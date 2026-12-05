"""Tests for Constellate Stage 2 embed — pure logic only.

No network, no database, no model download: the ONNX model is never loaded in
these tests.
"""

from __future__ import annotations

import json

import pytest

from pipeline.embed import (
    EMBEDDING_DIM,
    build_embedding_text,
    chunked,
    embedding_rows,
    parse_args,
)


# ---------------------------------------------------------------------------
# Document construction
# ---------------------------------------------------------------------------


def test_embedding_text_joins_title_and_abstract() -> None:
    assert build_embedding_text("My Title", "My abstract.") == "My Title\nMy abstract."


def test_embedding_text_collapses_whitespace() -> None:
    assert build_embedding_text("  My\n Title ", "line one.\n\nline two.") == (
        "My Title\nline one. line two."
    )


def test_embedding_text_without_abstract() -> None:
    assert build_embedding_text("Title only", None) == "Title only"
    assert build_embedding_text("Title only", "   ") == "Title only"


def test_embedding_text_without_title() -> None:
    assert build_embedding_text(None, "Abstract only.") == "Abstract only."


def test_embedding_text_empty() -> None:
    assert build_embedding_text(None, None) == ""
    assert build_embedding_text("", "") == ""


# ---------------------------------------------------------------------------
# Batching
# ---------------------------------------------------------------------------


def test_chunked_even_split() -> None:
    assert list(chunked([1, 2, 3, 4], 2)) == [[1, 2], [3, 4]]


def test_chunked_with_remainder() -> None:
    assert list(chunked([1, 2, 3, 4, 5], 2)) == [[1, 2], [3, 4], [5]]


def test_chunked_size_larger_than_input() -> None:
    assert list(chunked([1, 2], 10)) == [[1, 2]]


def test_chunked_empty_input() -> None:
    assert list(chunked([], 3)) == []


def test_chunked_rejects_bad_size() -> None:
    with pytest.raises(ValueError):
        list(chunked([1, 2], 0))


# ---------------------------------------------------------------------------
# Row construction
# ---------------------------------------------------------------------------


def _pending(*ids: str) -> list[dict]:
    """Rows shaped like fetch_pending's result."""
    return [
        {
            "id": paper_id,
            "title": f"Title {paper_id}",
            "abstract": "Abstract text.",
            "published_at": "2026-12-04T00:00:00+00:00",
            "url": f"https://arxiv.org/abs/{paper_id}",
        }
        for paper_id in ids
    ]


def test_embedding_schema_dim_is_384() -> None:
    # Must match papers.embedding vector(384) in supabase/schema.sql.
    assert EMBEDDING_DIM == 384


def test_embedding_rows_pairs_rows_with_vectors() -> None:
    vectors = [[0.1, 0.2], [0.3, 0.4]]
    rows = embedding_rows(_pending("a", "b"), vectors, dim=2)
    assert [row["id"] for row in rows] == ["a", "b"]
    assert rows[0]["embedding"] == [0.1, 0.2]
    assert rows[1]["embedding"] == [0.3, 0.4]


def test_embedding_rows_includes_not_null_columns() -> None:
    # Regression test: the payload MUST carry title/published_at/url, or
    # Postgres rejects the incoming tuple with 23502 before ON CONFLICT can
    # resolve — even when the row already exists (found in Stage 2).
    rows = embedding_rows(_pending("a"), [[0.5]], dim=1)
    assert set(rows[0]) == {"id", "title", "published_at", "url", "embedding"}
    assert rows[0]["title"] == "Title a"
    assert rows[0]["url"] == "https://arxiv.org/abs/a"


def test_embedding_rows_leaves_abstract_out() -> None:
    # abstract is nullable; re-sending it is unnecessary and risks clobbering
    # a value another process just updated.
    rows = embedding_rows(_pending("a"), [[0.5]], dim=1)
    assert "abstract" not in rows[0]


def test_embedding_rows_rounds_to_float_precision() -> None:
    # float32 noise should not bloat the JSON payload.
    vector = [0.1234567890123, -0.9876543210987]
    rows = embedding_rows(_pending("x"), [vector], dim=2)
    assert rows[0]["embedding"] == [0.1234568, -0.9876543]


def test_embedding_rows_is_json_serialisable() -> None:
    rows = embedding_rows(_pending("x"), [[0.25, -0.5]], dim=2)
    assert json.loads(json.dumps(rows)) == rows


def test_embedding_rows_rejects_count_mismatch() -> None:
    with pytest.raises(ValueError, match="mismatch"):
        embedding_rows(_pending("a", "b"), [[0.1]], dim=1)


def test_embedding_rows_rejects_wrong_dimension() -> None:
    with pytest.raises(ValueError, match="expected 384"):
        embedding_rows(_pending("a"), [[0.1, 0.2]], dim=EMBEDDING_DIM)
    with pytest.raises(ValueError, match="expected 2"):
        embedding_rows(_pending("a"), [[0.1, 0.2, 0.3]], dim=2)


def test_embedding_rows_rejects_non_finite_values() -> None:
    # Guards against NaN/Inf poisoning the vector index.
    with pytest.raises(ValueError, match="non-finite"):
        embedding_rows(_pending("a"), [[float("nan")]], dim=1)
    with pytest.raises(ValueError, match="non-finite"):
        embedding_rows(_pending("a"), [[float("inf")]], dim=1)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_parse_args_defaults() -> None:
    args = parse_args([])
    assert args.limit == 500
    assert args.batch_size == 64
    assert args.backfill is False
    assert args.dry_run is False


def test_parse_args_backfill_flag() -> None:
    args = parse_args(["--backfill", "--batch-size", "128"])
    assert args.backfill is True
    assert args.batch_size == 128
