from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


GRADE_RANK: dict[str, int] = {
    "T3": 3,
    "T2": 2,
    "T1": 1,
    "low_quality": 0,
    "ordinary": 0,
}


def grade_rank(grade: str) -> int:
    return GRADE_RANK.get(grade, 0)


DEFAULT_TIERS_CONFIG: dict[str, float | int] = {
    "s_min_followers": 1_000_000,
    "s_m_base": 0.04,
    "a_min_followers": 100_000,
    "a_m_base": 0.08,
    "b_min_followers": 10_000,
    "b_m_base": 0.15,
    "c_m_base": 0.30,
}

DEFAULT_GRADE_LADDER: dict[str, float] = {
    "t3_r": 8.0,
    "t3_m_mult": 3.0,
    "t2_r": 4.0,
    "t2_m_mult": 1.5,
    "t1_r": 2.0,
    "t1_m_mult": 1.0,
}


def resolve_metric_name(
    platform: str,
    *,
    is_frozen: bool = False,
    frozen_metric_name: str | None = None,
    youtube_core_metric: str = "views",
) -> str:
    """Resolve deterministic core metric unit for a work without mixed-unit fallback."""
    if is_frozen and frozen_metric_name:
        return frozen_metric_name
    if platform == "douyin":
        return "likes"
    if platform == "xhs":
        return "likes_plus_collects"
    if platform == "youtube":
        if youtube_core_metric not in ("views", "likes"):
            raise ValueError(f"invalid_youtube_core_metric:{youtube_core_metric}")
        return youtube_core_metric
    raise ValueError(f"unsupported_platform:{platform}")


def extract_metric_value(work: Mapping[str, Any], metric_name: str) -> int | None:
    """Extract the single deterministic core metric value. Returns None when missing."""
    if metric_name == "likes":
        val = work.get("likes")
        return None if val is None else max(0, int(val))
    if metric_name == "likes_plus_collects":
        likes = work.get("likes")
        collects = work.get("collects")
        if likes is None:
            return None
        return max(0, int(likes)) + max(0, int(collects or 0))
    if metric_name == "views":
        val = work.get("views")
        return None if val is None else max(0, int(val))
    raise ValueError(f"unsupported_metric_name:{metric_name}")


def compute_baseline_from_values(values: Sequence[int | float]) -> tuple[float, bool]:
    """Compute rolling median baseline (lower-bounded at 1.0) and cold_start flag (n < 5)."""
    n = len(values)
    if n == 0:
        return 1.0, True
    med = float(statistics.median(values))
    baseline = round(max(med, 1.0), 2)
    cold_start = n < 5
    return baseline, cold_start


@dataclass(frozen=True)
class BaselineSampleResult:
    baseline: float
    cold_start: bool
    samples: list[dict[str, Any]]


def compute_window_baseline(
    candidate_works: Sequence[Mapping[str, Any]],
    metric_name: str,
    window: int = 20,
) -> BaselineSampleResult:
    """Select up to `window` most recent non-null works in the same domain & metric_name,
    sorted deterministically by (create_time DESC, platform_work_id DESC), and compute median baseline.
    """
    valid_rows: list[tuple[int, str, int, Mapping[str, Any]]] = []
    for row in candidate_works:
        mv = extract_metric_value(row, metric_name)
        if mv is None:
            continue
        ctime = int(row.get("create_time") or 0)
        pwid = str(row.get("platform_work_id") or row.get("id") or "")
        valid_rows.append((ctime, pwid, mv, row))

    valid_rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = valid_rows[: max(1, int(window))]
    values = [item[2] for item in selected]
    baseline, cold_start = compute_baseline_from_values(values)
    samples = [
        {
            "work_id": item[3].get("id"),
            "platform_work_id": item[1],
            "metric_value": item[2],
            "create_time": item[0],
        }
        for item in selected
    ]
    return BaselineSampleResult(baseline=baseline, cold_start=cold_start, samples=samples)


def tier_of(
    followers: int | None,
    tiers_cfg: Mapping[str, float | int] | None = None,
) -> tuple[str | None, float | None]:
    """Classify creator volume tier (S/A/B/C) and M_base. Returns (None, None) when followers <= 0."""
    if followers is None or int(followers) <= 0:
        return None, None
    cfg = {**DEFAULT_TIERS_CONFIG, **(tiers_cfg or {})}
    f = int(followers)
    if f >= int(cfg["s_min_followers"]):
        return "S", float(cfg["s_m_base"])
    if f >= int(cfg["a_min_followers"]):
        return "A", float(cfg["a_m_base"])
    if f >= int(cfg["b_min_followers"]):
        return "B", float(cfg["b_m_base"])
    return "C", float(cfg["c_m_base"])


def compute_r_value(metric_value: int | float | None, baseline: float) -> float:
    if metric_value is None:
        return 0.0
    denom = max(float(baseline), 1.0)
    return round(float(metric_value) / denom, 2)


def compute_m_value(likes: int | None, followers: int | None) -> float:
    """Zero-follower anti-fake-breakout guard: followers <= 0 forces M = 0.0."""
    if followers is None or int(followers) <= 0:
        return 0.0
    lk = max(0, int(likes or 0))
    return round(lk / int(followers), 4)


def grade_work(
    r_value: float,
    m_value: float,
    m_base: float | None,
    *,
    followers_valid: bool,
    metric_missing: bool,
    ladder: Mapping[str, float] | None = None,
) -> str:
    """Five-tier short-circuit grading ladder: T3 / T2 / T1 / low_quality / ordinary."""
    if metric_missing:
        return "ordinary"
    cfg = {**DEFAULT_GRADE_LADDER, **(ladder or {})}
    t3_r = float(cfg["t3_r"])
    t3_m = float(cfg["t3_m_mult"])
    t2_r = float(cfg["t2_r"])
    t2_m = float(cfg["t2_m_mult"])
    t1_r = float(cfg["t1_r"])
    t1_m = float(cfg["t1_m_mult"])

    if followers_valid and m_base is not None and m_base > 0:
        if r_value >= t3_r and m_value >= round(t3_m * m_base, 8):
            return "T3"
        if r_value >= t2_r and m_value >= round(t2_m * m_base, 8):
            return "T2"
        if r_value >= t1_r and m_value >= round(t1_m * m_base, 8):
            return "T1"

    if r_value >= t1_r:
        return "low_quality"
    return "ordinary"
