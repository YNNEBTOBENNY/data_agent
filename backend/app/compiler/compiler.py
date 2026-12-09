"""意图编译器：Intent → 方言 SQL（确定性，纯代码，无 LLM）。

同一 Intent + 同一语义模型 = 永远相同的 SQL。
支持：度量聚合 + 维度分组 + 过滤 + 时间范围 + 排序/限量 + 比值占比 + 同比环比(窗口) +
多表 join + 会话级临时口径 override。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlglot
from sqlglot import exp

from ..semantic.model import Dimension, Measure, SemanticModelDef


class CompileError(Exception):
    pass


@dataclass
class CompiledResult:
    sql: str
    join_path: str
    caliber_source: str  # model | temporary | degrade


def _quote(ident: str, dialect: str) -> str:
    if dialect == "mysql":
        return "`" + ident.replace("`", "``") + "`"
    return '"' + ident.replace('"', '""') + '"'


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _qualified(alias: str, column: str, dialect: str) -> str:
    return f"{_quote(alias, dialect)}.{_quote(column, dialect)}"


def _qualify_expr(expression: str, alias: str, dialect: str) -> str:
    """把度量表达式里未限定的列名加上表别名前缀。"""
    tree = sqlglot.parse_one(expression, read=dialect)
    for col in tree.find_all(exp.Column):
        if not col.args.get("table"):
            col.set("table", sqlglot.to_identifier(alias))
    return tree.sql(dialect=dialect)


# ---------- 时间 ----------

def _resolve_time_range(time_range: dict | None, field: str) -> str | None:
    """把相对/绝对时间范围转成 WHERE 片段。相对时间按 Python 本地日期计算。"""
    if not time_range or not field:
        return None
    t = time_range.get("type")
    today = datetime.now().date()
    if t == "last_month":
        first = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
        next_first = today.replace(day=1)
        return f"{field} >= {_lit(str(first))} AND {field} < {_lit(str(next_first))}"
    if t == "last_week":
        monday = today - timedelta(days=today.weekday())
        prev_monday = monday - timedelta(days=7)
        return f"{field} >= {_lit(str(prev_monday))} AND {field} < {_lit(str(monday))}"
    if t == "this_year":
        return f"{field} >= {_lit(str(today.replace(month=1, day=1)))}"
    if t == "between":
        start = time_range.get("start")
        end = time_range.get("end")
        if start and end:
            # end 为纯日期时（如 2018-01-31）视为"该日全天"，补到 23:59:59，避免漏掉当天
            end = str(end).strip()
            if re.match(r"^\d{4}-\d{2}-\d{2}$", end):
                end = end + " 23:59:59"
            return f"{field} >= {_lit(str(start))} AND {field} <= {_lit(end)}"
    return None


def _period_expr(field_sql: str, granularity: str, dialect: str) -> str:
    """周期截断：把时间列截断到 小时/天/周/月/季/年。"""
    if dialect == "mysql":
        if granularity == "hour":
            return f"DATE_FORMAT({field_sql}, '%Y-%m-%d %H:00')"
        if granularity == "day":
            return f"DATE_FORMAT({field_sql}, '%Y-%m-%d')"
        if granularity == "week":
            return f"DATE_FORMAT({field_sql}, '%x-W%v')"
        if granularity == "month":
            return f"DATE_FORMAT({field_sql}, '%Y-%m')"
        if granularity == "quarter":
            return f"CONCAT(YEAR({field_sql}), '-Q', QUARTER({field_sql}))"
        return f"YEAR({field_sql})"
    # postgres
    if granularity == "hour":
        return f"to_char({field_sql}, 'YYYY-MM-DD HH24:00')"
    if granularity == "day":
        return f"to_char({field_sql}, 'YYYY-MM-DD')"
    if granularity == "week":
        return f"to_char({field_sql}, 'IYYY-IW')"
    if granularity == "month":
        return f"to_char({field_sql}, 'YYYY-MM')"
    if granularity == "quarter":
        return f"to_char({field_sql}, 'YYYY\"-Q\"Q')"
    return f"to_char({field_sql}, 'YYYY')"


def _duration_expr(start_sql: str, end_sql: str, unit: str, dialect: str) -> str:
    """时间差表达式（second/minute/hour）。"""
    if dialect == "mysql":
        sql_unit = {"second": "SECOND", "minute": "MINUTE", "hour": "HOUR"}.get(unit, "MINUTE")
        return f"TIMESTAMPDIFF({sql_unit}, {start_sql}, {end_sql})"
    factor = {"second": 1, "minute": 60, "hour": 3600}.get(unit, 60)
    return f"EXTRACT(EPOCH FROM ({end_sql} - {start_sql})) / {factor}"


# ---------- 模型/字段解析 ----------

def _find_measure(models: list[SemanticModelDef], name: str):
    for m in models:
        for measure in m.measures:
            if measure.business_name == name:
                return m, measure
    return None, None


def _find_measures(models: list[SemanticModelDef], name: str):
    return [(m, ms) for m in models for ms in m.measures if ms.business_name == name]


def _resolve_measure(intent: dict, models: list[SemanticModelDef], name: str):
    """解析度量：优先按 intent.models 消歧；歧义时抛错（走降级），绝不静默取第一个。"""
    matches = _find_measures(models, name)
    if not matches:
        return None, None
    if intent.get("models"):
        limited = [(m, ms) for m, ms in matches if m.name in intent["models"]]
        if limited:
            matches = limited
    if len(matches) > 1:
        names = [m.name for m, _ in matches]
        raise CompileError(f"度量「{name}」在多个语义模型中定义（{', '.join(names)}），语义歧义")
    return matches[0]


def _find_dimension(models: list[SemanticModelDef], name: str):
    for m in models:
        for d in m.dimensions:
            if d.business_name == name:
                return m, d.physical
    for m in models:
        for c in m.columns:
            if c.business_name == name:
                return m, c.physical
    return None, None


def _find_dimensions(models: list[SemanticModelDef], name: str):
    """收集所有匹配（维度 + 列），按 (模型名, 物理列) 去重。"""
    result: list = []
    seen: set = set()
    for m in models:
        for d in m.dimensions:
            if d.business_name == name and (m.name, d.physical) not in seen:
                seen.add((m.name, d.physical))
                result.append((m, d.physical))
    for m in models:
        for c in m.columns:
            if c.business_name == name and (m.name, c.physical) not in seen:
                seen.add((m.name, c.physical))
                result.append((m, c.physical))
    return result


def _resolve_dimension(intent: dict, models: list[SemanticModelDef], name: str):
    """解析维度/字段：优先按 intent.models 消歧；歧义时抛错（走降级）。"""
    matches = _find_dimensions(models, name)
    if not matches:
        return None, None
    if intent.get("models"):
        limited = [(m, p) for m, p in matches if m.name in intent["models"]]
        if limited:
            matches = limited
    if len(matches) > 1:
        names = [m.name for m, _ in matches]
        raise CompileError(f"维度「{name}」在多个语义模型中定义（{', '.join(names)}），语义歧义")
    return matches[0]


def _find_field_enum(models: list[SemanticModelDef], name: str) -> dict:
    """查找字段的枚举映射（业务词 → 物理值）。"""
    for m in models:
        for d in m.dimensions:
            if d.business_name == name and d.enum:
                return d.enum
    for m in models:
        for c in m.columns:
            if c.business_name == name and c.enum:
                return c.enum
    return {}


def _translate_enum_value(models: list[SemanticModelDef], field: str, value: str):
    """把业务词翻译成物理值（如 现金→2、是→Yes）。命中枚举则返回物理值，否则原样返回。"""
    enum = _find_field_enum(models, field)
    if enum and value in enum:
        return enum[value]
    return value


def _lit_value(v) -> str:
    """值转 SQL 字面量：数值不加引号，字符串加引号。"""
    if isinstance(v, (int, float)):
        return str(v)
    return _lit(str(v))


def _as_value_list(value) -> list:
    """把 filter 的 value 归一化为列表（支持 list / 逗号分隔字符串）。"""
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [v.strip() for v in str(value).split(",") if v.strip()]


def _resolve_field_physical(model: SemanticModelDef, business_name: str) -> str | None:
    for d in model.dimensions:
        if d.business_name == business_name:
            return d.physical
    for c in model.columns:
        if c.business_name == business_name:
            return c.physical
    return None


def check_coverage(intent: dict, models: list[SemanticModelDef]) -> dict:
    """客观检查意图对语义模型的字段匹配情况（纯代码，不涉及 LLM 判断）。

    返回 {matched, unmatched, all_unmatched}。
    all_unmatched=True 表示意图里引用的度量/维度/过滤字段一个都没在语义模型里定义，
    这是"问题与数据源无关 / 字段未建模 / 用词不同"的客观信号。
    """
    measure_names = {ms.business_name for m in models for ms in m.measures}
    field_names = set()
    for m in models:
        for d in m.dimensions:
            field_names.add(d.business_name)
        for c in m.columns:
            field_names.add(c.business_name)

    refs: list[str] = []
    refs += [r for r in (intent.get("measures") or []) if r]
    refs += [r for r in (intent.get("dimensions") or []) if r]
    for f in intent.get("filters") or []:
        if f.get("field"):
            refs.append(f["field"])
    tr = intent.get("time_range")
    if tr and tr.get("field"):
        refs.append(tr["field"])
    tg = intent.get("time_group")
    if tg and tg.get("field"):
        refs.append(tg["field"])
    for d in intent.get("derived_measures") or []:
        if d.get("measure"):
            refs.append(d["measure"])
        for k in ("start_field", "end_field"):
            if d.get(k):
                refs.append(d[k])
    analysis = intent.get("analysis") or {}
    if analysis.get("measure"):
        refs.append(analysis["measure"])
    if analysis.get("compare_measure"):
        refs.append(analysis["compare_measure"])
    if analysis.get("time_field"):
        refs.append(analysis["time_field"])
    if analysis.get("dimension"):
        refs.append(analysis["dimension"])
    for f in (analysis.get("filter"), analysis.get("compare_filter")):
        if f and f.get("field"):
            refs.append(f["field"])

    if not refs:
        return {"matched": [], "unmatched": [], "all_unmatched": True}

    matched = [r for r in refs if r in measure_names or r in field_names]
    unmatched = [r for r in refs if r not in measure_names and r not in field_names]
    return {"matched": matched, "unmatched": unmatched, "all_unmatched": len(unmatched) == len(refs)}


def _ambiguous_token(name: str, question: str) -> str:
    """返回 name 在 question 中出现的最长后缀/前缀（即用户实际使用的简称）。"""
    best = ""
    for i in range(1, len(name) + 1):
        if name[-i:] in question:
            best = name[-i:]
    for i in range(1, len(name) + 1):
        if name[:i] in question and len(name[:i]) > len(best):
            best = name[:i]
    return best


def _dimension_names(models: list[SemanticModelDef]) -> list[str]:
    names: list[str] = []
    for m in models:
        for d in m.dimensions:
            names.append(d.business_name)
        for c in m.columns:
            names.append(c.business_name)
    return list(dict.fromkeys(names))


def _all_business_names(models: list[SemanticModelDef]) -> list[str]:
    """所有业务名：度量 + 维度 + 列（覆盖比对用）。"""
    names: list[str] = []
    for m in models:
        for ms in m.measures:
            names.append(ms.business_name)
        for d in m.dimensions:
            names.append(d.business_name)
        for c in m.columns:
            names.append(c.business_name)
    return list(dict.fromkeys(names))


def autocorrect_dimensions(question: str, intent: dict, models: list[SemanticModelDef]) -> dict:
    """确定性修正：若问题里出现完整维度名，而意图选的是另一个同源维度（如「各卖家城市的营收」
    里 LLM 误选「卖家州」），则把维度改回问题里明确写出的那个，防 LLM 误选。"""
    dims = intent.get("dimensions") or []
    if not dims:
        return intent
    names = _dimension_names(models)
    new_dims = list(dims)
    changed = False
    for i, d in enumerate(dims):
        if not d or d in question:
            continue
        token = _ambiguous_token(d, question)
        if not token:
            continue
        candidates = [n for n in names if n != d and (n.endswith(token) or n.startswith(token))]
        exact = [c for c in candidates if c in question]
        if exact:
            new_dims[i] = exact[0]
            changed = True
    if not changed:
        return intent
    out = dict(intent)
    out["dimensions"] = new_dims
    return out


def detect_ambiguity(question: str, intent: dict, models: list[SemanticModelDef]) -> list[dict]:
    """确定性消歧检查（纯代码，不涉及 LLM 判断）。

    意图引用的维度，若其完整业务名未出现在原始问题中，而问题里的简称（后缀/前缀）
    同时是多个维度业务名的公共部分，且问题里**没有出现任何一个候选的完整名**，
    则判定为语义歧义，返回追问；否则返回空列表。
    防止 LLM 在生成 Intent 时静默把「州」消歧成「卖家州/客户州」这类静默错误。
    """
    names = _dimension_names(models)
    refs = [r for r in (intent.get("dimensions") or []) if r]
    questions: list[dict] = []
    for d in refs:
        if not d or d in question:
            continue
        token = _ambiguous_token(d, question)
        if not token:
            continue
        candidates = [n for n in names if n != d and (n.endswith(token) or n.startswith(token))]
        if not candidates:
            continue
        # 问题里已出现某个候选的完整名 → 用户是明确的，非歧义（交由 autocorrect 修正）
        if any(c in question for c in candidates):
            continue
        options = sorted({d, *candidates})
        questions.append({
            "question": f"「{token}」有歧义，请确认具体指哪个维度",
            "options": options,
            "slot": "dimension",
        })
    return questions


def _collect_intent_refs(intent: dict) -> set[str]:
    """收集 intent 里引用的所有业务名（度量 + 维度类字段），用于覆盖比对。"""
    covered: set[str] = set()
    covered.update(r for r in (intent.get("measures") or []) if r)
    covered.update(r for r in (intent.get("dimensions") or []) if r)
    for f in intent.get("filters") or []:
        if f.get("field"):
            covered.add(f["field"])
    tr = intent.get("time_range")
    if tr and tr.get("field"):
        covered.add(tr["field"])
    tg = intent.get("time_group")
    if tg and tg.get("field"):
        covered.add(tg["field"])
    analysis = intent.get("analysis") or {}
    if analysis.get("dimension"):
        covered.add(analysis["dimension"])
    if analysis.get("time_field"):
        covered.add(analysis["time_field"])
    # 派生度量里的度量 + 过滤字段 + 起止字段（如「现金占比」的 numerator）
    for d in intent.get("derived_measures") or []:
        for ref in (d.get("numerator"), d.get("denominator"), d):
            if isinstance(ref, dict):
                if ref.get("measure"):
                    covered.add(ref["measure"])
                f = ref.get("filter")
                if isinstance(f, dict) and f.get("field"):
                    covered.add(f["field"])
        if d.get("start_field"):
            covered.add(d["start_field"])
        if d.get("end_field"):
            covered.add(d["end_field"])
    return covered


def detect_missing_dimensions(question: str, intent: dict, models: list[SemanticModelDef]) -> list[dict]:
    """确定性覆盖校验（纯代码）：问题里提到、但意图未覆盖的维度词（LLM 静默丢弃维度）。

    与 detect_ambiguity 互补：detect_ambiguity 查「意图有维度、问题用简称」的歧义；
    本函数查「问题里提到维度（全称或简称）、意图里却没有任何对应维度」的丢失。
    """
    names = _dimension_names(models)  # 维度 + 列（不含度量，度量丢失由独立校验器兜底）
    covered = _collect_intent_refs(intent)  # 所有引用（含度量）

    missing: list[str] = []
    for name in names:
        if name in question:
            # 完整维度/列名出现在问题里，但未覆盖，且不是某个已覆盖词的子串（如「月费」是「月费总额」的子串）
            if name not in covered and not any(name in c for c in covered):
                missing.append(name)
            continue
        token = _ambiguous_token(name, question)
        if not token:
            continue
        # token 本身若是某个已覆盖词（如度量「订单数」）的子串，说明它是那个词的简称，不是维度丢失
        if any(token in c for c in covered):
            continue
        siblings = {n for n in names if token in n}
        # 简称（含单字简称）确实指向某维度，但含该简称的维度一个都没被覆盖 → 丢失
        if siblings and not any(s in covered for s in siblings):
            missing.append(token)

    seen: set[str] = set()
    out: list[dict] = []
    for m in missing:
        if m in seen:
            continue
        seen.add(m)
        out.append({
            "question": f"问题里的「{m}」没有在查询中体现，请确认是否遗漏该维度",
            "options": [],
            "slot": "dimension",
        })
    return out


_PERSON_SEEKING_RE = re.compile(r"谁|哪位|哪个人|哪一个|哪个司机|哪个客户|哪个用户|哪个卖家")


def detect_semantic_conflicts(question: str, intent: dict, models: list[SemanticModelDef]) -> list[dict]:
    """确定性语义冲突检查（纯代码）：返回追问列表。

    针对「主语实体未建模」：问题明显在追问某个个体（谁/哪位/哪个…），
    但意图里没有维度、只回标量聚合——很可能是 LLM 把未建模的主语（如「司机」）
    丢弃后用了看似相关的度量替代，属静默幻觉，需向用户确认。
    """
    questions: list[dict] = []
    dims = [d for d in (intent.get("dimensions") or []) if d]
    # 有维度诉求（分组/排序到某个维度）时不算无主语，跳过
    order_fields = [o.get("field") for o in (intent.get("order_by") or []) if o.get("field")]
    dim_names = {d.business_name for m in models for d in m.dimensions}
    has_entity_dim = bool(dims) or any(f in dim_names for f in order_fields)

    if _PERSON_SEEKING_RE.search(question) and not has_entity_dim:
        questions.append({
            "question": "问题追问的是具体个体（谁/哪位），但当前数据源没有对应的个体维度，请确认查询对象",
            "options": [],
            "slot": "dimension",
        })
    return questions


_ENTITY_SUPERLATIVE_RE = re.compile(r"最.{0,8}的|哪个|哪些")


def needs_coverage_verify(question: str, intent: dict, models: list[SemanticModelDef]) -> bool:
    """确定性门控：是否需要调用 LLM 做「问题→模型」覆盖校验（缺陷 9 兜底）。

    触发条件（任一）：
    1. 问题含实体/最高级追问（最…的 / 谁 / 哪位 / 哪个 / 哪些），但意图没有维度覆盖该主语；
    2. 意图部分未匹配（引用了一些未定义的字段，但非全部未匹配）。
    """
    dims = [d for d in (intent.get("dimensions") or []) if d]
    if _ENTITY_SUPERLATIVE_RE.search(question):
        if not (dims and any(d in question for d in dims)):
            return True
    cov = check_coverage(intent, models)
    if cov["matched"] and cov["unmatched"]:
        return True
    return False


def compile_analysis(intent: dict, models: list[SemanticModelDef], dialect: str) -> dict:
    """编译抽象分析的基础查询。返回 {type, sql, kind, extra_sql?}。

    kind 表示基础查询返回的形态：single_value / time_series / raw_values / top_n。
    本地分析模块（app/analysis.py）根据 kind 对结果做统计计算并分档。
    """
    analysis = intent.get("analysis") or {}
    atype = analysis.get("type")
    measure_name = analysis.get("measure")
    if not atype or not measure_name:
        raise CompileError("analysis 缺少 type 或 measure")

    model_map = {x.name: x for x in models}

    # distribution 的 measure 是「原始数值列」，其他 type 的 measure 是「聚合度量」
    if atype == "distribution":
        dm, dphysical = _resolve_dimension(intent, models, measure_name)
        if dphysical is None:
            raise CompileError(f"字段「{measure_name}」未在语义模型中定义为数值列")
        raw_col = _qualified(dm.name, dphysical, dialect)
        from_clause, joins, _ = _build_from_and_joins(dm, model_map, dialect, {dm.name})
        sql = f"SELECT {raw_col} AS \"value\" FROM {' '.join([from_clause] + joins)} LIMIT 10000"
        return {"type": atype, "sql": sql, "kind": "raw_values"}

    m, measure = _resolve_measure(intent, models, measure_name)
    if measure is None:
        raise CompileError(f"度量「{measure_name}」未在语义模型中定义")
    measure_expr = _qualify_expr(measure.expression, m.name, dialect)

    referenced = {m.name}
    base = m

    def _from_clause() -> str:
        from_clause, joins, _ = _build_from_and_joins(base, model_map, dialect, referenced)
        parts = [from_clause] + joins
        return " ".join(parts)

    if atype == "difference":
        a_expr = measure_expr
        if analysis.get("filter"):
            a_expr = _conditional_aggregate(measure.expression, analysis["filter"], m, models, dialect)

        compare_measure_name = analysis.get("compare_measure")
        compare_filter = analysis.get("compare_filter")
        if compare_measure_name:
            cm, cm_measure = _resolve_measure(intent, models, compare_measure_name)
            if cm_measure is None:
                raise CompileError(f"度量「{compare_measure_name}」未在语义模型中定义")
            referenced.add(cm.name)
            b_expr = _qualify_expr(cm_measure.expression, cm.name, dialect)
            if compare_filter:
                b_expr = _conditional_aggregate(cm_measure.expression, compare_filter, cm, models, dialect)
        elif compare_filter:
            b_expr = _conditional_aggregate(measure.expression, compare_filter, m, models, dialect)
        else:
            raise CompileError("difference 需要 compare_measure 或 compare_filter")

        sql = f"SELECT ({a_expr}) AS \"a\", ({b_expr}) AS \"b\", ({a_expr}) - ({b_expr}) AS \"差值\" FROM {_from_clause()}"
        return {"type": atype, "sql": sql, "kind": "single_value"}

    if atype in ("trend", "volatility"):
        time_field = analysis.get("time_field")
        granularity = analysis.get("granularity", "day")
        tm, physical = _resolve_dimension(intent, models, time_field)
        if physical is None:
            raise CompileError(f"时间字段「{time_field}」未在语义模型中定义")
        referenced.add(tm.name)
        tq = _qualified(tm.name, physical, dialect)
        period = _period_expr(tq, granularity, dialect)
        sql = (
            f"SELECT {period} AS \"period\", {measure_expr} AS \"value\" "
            f"FROM {_from_clause()} GROUP BY {period} ORDER BY {period}"
        )
        return {"type": atype, "sql": sql, "kind": "time_series"}

    if atype == "concentration":
        dim_name = analysis.get("dimension")
        top_n = analysis.get("top_n", 10)
        dm, dphysical = _resolve_dimension(intent, models, dim_name)
        if dphysical is None:
            raise CompileError(f"维度「{dim_name}」未在语义模型中定义")
        referenced.add(dm.name)
        dq = _qualified(dm.name, dphysical, dialect)
        sql = (
            f"SELECT {dq} AS \"dimension\", {measure_expr} AS \"value\" "
            f"FROM {_from_clause()} GROUP BY {dq} ORDER BY {measure_expr} DESC LIMIT {int(top_n)}"
        )
        total_sql = f"SELECT {measure_expr} AS \"total\" FROM {_from_clause()}"
        return {"type": atype, "sql": sql, "extra_sql": total_sql, "kind": "top_n"}

    raise CompileError(f"不支持的 analysis 类型: {atype}")


def _base_model(intent: dict, models: list[SemanticModelDef], model_map: dict) -> SemanticModelDef:
    if intent.get("models"):
        m = model_map.get(intent["models"][0])
        if m:
            return m
    for name in intent.get("measures", []) or []:
        m, _ = _find_measure(models, name)
        if m:
            return m
    for name in intent.get("dimensions", []) or []:
        m, _ = _find_dimension(models, name)
        if m:
            return m
    return models[0]


def _build_join_graph(models: list[SemanticModelDef]) -> dict:
    """构建有向 join 邻接表：{模型名: [(目标模型名, key, foreign_key, direction), ...]}"""
    graph: dict = {}
    for m in models:
        edges = [(j.model, j.key, j.foreign_key or j.key, j.direction) for j in m.joins]
        graph[m.name] = edges
    return graph


def _find_join_path(graph: dict, base: str, target: str, max_hops: int = 3) -> list | None:
    """BFS 找 base 到 target 的最短路径，返回边列表 [(from, to, key, foreign_key, direction), ...]。
    超过 max_hops 或无路径返回 None。"""
    from collections import deque

    queue = deque([(base, [])])
    visited = {base}
    while queue:
        node, path = queue.popleft()
        if len(path) >= max_hops:
            continue
        for edge in graph.get(node, []):
            to_name = edge[0]
            if to_name == target:
                return path + [(node, *edge)]
            if to_name not in visited:
                visited.add(to_name)
                queue.append((to_name, path + [(node, *edge)]))
    return None


def _build_from_and_joins(
    base: SemanticModelDef, model_map: dict, dialect: str, referenced: set[str] | None = None
) -> tuple[str, list[str], list[str]]:
    """返回 (from 子句, join 子句列表, 参与的表别名列表)。支持多跳 join（最短路径，≤3 跳）。"""
    from_clause = f"{_quote(base.table, dialect)} AS {_quote(base.name, dialect)}"
    joins: list[str] = []
    aliases = [base.name]

    if not referenced:
        return from_clause, joins, aliases

    graph = _build_join_graph(list(model_map.values()))

    for target_name in referenced:
        if target_name == base.name or target_name in aliases or target_name not in model_map:
            continue
        path = _find_join_path(graph, base.name, target_name, max_hops=3)
        if path is None:
            continue  # 无路径（>3 跳或无连接），让后续字段解析报错走降级
        for from_name, to_name, key, foreign_key, direction in path:
            if to_name in aliases:
                continue
            to_model = model_map[to_name]
            dir_sql = {"LEFT": "LEFT JOIN", "RIGHT": "RIGHT JOIN", "INNER": "INNER JOIN"}.get(
                direction.upper(), "LEFT JOIN"
            )
            joins.append(
                f"{dir_sql} {_quote(to_model.table, dialect)} AS {_quote(to_name, dialect)} "
                f"ON {_qualified(from_name, key, dialect)} = {_qualified(to_name, foreign_key, dialect)}"
            )
            aliases.append(to_name)

    # 引用了但 join 不到（>3 跳或无连接）的模型 → 报错走降级，而非生成残缺 SQL
    for name in referenced:
        if name != base.name and name in model_map and name not in aliases:
            raise CompileError(f"模型「{name}」无法从「{base.name}」在 3 跳内 join 到")

    return from_clause, joins, aliases


def _referenced_models(intent: dict, models: list[SemanticModelDef]) -> set[str]:
    """收集 Intent 里实际引用的模型名（与编译时的消歧逻辑一致，尊重 intent.models）。"""
    names: set[str] = set()

    def _add_measure(name):
        try:
            m, _ = _resolve_measure(intent, models, name)
        except CompileError:
            m, _ = _find_measure(models, name)
        if m:
            names.add(m.name)

    def _add_dimension(name):
        if not name:
            return
        try:
            m, _ = _resolve_dimension(intent, models, name)
        except CompileError:
            m, _ = _find_dimension(models, name)
        if m:
            names.add(m.name)

    for name in intent.get("measures", []) or []:
        _add_measure(name)
    for name in intent.get("dimensions", []) or []:
        _add_dimension(name)
    for f in intent.get("filters", []) or []:
        _add_dimension(f.get("field"))
    tr = intent.get("time_range")
    if tr and tr.get("field"):
        _add_dimension(tr["field"])
    tg = intent.get("time_group")
    if tg and tg.get("field"):
        _add_dimension(tg["field"])
    for d in intent.get("derived_measures", []) or []:
        for ref in (d.get("numerator"), d.get("denominator"), d):
            if isinstance(ref, dict):
                mm = None
                if ref.get("measure"):
                    _add_measure(ref["measure"])
                    mm, _ = _find_measure(models, ref["measure"])
                f = ref.get("filter")
                if isinstance(f, dict) and f.get("field"):
                    # 只在度量模型里找不到该 filter 字段时，才跨模型加入（避免歧义字段误加）
                    if mm is None or _resolve_field_physical(mm, f["field"]) is None:
                        _add_dimension(f["field"])
        if d.get("time_field"):
            _add_dimension(d["time_field"])
        if d.get("start_field"):
            _add_dimension(d["start_field"])
        if d.get("end_field"):
            _add_dimension(d["end_field"])
    return names


# ---------- 度量表达式 ----------

def _conditional_aggregate(
    expression: str, filter_dict: dict, model: SemanticModelDef,
    models: list[SemanticModelDef], dialect: str,
) -> str:
    """把聚合度量包进 CASE WHEN 实现条件聚合，如 SUM(order_amount) + region=华东 →
    SUM(CASE WHEN region='华东' THEN order_amount ELSE 0 END)。"""
    tree = sqlglot.parse_one(expression, read=dialect)
    agg = next(tree.find_all(exp.AggFunc), None)
    if agg is None:
        raise CompileError(f"度量表达式不是聚合函数: {expression}")
    func = agg.sql_name().upper()
    inner = agg.this

    field = filter_dict.get("field")
    op = filter_dict.get("op", "=")
    value = filter_dict.get("value", "")
    # 优先在度量所在模型解析（保持既有语义）；找不到再跨模型（支撑 join 模型的过滤字段）
    physical = _resolve_field_physical(model, field)
    if physical is not None:
        fm = model
    else:
        fm, physical = _find_dimension(models, field)
    if physical is None:
        raise CompileError(f"条件聚合字段「{field}」未在语义模型中定义")
    qualified = _qualified(fm.name, physical, dialect)
    if op == "not_in":
        vals = [_translate_enum_value(models, field, v) for v in _as_value_list(value)]
        cond = f"{qualified} NOT IN ({', '.join(_lit_value(v) for v in vals)})"
    else:
        translated = _translate_enum_value(models, field, value)
        cond = f"{qualified} {op} {_lit_value(translated)}"

    if isinstance(inner, exp.Star):
        return f"SUM(CASE WHEN {cond} THEN 1 ELSE 0 END)"

    inner_sql = _qualify_expr(inner.sql(dialect=dialect), model.name, dialect)
    neutral = "0" if func == "SUM" else "NULL"
    return f"{func}(CASE WHEN {cond} THEN {inner_sql} ELSE {neutral} END)"


def _measure_ref_expr(
    intent: dict, ref: dict, models: list[SemanticModelDef], dialect: str
) -> str:
    """度量引用 → SQL 表达式（含条件聚合）。ref = {measure, filter?}"""
    name = ref.get("measure")
    m, measure = _resolve_measure(intent, models, name)
    if measure is None:
        raise CompileError(f"度量「{name}」未在语义模型中定义")
    filter_dict = ref.get("filter")
    if filter_dict:
        return _conditional_aggregate(measure.expression, filter_dict, m, models, dialect)
    return _qualify_expr(measure.expression, m.name, dialect)


# ---------- 主编译 ----------

def compile_intent(
    intent: dict, models: list[SemanticModelDef], dialect: str = "mysql"
) -> CompiledResult:
    """将 Intent 编译为方言 SQL。"""
    if dialect not in ("mysql", "postgres"):
        raise CompileError(f"不支持的方言: {dialect}")
    if not models:
        raise CompileError("无语义模型")

    model_map = {m.name: m for m in models}
    derived = intent.get("derived_measures", []) or []
    window_derived = [d for d in derived if d.get("kind") in ("yoy", "mom")]
    if window_derived:
        return _compile_with_window(intent, models, model_map, dialect, window_derived)

    base = _base_model(intent, models, model_map)
    referenced = _referenced_models(intent, models)
    from_clause, joins, _aliases = _build_from_and_joins(base, model_map, dialect, referenced)

    # 临时口径 override
    temp_by_name = {
        m.get("name"): m.get("expression")
        for m in intent.get("temporary_measures", []) or []
    }

    select_parts: list[str] = []
    caliber_source = "model"
    measure_names = intent.get("measures", []) or []
    if not measure_names and not derived:
        raise CompileError("Intent 缺少度量")

    # 度量
    for name in measure_names:
        if name in temp_by_name:
            select_parts.append(
                f"{_qualify_expr(temp_by_name[name], base.name, dialect)} AS {_quote(name, dialect)}"
            )
            caliber_source = "temporary"
            continue
        m, measure = _resolve_measure(intent, models, name)
        if measure is None:
            raise CompileError(f"度量「{name}」未在语义模型中定义")
        select_parts.append(
            f"{_qualify_expr(measure.expression, m.name, dialect)} AS {_quote(name, dialect)}"
        )

    # 维度 + GROUP BY
    group_parts: list[str] = []
    dimension_names = intent.get("dimensions", []) or []
    for name in dimension_names:
        m, physical = _resolve_dimension(intent, models, name)
        if physical is None:
            raise CompileError(f"维度「{name}」未在语义模型中定义")
        qualified = _qualified(m.name, physical, dialect)
        select_parts.append(f"{qualified} AS {_quote(name, dialect)}")
        group_parts.append(qualified)

    # 条件聚合占比 + 分组维度冲突：带 filter 的 ratio（分子/分母是条件聚合）在分组下会把
    # 无 filter 一侧算成组内值（静默错）。分组内 ratio（如人均 = 营收/卖家数，分子分母都不带
    # filter）是合法的，放行。
    for d in derived:
        if d.get("kind") != "ratio":
            continue
        has_conditional = bool(
            (d.get("numerator") or {}).get("filter") or (d.get("denominator") or {}).get("filter")
        )
        if has_conditional and dimension_names:
            raise CompileError(
                "条件聚合占比与分组维度冲突：带过滤条件的占比在分组下会算错，请去掉分组维度或改用各分组口径"
            )

    # 时间粒度分组（按天/月/小时等）
    time_group = intent.get("time_group")
    if time_group and time_group.get("field"):
        tg_field = time_group.get("field")
        tg_gran = time_group.get("granularity", "day")
        m, physical = _resolve_dimension(intent, models, tg_field)
        if physical is None:
            raise CompileError(f"时间字段「{tg_field}」未在语义模型中定义")
        qualified = _qualified(m.name, physical, dialect)
        truncated = _period_expr(qualified, tg_gran, dialect)
        alias = f"{tg_field}(按{tg_gran})"
        select_parts.append(f"{truncated} AS {_quote(alias, dialect)}")
        group_parts.append(truncated)

    # 派生度量（非窗口）：比值/占比、时长、单位换算
    for d in derived:
        kind = d.get("kind")
        if kind == "ratio":
            num = _measure_ref_expr(intent, d.get("numerator", {}), models, dialect)
            den = _measure_ref_expr(intent, d.get("denominator", {}), models, dialect)
            select_parts.append(f"({num}) / ({den}) AS {_quote(d.get('name', ''), dialect)}")
        elif kind == "duration":
            start_m, start_p = _resolve_dimension(intent, models, d.get("start_field", ""))
            end_m, end_p = _resolve_dimension(intent, models, d.get("end_field", ""))
            if not start_p or not end_p:
                raise CompileError(f"时长派生度量缺少 start_field/end_field")
            start_q = _qualified(start_m.name, start_p, dialect)
            end_q = _qualified(end_m.name, end_p, dialect)
            dur = _duration_expr(start_q, end_q, d.get("unit", "minute"), dialect)
            select_parts.append(f"AVG({dur}) AS {_quote(d.get('name', ''), dialect)}")
        elif kind == "scale":
            m, measure = _resolve_measure(intent, models, d.get("measure", ""))
            if measure is None:
                raise CompileError(f"单位换算的基础度量「{d.get('measure')}」未定义")
            expr = _qualify_expr(measure.expression, m.name, dialect)
            factor = d.get("factor", 1)
            select_parts.append(f"({expr}) * {factor} AS {_quote(d.get('name', ''), dialect)}")

    # 过滤 + 时间范围
    where_parts: list[str] = []
    for f in intent.get("filters", []) or []:
        field = f.get("field")
        op = f.get("op", "=")
        value = f.get("value", "")
        m, physical = _resolve_dimension(intent, models, field)
        if physical is None:
            raise CompileError(f"过滤字段「{field}」未在语义模型中定义")
        qualified = _qualified(m.name, physical, dialect)
        if op == "is_null":
            where_parts.append(f"{qualified} IS NULL")
        elif op == "is_not_null":
            where_parts.append(f"{qualified} IS NOT NULL")
        elif op == "in":
            where_parts.append(f"{qualified} IN ({value})")
        elif op == "not_in":
            vals = [_translate_enum_value(models, field, v) for v in _as_value_list(value)]
            where_parts.append(f"{qualified} NOT IN ({', '.join(_lit_value(v) for v in vals)})")
        elif op == "like":
            if any(w in value for w in ("%", "_")):
                where_parts.append(f"{qualified} LIKE {_lit(value)}")
            else:
                where_parts.append(f"{qualified} = {_lit(value)}")
        else:
            translated = _translate_enum_value(models, field, value)
            where_parts.append(f"{qualified} {op} {_lit_value(translated)}")

    time_range = intent.get("time_range")
    if time_range and time_range.get("field"):
        m, physical = _resolve_dimension(intent, models, time_range["field"])
        if physical:
            time_sql = _resolve_time_range(time_range, _qualified(m.name, physical, dialect))
            if time_sql:
                where_parts.append(time_sql)

    sql = "SELECT " + ", ".join(select_parts) + f" FROM {from_clause}"
    for j in joins:
        sql += " " + j
    if where_parts:
        sql += " WHERE " + " AND ".join(where_parts)
    if group_parts:
        sql += " GROUP BY " + ", ".join(group_parts)

    # 排序 + 限量
    sql += _build_order_limit(intent, models, dialect, select_parts, group_parts)

    join_path = " -> ".join([base.name] + _aliases[1:]) if len(_aliases) > 1 else base.name
    return CompiledResult(sql=sql, join_path=join_path, caliber_source=caliber_source)


def _build_order_limit(
    intent: dict, models: list[SemanticModelDef], dialect: str,
    select_parts: list[str], group_parts: list[str],
) -> str:
    order_by = intent.get("order_by", []) or []
    limit = intent.get("limit")
    parts = ""
    if order_by:
        orders = []
        tg = intent.get("time_group") or {}
        for ob in order_by:
            field = ob.get("field")
            direction = "ASC" if ob.get("direction", "asc").lower() != "desc" else "DESC"
            # 时间分组字段：按截断后的 period 表达式排（别名是「字段(按粒度)」，不是字段名）
            if field and field == tg.get("field"):
                tm, tphysical = _resolve_dimension(intent, models, field)
                if tphysical is not None:
                    tq = _qualified(tm.name, tphysical, dialect)
                    period = _period_expr(tq, tg.get("granularity", "day"), dialect)
                    orders.append(f"{period} {direction}")
                    continue
            # 派生度量（ratio/duration/scale 的 name）：select 里有别名，直接按别名排
            derived_names = {d.get("name") for d in (intent.get("derived_measures") or [])}
            if field in derived_names:
                orders.append(f"{_quote(field, dialect)} {direction}")
                continue
            m, physical = _find_dimension(models, field)
            m2, measure = _find_measure(models, field)
            if physical is None and measure is None:
                raise CompileError(f"排序字段「{field}」未定义")
            if physical is not None:
                # 维度：按物理列排（稳健，与 select 别名等价且不依赖别名存在）
                orders.append(f"{_qualified(m.name, physical, dialect)} {direction}")
            else:
                # 度量：select 里按业务名起了别名，直接按别名排
                orders.append(f"{_quote(field, dialect)} {direction}")
        parts += " ORDER BY " + ", ".join(orders)
    if limit is not None:
        parts += f" LIMIT {int(limit)}"
    return parts


def _compile_with_window(
    intent: dict, models: list[SemanticModelDef], model_map: dict,
    dialect: str, window_derived: list[dict],
) -> CompiledResult:
    """同比/环比：内层按周期聚合，外层用 LAG 窗口函数计算。"""
    base = _base_model(intent, models, model_map)
    referenced = _referenced_models(intent, models)
    from_clause, joins, _ = _build_from_and_joins(base, model_map, dialect, referenced)

    measure_names = intent.get("measures", []) or []
    if not measure_names:
        raise CompileError("窗口派生度量需要一个基础度量")
    m, measure = _resolve_measure(intent, models, measure_names[0])
    if measure is None:
        raise CompileError(f"度量「{measure_names[0]}」未在语义模型中定义")
    measure_expr = _qualify_expr(measure.expression, m.name, dialect)

    d = window_derived[0]
    time_field = d.get("time_field")
    granularity = d.get("granularity", "month")
    tm, time_physical = _find_dimension(models, time_field)
    if time_physical is None:
        raise CompileError(f"时间字段「{time_field}」未在语义模型中定义")
    time_qualified = _qualified(tm.name, time_physical, dialect)
    period = _period_expr(time_qualified, granularity, dialect)

    offset = {"yoy": {"month": 12, "quarter": 4, "year": 1}, "mom": {"month": 1, "quarter": 1, "year": 1}}[
        d.get("kind")
    ].get(granularity, 12)

    # 过滤（可选）
    where_parts = []
    for f in intent.get("filters", []) or []:
        field = f.get("field"); op = f.get("op", "="); value = f.get("value", "")
        fm, physical = _find_dimension(models, field)
        if physical:
            where_parts.append(f"{_qualified(fm.name, physical, dialect)} {op} {_lit(value)}")

    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""

    inner = (
        f"SELECT {period} AS {_quote('period', dialect)}, "
        f"{measure_expr} AS {_quote(measure.business_name, dialect)} "
        f"FROM {from_clause}"
    )
    for j in joins:
        inner += " " + j
    inner += where_sql + f" GROUP BY {period}"

    mn = measure.business_name
    qn = _quote(mn, dialect)
    lag = f"LAG({qn}, {offset}) OVER (ORDER BY {_quote('period', dialect)})"
    ratio = f"({qn} - {lag}) / NULLIF({lag}, 0)"

    outer = (
        f"SELECT {_quote('period', dialect)}, {qn}, {ratio} AS {_quote(d.get('name', ''), dialect)} "
        f"FROM ({inner}) AS t"
    )

    return CompiledResult(sql=outer, join_path=base.name, caliber_source="model")
