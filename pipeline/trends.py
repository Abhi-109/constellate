"""Constellate — Stage 4: score how each topic is trending.

Reads every paper's `topic_id` and `published_at`, buckets them into ISO weeks
(Monday 00:00 UTC) and compares the latest **complete** week with the average
of the earlier complete weeks.

Partial weeks are excluded, never treated as a drop:

* the first week is partial unless the corpus starts exactly on a Monday, and
* the latest week is partial when it has not fully elapsed, or when the corpus
  stops before the week's end (ingest lag, a holiday break). A mid-week cut-off
  would otherwise show every topic as "fading".

Weekly totals are not flat: the corpus grew from 2,536 to 3,723 papers per
week over the first three complete weeks (+47%), so raw counts would mark
almost every large topic "rising". The score therefore compares **shares of
that week's papers**, not raw counts — rising means growing faster than arXiv
as a whole:

    share(week) = topic papers that week / clustered papers that week
    prior       = mean(share of the earlier complete weeks)
    latest      = share in the latest complete week
    score       = (latest + P) / (prior + P) - 1,   P = pseudo_share

`PSEUDO_COUNT` smooths both sides exactly as before, converted to a share of
the average week (`P = PSEUDO_COUNT / mean weekly total`), so a topic going
1 -> 3 papers in a ~600-paper week is +0.33, not +2.0. Shares use the
clustered total (papers with a `topic_id`), so the shares of all topics sum to
1 in every week. A topic with fewer than `MIN_TREND_PAPERS` papers in the
complete window is not scored: its `trend_score` is NULL and its `trend_label`
is "too small".

Labels (on the score): `rising` >= +0.25, `fading` <= -0.25, else `stable`.

Writes `topic_weekly` (per-topic weekly counts) and
`topics.trend_score` / `topics.trend_label`.

Usage:
    python -m pipeline.trends --dry-run   # report only, no DB writes
    python -m pipeline.trends             # compute and write

Secrets (never hardcode): SUPABASE_DB_URL.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

from dotenv import load_dotenv

from pipeline.db import database_url, describe_database

logger = logging.getLogger("constellate.trends")

# --- Trend configuration ---------------------------------------------------
MIN_TREND_PAPERS = 20          # below this a topic's score is meaningless
PSEUDO_COUNT = 5.0             # smoothing, in papers, on both sides of the ratio
RISING_THRESHOLD = 0.25        # score >= this -> "rising"
FADING_THRESHOLD = -0.25       # score <= this -> "fading"

LABEL_RISING = "rising"
LABEL_STABLE = "stable"
LABEL_FADING = "fading"
LABEL_TOO_SMALL = "too small"

WEEK_DAYS = 7


# ---------------------------------------------------------------------------
# Pure helpers (no I/O — unit tested)
# ---------------------------------------------------------------------------


def week_start(value: datetime) -> date:
    """The Monday 00:00 UTC of `value`'s ISO week.

    Naive datetimes are assumed to already be UTC.
    """
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.date() - timedelta(days=value.weekday())


def monday_midnight(day: date) -> datetime:
    """`day` at 00:00 UTC (a Monday for every value produced by week_start)."""
    return datetime.combine(day, time.min, tzinfo=timezone.utc)


def bucket_weekly(
    rows: Iterable[tuple[int | None, datetime]],
) -> dict[tuple[int, date], int]:
    """Count papers per (topic, week_start); unclustered papers are ignored."""
    counts: dict[tuple[int, date], int] = {}
    for topic_id, published_at in rows:
        if topic_id is None:
            continue
        key = (int(topic_id), week_start(published_at))
        counts[key] = counts.get(key, 0) + 1
    return counts


def complete_weeks(
    first_published: datetime,
    last_published: datetime,
    now: datetime | None = None,
) -> list[date]:
    """Every fully covered, fully elapsed week between the corpus edges.

    A week qualifies when all three hold:

    1. it starts at or after the Monday of the first paper — unless the corpus
       starts exactly at that Monday's midnight, the first week is partial;
    2. it has fully elapsed (`week_end <= now`);
    3. the corpus reaches the week's last day (Sunday, UTC), so a week cut
       short by ingest lag or a holiday break is never scored as a drop.

    Returns the qualifying Mondays in ascending order (possibly empty).
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if last_published.tzinfo is None:
        last_published = last_published.replace(tzinfo=timezone.utc)
    if first_published.tzinfo is None:
        first_published = first_published.replace(tzinfo=timezone.utc)

    start = week_start(first_published)
    if first_published > monday_midnight(start):
        start += timedelta(days=WEEK_DAYS)

    weeks: list[date] = []
    current = start
    current_week = week_start(now)
    while current < current_week:
        end = monday_midnight(current + timedelta(days=WEEK_DAYS))
        sunday = current + timedelta(days=WEEK_DAYS - 1)
        covered = last_published.date() >= sunday
        if end <= now and covered:
            weeks.append(current)
        current += timedelta(days=WEEK_DAYS)
    return weeks


def weekly_shares(
    counts: Sequence[int], totals: Sequence[int]
) -> list[float]:
    """Each week's share of the papers clustered that week (0.0 if empty)."""
    return [
        count / total if total else 0.0
        for count, total in zip(counts, totals)
    ]


def pseudo_share(weekly_totals: Sequence[int]) -> float:
    """`PSEUDO_COUNT` papers expressed as a share of the average week.

    Keeps the smoothing identical in spirit to the count-based score: about
    five papers' worth of evidence, whatever the corpus size is that week.
    """
    if not weekly_totals:
        return 0.0
    mean_total = sum(weekly_totals) / len(weekly_totals)
    return PSEUDO_COUNT / mean_total if mean_total else 0.0


def compute_trend_score(
    latest: float, earlier: Sequence[float], pseudo: float = 0.0
) -> float:
    """Smoothed growth of `latest` over the mean of the `earlier` weeks.

    ``(latest + pseudo) / (mean(earlier) + pseudo) - 1``, applied to shares of
the week's papers. An empty `earlier` has no baseline to compare against, so
the score is 0.0 (stable).
    """
    if not earlier:
        return 0.0
    prior = sum(earlier) / len(earlier)
    return (latest + pseudo) / (prior + pseudo) - 1.0


def trend_label(total_papers: int, score: float | None) -> str:
    """Classify a topic from its complete-window paper total and score."""
    if total_papers < MIN_TREND_PAPERS or score is None:
        return LABEL_TOO_SMALL
    if score >= RISING_THRESHOLD:
        return LABEL_RISING
    if score <= FADING_THRESHOLD:
        return LABEL_FADING
    return LABEL_STABLE


@dataclass
class TopicTrend:
    """One topic's weekly series and trend verdict."""

    topic_id: int
    name: str = ""
    counts: list[int] = field(default_factory=list)  # aligned with the weeks
    shares: list[float] = field(default_factory=list)  # same alignment
    total: int = 0
    score: float | None = None
    label: str = LABEL_TOO_SMALL

    @property
    def latest(self) -> int:
        return self.counts[-1] if self.counts else 0

    @property
    def latest_share(self) -> float:
        return self.shares[-1] if self.shares else 0.0

    @property
    def earlier(self) -> list[int]:
        return self.counts[:-1]


def build_trends(
    topic_names: Mapping[int, str],
    rows: Iterable[tuple[int | None, datetime]],
    weeks: Sequence[date],
    *,
    min_papers: int = MIN_TREND_PAPERS,
) -> list[TopicTrend]:
    """Score every topic over `weeks` (zero-filling weeks with no papers).

    Topics absent from `rows` still get a result (all-zero series, "too
    small"), so an orphaned topic is explicitly labelled rather than left with
    a stale score from a previous run.
    """
    bucket = bucket_weekly(rows)
    totals: dict[date, int] = {}
    for (_, week), count in bucket.items():
        totals[week] = totals.get(week, 0) + count
    weekly_totals = [totals.get(week, 0) for week in weeks]
    smoothing = pseudo_share(weekly_totals)
    results: list[TopicTrend] = []

    for topic_id, name in sorted(topic_names.items(), key=lambda kv: kv[0]):
        counts = [bucket.get((topic_id, week), 0) for week in weeks]
        shares = weekly_shares(counts, weekly_totals)
        total = sum(counts)
        score: float | None = None
        if weeks and total >= min_papers:
            score = compute_trend_score(shares[-1], shares[:-1], smoothing)
        results.append(
            TopicTrend(
                topic_id=topic_id,
                name=name or f"topic {topic_id}",
                counts=counts,
                shares=shares,
                total=total,
                score=score,
                label=trend_label(total, score),
            )
        )
    return results


def format_preview(
    results: Sequence[TopicTrend], weeks: Sequence[date], top: int = 10
) -> str:
    """Top rising / top fading topics with their weekly counts, plus totals."""
    scored = [r for r in results if r.label != LABEL_TOO_SMALL and r.score is not None]
    rising = sorted(scored, key=lambda r: (-r.score, -r.total))[:top]
    fading = sorted(scored, key=lambda r: (r.score, -r.total))[:top]
    too_small = [r for r in results if r.label == LABEL_TOO_SMALL]

    def series(counts: Sequence[int], shares: Sequence[float]) -> str:
        return " ".join(
            f"{week.strftime('%m-%d')}:{count}({share:.1%})"
            for week, count, share in zip(weeks, counts, shares)
        )

    totals = [sum(r.counts[i] for r in results) for i in range(len(weeks))]
    lines = [
        f"Constellate trends — {len(weeks)} complete weeks "
        f"({weeks[0].isoformat()} … {weeks[-1].isoformat()}), share-based"
        if weeks
        else "Constellate trends — no complete weeks"
    ]
    if totals:
        lines.append(
            "weekly clustered totals: "
            + " ".join(
                f"{week.strftime('%m-%d')}:{total}"
                for week, total in zip(weeks, totals)
            )
        )
    lines.append(
        f"topics: {len(results)} | scored: {len(scored)} | "
        f"too small (< {MIN_TREND_PAPERS} papers): {len(too_small)}"
    )

    for title, items in (("top rising", rising), ("top fading", fading)):
        lines.append("")
        lines.append(f"{title}:")
        if not items:
            lines.append("  (none)")
        for trend in items:
            lines.append(
                f"  {trend.score:+.2f}  {trend.name}  "
                f"[total {trend.total}]  {series(trend.counts, trend.shares)}"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# I/O: Postgres
# ---------------------------------------------------------------------------


def load_paper_weeks(conn: Any) -> list[tuple[int | None, datetime]]:
    """Every clustered paper's (topic_id, published_at); ~one row per paper."""
    with conn.cursor() as cur:
        cur.execute(
            "select topic_id, published_at from papers "
            "where topic_id is not null order by topic_id"
        )
        return [(row[0], row[1]) for row in cur.fetchall()]


def load_topic_names(conn: Any) -> dict[int, str]:
    """All topics as {id: name} (includes topics left with no papers)."""
    with conn.cursor() as cur:
        cur.execute("select id, name from topics order by id")
        return {int(row[0]): row[1] or f"topic {row[0]}" for row in cur.fetchall()}


def write_trends(
    conn: Any, results: Sequence[TopicTrend], weeks: Sequence[date]
) -> int:
    """Persist weekly counts + topic scores, removing stale rows.

    Every write is bounded: stale weeks are deleted by an explicit range, and
    rows of topics that no longer exist are deleted by an id list. No
    unconditional delete or truncate.
    """
    if not weeks:
        logger.warning("no complete weeks — leaving topic_weekly untouched")
        return 0

    now = datetime.now(timezone.utc)
    first, last = weeks[0], weeks[-1]

    with conn.cursor() as cur:
        # Drop weeks outside the current complete window (e.g. a week that
        # became partial after a late ingest) and rows for removed topics.
        cur.execute(
            "delete from topic_weekly where week_start < %s or week_start > %s",
            (first, last),
        )
        topic_ids = [trend.topic_id for trend in results]
        if topic_ids:
            cur.execute(
                "delete from topic_weekly where topic_id <> all(%s)", (topic_ids,)
            )
        else:
            logger.warning("no topics to score — clearing topic_weekly")
            cur.execute("delete from topic_weekly where week_start is not null")

        rows = [
            (trend.topic_id, week, count)
            for trend in results
            for week, count in zip(weeks, trend.counts)
        ]
        for chunk_start in range(0, len(rows), 1000):
            chunk = rows[chunk_start : chunk_start + 1000]
            cur.executemany(
                "insert into topic_weekly (topic_id, week_start, paper_count) "
                "values (%s, %s, %s) "
                "on conflict (topic_id, week_start) do update "
                "set paper_count = excluded.paper_count",
                chunk,
            )

        for trend in results:
            cur.execute(
                "update topics set trend_score = %s, trend_label = %s, "
                "last_computed_at = %s where id = %s",
                (trend.score, trend.label, now, trend.topic_id),
            )

    conn.commit()
    return len(rows)


def run(*, dry_run: bool, top: int = 10) -> int:
    """Compute trends; write unless `dry_run`. Returns a process exit code."""
    try:
        url = database_url()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

    from pipeline.db import connect

    logger.info("connecting to %s", describe_database(url))
    with connect(url) as conn:
        rows = load_paper_weeks(conn)
        names = load_topic_names(conn)

    if not rows:
        logger.error("no clustered papers — run pipeline.cluster first")
        return 1

    published = [row[1] for row in rows if row[1] is not None]
    weeks = complete_weeks(min(published), max(published))
    if len(weeks) < 2:
        logger.warning(
            "only %d complete week(s) — trends need at least 2; nothing written",
            len(weeks),
        )
        return 1

    results = build_trends(names, rows, weeks)
    report = format_preview(results, weeks, top=top)
    logger.info("%s", report)

    if dry_run:
        logger.info("dry run — no database writes")
        return 0

    with connect(url) as conn:
        written = write_trends(conn, results, weeks)
    logger.info(
        "wrote %d weekly counts for %d topics (%d too small, %d rising, %d fading)",
        written,
        len(results),
        sum(1 for r in results if r.label == LABEL_TOO_SMALL),
        sum(1 for r in results if r.label == LABEL_RISING),
        sum(1 for r in results if r.label == LABEL_FADING),
    )
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="constellate-trends",
        description="Score topic trends over complete ISO weeks.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the report without writing to the database",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=10,
        metavar="N",
        help="how many rising/fading topics to print (default: 10)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    load_dotenv()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.top < 1:
        logger.error("--top must be >= 1")
        return 1
    try:
        return run(dry_run=args.dry_run, top=args.top)
    except Exception:
        logger.exception("trends run failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
