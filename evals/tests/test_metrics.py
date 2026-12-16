"""Metrics on hand-worked examples."""

import pytest

from evals.metrics import (
    Scored,
    percentile,
    precision_at_k,
    ranking_report,
    ranks,
    spearman,
)


def _items(jd: str, *score_label: tuple[float, int]) -> list[Scored]:
    return [
        Scored(pair_id=f"{jd}__{i:02d}", jd=jd, label=label, score=score)
        for i, (score, label) in enumerate(score_label)
    ]


def test_ranks_average_ties() -> None:
    assert ranks([10, 20, 20, 30]) == [1.0, 2.5, 2.5, 4.0]
    assert ranks([3, 3, 3]) == [2.0, 2.0, 2.0]


def test_spearman_hand_worked() -> None:
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    # ranks x = 1,2,3,4 ; y = 2,1,4,3 -> d^2 = 1+1+1+1 = 4 -> 1 - 6*4/(4*15) = 0.6
    assert spearman([1, 2, 3, 4], [2, 1, 4, 3]) == pytest.approx(0.6)
    # ties: x ranks 1,2.5,2.5,4 ; y ranks 1,2,3,4 -> Pearson of ranks = 0.9486833
    assert spearman([1, 2, 2, 3], [1, 2, 3, 4]) == pytest.approx(0.9486833, abs=1e-6)


def test_spearman_undefined_cases() -> None:
    assert spearman([1, 2], [1, 2]) is None  # too few
    assert spearman([5, 5, 5], [1, 2, 3]) is None  # constant scores
    with pytest.raises(ValueError):
        spearman([1, 2, 3], [1, 2])


def test_precision_at_5_counts_labels_4_and_5_in_the_top_five_by_score() -> None:
    items = _items(
        "jd",
        (90, 5),
        (80, 2),  # top 5, not relevant
        (70, 4),
        (60, 4),
        (50, 3),  # top 5, not relevant
        (40, 5),  # relevant, but ranked 6th
    )

    result = precision_at_k(items)

    assert (result.value, result.k, result.relevant_in_top) == (0.6, 5, 3)
    assert (result.labeled, result.relevant_labeled) == (6, 4)


def test_precision_ties_break_by_pair_id_and_short_lists_use_what_exists() -> None:
    tied = _items("jd", (50, 1), (50, 5), (50, 1), (50, 5), (50, 1), (50, 5))
    assert precision_at_k(tied).relevant_in_top == 2  # ids 00..04 -> labels 1,5,1,5,1

    short = precision_at_k(_items("jd", (90, 5), (10, 1)))
    assert (short.value, short.k) == (0.5, 2)
    assert precision_at_k([]).value is None


def test_ranking_report_per_jd_mean_pooled_and_indicative_flag() -> None:
    a = _items("a", (90, 5), (80, 4), (70, 1), (60, 2), (50, 1), (40, 1))  # p@5 = 0.4
    b = _items("b", (90, 1), (80, 1), (70, 5), (60, 5), (50, 5), (40, 4))  # p@5 = 0.6

    report = ranking_report(a + b)

    assert report.per_jd["a"][0].value == pytest.approx(0.4)
    assert report.per_jd["b"][0].value == pytest.approx(0.6)
    assert report.mean_precision == pytest.approx(0.5)
    assert report.per_jd["b"][1] < 0 < report.per_jd["a"][1]
    assert report.pooled_spearman is not None
    assert report.indicative_only  # 6 labels per JD < 15

    many = [s for jd in ("a", "b") for s in _items(jd, *[(float(i), 1 + i % 5) for i in range(15)])]
    assert not ranking_report(many).indicative_only


@pytest.mark.parametrize(("q", "expected"), [(0.0, 1), (0.5, 3), (0.95, 5), (1.0, 5)])
def test_percentile_nearest_rank(q: float, expected: float) -> None:
    assert percentile([5, 1, 4, 2, 3], q) == expected
