"""Tests for Constellate Stage 1 ingest.

Pure logic only: no network, no database. The fixture is a trimmed arXiv Atom
response with two versions of the same paper, one in-window paper and one
paper outside the window. The pagination-cap tests serve synthetic Atom pages
from memory instead of calling arXiv.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest

import pipeline.ingest as ingest_module
from pipeline.ingest import (
    BACKFILL_MAX_PAGES,
    MAX_PAGES,
    PAGE_SIZE,
    build_search_query,
    collapse_whitespace,
    compute_window,
    dedupe,
    fetch_papers_in_window,
    filter_by_window,
    normalize_arxiv_id,
    parse_args,
    parse_feed,
    resolve_max_pages,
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
    with pytest.raises(ValueError):
        parse_feed("this is not xml at all")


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

    def fake(client: object, query: str, start: int) -> str:
        index = start // PAGE_SIZE
        if index >= len(pages):
            raise AssertionError(
                f"asked for page {index}, but only {len(pages)} exist — "
                "the pagination loop did not stop where expected"
            )
        return pages[index]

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
