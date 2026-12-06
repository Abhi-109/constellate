"""Tests for Constellate Stage 1 ingest.

Pure logic only: no network, no database. The fixture is a trimmed arXiv Atom
response with two versions of the same paper, one in-window paper and one
paper outside the window. The pagination-cap and retry tests serve synthetic
Atom pages / HTTP responses from memory instead of calling arXiv, and the
chunked-ingest tests drive `ingest_chunks` with a fake fetcher and a fake
Supabase client.
"""

from __future__ import annotations

import argparse
import logging
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Sequence

import httpx
import pytest

import pipeline.ingest as ingest_module
from pipeline.ingest import (
    ARXIV_API_URL,
    BACKFILL_MAX_PAGES,
    FeedParseError,
    IngestStats,
    MAX_ATTEMPTS,
    MAX_PAGES,
    PAGE_SIZE,
    Paper,
    build_day_query,
    build_search_query,
    collapse_whitespace,
    compute_window,
    day_chunks,
    dedupe,
    fetch_page,
    fetch_papers_in_window,
    filter_by_window,
    ingest_chunks,
    main,
    normalize_arxiv_id,
    parse_args,
    parse_feed,
    parse_iso_date,
    parse_retry_after,
    resolve_max_pages,
    resolve_window,
    retry_delay,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "arxiv_sample.xml"

WINDOW_START = datetime(2026, 12, 3, tzinfo=timezone.utc)
WINDOW_END = datetime(2026, 12, 5, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def fixture_xml() -> str:
    return FIXTURE_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def papers(fixture_xml: str):
    return parse_feed(fixture_xml)


# ---------------------------------------------------------------------------
# ID normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://arxiv.org/abs/2401.12345v2", "2401.12345"),
        ("2401.12345v1", "2401.12345"),
        ("2401.12345", "2401.12345"),
        ("http://arxiv.org/abs/math.GT/0309136v1", "math.GT/0309136"),
        ("https://arxiv.org/pdf/2401.67890v3", "2401.67890"),
        ("  2401.00042v7  ", "2401.00042"),
    ],
)
def test_normalize_arxiv_id(raw: str, expected: str) -> None:
    assert normalize_arxiv_id(raw) == expected


def test_collapse_whitespace() -> None:
    assert collapse_whitespace("  a\n\t b   c  ") == "a b c"


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_parse_feed_reads_all_entries(papers) -> None:
    assert len(papers) == 4


def test_parse_entry_fields(papers) -> None:
    paper = papers[0]
    assert paper.id == "2401.12345"
    assert paper.title == "Understanding Constellations in Deep Representation Learning"
    assert "cluster structure emerges" in paper.abstract
    assert "\n" not in paper.abstract
    assert paper.authors == ("Ada Lovelace", "Alan Turing")
    assert paper.categories == ("cs.LG", "cs.CL")
    assert paper.primary_category == "cs.LG"
    assert paper.url == "https://arxiv.org/abs/2401.12345"
    assert paper.pdf_url == "https://arxiv.org/pdf/2401.12345"


def test_published_at_is_utc(papers) -> None:
    published = papers[0].published_at
    assert published.tzinfo == timezone.utc
    assert (published.year, published.month, published.day) == (2026, 12, 4)


def test_to_row_matches_schema_columns(papers) -> None:
    row = papers[0].to_row()
    assert set(row) == {
        "id",
        "title",
        "abstract",
        "authors",
        "categories",
        "primary_category",
        "published_at",
        "url",
        "pdf_url",
    }
    assert row["authors"] == ["Ada Lovelace", "Alan Turing"]
    assert row["published_at"].startswith("2026-12-04T09:30:00")


def test_parse_feed_rejects_garbage() -> None:
    with pytest.raises(FeedParseError, match="not a recognisable feed"):
        parse_feed("this is not xml at all")


def test_parse_feed_accepts_an_empty_atom_feed() -> None:
    """A well-formed feed with zero entries is an empty day, not a failure."""
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">\n'
        "  <title>ArXiv Query: submittedDate</title>\n"
        "  <id>http://arxiv.org/</id>\n"
        "  <updated>2026-12-06T00:00:00-05:00</updated>\n"
        "  <opensearch:totalResults>0</opensearch:totalResults>\n"
        "  <opensearch:itemsPerPage>100</opensearch:itemsPerPage>\n"
        "  <opensearch:startIndex>0</opensearch:startIndex>\n"
        "</feed>\n"
    )
    assert parse_feed(body, status_code=200, content_type="application/atom+xml") == []


def test_parse_feed_rejects_an_arxiv_error_entry_feed() -> None:
    """arXiv reports query errors as a feed holding a single error entry."""
    body = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">\n'
        "  <title>ArXiv Query: search_query=bad</title>\n"
        "  <id>http://arxiv.org/api/kvuntZ8c9a4Eq5CF7KY03nMug+Q</id>\n"
        "  <updated>2026-12-06T00:00:00-05:00</updated>\n"
        "  <entry>\n"
        '    <id xmlns="http://www.w3.org/2005/Atom">'
        "http://arxiv.org/api/errors#incorrect_id_format_for_1234.12345</id>\n"
        '    <title xmlns="http://www.w3.org/2005/Atom">Error</title>\n'
        "    <summary>Error: Bad id format</summary>\n"
        "  </entry>\n"
        "</feed>\n"
    )
    with pytest.raises(FeedParseError, match="error feed: Error: Bad id format"):
        parse_feed(body, status_code=200, content_type="application/atom+xml")


def test_parse_feed_rejects_an_html_error_body_with_diagnostics() -> None:
    """HTTP 200 + HTML body: log status, content-type and a body prefix."""
    body = (
        "<!DOCTYPE html>\n<html><head><title>503 Service Unavailable</title>"
        "</head><body><h1>Service Unavailable</h1></body></html>"
    )
    with pytest.raises(FeedParseError) as excinfo:
        parse_feed(body, status_code=200, content_type="text/html")

    message = str(excinfo.value)
    assert "HTTP 200" in message
    assert "content-type text/html" in message
    assert "body[:300]=" in message
    assert "Service Unavailable" in message
    assert len(message.split("body[:300]=")[1]) <= 302  # repr of 300 chars


# ---------------------------------------------------------------------------
# Window filtering
# ---------------------------------------------------------------------------


def test_filter_by_window_keeps_only_in_window(papers) -> None:
    in_window = filter_by_window(papers, WINDOW_START, WINDOW_END)
    assert [paper.id for paper in in_window] == [
        "2401.12345",
        "2401.12345",
        "2401.67890",
    ]
    assert all(WINDOW_START <= p.published_at < WINDOW_END for p in in_window)


def test_filter_by_window_boundaries(papers) -> None:
    # End is exclusive: the two 2026-12-04T09:30 papers fall outside
    # [2026-12-03, 2026-12-04) and only the 12-03T18:00 paper remains.
    tight_end = datetime(2026, 12, 4, tzinfo=timezone.utc)
    kept = filter_by_window(papers, WINDOW_START, tight_end)
    assert [paper.id for paper in kept] == ["2401.67890"]


# ---------------------------------------------------------------------------
# Dedupe
# ---------------------------------------------------------------------------


def test_dedupe_by_arxiv_id_ignores_versions(papers) -> None:
    unique, skipped = dedupe(papers)
    assert [paper.id for paper in unique] == ["2401.12345", "2401.67890", "2310.54321"]
    assert skipped == 1


def test_dedupe_keeps_first_occurrence(papers) -> None:
    unique, _ = dedupe(papers)
    # First occurrence is the v2 entry (the one with two authors).
    assert unique[0].authors == ("Ada Lovelace", "Alan Turing")


def test_dedupe_with_no_duplicates(papers) -> None:
    unique, skipped = dedupe(papers[:1])
    assert len(unique) == 1
    assert skipped == 0


def test_dedupe_empty() -> None:
    unique, skipped = dedupe([])
    assert unique == []
    assert skipped == 0


# ---------------------------------------------------------------------------
# Window computation / query building
# ---------------------------------------------------------------------------


def test_compute_window_yesterday_only() -> None:
    now = datetime(2026, 12, 5, 4, 20, tzinfo=timezone.utc)
    start, end = compute_window(1, now=now)
    assert end == datetime(2026, 12, 5, tzinfo=timezone.utc)
    assert start == datetime(2026, 12, 4, tzinfo=timezone.utc)


def test_compute_window_days_back() -> None:
    now = datetime(2026, 12, 5, 4, 20, tzinfo=timezone.utc)
    start, end = compute_window(30, now=now)
    assert (end - start).days == 30


def test_compute_window_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        compute_window(0)


def test_build_search_query() -> None:
    assert (
        build_search_query(("cs.LG", "cs.AI"))
        == "cat:cs.LG OR cat:cs.AI"
    )
    assert build_search_query() == (
        "cat:cs.LG OR cat:cs.CL OR cat:cs.CV OR cat:cs.AI"
    )


# ---------------------------------------------------------------------------
# Page cap (--max-pages) and truncation warning
# ---------------------------------------------------------------------------

IN_WINDOW_PUBLISHED = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
BEFORE_WINDOW_PUBLISHED = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)


def _atom_page(entries: list[tuple[str, datetime]]) -> str:
    """Build a synthetic arXiv Atom page (offline stand-in for arXiv)."""
    blocks = []
    for arxiv_id, published in entries:
        stamp = published.strftime("%Y-%m-%dT%H:%M:%SZ")
        blocks.append(
            "  <entry>\n"
            f"    <id>http://arxiv.org/abs/{arxiv_id}v1</id>\n"
            f"    <published>{stamp}</published>\n"
            f"    <title>Paper {arxiv_id}</title>\n"
            f"    <summary>Abstract for {arxiv_id}.</summary>\n"
            "    <author><name>Test Author</name></author>\n"
            '    <category term="cs.LG"/>\n'
            "  </entry>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        + "\n".join(blocks)
        + "\n</feed>\n"
    )


def _full_page(first_index: int) -> str:
    """A full PAGE_SIZE page of in-window papers."""
    return _atom_page(
        [
            (f"2401.{first_index + i:05d}", IN_WINDOW_PUBLISHED)
            for i in range(PAGE_SIZE)
        ]
    )


def _replay_pages(pages: list[str]):
    """fetch_page replacement that replays `pages` keyed by start offset."""

    def fake(client: object, query: str, start: int) -> list[Paper]:
        index = start // PAGE_SIZE
        if index >= len(pages):
            raise AssertionError(
                f"asked for page {index}, but only {len(pages)} exist — "
                "the pagination loop did not stop where expected"
            )
        return parse_feed(pages[index], status_code=200)

    return fake


def _ingest_warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "constellate.ingest" and record.levelno >= logging.WARNING
    ]


def test_resolve_max_pages_defaults_to_daily_cap() -> None:
    assert resolve_max_pages(1) == MAX_PAGES == 50


def test_resolve_max_pages_raises_cap_for_backfill() -> None:
    # ~440 papers/day over 100-per-page ≈ 124 pages for 28 days, so the
    # daily cap of 50 would silently truncate a backfill.
    assert resolve_max_pages(28) == BACKFILL_MAX_PAGES == 400


def test_resolve_max_pages_explicit_value_wins() -> None:
    assert resolve_max_pages(28, max_pages=10) == 10
    assert resolve_max_pages(1, max_pages=999) == 999


def test_parse_args_max_pages_is_auto_by_default() -> None:
    assert parse_args([]).max_pages is None
    assert parse_args(["--max-pages", "200"]).max_pages == 200


def test_cap_hit_before_window_start_logs_warning(monkeypatch, caplog) -> None:
    # Two full, fully in-window pages: nothing but the cap can stop the loop.
    pages = [_full_page(0), _full_page(PAGE_SIZE)]
    monkeypatch.setattr(ingest_module, "fetch_page", _replay_pages(pages))

    with caplog.at_level(logging.DEBUG, logger="constellate.ingest"):
        papers = fetch_papers_in_window(
            WINDOW_START, WINDOW_END, delay=0, max_pages=2
        )

    assert len(papers) == 2 * PAGE_SIZE
    warnings = _ingest_warnings(caplog)
    assert len(warnings) == 1
    assert "2-page cap" in warnings[0]
    assert "truncated" in warnings[0]
    assert "--max-pages" in warnings[0]


def test_no_warning_when_window_start_reached_within_cap(
    monkeypatch, caplog
) -> None:
    # Page 2 dips below the window start, so the loop stops normally.
    older = [(f"2310.{i:05d}", BEFORE_WINDOW_PUBLISHED) for i in range(3)]
    newer = [
        (f"2401.{PAGE_SIZE + i:05d}", IN_WINDOW_PUBLISHED)
        for i in range(PAGE_SIZE - 3)
    ]
    pages = [_full_page(0), _atom_page(newer + older)]
    monkeypatch.setattr(ingest_module, "fetch_page", _replay_pages(pages))

    with caplog.at_level(logging.DEBUG, logger="constellate.ingest"):
        papers = fetch_papers_in_window(
            WINDOW_START, WINDOW_END, delay=0, max_pages=50
        )

    assert _ingest_warnings(caplog) == []
    # The three older entries are fetched but filtered out of the window.
    assert len(papers) == 2 * PAGE_SIZE - 3


def test_no_warning_when_feed_ends_before_cap(monkeypatch, caplog) -> None:
    # A short page means arXiv ran out of results — not a truncation.
    short = _atom_page(
        [(f"2401.{i:05d}", IN_WINDOW_PUBLISHED) for i in range(PAGE_SIZE - 40)]
    )
    monkeypatch.setattr(ingest_module, "fetch_page", _replay_pages([short]))

    with caplog.at_level(logging.DEBUG, logger="constellate.ingest"):
        papers = fetch_papers_in_window(
            WINDOW_START, WINDOW_END, delay=0, max_pages=50
        )

    assert len(papers) == PAGE_SIZE - 40
    assert _ingest_warnings(caplog) == []


# ---------------------------------------------------------------------------
# Date range (--since / --until) and day chunks
# ---------------------------------------------------------------------------


NOW = datetime(2026, 12, 5, 4, 20, tzinfo=timezone.utc)


def _day(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, tzinfo=timezone.utc)


def test_parse_iso_date_returns_utc_midnight() -> None:
    assert parse_iso_date("2026-11-08") == _day(2026, 11, 8)


def test_parse_iso_date_rejects_garbage() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        parse_iso_date("08/11/2026")
    with pytest.raises(argparse.ArgumentTypeError):
        parse_iso_date("2026-13-01")


def test_resolve_window_defaults_to_days_back() -> None:
    # No --since/--until: identical to the original compute_window behaviour.
    assert resolve_window(1, now=NOW) == compute_window(1, now=NOW)
    assert resolve_window(7, now=NOW) == compute_window(7, now=NOW)


def test_resolve_window_since_only_runs_through_yesterday() -> None:
    start, end = resolve_window(1, since=_day(2026, 12, 1), now=NOW)
    assert start == _day(2026, 12, 1)
    assert end == _day(2026, 12, 5)  # today, exclusive -> through yesterday


def test_resolve_window_until_only_counts_back_from_until() -> None:
    start, end = resolve_window(3, until=_day(2026, 11, 30), now=NOW)
    assert start == _day(2026, 11, 28)
    assert end == _day(2026, 12, 1)  # day after the inclusive --until


def test_resolve_window_since_and_until_are_inclusive() -> None:
    start, end = resolve_window(
        99, since=_day(2026, 11, 8), until=_day(2026, 11, 30), now=NOW
    )
    assert start == _day(2026, 11, 8)
    assert end == _day(2026, 12, 1)
    # 8 Nov .. 30 Nov inclusive is exactly 23 days.
    assert (end - start).days == 23


def test_resolve_window_rejects_empty_or_inverted_ranges() -> None:
    # --since today with no --until has nothing to fetch.
    with pytest.raises(ValueError):
        resolve_window(1, since=_day(2026, 12, 5), now=NOW)
    # --since later than --until.
    with pytest.raises(ValueError):
        resolve_window(
            1, since=_day(2026, 12, 10), until=_day(2026, 11, 30), now=NOW
        )
    with pytest.raises(ValueError):
        resolve_window(0, now=NOW)


def test_day_chunks_splits_an_aligned_window_into_days() -> None:
    chunks = day_chunks(_day(2026, 12, 1), _day(2026, 12, 4))
    assert chunks == [
        (_day(2026, 12, 1), _day(2026, 12, 2)),
        (_day(2026, 12, 2), _day(2026, 12, 3)),
        (_day(2026, 12, 3), _day(2026, 12, 4)),
    ]
    # Contiguous: no gap and no overlap between neighbouring chunks.
    assert all(a[1] == b[0] for a, b in zip(chunks, chunks[1:]))


def test_day_chunks_slices_at_most_one_day_and_tiles_the_window() -> None:
    start = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc)
    chunks = day_chunks(start, end)
    # One-day slices from the window start; the last one clamps to `end`.
    assert chunks == [
        (start, datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)),
        (datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc), end),
    ]
    assert all(
        a[1] == b[0] for a, b in zip(chunks, chunks[1:])
    ), "chunks must tile the window without gaps"
    assert all(
        timedelta(0) < b - a <= timedelta(days=1) for a, b in chunks
    ), "no empty or longer-than-a-day chunk"


def test_day_chunks_single_day_and_rejects_empty_window() -> None:
    start = _day(2026, 12, 1)
    assert day_chunks(start, start + timedelta(days=1)) == [
        (start, start + timedelta(days=1))
    ]
    with pytest.raises(ValueError):
        day_chunks(start, start)


def test_build_day_query_formats_the_submitted_date_range() -> None:
    query = build_day_query(_day(2026, 12, 3), _day(2026, 12, 4), ("cs.LG", "cs.AI"))
    assert query == (
        "(cat:cs.LG OR cat:cs.AI) AND submittedDate:[202612030000 TO 202612040000]"
    )


def test_fetch_papers_in_window_queries_the_submitted_date(
    monkeypatch,
) -> None:
    captured: dict[str, str] = {}
    short = _atom_page([("2401.00001", IN_WINDOW_PUBLISHED)])

    def fake(client: object, query: str, start: int) -> list[Paper]:
        captured["query"] = query
        return parse_feed(short, status_code=200)

    monkeypatch.setattr(ingest_module, "fetch_page", fake)
    fetch_papers_in_window(WINDOW_START, WINDOW_END, delay=0, max_pages=5)

    assert captured["query"] == (
        "(cat:cs.LG OR cat:cs.CL OR cat:cs.CV OR cat:cs.AI) "
        "AND submittedDate:[202612030000 TO 202612050000]"
    )


def test_parse_args_reads_since_and_until() -> None:
    args = parse_args(["--since", "2026-11-08", "--until", "2026-11-30"])
    assert args.since == _day(2026, 11, 8)
    assert args.until == _day(2026, 11, 30)

    defaults = parse_args([])
    assert defaults.since is None
    assert defaults.until is None


def test_parse_args_rejects_a_malformed_date() -> None:
    with pytest.raises(SystemExit):
        parse_args(["--since", "08/11/2026"])


# ---------------------------------------------------------------------------
# Retry policy (429 / 5xx / timeouts)
# ---------------------------------------------------------------------------


class _FakeResponse:
    """Minimal httpx.Response stand-in for fetch_page tests."""

    def __init__(
        self,
        status_code: int,
        text: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.request = httpx.Request("GET", ARXIV_API_URL)

    def raise_for_status(self) -> None:
        raise httpx.HTTPStatusError(
            f"HTTP {self.status_code}", request=self.request, response=self
        )


class _FakeArxivClient:
    """Serves a scripted sequence of responses / exceptions, then complains."""

    def __init__(self, script: list[object]) -> None:
        self.script = list(script)
        self.calls = 0

    def get(self, url: str, params: object = None, timeout: object = None) -> object:
        self.calls += 1
        if not self.script:
            raise AssertionError("fetch_page issued more requests than scripted")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _SleepRecorder:
    """Drop-in for the `time` module that records sleeps instead of waiting."""

    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def _record_sleeps(monkeypatch) -> list[float]:
    recorder = _SleepRecorder()
    monkeypatch.setattr(ingest_module, "time", recorder)
    return recorder.sleeps


def test_retry_delay_doubles_and_hits_the_ceiling() -> None:
    delays = [retry_delay(attempt) for attempt in range(1, 7)]
    assert delays == [60.0, 120.0, 240.0, 300.0, 300.0, 300.0]


def test_retry_delay_honours_retry_after() -> None:
    assert retry_delay(1, "17") == 17.0
    assert retry_delay(5, " 120 ") == 120.0
    assert retry_delay(1, "0") == 0.0


def test_retry_delay_falls_back_when_retry_after_is_unusable() -> None:
    assert retry_delay(1, None) == 60.0
    assert retry_delay(1, "") == 60.0
    assert retry_delay(2, "whenever") == 120.0


def test_parse_retry_after_accepts_an_http_date() -> None:
    header = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90))
    parsed = parse_retry_after(header)
    assert parsed is not None
    assert 60 <= parsed <= 95


def _ok_page() -> str:
    """A valid Atom body fetch_page should accept (one in-window paper)."""
    return _atom_page([("2401.00001", IN_WINDOW_PUBLISHED)])


def test_fetch_page_429_honours_retry_after_then_succeeds(monkeypatch) -> None:
    sleeps = _record_sleeps(monkeypatch)
    client = _FakeArxivClient(
        [
            _FakeResponse(429, headers={"Retry-After": "17"}),
            _FakeResponse(200, _ok_page()),
        ]
    )

    papers = fetch_page(client, "cat:cs.LG", 0)

    assert [paper.id for paper in papers] == ["2401.00001"]
    assert client.calls == 2
    assert sleeps == [17.0]


def test_fetch_page_backs_off_doubling_without_retry_after(monkeypatch) -> None:
    sleeps = _record_sleeps(monkeypatch)
    client = _FakeArxivClient(
        [_FakeResponse(429), _FakeResponse(503), _FakeResponse(200, _ok_page())]
    )

    assert [p.id for p in fetch_page(client, "cat:cs.LG", 0)] == ["2401.00001"]
    assert sleeps == [60.0, 120.0]


def test_fetch_page_retries_timeouts(monkeypatch) -> None:
    sleeps = _record_sleeps(monkeypatch)
    request = httpx.Request("GET", ARXIV_API_URL)
    client = _FakeArxivClient(
        [httpx.ReadTimeout("timed out", request=request), _FakeResponse(200, _ok_page())]
    )

    assert [p.id for p in fetch_page(client, "cat:cs.LG", 0)] == ["2401.00001"]
    assert sleeps == [60.0]


def test_fetch_page_gives_up_after_max_attempts(monkeypatch) -> None:
    sleeps = _record_sleeps(monkeypatch)
    client = _FakeArxivClient([_FakeResponse(500)] * MAX_ATTEMPTS)

    with pytest.raises(RuntimeError, match=f"after {MAX_ATTEMPTS} attempts"):
        fetch_page(client, "cat:cs.LG", 0)

    assert client.calls == MAX_ATTEMPTS
    # One sleep per failed attempt except the last, which raises instead.
    assert sleeps == [60.0, 120.0, 240.0, 300.0, 300.0]


def test_fetch_page_fails_fast_on_a_non_retryable_status(monkeypatch) -> None:
    sleeps = _record_sleeps(monkeypatch)
    client = _FakeArxivClient([_FakeResponse(400)])

    with pytest.raises(httpx.HTTPStatusError):
        fetch_page(client, "cat:cs.LG", 0)

    assert client.calls == 1
    assert sleeps == []


def test_fetch_page_retries_an_html_body_then_succeeds(
    monkeypatch, caplog
) -> None:
    """HTTP 200 with an HTML body is retried like a transient error."""
    sleeps = _record_sleeps(monkeypatch)
    html = "<!DOCTYPE html><html><body>503 Service Unavailable</body></html>"
    client = _FakeArxivClient(
        [
            _FakeResponse(200, html, headers={"content-type": "text/html"}),
            _FakeResponse(200, _ok_page(), headers={"content-type": "application/atom+xml"}),
        ]
    )

    with caplog.at_level(logging.WARNING, logger="constellate.ingest"):
        papers = fetch_page(client, "cat:cs.LG", 0)

    assert [p.id for p in papers] == ["2401.00001"]
    assert client.calls == 2
    assert sleeps == [60.0]

    warnings = _ingest_warnings(caplog)
    assert len(warnings) == 1
    # Status, content-type and a body prefix land in the log for diagnosis.
    assert "HTTP 200" in warnings[0]
    assert "content-type text/html" in warnings[0]
    assert "Service Unavailable" in warnings[0]


def test_fetch_page_gives_up_on_a_persistently_unparseable_body(
    monkeypatch,
) -> None:
    html = "<!DOCTYPE html><html><body>nope</body></html>"
    client = _FakeArxivClient(
        [
            _FakeResponse(200, html, headers={"content-type": "text/html"})
            for _ in range(MAX_ATTEMPTS)
        ]
    )
    sleeps = _record_sleeps(monkeypatch)

    with pytest.raises(RuntimeError, match=f"after {MAX_ATTEMPTS} attempts"):
        fetch_page(client, "cat:cs.LG", 0)

    assert client.calls == MAX_ATTEMPTS
    assert len(sleeps) == MAX_ATTEMPTS - 1


def test_fetch_page_returns_nothing_for_an_empty_feed(monkeypatch) -> None:
    """A valid feed with zero entries is an empty result, not an error."""
    empty = _atom_page([])
    client = _FakeArxivClient([_FakeResponse(200, empty)])

    assert fetch_page(client, "cat:cs.LG", 0) == []
    assert client.calls == 1


# ---------------------------------------------------------------------------
# Chunked ingest: per-chunk upsert, failure isolation, resume
# ---------------------------------------------------------------------------


def _paper_for(day: datetime, index: int = 1) -> Paper:
    """A synthetic paper published at noon on `day`."""
    arxiv_id = f"2401.{day.strftime('%m%d')}{index:02d}"
    return Paper(
        id=arxiv_id,
        title=f"Paper for {day.date()} #{index}",
        abstract=f"Abstract for {day.date()}.",
        authors=("Test Author",),
        categories=("cs.LG",),
        primary_category="cs.LG",
        published_at=day.replace(hour=12),
        url=f"https://arxiv.org/abs/{arxiv_id}",
        pdf_url=f"https://arxiv.org/pdf/{arxiv_id}",
    )


class _FakeSupabaseTable:
    def __init__(self, db: "_FakeSupabase") -> None:
        self.db = db
        self._ids: list[str] = []
        self._rows: list[dict] | None = None

    def select(self, *columns: str) -> "_FakeSupabaseTable":
        return self

    def in_(self, column: str, values: Sequence[str]) -> "_FakeSupabaseTable":
        self._ids = list(values)
        return self

    def upsert(self, rows: list[dict], on_conflict: str | None = None) -> "_FakeSupabaseTable":
        if on_conflict != "id":
            raise AssertionError(f"unexpected on_conflict={on_conflict!r}")
        self._rows = list(rows)
        return self

    def execute(self) -> SimpleNamespace:
        if self._rows is not None:
            self.db.upsert_batches.append(self._rows)
            for row in self._rows:
                self.db.rows[row["id"]] = row
            return SimpleNamespace(data=None)
        return SimpleNamespace(
            data=[{"id": row_id} for row_id in self._ids if row_id in self.db.rows]
        )


class _FakeSupabase:
    """Stand-in for the supabase client: remembers rows, records upserts."""

    def __init__(self, existing: set[str] | None = None) -> None:
        self.rows: dict[str, dict] = {row_id: {} for row_id in existing or set()}
        self.upsert_batches: list[list[dict]] = []

    def table(self, name: str) -> _FakeSupabaseTable:
        if name != "papers":
            raise AssertionError(f"unexpected table {name!r}")
        return _FakeSupabaseTable(self)


def _chunks(days: list[int], month: int = 12) -> list[tuple[datetime, datetime]]:
    return day_chunks(_day(2026, month, days[0]), _day(2026, month, days[-1] + 1))


def test_ingest_chunks_upserts_each_day_before_fetching_the_next(
    monkeypatch,
) -> None:
    chunks = _chunks([1, 2, 3])
    db = _FakeSupabase()
    events: list[str] = []

    real_insert = ingest_module.insert_papers

    def recording_insert(client: object, papers: Sequence[Paper]) -> int:
        events.append(f"insert {papers[0].published_at.date()}")
        return real_insert(client, papers)

    monkeypatch.setattr(ingest_module, "insert_papers", recording_insert)

    def fake_fetch(start, end, *, client=None, delay=0.0, max_pages=50):
        events.append(f"fetch {start.date()}")
        return [_paper_for(start)]

    stats = ingest_chunks(
        chunks, client=db, max_pages=50, chunk_pause=0, fetch=fake_fetch
    )

    assert stats.failed_days == []
    assert stats.inserted == 3
    assert len(db.upsert_batches) == 3, "one upsert per day chunk"
    # Each day lands in the DB before the next day is even requested.
    assert events == [
        "fetch 2026-12-01",
        "insert 2026-12-01",
        "fetch 2026-12-02",
        "insert 2026-12-02",
        "fetch 2026-12-03",
        "insert 2026-12-03",
    ]


def test_ingest_chunks_continues_after_a_failed_day(monkeypatch, caplog) -> None:
    chunks = _chunks([1, 2, 3])
    db = _FakeSupabase()
    events: list[str] = []
    failures = {date(2026, 12, 2)}

    def fake_fetch(start, end, *, client=None, delay=0.0, max_pages=50):
        events.append(f"fetch {start.date()}")
        if start.date() in failures:
            raise RuntimeError(f"HTTP 500 on {start.date()}")
        return [_paper_for(start)]

    with caplog.at_level(logging.ERROR, logger="constellate.ingest"):
        stats = ingest_chunks(
            chunks, client=db, max_pages=50, chunk_pause=0, fetch=fake_fetch
        )

    # The failed day is reported, the days around it still run.
    assert stats.failed_days == ["2026-12-02"]
    assert stats.inserted == 2
    assert set(db.rows) == {"2401.120101", "2401.120301"}
    assert events == [
        "fetch 2026-12-01",
        "fetch 2026-12-02",
        "fetch 2026-12-03",
    ]
    assert any("2026-12-02" in record.getMessage() for record in caplog.records)


def test_ingest_chunks_logs_an_empty_day_and_continues(monkeypatch, caplog) -> None:
    """A day with no papers is a result: logged, not failed, nothing written."""
    chunks = _chunks([1, 2, 3])
    db = _FakeSupabase()
    events: list[str] = []
    empty_days = {date(2026, 12, 2)}

    def fake_fetch(start, end, *, client=None, delay=0.0, max_pages=50):
        events.append(f"fetch {start.date()}")
        if start.date() in empty_days:
            return []  # valid feed, zero entries
        return [_paper_for(start)]

    with caplog.at_level(logging.INFO, logger="constellate.ingest"):
        stats = ingest_chunks(
            chunks, client=db, max_pages=50, chunk_pause=0, fetch=fake_fetch
        )

    assert stats.failed_days == [], "an empty day must not fail the run"
    assert stats.inserted == 2
    assert set(db.rows) == {"2401.120101", "2401.120301"}
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "no papers for this day (2026-12-02)" in message for message in messages
    )
    # The remaining days still ran and were written.
    assert events == [
        "fetch 2026-12-01",
        "fetch 2026-12-02",
        "fetch 2026-12-03",
    ]


def test_rerun_after_a_failure_repairs_only_the_missing_day() -> None:
    chunks = _chunks([1, 2, 3])
    db = _FakeSupabase()
    failures = {date(2026, 12, 2)}

    def flaky_fetch(start, end, *, client=None, delay=0.0, max_pages=50):
        if start.date() in failures:
            raise RuntimeError(f"HTTP 500 on {start.date()}")
        return [_paper_for(start)]

    first = ingest_chunks(
        chunks, client=db, max_pages=50, chunk_pause=0, fetch=flaky_fetch
    )
    assert first.failed_days == ["2026-12-02"]
    assert set(db.rows) == {"2401.120101", "2401.120301"}

    # Re-run: days 1 and 3 were already committed, so only the missing
    # day 2 is fetched and written again.
    def healthy_fetch(start, end, *, client=None, delay=0.0, max_pages=50):
        return [_paper_for(start)]

    second = ingest_chunks(
        chunks, client=db, max_pages=50, chunk_pause=0, fetch=healthy_fetch
    )

    assert second.failed_days == []
    assert second.inserted == 1, "only the missing day is written"
    assert second.already_in_db == 2, "the two healthy days are skipped"
    assert set(db.rows) == {"2401.120101", "2401.120201", "2401.120301"}
    # Run 1 wrote days 1 and 3, run 2 wrote day 2 — nothing was re-sent.
    assert len(db.upsert_batches) == 3


def test_ingest_chunks_dry_run_writes_nothing() -> None:
    chunks = _chunks([1, 2])

    def fake_fetch(start, end, *, client=None, delay=0.0, max_pages=50):
        return [_paper_for(start)]

    stats = ingest_chunks(
        chunks, client=None, max_pages=50, chunk_pause=0, fetch=fake_fetch
    )

    assert stats.fetched == 2
    assert stats.inserted == 0
    assert stats.failed_days == []


def test_ingest_chunks_pauses_between_days(monkeypatch) -> None:
    sleeps = _record_sleeps(monkeypatch)
    chunks = _chunks([1, 2, 3])

    def fake_fetch(start, end, *, client=None, delay=0.0, max_pages=50):
        return [_paper_for(start)]

    ingest_chunks(
        chunks, client=None, max_pages=50, chunk_pause=5.0, fetch=fake_fetch
    )

    # A pause before each day except the first — including after a failure.
    assert sleeps == [5.0, 5.0]


def test_main_exits_zero_when_every_day_succeeds(monkeypatch) -> None:
    monkeypatch.setattr(
        ingest_module,
        "ingest_chunks",
        lambda chunks, *, client, max_pages: IngestStats(fetched=1, inserted=1),
    )
    assert main(["--dry-run"]) == 0


def test_main_exits_nonzero_when_a_day_fails(monkeypatch, caplog) -> None:
    monkeypatch.setattr(
        ingest_module,
        "ingest_chunks",
        lambda chunks, *, client, max_pages: IngestStats(
            failed_days=["2026-12-04"]
        ),
    )
    with caplog.at_level(logging.ERROR, logger="constellate.ingest"):
        assert main(["--dry-run"]) == 1

    assert any(
        "2026-12-04" in record.getMessage() for record in caplog.records
    ), "the failed day must be listed so a rerun can target it"


def test_main_rejects_an_inverted_date_range() -> None:
    assert (
        main(
            ["--since", "2026-12-10", "--until", "2026-12-01", "--dry-run"]
        )
        == 1
    )
