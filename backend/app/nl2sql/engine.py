"""NL2SQL 引擎：自然语言 → 结构化 Intent（经 LLM function calling）。"""
import json
import logging

from ..llm.adapter import LLMError, get_llm
from ..llm.sanitizer import replace_pii

logger = logging.getLogger(__name__)


INTENT_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "build_intent",
        "description": "将用户的数据查询需求转换为结构化意图查询",
        "parameters": {
            "type": "object",
            "properties": {
                "models": {"type": "array", "items": {"type": "string"}, "description": "涉及的语义模型名"},
                "measures": {"type": "array", "items": {"type": "string"}, "description": "度量（指标）业务名"},
                "dimensions": {"type": "array", "items": {"type": "string"}, "description": "维度业务名"},
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "field": {"type": "string"},
                            "op": {"type": "string", "enum": ["=", "!=", ">", "<", ">=", "<=", "in", "like", "is_null", "is_not_null"]},
                            "value": {"type": "string"},
                        },
                        "required": ["field", "op", "value"],
                    },
                    "description": "过滤条件；为空/非空用 op=is_null/is_not_null",
                },
                "time_range": {
                    "type": "object",
                    "properties": {
                        "field": {"type": "string"},
                        "type": {"type": "string", "enum": ["last_month", "last_week", "this_year", "between"]},
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                    },
                },
                "time_group": {
                    "type": "object",
                    "properties": {
                        "field": {"type": "string", "description": "时间字段业务名"},
                        "granularity": {"type": "string", "enum": ["hour", "day", "week", "month", "quarter", "year"], "description": "时间分组粒度"},
                    },
                    "required": ["field", "granularity"],
                    "description": "按时间粒度分组统计（按天/按月/按小时等）",
                },
                "derived_measures": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "派生度量业务名"},
                            "kind": {"type": "string", "enum": ["ratio", "yoy", "mom", "duration", "scale"], "description": "比值/同比/环比/时长/单位换算"},
                            "numerator": {"type": "object", "description": "比值分子：{measure, filter?}"},
                            "denominator": {"type": "object", "description": "比值分母：{measure, filter?}"},
                            "measure": {"type": "string", "description": "同比环比/单位换算的基础度量名"},
                            "time_field": {"type": "string", "description": "同比/环比的时间字段"},
                            "granularity": {"type": "string", "enum": ["month", "quarter", "year"], "description": "同比/环比周期粒度"},
                            "start_field": {"type": "string", "description": "时长计算起始时间字段"},
                            "end_field": {"type": "string", "description": "时长计算结束时间字段"},
                            "unit": {"type": "string", "enum": ["second", "minute", "hour"], "description": "时长单位"},
                            "factor": {"type": "number", "description": "单位换算系数（如万元=0.0001）"},
                        },
                        "required": ["name", "kind"],
                    },
                    "description": "派生度量（比值/占比、同比、环比、时长、单位换算）",
                },
                "order_by": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "field": {"type": "string", "description": "排序字段（度量名或维度名）"},
                            "direction": {"type": "string", "enum": ["asc", "desc"]},
                        },
                        "required": ["field"],
                    },
                    "description": "排序（如“最高的/前几名”）",
                },
                "limit": {"type": "integer", "description": "返回行数上限"},
                "temporary_measures": {"type": "array", "items": {"type": "object"}},
                "analysis": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "enum": ["difference", "volatility", "distribution", "concentration", "trend"], "description": "抽象分析类型"},
                        "measure": {"type": "string", "description": "分析的目标度量"},
                        "compare_measure": {"type": "string", "description": "对比度量（difference 用，两度量相减）"},
                        "filter": {"type": "object", "description": "对比的过滤条件（difference 用）"},
                        "compare_filter": {"type": "object", "description": "对比的另一侧过滤条件（difference 用）"},
                        "time_field": {"type": "string", "description": "时间字段（trend/volatility 用）"},
                        "granularity": {"type": "string", "enum": ["hour", "day", "week", "month", "quarter", "year"], "description": "时间粒度（trend/volatility 用）"},
                        "dimension": {"type": "string", "description": "分组维度（concentration 用）"},
                        "top_n": {"type": "integer", "description": "集中度分析的头部数量（concentration 用）"},
                    },
                    "required": ["type", "measure"],
                    "description": "抽象分析（趋势/分布/波动/集中度/对比差值）",
                },
                "missing_slots": {"type": "array", "items": {"type": "string"}, "description": "缺失的关键槽位（时间/过滤等）"},
                "clarify_questions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string", "description": "向用户追问的问题"},
                            "options": {"type": "array", "items": {"type": "string"}, "description": "候选解释/选项（基于语义模型中确实存在的度量/维度给出）"},
                            "slot": {"type": "string", "description": "追问对应的槽位：measure/dimension/time_range/filter"},
                        },
                        "required": ["question"],
                    },
                    "description": "当问题含二档模糊词（表现/活跃度/效率/渗透率/留存等未在语义模型中直接定义的概念）或缺少无法推断的关键信息时，列出追问问题并给出选项，不要强行编造 measures",
                },
            },
            "required": ["measures"],
        },
    },
}


def _build_system_prompt(context: str) -> str:
    return (
        "你是数据分析助手，把用户的中文自然语言问题转换为结构化意图查询。\n"
        "只使用下方语义模型中定义的度量、维度、字段；未定义的不要编造。\n"
        "缺少关键信息（如时间范围、过滤条件）时，在 missing_slots 中列出即可，"
        "时间范围默认取全部数据，**不要因此用 clarify_questions 追问**。\n"
        "clarify_questions 只用于「二档模糊词」——即用户使用了需要业务定义才能映射到具体度量的"
        "模糊概念，如：表现、活跃度、效率、渗透率、留存、粘性、健康度、转化率、贡献度等。"
        "遇到这类词时才追问，并在 options 里给出基于语义模型现有度量的候选解释"
        "（如活跃度可选：近30天下单次数/下单金额）。\n"
        "如果某个字段/对象（如司机、仓库）在语义模型中完全不存在，不要 clarify，"
        "直接返回 measures 为空或照常生成，由系统提示无匹配。\n"
        "特别注意：当问题的**主语/对象**（如「最赚钱的司机是谁」里的司机）未建模时，"
        "**不要**用一个看似相关的度量（如总营收）去替代回答，应返回 measures 为空。\n"
        "只有当问题能明确映射到语义模型度量时才填 measures；否则优先 clarify_questions。\n"
        "排序/前几名需求用 order_by 和 limit 表达；比值/占比用 derived_measures(kind=ratio)；"
        "同比/环比用 derived_measures(kind=yoy/mom)。\n"
        "时间分组（按天/按月/按小时统计）用 time_group 表达。\n"
        "字段值为空/非空用 filters 的 op=is_null/is_not_null。\n"
        "两个时间字段的差值（如行程时长）用 derived_measures(kind=duration, start_field, end_field, unit)。\n"
        "单位换算（如万元/亿元）用 derived_measures(kind=scale, measure, factor)。\n"
        "抽象分析用 analysis 字段，type 取值：\n"
        "  - 对比差值（A比B多/少多少）→ difference（measure + compare_measure 或 filter + compare_filter）\n"
        "  - 趋势（整体上升/下降/平稳）→ trend（measure + time_field + granularity）\n"
        "  - 波动（波动大不大）→ volatility（measure + time_field + granularity）\n"
        "  - 分布（数值怎么分布）→ distribution（measure 用「列」定义里的原始数值列，如月费，不要用聚合度量如平均月费）\n"
        "  - 集中度（是否集中在头部）→ concentration（measure + dimension，dimension 用语义模型里确切存在的维度名）\n"
        "analysis 里的 measure/dimension/time_field 必须用语义模型里**确切存在**的业务名，不要自己造近义词。\n"
        "过滤时尽量用语义模型里枚举定义中的业务词作为 value。\n"
        "同一度量在多个模型中定义时，必须在 models 里明确列出用哪个模型；"
        "若问题涉及多个事实表的合并（如黄色+绿色出租车），优先使用合并模型（如 trips）。\n\n"
        f"语义模型定义：\n{context}"
    )


def _parse_intent(message: dict) -> dict:
    """从 LLM 返回的 message 对象中解析出 Intent 字典。"""
    tool_calls = message.get("tool_calls") or []
    if not tool_calls:
        raise LLMError("LLM 未返回结构化意图（无 tool_calls）")

    args_str = tool_calls[0]["function"].get("arguments", "{}")
    try:
        return json.loads(args_str)
    except json.JSONDecodeError as e:
        raise LLMError(f"意图 JSON 解析失败: {args_str[:300]}") from e


def _build_messages(question: str, context: str) -> list[dict]:
    return [
        {"role": "system", "content": _build_system_prompt(context)},
        # 用户输入先做 PII 替换再出域
        {"role": "user", "content": replace_pii(question)},
    ]


def generate_intent(question: str, context: str) -> tuple[dict, str]:
    """生成 Intent，返回 (intent, reasoning)。context 为语义模型摘要（业务名/描述）。"""
    llm = get_llm()
    message, reasoning = llm.chat_with_reasoning(_build_messages(question, context), tools=[INTENT_TOOL_SCHEMA])
    return _parse_intent(message), reasoning


async def generate_intent_async(question: str, context: str) -> tuple[dict, str]:
    """异步生成 Intent（可被取消），返回 (intent, reasoning)。"""
    llm = get_llm()
    message, reasoning = await llm.achat_with_reasoning(_build_messages(question, context), tools=[INTENT_TOOL_SCHEMA])
    return _parse_intent(message), reasoning


COVERAGE_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "report_uncovered",
        "description": "报告问题中语义模型未覆盖、且无法合理映射的关键概念",
        "parameters": {
            "type": "object",
            "properties": {
                "uncovered": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "未覆盖的关键概念列表，没有则为空数组",
                },
            },
            "required": ["uncovered"],
        },
    },
}


def _build_coverage_messages(question: str, intent: dict, context: str) -> list[dict]:
    intent_json = json.dumps(intent, ensure_ascii=False)
    system = (
        "你是数据分析助手的独立校验器，像严格的审查员一样，判断自然语言问题是否被给定的结构化意图完整、正确地覆盖。\n"
        "只报告：问题里「意图没覆盖、且语义模型里不存在或无法映射」的关键概念，以及「意图明显理解错」的地方。\n"
        "规则：\n"
        "1. 问题的主语/对象/维度词（如司机、仓库、州、支付方式）在语义模型里存在但意图里没体现 → 报告该概念（被遗漏）。\n"
        "2. 否定表达（如「非现金」「排除前5」）的排除值/范围是否搞反了 → 若搞反，报告被误解的词（如「非现金」）。\n"
        "3. 近义词不算未覆盖（如「赚钱/销售额/收入」可映射到「营收」），不要报告。\n"
        "4. 时间词、数量词、问句虚词（多少/各/最/的/是/哪个）不算关键概念。\n"
        "5. 意图已完整且正确覆盖问题时，返回空数组。\n\n"
        f"语义模型定义：\n{context}"
    )
    user = f"用户问题：{question}\n已生成意图：{intent_json}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _parse_uncovered(message: dict) -> list[str]:
    tool_calls = message.get("tool_calls") or []
    if not tool_calls:
        return []
    try:
        args = json.loads(tool_calls[0]["function"].get("arguments", "{}"))
    except json.JSONDecodeError:
        return []
    uncovered = args.get("uncovered") or []
    return [u for u in uncovered if isinstance(u, str) and u.strip()]


def verify_intent_coverage(question: str, intent: dict, context: str) -> list[str]:
    """校验问题是否被意图完整覆盖，返回未覆盖概念列表（同步）。"""
    llm = get_llm()
    message, _ = llm.chat_with_reasoning(
        _build_coverage_messages(question, intent, context),
        tools=[COVERAGE_TOOL_SCHEMA],
        temperature=0.0,
    )
    return _parse_uncovered(message)


async def verify_intent_coverage_async(question: str, intent: dict, context: str) -> list[str]:
    """校验问题是否被意图完整覆盖，返回未覆盖概念列表（异步，可取消）。"""
    llm = get_llm()
    message, _ = await llm.achat_with_reasoning(
        _build_coverage_messages(question, intent, context),
        tools=[COVERAGE_TOOL_SCHEMA],
        temperature=0.0,
    )
    return _parse_uncovered(message)


PLANNER_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "plan_steps",
        "description": "判断自然语言问题是否需要拆分成多个步骤（依赖型/并列型多问题），并规划步骤",
        "parameters": {
            "type": "object",
            "properties": {
                "is_multi_step": {"type": "boolean"},
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "step": {"type": "integer"},
                            "question": {"type": "string", "description": "这一步的子问题描述（query 步骤必须是完整可独立执行的自然语言）"},
                            "op": {"type": "string", "enum": ["query", "exclude_top_n", "difference", "ratio_to_total"]},
                            "output": {"type": "string", "description": "这一步输出的名字，供后续步骤 depends_on 引用"},
                            "output_kind": {"type": "string", "enum": ["dim_values", "scalar"], "description": "dim_values=维度值列表，scalar=聚合单值"},
                            "depends_on": {"type": "array", "items": {"type": "string"}},
                            "measure": {"type": "string", "description": "exclude_top_n 用到的度量业务名"},
                            "dimension": {"type": "string", "description": "exclude_top_n 被排除的维度业务名"},
                            "aggregation": {"type": "string", "enum": ["sum", "ratio"], "description": "exclude_top_n 的聚合方式"},
                        },
                        "required": ["step", "question", "op", "output", "output_kind", "depends_on"],
                    },
                },
            },
            "required": ["is_multi_step", "steps"],
        },
    },
}


def _build_plan_messages(question: str, context: str) -> list[dict]:
    system = (
        "你是数据查询规划器。判断用户问题是否需要拆分成多个步骤，并规划步骤。\n"
        "规则：\n"
        "1. 只有问题包含「相互依赖、需要先算中间结果才能算下一步」或「多个并列独立子问题」时才拆（is_multi_step=true）。\n"
        "2. 单个查询能回答的问题（多度量/多维度、简单聚合）不要拆，is_multi_step=false。\n"
        "3. 依赖型拆分示例：「剔除营收前5的卖家州后其余占比」→ 步骤1 query 查 top-5 维度值（output_kind=dim_values），"
        "步骤2 exclude_top_n（depends_on 步骤1，aggregation=ratio）。\n"
        "4. query 步骤的 question 必须是完整、可独立执行的自然语言子问题，不要含依赖占位符。\n"
        "5. exclude_top_n 需要 measure（度量业务名）+ dimension（被排除的维度业务名）+ aggregation（sum 或 ratio）。\n"
        "6. difference 依赖两个 scalar 步骤算差值；ratio_to_total 依赖两个 scalar 步骤算占比。\n"
        "7. 度量/维度名必须用语义模型里确切存在的业务名。\n"
        "8. op 只能从 query / exclude_top_n / difference / ratio_to_total 中选。\n\n"
        f"语义模型定义：\n{context}"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"用户问题：{question}"},
    ]


def _parse_plan(message: dict) -> dict:
    tool_calls = message.get("tool_calls") or []
    if not tool_calls:
        return {"is_multi_step": False, "steps": []}
    try:
        return json.loads(tool_calls[0]["function"].get("arguments", "{}"))
    except json.JSONDecodeError:
        return {"is_multi_step": False, "steps": []}


def plan_question(question: str, context: str) -> dict:
    """规划：判断是否分步 + 生成步骤结构（同步）。"""
    llm = get_llm()
    message, _ = llm.chat_with_reasoning(
        _build_plan_messages(question, context),
        tools=[PLANNER_TOOL_SCHEMA],
        temperature=0.0,
    )
    return _parse_plan(message)


async def plan_question_async(question: str, context: str) -> dict:
    """规划：判断是否分步 + 生成步骤结构（异步，可取消）。"""
    llm = get_llm()
    message, _ = await llm.achat_with_reasoning(
        _build_plan_messages(question, context),
        tools=[PLANNER_TOOL_SCHEMA],
        temperature=0.0,
    )
    return _parse_plan(message)
