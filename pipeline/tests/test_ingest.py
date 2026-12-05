"""Tests for Constellate Stage 1 ingest.

Pure logic only: no network, no database. The fixture is a trimmed arXiv Atom
response with two versions of the same paper, one in-window paper and one
paper outside the window.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from pipeline.ingest import (
    build_search_query,
    collapse_whitespace,
    compute_window,
    dedupe,
    filter_by_window,
    normalize_arxiv_id,
    parse_feed,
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
