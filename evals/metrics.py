"""Eval metrics, dependency-free so they can be checked by hand.

- precision@5 per JD: of the 5 highest-scored labeled pairs for a job, the share the developer
  labeled relevant (4 or 5). Ties in score are broken by pair id, so the result is stable.
  With fewer than 5 labeled pairs, k is the number available (reported alongside).
- Spearman rank correlation between model scores and labels, per JD and pooled: Pearson
  correlation of average ranks (ties share the mean rank). Undefined (None) for fewer than 3
  pairs or when either side is constant.
- Latency and cost: nearest-rank percentiles (as in the Phase 1 parse report).
"""

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from evals.dataset import RELEVANT_MIN_LABEL

K = 5
INDICATIVE_BELOW = 15  # precision@5 is "indicative only" until every JD has this many labels


@dataclass(frozen=True)
class Scored:
    pair_id: str
    jd: str
    label: int
    score: float


def percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def ranks(values: Sequence[float]) -> list[float]:
    """1-based average ranks (ties get the mean of the ranks they span)."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    result = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        mean_rank = (i + j) / 2 + 1
        for k in range(i, j + 1):
            result[order[k]] = mean_rank
        i = j + 1
    return result


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys):
        raise ValueError("xs and ys differ in length")
    if len(xs) < 3:
        return None
    rx, ry = ranks(xs), ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    if vx == 0 or vy == 0:
        return None
    return cov / math.sqrt(vx * vy)


@dataclass(frozen=True)
class Precision:
    value: float | None
    k: int  # pairs considered (min(K, labeled))
    relevant_in_top: int
    labeled: int
    relevant_labeled: int


def precision_at_k(items: Sequence[Scored], k: int = K) -> Precision:
    ranked = sorted(items, key=lambda s: (-s.score, s.pair_id))
    top = ranked[:k]
    relevant = sum(s.label >= RELEVANT_MIN_LABEL for s in top)
    return Precision(
        value=relevant / len(top) if top else None,
        k=len(top),
        relevant_in_top=relevant,
        labeled=len(items),
        relevant_labeled=sum(s.label >= RELEVANT_MIN_LABEL for s in items),
    )


@dataclass(frozen=True)
class RankingReport:
    per_jd: dict[str, tuple[Precision, float | None]]  # jd -> (precision@5, spearman)
    mean_precision: float | None
    pooled_spearman: float | None
    indicative_only: bool


def ranking_report(items: Sequence[Scored]) -> RankingReport:
    by_jd: dict[str, list[Scored]] = defaultdict(list)
    for item in items:
        by_jd[item.jd].append(item)
    per_jd = {
        jd: (
            precision_at_k(group),
            spearman([s.score for s in group], [s.label for s in group]),
        )
        for jd, group in sorted(by_jd.items())
    }
    precisions = [p.value for p, _ in per_jd.values() if p.value is not None]
    return RankingReport(
        per_jd=per_jd,
        mean_precision=sum(precisions) / len(precisions) if precisions else None,
        pooled_spearman=spearman([s.score for s in items], [s.label for s in items]),
        indicative_only=not per_jd or any(p.labeled < INDICATIVE_BELOW for p, _ in per_jd.values()),
    )
