"""查询编排服务：自然语言 → Intent → 编译 → 执行 → 结果记录。

编译失败或超出语义模型覆盖时，走降级路径（LLM 直接生成 SQL，标注未校验）。
"""
from __future__ import annotations

import asyncio
import json

from sqlalchemy.orm import Session

from .compiler.compiler import (
    CompileError,
    autocorrect_dimensions,
    check_coverage,
    compile_analysis,
    compile_intent,
    detect_ambiguity,
    detect_missing_dimensions,
    detect_semantic_conflicts,
    needs_coverage_verify,
)
from .analysis import analyze as local_analyze
from .executor.engine import ExecutionError, correct_and_execute, validate_readonly
from .llm.adapter import get_llm
from .llm.sanitizer import replace_pii
from .models import (
    CaliberDraft,
    ColumnMeta,
    Datasource,
    QueryRecord,
    SemanticModel,
    TableMeta,
    User,
)
from .db import SessionLocal
from .nl2sql.degrade import generate_sql
from .nl2sql.engine import (
    generate_intent,
    generate_intent_async,
    plan_question,
    plan_question_async,
    verify_intent_coverage,
    verify_intent_coverage_async,
)
from . import orchestrator
from .semantic.model import SemanticModelDef, SemanticModelError, parse_semantic_model


def _build_model_context(sm: SemanticModel) -> str:
    """构建语义模型摘要（业务名/描述）作为 LLM 注入上下文。"""
    try:
        m = parse_semantic_model(sm.yaml_content)
    except SemanticModelError:
        return ""
    lines = [f"模型 {m.name}（表 {m.table}）:"]
    for measure in m.measures:
        lines.append(f"  度量: {measure.business_name} = {measure.expression} ({measure.description})")
    for dim in m.dimensions:
        line = f"  维度: {dim.business_name} -> {dim.physical}"
        if dim.enum:
            enum_str = ", ".join(f"{k}={v}" for k, v in dim.enum.items())
            line += f" [取值: {enum_str}]"
        lines.append(line)
    for col in m.columns:
        line = f"  列: {col.business_name} -> {col.physical}"
        if col.enum:
            enum_str = ", ".join(f"{k}={v}" for k, v in col.enum.items())
            line += f" [取值: {enum_str}]"
        lines.append(line)
    for j in m.joins:
        lines.append(f"  关联: -> {j.model} (key={j.key}, {j.direction})")
    return "\n".join(lines)


def _load_columns(db: Session, datasource_id: int) -> list[ColumnMeta]:
    return (
        db.query(ColumnMeta)
        .join(TableMeta, ColumnMeta.table_id == TableMeta.id)
        .filter(TableMeta.datasource_id == datasource_id)
        .all()
    )


def _build_physical_schema(db: Session, datasource_id: int) -> dict[str, list[dict]]:
    """构建物理 schema（表名 → 列清单），经敏感对象黑名单过滤（is_sensitive 为 False）。"""
    schema: dict[str, list[dict]] = {}
    tables = db.query(TableMeta).filter(TableMeta.datasource_id == datasource_id).all()
    for t in tables:
        cols = (
            db.query(ColumnMeta)
            .filter(ColumnMeta.table_id == t.id, ColumnMeta.is_sensitive == False)  # noqa: E712
            .all()
        )
        schema[t.name] = [{"name": c.name, "type": c.type} for c in cols]
    return schema


def _do_degrade(db: Session, user: User, ds: Datasource, question: str) -> dict:
    """降级路径：LLM 直接生成 SQL，仅校验语法与字段存在性，标注未验证。

    语法/执行错误时带错误信息让 LLM 重写（最多 3 次），避免一次生成坏 SQL 就直接 400。
    """
    schema = _build_physical_schema(db, ds.id)
    if not schema:
        raise ExecutionError("该数据源尚无元数据，无法降级生成 SQL")
    columns = _load_columns(db, ds.id)

    sql = None
    result = None
    last_err = None
    for attempt in range(3):
        try:
            sql = generate_sql(question, schema, ds.type, error_hint=last_err)
            validate_readonly(sql, ds.type)
            result = correct_and_execute(ds, sql, columns)
            break
        except (ExecutionError, ValueError) as e:
            last_err = str(e)
            if attempt == 2:
                raise ExecutionError(f"降级路径未能生成可执行 SQL：{last_err}") from e

    if result is None:
        raise ExecutionError("降级路径未能生成可执行 SQL")

    # 降级成功且行数>0 → 同步提交口径草稿
    if result["row_count"] > 0:
        db.add(
            CaliberDraft(
                measure_name="",  # 由管理员裁决时补全
                expression=sql,
                source="degrade",
                source_question=question,
                degrade_sql=sql,
                datasource_id=ds.id,
                status="pending",
            )
        )
        db.commit()

    record = QueryRecord(
        user_id=user.id,
        question=question,
        intent_json="",
        sql=result["sql"],
        source="degrade",
        semantic_model_name="",
        semantic_model_version=None,
        join_path="",
        caliber_source="degrade",
        status="corrected" if result["corrected"] else "success",
        correction_count=result["correction_count"],
        row_count=result["row_count"],
    )
    db.add(record)
    db.commit()

    return {
        "sql": result["sql"],
        "columns": result["columns"],
        "rows": result["rows"],
        "row_count": result["row_count"],
        "truncated": result["truncated"],
        "source": "degrade",
        "caliber_source": "degrade",
        "semantic_model_name": "",
        "semantic_model_version": None,
        "join_path": "",
        "corrected": result["corrected"],
        "correction_count": result["correction_count"],
    }


def _generate_conclusion(question: str, analysis_type: str, facts: dict) -> str:
    """LLM 措辞：只拿分档事实（方向×幅度）+ 问题，写结论句，不碰绝对数值。"""
    facts_str = json.dumps(facts, ensure_ascii=False)
    prompt = (
        f"用户的数据分析问题是：{question}\n"
        f"分析类型：{analysis_type}\n"
        f"本地计算出的相对事实（方向×幅度档位）：{facts_str}\n\n"
        "请用一句中文给出结论（不要编造具体数值，只基于上面的事实概括）。"
    )
    try:
        conclusion = get_llm().chat_text(
            [{"role": "system", "content": "你是数据分析助手，给出简洁客观的结论。"},
             {"role": "user", "content": replace_pii(prompt)}],
            temperature=0.3,
        ).strip()
    except Exception:
        conclusion = "（结论生成失败）"
    return conclusion


def _backfill_local_number(analysis_type: str, analyzed: dict, conclusion: str) -> str:
    """本地回填关键数值到结论（数值一律本地生成，不经 LLM，防止答案被埋没成明细行）。"""
    supporting = analyzed.get("supporting") or {}
    if analysis_type == "concentration" and supporting.get("top_ratio") is not None:
        return f"{conclusion}（头部合计占比 {supporting['top_ratio']:.1%}）"
    return conclusion


def _do_analysis(db: Session, user: User, ds: Datasource, intent: dict, question: str, model_defs, reasoning: str = "") -> dict:
    """抽象分析：编译基础查询 → 执行 → 本地分析 → 分档事实 → LLM 措辞 → 返回结论 + 支撑数据。"""
    analysis_info = compile_analysis(intent, model_defs, dialect=ds.type)

    columns = _load_columns(db, ds.id)
    result = correct_and_execute(ds, analysis_info["sql"], columns)

    total_result = None
    if analysis_info.get("extra_sql"):
        try:
            total_result = correct_and_execute(ds, analysis_info["extra_sql"], columns)
        except Exception:  # noqa: BLE001
            total_result = None

    analyzed = local_analyze(analysis_info, result, total_result)
    conclusion = _generate_conclusion(question, analysis_info["type"], analyzed["facts"])
    conclusion = _backfill_local_number(analysis_info["type"], analyzed, conclusion)

    # 记录
    db.add(QueryRecord(
        user_id=user.id,
        question=question,
        intent_json=json.dumps(intent, ensure_ascii=False),
        sql=result["sql"],
        source="analysis",
        semantic_model_name="",
        semantic_model_version=None,
        join_path="",
        caliber_source="model",
        status="success",
        correction_count=result["correction_count"],
        row_count=result["row_count"],
    ))
    db.commit()

    return {
        "sql": result["sql"],
        "source": "analysis",
        "reasoning": reasoning,
        "analysis": {
            "type": analysis_info["type"],
            "conclusion": conclusion,
            "facts": analyzed["facts"],
            "supporting": analyzed["supporting"],
        },
        "columns": result["columns"],
        "rows": result["rows"],
        "row_count": result["row_count"],
        "truncated": result["truncated"],
        "caliber_source": "model",
        "semantic_model_name": "",
        "semantic_model_version": None,
        "join_path": "",
        "corrected": result["corrected"],
        "correction_count": result["correction_count"],
    }


def _load_models_context(db: Session, ds: Datasource) -> tuple[list[SemanticModel], list[SemanticModelDef], str]:
    """取该数据源已生效的语义模型，返回 (models, model_defs, context)。"""
    models = db.query(SemanticModel).filter(
        SemanticModel.datasource_id == ds.id,
        SemanticModel.status == "active",
    ).all()
    if not models:
        return [], [], ""
    model_defs: list[SemanticModelDef] = []
    context_parts: list[str] = []
    for sm in models:
        try:
            model_defs.append(parse_semantic_model(sm.yaml_content))
        except SemanticModelError:
            continue
        ctx = _build_model_context(sm)
        if ctx:
            context_parts.append(ctx)
    return models, model_defs, "\n\n".join(context_parts)


def _run_with_intent(
    db: Session,
    user: User,
    ds: Datasource,
    intent: dict,
    reasoning: str,
    question: str,
    model_defs: list[SemanticModelDef],
    models: list[SemanticModel],
) -> dict:
    """拿到 Intent 之后的确定性环节：澄清检测 → 匹配检查 → 分析/编译/执行/记录。"""
    # 澄清追问：二档模糊词或缺关键参数 → 返回追问，不编译、不降级
    clarifies = intent.get("clarify_questions") or []
    if clarifies and not (intent.get("measures") or intent.get("analysis")):
        return {
            "needs_clarification": True,
            "questions": clarifies,
            "reasoning": reasoning,
        }

    # 确定性维度消歧：问题用简称（如「州」）命中多个维度 → 追问，绝不静默选第一个
    intent = autocorrect_dimensions(question, intent, model_defs)
    ambig = detect_ambiguity(question, intent, model_defs)
    if ambig and not (intent.get("analysis")):
        return {
            "needs_clarification": True,
            "questions": ambig,
            "reasoning": reasoning,
        }

    # 确定性语义冲突：主语实体未建模（谁/哪位 + 无维度）→ 追问，防 LLM 静默幻觉
    conflicts = detect_semantic_conflicts(question, intent, model_defs)
    if conflicts and not (intent.get("analysis")):
        return {
            "needs_clarification": True,
            "questions": conflicts,
            "reasoning": reasoning,
        }

    # 客观匹配检查：意图一个度量/维度都没命中语义模型 → 明确提示，不降级、不执行
    cov = check_coverage(intent, model_defs)
    if cov["all_unmatched"]:
        raise ExecutionError(
            f"你的问题没有匹配到当前数据源的任何已定义度量/维度"
            f"（未匹配: {', '.join(cov['unmatched'][:5])}）。"
            f"可能是 ①与数据源无关 ②所需字段未建模 ③用词不同，请确认数据源或换一种问法。"
        )

    # 抽象分析（趋势/分布/波动/集中度/对比差值）
    if intent.get("analysis"):
        return _do_analysis(db, user, ds, intent, question, model_defs, reasoning)

    # 编译（尝试覆盖内）
    try:
        compiled = compile_intent(intent, model_defs, dialect=ds.type)
    except CompileError:
        # 编译失败 → 降级
        return _do_degrade(db, user, ds, question)

    # 执行（含纠错）
    columns = _load_columns(db, ds.id)
    result = correct_and_execute(ds, compiled.sql, columns)

    # 记录（覆盖内）
    sm = next((m for m in models if m.name == intent.get("models", [None])[0]), models[0])
    record = QueryRecord(
        user_id=user.id,
        question=question,
        intent_json=json.dumps(intent, ensure_ascii=False),
        sql=result["sql"],
        source="compile",
        semantic_model_name=sm.name,
        semantic_model_version=sm.version,
        join_path=compiled.join_path,
        caliber_source=compiled.caliber_source,
        status="corrected" if result["corrected"] else "success",
        correction_count=result["correction_count"],
        row_count=result["row_count"],
    )
    db.add(record)
    db.commit()

    return {
        "sql": result["sql"],
        "columns": result["columns"],
        "rows": result["rows"],
        "row_count": result["row_count"],
        "truncated": result["truncated"],
        "source": "compile",
        "reasoning": reasoning,
        "caliber_source": compiled.caliber_source,
        "semantic_model_name": sm.name,
        "semantic_model_version": sm.version,
        "join_path": compiled.join_path,
        "corrected": result["corrected"],
        "correction_count": result["correction_count"],
    }


def _coverage_clarify(uncovered: list[str], reasoning: str) -> dict:
    return {
        "needs_clarification": True,
        "questions": [{
            "question": f"问题涉及的「{'、'.join(uncovered)}」在当前数据源中未建模，请确认查询对象或换一种问法",
            "options": [],
            "slot": "dimension",
        }],
        "reasoning": reasoning,
    }


COVERAGE_VERIFY_MODE = "always"  # "always" 生成后必审 | "risky_only" 仅高风险词触发


def _coverage_check(question: str, intent: dict, model_defs, context: str) -> list[str]:
    """同步覆盖校验（默认生成后必审）：返回未覆盖概念列表（空 = 无需追问）。"""
    if COVERAGE_VERIFY_MODE == "risky_only" and not needs_coverage_verify(question, intent, model_defs):
        return []
    return verify_intent_coverage(question, intent, context)


async def _coverage_check_async(question: str, intent: dict, model_defs, context: str) -> list[str]:
    """异步覆盖校验（可取消）。"""
    if COVERAGE_VERIFY_MODE == "risky_only" and not needs_coverage_verify(question, intent, model_defs):
        return []
    return await verify_intent_coverage_async(question, intent, context)


def _run_multi_if_needed(db, user, ds, question, context, models, model_defs):
    """规划 + 编排：若是多步问题返回 multi 结果，否则返回 None（走原单查询链路）。"""
    plan = plan_question(question, context)
    if not plan.get("is_multi_step") or len(plan.get("steps", [])) < 2:
        return None
    return _run_multi(db, user, ds, plan, models, model_defs)


def _run_multi(db, user, ds, plan, models, model_defs):
    """按 plan 逐步执行，中间结果域内流转，不回传 LLM。"""
    ctx = {}
    steps_out = []
    for st in plan.get("steps", []):
        op = st.get("op", "query")
        try:
            result = orchestrator.execute_op(
                db, ds, st, ctx, model_defs,
                lambda q: run_query(db, user, ds, q, _skip_plan=True),
            )
        except Exception as e:  # noqa: BLE001
            result = {"sql": "", "columns": [], "rows": [], "row_count": 0, "error": str(e)}
        if result.get("needs_clarification"):
            return result  # 中间步歧义 → 终止并返回追问
        ctx[st["output"]] = orchestrator.extract_output(result, st.get("output_kind"))
        steps_out.append({
            "step": st["step"],
            "question": st["question"],
            "op": op,
            "result": result,
        })
    return {"multi": True, "steps": steps_out}


def run_query(db: Session, user: User, ds: Datasource, question: str, _skip_plan: bool = False) -> dict:
    models, model_defs, context = _load_models_context(db, ds)

    if not models:
        return _do_degrade(db, user, ds, question)

    if not _skip_plan:
        multi = _run_multi_if_needed(db, user, ds, question, context, models, model_defs)
        if multi is not None:
            return multi

    intent, reasoning = generate_intent(question, context)

    # A: 维度丢失检测（纯代码，零成本）：问题里提到、意图未覆盖的维度 → 追问
    missing = detect_missing_dimensions(question, intent, model_defs)
    if missing:
        return {"needs_clarification": True, "questions": missing, "reasoning": reasoning}

    # B: 独立覆盖校验（生成后必审，+1 LLM）
    uncovered = _coverage_check(question, intent, model_defs, context)
    if uncovered:
        return _coverage_clarify(uncovered, reasoning)
    return _run_with_intent(db, user, ds, intent, reasoning, question, model_defs, models)


_EXECUTE_TIMEOUT_SECONDS = 130


def _run_in_fresh_session(fn, user: User, ds: Datasource, *args, **kwargs) -> dict:
    """在独立 Session 中执行写库流程，避免流式取消时跨线程共享/提前关闭会话。"""
    db = SessionLocal()
    try:
        u = db.get(User, user.id)
        return fn(db, u, ds, *args, **kwargs)
    finally:
        db.close()


async def _execute_with_timeout(fn, *args, **kwargs):
    """在独立线程跑同步流程并加超时；超时返回 None（线程仍在后台，无法硬中断）。"""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(fn, *args, **kwargs),
            timeout=_EXECUTE_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return None


async def run_query_stream(db: Session, user: User, ds: Datasource, question: str):
    """异步流式查询：yield (event, data)。generate_intent 为异步调用，可被客户端断开取消。"""
    models, model_defs, context = _load_models_context(db, ds)
    if not models:
        result = await _execute_with_timeout(_run_in_fresh_session, _do_degrade, user, ds, question)
        if result is None:
            yield "error", "查询执行超时"
            return
        yield "result", result
        return

    yield "status", {"phase": "thinking"}

    # 分步规划（异步，可取消）：多步问题走编排，单问题走原链路
    plan = await plan_question_async(question, context)
    if plan.get("is_multi_step") and len(plan.get("steps", [])) >= 2:
        multi = await _execute_with_timeout(
            _run_in_fresh_session, _run_multi, user, ds, plan, models, model_defs
        )
        if multi is None:
            yield "error", "分步执行超时"
            return
        yield "result", multi
        return

    intent, reasoning = await generate_intent_async(question, context)
    yield "status", {"phase": "intent_done", "reasoning": reasoning}

    # A: 维度丢失检测（纯代码，零成本）
    missing = detect_missing_dimensions(question, intent, model_defs)
    if missing:
        yield "result", {"needs_clarification": True, "questions": missing, "reasoning": reasoning}
        return

    # B: 独立覆盖校验（生成后必审）
    uncovered = await _coverage_check_async(question, intent, model_defs, context)
    if uncovered:
        yield "result", _coverage_clarify(uncovered, reasoning)
        return

    result = await _execute_with_timeout(
        _run_in_fresh_session, _run_with_intent, user, ds, intent, reasoning, question, model_defs, models
    )
    if result is None:
        yield "error", "查询执行超时"
        return
    yield "result", result
