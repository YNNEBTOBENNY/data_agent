"""本地分析模块：对抽象分析的基础查询结果做统计计算并分档。

原则：绝对数值不出域。这里算出「方向 × 幅度」这类相对分档事实（给 LLM 措辞），
以及支撑数据（原始结果，只给用户展示）。LLM 只拿 facts，不拿绝对数值。
"""
from __future__ import annotations

import math


def _linear_slope(series: list) -> float | None:
    """最小二乘线性回归，返回归一化斜率（斜率 / 均值绝对值）。"""
    ys = [float(v) for v in series if v is not None]
    n = len(ys)
    if n < 2:
        return None
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    num = sum((xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n))
    den = sum((xs[i] - mean_x) ** 2 for i in range(n))
    if den == 0:
        return 0.0
    slope = num / den
    if mean_y != 0:
        return slope / abs(mean_y)
    return slope


def _coefficient_of_variation(series: list) -> float | None:
    """变异系数 CV = stddev / |mean|。"""
    ys = [float(v) for v in series if v is not None]
    n = len(ys)
    if n < 2:
        return None
    mean = sum(ys) / n
    var = sum((y - mean) ** 2 for y in ys) / n
    std = math.sqrt(var)
    if mean == 0:
        return 0.0
    return std / abs(mean)


def _percentiles(values: list) -> dict | None:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    n = len(vals)

    def p(q: float) -> float:
        idx = q * (n - 1)
        lo = int(idx)
        hi = min(lo + 1, n - 1)
        frac = idx - lo
        return vals[lo] * (1 - frac) + vals[hi] * frac

    return {"p25": p(0.25), "p50": p(0.5), "p75": p(0.75), "min": vals[0], "max": vals[-1]}


def _trend_bins(slope: float | None) -> tuple[str, str]:
    if slope is None:
        return "未知", "未知"
    direction = "上升" if slope > 0.005 else ("下降" if slope < -0.005 else "平稳")
    mag = abs(slope)
    magnitude = "强" if mag > 0.05 else ("中" if mag > 0.005 else "弱")
    return direction, magnitude


def _volatility_bins(cv: float | None) -> str:
    if cv is None:
        return "未知"
    if cv > 0.5:
        return "大"
    if cv > 0.1:
        return "中"
    return "小"


def _distribution_shape(p: dict | None) -> str:
    if p is None:
        return "未知"
    iqr = p["p75"] - p["p25"]
    mid = (p["p25"] + p["p75"]) / 2
    # 偏态：中位数偏离四分位中点
    if iqr == 0:
        return "集中在单一值附近"
    skew = (mid - p["p50"]) / iqr
    if skew > 0.2:
        return "右偏（少数大值拉高）"
    if skew < -0.2:
        return "左偏（少数小值拉低）"
    return "大致均匀"


def _concentration_bins(ratio: float) -> str:
    if ratio > 0.8:
        return "高"
    if ratio > 0.5:
        return "中"
    return "低"


def analyze(analysis_info: dict, result: dict, total_result: dict | None = None) -> dict:
    """对基础查询结果做本地分析，返回 {facts(分档，给 LLM), supporting(原始结果，给用户)}。"""
    atype = analysis_info["type"]
    rows = result.get("rows", [])

    if atype == "difference":
        if rows and rows[0]:
            a = float(rows[0][0] or 0)
            b = float(rows[0][1] or 0)
            diff = float(rows[0][2] or 0)
            denom = max(abs(a), abs(b), 1.0)
            ratio = abs(diff) / denom
            direction = "多" if diff > 0 else ("少" if diff < 0 else "持平")
            magnitude = "大" if ratio > 0.5 else ("中" if ratio > 0.1 else "小")
            facts = {"direction": direction, "magnitude": magnitude}
        else:
            facts = {"direction": "未知", "magnitude": "未知"}
        return {"facts": facts, "supporting": result}

    if atype in ("trend", "volatility"):
        ys = [r[1] for r in rows]
        if atype == "trend":
            slope = _linear_slope(ys)
            direction, magnitude = _trend_bins(slope)
            facts = {"direction": direction, "magnitude": magnitude}
        else:
            cv = _coefficient_of_variation(ys)
            facts = {"level": _volatility_bins(cv)}
        return {"facts": facts, "supporting": result}

    if atype == "distribution":
        vals = [r[0] for r in rows]
        p = _percentiles(vals)
        facts = {"shape": _distribution_shape(p)}
        supporting = {
            "columns": result.get("columns", []),
            "rows": result.get("rows", []),
            "percentiles": p,
        }
        return {"facts": facts, "supporting": supporting}

    if atype == "concentration":
        top_sum = sum(float(r[1] or 0) for r in rows)
        total = 0.0
        if total_result and total_result.get("rows") and total_result["rows"][0]:
            total = float(total_result["rows"][0][0] or 0)
        ratio = (top_sum / total) if total else 0.0
        facts = {"level": _concentration_bins(ratio)}
        supporting = {**result, "top_ratio": ratio}
        return {"facts": facts, "supporting": supporting}

    return {"facts": {}, "supporting": result}
