"""分步编排：LLM 规划步骤 + 纯代码执行结构化 op + 域内中间结果。

关键：中间结果（维度值列表 / 标量）只在编排器进程内流转，绝不回传 LLM。
"""
from __future__ import annotations

from .compiler.compiler import compile_intent
from .executor.engine import correct_and_execute

OP_WHITELIST = ["query", "exclude_top_n", "difference", "ratio_to_total"]


def compile_exclude_top_n(measure: str, dimension: str, exclude_values, aggregation: str, model_defs, dialect: str) -> str:
    """排除某维度值集合后做聚合：sum 或 ratio（占比）。纯代码，复用编译器。"""
    values = list(exclude_values) if exclude_values else []
    if aggregation == "ratio":
        intent = {
            "measures": [measure],
            "derived_measures": [
                {
                    "name": "排除后占比",
                    "kind": "ratio",
                    "numerator": {"measure": measure, "filter": {"field": dimension, "op": "not_in", "value": values}},
                    "denominator": {"measure": measure},
                }
            ],
        }
    else:
        intent = {
            "measures": [measure],
            "filters": [{"field": dimension, "op": "not_in", "value": values}],
        }
    return compile_intent(intent, model_defs, dialect).sql


def scalar_arithmetic(op: str, args) -> float | None:
    """标量算术：difference=差值，ratio_to_total=占比。纯代码。"""
    vals = [float(a) for a in args if a is not None]
    if op == "difference":
        if len(vals) < 2:
            return None
        return vals[0] - vals[1]
    if op == "ratio_to_total":
        if len(vals) < 2:
            return None
        return vals[0] / vals[1] if vals[1] else 0.0
    return None


def extract_output(result: dict, output_kind: str):
    """从步骤结果提取中间值：dim_values=维度值列表（最后一列），scalar=第一个数值。"""
    if output_kind == "dim_values":
        rows = result.get("rows") or []
        columns = result.get("columns") or []
        if not rows or not columns:
            return []
        dim_idx = len(columns) - 1
        return [r[dim_idx] for r in rows if dim_idx < len(r) and r[dim_idx] is not None]
    for row in result.get("rows") or []:
        for c in row:
            if isinstance(c, (int, float)):
                return c
    return None


def execute_op(db, ds, step: dict, ctx: dict, model_defs, run_query_fn) -> dict:
    """执行单步。query 走 run_query_fn（注入，避免循环导入）；其余纯代码。"""
    op = step.get("op", "query")
    deps = step.get("depends_on") or []

    if op == "query":
        return run_query_fn(step.get("question", ""))

    if op == "exclude_top_n":
        exclude_values = ctx.get(deps[0]) if deps else []
        sql = compile_exclude_top_n(
            step.get("measure", ""),
            step.get("dimension", ""),
            exclude_values,
            step.get("aggregation", "sum"),
            model_defs,
            ds.type,
        )
        result = correct_and_execute(ds, sql, [])
        result["source"] = "exclude_top_n"
        result["caliber_source"] = "computed"
        return result

    if op in ("difference", "ratio_to_total"):
        args = [ctx.get(d) for d in deps]
        val = scalar_arithmetic(op, args)
        return {
            "sql": "",
            "columns": ["结果"],
            "rows": [[val]],
            "row_count": 1,
            "truncated": False,
            "source": op,
            "caliber_source": "computed",
            "semantic_model_name": "",
            "semantic_model_version": None,
            "join_path": "",
            "corrected": False,
            "correction_count": 0,
        }

    return {"sql": "", "columns": [], "rows": [], "row_count": 0, "error": f"未知 op {op}"}
