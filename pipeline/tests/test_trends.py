"""Tests for pipeline/trends.py — pure maths only, no network or database."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from pipeline import trends


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


# --- Monday bucketing ------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (utc(2026, 11, 9, 0, 0), date(2026, 11, 9)),   # Monday
        (utc(2026, 11, 8, 23, 59), date(2026, 11, 2)),  # Sunday -> previous Mon
        (utc(2026, 11, 12, 12, 0), date(2026, 11, 9)),  # Thursday
        (utc(2026, 12, 7, 5, 0), date(2026, 12, 7)),    # Monday
    ],
)
def test_week_start_is_monday(value: datetime, expected: date) -> None:
    assert trends.week_start(value) == expected


def test_week_start_converts_timezone_to_utc() -> None:
    # 02:00 Monday in UTC+3 is still Sunday 23:00 UTC -> previous Monday.
    value = datetime(2026, 11, 9, 2, 0, tzinfo=timezone(timedelta(hours=3)))
    assert trends.week_start(value) == date(2026, 11, 2)


def test_bucket_weekly_counts_per_topic_and_week() -> None:
    rows = [
        (1, utc(2026, 11, 10, 9, 0)),
        (1, utc(2026, 11, 11, 9, 0)),
        (1, utc(2026, 11, 17, 9, 0)),
        (2, utc(2026, 11, 10, 9, 0)),
        (None, utc(2026, 11, 10, 9, 0)),  # unclustered: ignored
    ]
    assert trends.bucket_weekly(rows) == {
        (1, date(2026, 11, 9)): 2,
        (1, date(2026, 11, 16)): 1,
        (2, date(2026, 11, 9)): 1,
    }


# --- Complete weeks --------------------------------------------------------


def test_complete_weeks_drop_partial_first_and_latest() -> None:
    # Corpus: Sun 8 Nov .. Thu 3 Dec 2026, run on Mon 7 Dec.
    weeks = trends.complete_weeks(
        first_published=utc(2026, 11, 8, 12, 0),
        last_published=utc(2026, 12, 3, 12, 0),
        now=utc(2026, 12, 7, 6, 0),
    )
    # Nov 2 week is partial at the start; Nov 30 week is cut short on Dec 3.
    assert weeks == [date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]


def test_complete_weeks_include_latest_when_it_ends_on_sunday() -> None:
    weeks = trends.complete_weeks(
        first_published=utc(2026, 11, 2, 0, 0),   # exactly Monday midnight
        last_published=utc(2026, 11, 15, 23, 0),  # Sunday night
        now=utc(2026, 11, 16, 1, 0),
    )
    assert weeks == [date(2026, 11, 2), date(2026, 11, 9)]


def test_complete_weeks_exclude_current_week_even_if_it_has_papers() -> None:
    weeks = trends.complete_weeks(
        first_published=utc(2026, 11, 9, 0, 1),
        last_published=utc(2026, 11, 18, 12, 0),   # Wednesday of week 2
        now=utc(2026, 11, 18, 13, 0),
    )
    # Week 2 has not elapsed, so only week 1 is complete.
    assert weeks == []


def test_complete_weeks_empty_when_corpus_is_under_a_week() -> None:
    assert (
        trends.complete_weeks(
            first_published=utc(2026, 11, 9, 0, 0),
            last_published=utc(2026, 11, 12, 0, 0),
            now=utc(2026, 11, 20, 0, 0),
        )
        == []
    )


# --- Shares ----------------------------------------------------------------


def test_weekly_shares_divide_by_that_weeks_total() -> None:
    assert trends.weekly_shares([10, 20], [100, 400]) == pytest.approx([0.1, 0.05])


def test_weekly_shares_zero_for_an_empty_week() -> None:
    assert trends.weekly_shares([0], [0]) == [0.0]


def test_pseudo_share_is_five_papers_of_the_average_week() -> None:
    # mean total = (100 + 300) / 2 = 200 -> 5 / 200
    assert trends.pseudo_share([100, 300]) == pytest.approx(0.025)
    assert trends.pseudo_share([]) == 0.0


# --- Score maths -----------------------------------------------------------


def test_trend_score_growth_of_smoothed_ratio() -> None:
    # (0.03 + 0.005) / (0.01 + 0.005) - 1
    assert trends.compute_trend_score(0.03, [0.01, 0.01], 0.005) == pytest.approx(
        0.035 / 0.015 - 1
    )


def test_trend_score_uses_mean_of_earlier_weeks() -> None:
    # prior = (0.004 + 0.012) / 2 = 0.008; (0.010 + 0.002) / (0.008 + 0.002) - 1
    assert trends.compute_trend_score(0.010, [0.004, 0.012], 0.002) == pytest.approx(
        0.012 / 0.010 - 1
    )


def test_trend_score_smoothing_keeps_tiny_topics_from_spiking() -> None:
    # 1 -> 3 papers in a ~600-paper week; P = 5/600
    share = 3 / 600
    prior = 1 / 600
    tiny = trends.compute_trend_score(share, [prior], trends.PSEUDO_COUNT / 600)
    assert tiny == pytest.approx((share + 5 / 600) / (prior + 5 / 600) - 1)
    assert tiny < 0.5  # roughly +0.33, not +2.0


def test_trend_score_falls_when_latest_share_drops() -> None:
    assert trends.compute_trend_score(0.01, [0.02, 0.03], 0.001) < 0


def test_trend_score_zero_without_baseline() -> None:
    assert trends.compute_trend_score(0.05, []) == 0.0


def test_keeping_pace_with_a_growing_corpus_is_stable() -> None:
    """Raw counts double, but so did the whole corpus: the share is flat."""
    shares = trends.weekly_shares([20, 40], [1000, 2000])
    score = trends.compute_trend_score(shares[-1], shares[:-1], 0.0)
    assert score == pytest.approx(0.0)


def test_losing_share_against_a_growing_corpus_is_fading() -> None:
    shares = trends.weekly_shares([30, 40], [1000, 2000])
    score = trends.compute_trend_score(shares[-1], shares[:-1], 0.0)
    assert score < -0.25


# --- Labels ----------------------------------------------------------------


def test_trend_labels_follow_thresholds() -> None:
    assert trends.trend_label(100, 0.25) == "rising"
    assert trends.trend_label(100, 0.24) == "stable"
    assert trends.trend_label(100, -0.24) == "stable"
    assert trends.trend_label(100, -0.25) == "fading"


def test_small_topics_are_labelled_too_small() -> None:
    assert trends.trend_label(trends.MIN_TREND_PAPERS - 1, 5.0) == "too small"
    assert trends.trend_label(0, None) == "too small"
    assert trends.trend_label(trends.MIN_TREND_PAPERS, 0.0) == "stable"


# --- build_trends ----------------------------------------------------------


def test_build_trends_zero_fills_missing_weeks_and_keeps_orphans() -> None:
    weeks = [date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    rows = [(1, utc(2026, 11, 10, 0, 0)) for _ in range(30)]
    rows += [(1, utc(2026, 11, 24, 0, 0)) for _ in range(40)]
    results = {
        trend.topic_id: trend
        for trend in trends.build_trends({1: "growing", 2: "orphan"}, rows, weeks)
    }
    assert results[1].counts == [30, 0, 40]
    assert results[1].shares == pytest.approx([1.0, 0.0, 1.0])
    assert results[1].label == "rising"
    assert results[2].counts == [0, 0, 0]
    assert results[2].label == "too small"
    assert results[2].score is None


def test_build_trends_uses_shares_not_raw_counts() -> None:
    """A topic that triples while the corpus triples is not "rising"."""
    weeks = [date(2026, 11, 9), date(2026, 11, 16)]
    rows = [(1, utc(2026, 11, 10, 0, 0)) for _ in range(30)]
    rows += [(1, utc(2026, 11, 17, 0, 0)) for _ in range(90)]
    # Rest of the corpus grows just as fast (300 -> 900 papers overall).
    rows += [(2, utc(2026, 11, 10, 0, 0)) for _ in range(270)]
    rows += [(2, utc(2026, 11, 17, 0, 0)) for _ in range(810)]
    result = {
        trend.topic_id: trend
        for trend in trends.build_trends({1: "flat", 2: "flat too"}, rows, weeks)
    }[1]
    assert result.counts == [30, 90]                # raw counts tripled
    assert result.latest_share == pytest.approx(0.1)  # share did not move
    assert result.score == pytest.approx(0.0)
    assert result.label == "stable"


def test_build_trends_marks_small_topic_too_small() -> None:
    weeks = [date(2026, 11, 9), date(2026, 11, 16)]
    rows = [(7, utc(2026, 11, 10, 0, 0)) for _ in range(5)]
    rows += [(7, utc(2026, 11, 17, 0, 0)) for _ in range(2)]
    result = trends.build_trends({7: "tiny"}, rows, weeks)[0]
    assert result.total == 7
    assert result.score is None
    assert result.label == "too small"


# --- Preview ---------------------------------------------------------------


def test_format_preview_lists_rising_fading_and_too_small_count() -> None:
    weeks = [date(2026, 11, 9), date(2026, 11, 16)]
    results = [
        trends.TopicTrend(
            topic_id=1, name="Hot Topic", counts=[10, 60], shares=[0.001, 0.006],
            total=70, score=1.0, label="rising",
        ),
        trends.TopicTrend(
            topic_id=2, name="Cold Topic", counts=[60, 5], shares=[0.006, 0.0005],
            total=65, score=-0.9, label="fading",
        ),
        trends.TopicTrend(
            topic_id=3, name="Tiny", counts=[1, 2], total=3,
            score=None, label="too small",
        ),
    ]
    report = trends.format_preview(results, weeks)
    assert "top rising:" in report and "Hot Topic" in report
    assert "top fading:" in report and "Cold Topic" in report
    assert "too small (< 20 papers): 1" in report
    assert "11-09:10(0.1%)" in report
    assert "weekly clustered totals: 11-09:71 11-16:67" in report
