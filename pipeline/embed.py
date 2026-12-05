"""Constellate — Stage 2: embed papers into Supabase with fastembed.

Vectorises `title + abstract` for every paper whose `embedding` is still NULL,
using BAAI/bge-small-en-v1.5 (384 dims, ONNX/CPU — no PyTorch), and writes the
vectors back to `papers.embedding` in batches.

Only rows with `embedding IS NULL` are ever selected, so re-running is safe and
a daily run only processes the papers the ingest just added.

Usage:
    python -m pipeline.embed                # up to 500 pending papers (daily)
    python -m pipeline.embed --backfill     # one-off: everything pending
    python -m pipeline.embed --dry-run      # report pending count, no model

Secrets (never hardcode): SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import time
from typing import Any, Iterator, Mapping, Sequence

from dotenv import load_dotenv

from pipeline.ingest import collapse_whitespace, create_supabase_client

logger = logging.getLogger("constellate.embed")

DEFAULT_MODEL_NAME = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384                 # must match papers.embedding vector(384)
DEFAULT_BATCH_SIZE = 64             # papers per embed + DB write
DEFAULT_LIMIT = 500                 # max papers per daily run
VECTOR_DECIMALS = 7                 # float32 precision; keeps payloads small


# ---------------------------------------------------------------------------
# Pure helpers (no I/O — unit tested)
# ---------------------------------------------------------------------------


def build_embedding_text(title: str | None, abstract: str | None) -> str:
    """One document per paper: title, then abstract, whitespace-collapsed."""
    clean_title = collapse_whitespace(title or "")
    clean_abstract = collapse_whitespace(abstract or "")
    if clean_title and clean_abstract:
        return f"{clean_title}\n{clean_abstract}"
    return clean_title or clean_abstract


def chunked(items: Sequence[Any], size: int) -> Iterator[list[Any]]:
    """Yield successive lists of at most `size` items."""
    if size < 1:
        raise ValueError("size must be >= 1")
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def embedding_rows(
    pending: Sequence[Mapping[str, Any]],
    vectors: Sequence[Sequence[float]],
    dim: int = EMBEDDING_DIM,
) -> list[dict[str, Any]]:
    """Pair pending paper rows with their vectors into upsert rows.

    The payload deliberately re-sends the table's NOT NULL columns
    (title, published_at, url next to id): Postgres validates NOT NULL on the
    incoming tuple *before* ON CONFLICT can resolve, so a payload containing
    only {id, embedding} fails with 23502 even when the row already exists.
    On conflict these columns are rewritten with the values just read and
    `embedding` gets the new vector; `abstract` and the rest stay untouched.
    """
    if len(pending) != len(vectors):
        raise ValueError(
            f"id/vector count mismatch: {len(pending)} rows vs {len(vectors)} vectors"
        )
    rows: list[dict[str, Any]] = []
    for paper, vector in zip(pending, vectors):
        paper_id = str(paper["id"])
        if len(vector) != dim:
            raise ValueError(
                f"paper {paper_id}: vector has {len(vector)} dims, expected {dim}"
            )
        rounded: list[float] = []
        for value in vector:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(
                    f"paper {paper_id}: vector contains non-finite value {number}"
                )
            rounded.append(round(number, VECTOR_DECIMALS))
        rows.append(
            {
                "id": paper_id,
                "title": paper["title"],
                "published_at": paper["published_at"],
                "url": paper["url"],
                "embedding": rounded,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# I/O: Supabase
# ---------------------------------------------------------------------------


def fetch_pending(client: Any, limit: int) -> list[dict[str, Any]]:
    """Fetch up to `limit` papers that still need an embedding.

    Oldest papers first so backfills fill the table from the bottom up.
    `title`, `published_at` and `url` are fetched because the upsert must
    re-send every NOT NULL column (see `embedding_rows`).
    """
    response = (
        client.table("papers")
        .select("id, title, abstract, published_at, url")
        .is_("embedding", "null")
        .order("published_at", desc=False)
        .limit(limit)
        .execute()
    )
    return response.data or []


def upsert_embeddings(client: Any, rows: Sequence[dict[str, Any]]) -> None:
    """Write embedding rows; ON CONFLICT rewrites only the sent columns."""
    client.table("papers").upsert(list(rows), on_conflict="id").execute()


def count_pending(client: Any) -> int | None:
    """How many papers still lack an embedding (None if counting fails)."""
    try:
        response = (
            client.table("papers")
            .select("id", count="exact")
            .is_("embedding", "null")
            .limit(1)
            .execute()
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("could not count pending papers: %s", exc)
        return None
    return getattr(response, "count", None)


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


def load_model(model_name: str) -> Any:
    """Load the ONNX embedding model (downloads on first use, then cached)."""
    from fastembed import TextEmbedding

    logger.info("loading embedding model %s", model_name)
    started = time.monotonic()
    model = TextEmbedding(model_name=model_name)
    logger.info("model ready in %.1fs", time.monotonic() - started)
    return model


def embed_texts(model: Any, texts: Sequence[str]) -> list[Sequence[float]]:
    """Embed a batch of documents, returning plain float lists."""
    return [vector.tolist() for vector in model.embed(list(texts))]


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def embed_pending(
    client: Any,
    *,
    model_name: str,
    batch_size: int,
    limit: int | None,
) -> int:
    """Embed papers until none are pending (or `limit` papers are done).

    Returns the number of papers embedded.
    """
    first_batch = fetch_pending(client, 1)
    if not first_batch:
        logger.info("no papers pending an embedding — nothing to do")
        return 0

    pending_total = count_pending(client)
    if pending_total is not None:
        logger.info("%d papers pending an embedding", pending_total)

    model = load_model(model_name)
    embedded = 0
    previous_ids: list[str] = []

    while limit is None or embedded < limit:
        take = batch_size if limit is None else min(batch_size, limit - embedded)
        pending = fetch_pending(client, take)
        if not pending:
            break
        current_ids = [row["id"] for row in pending]
        if current_ids == previous_ids:
            raise RuntimeError(
                "the same papers came back after writing — embeddings are not "
                "persisting; check Supabase permissions on papers.embedding"
            )
        previous_ids = current_ids

        texts = [
            build_embedding_text(row.get("title"), row.get("abstract"))
            for row in pending
        ]
        vectors = embed_texts(model, texts)
        rows = embedding_rows(pending, vectors)
        upsert_embeddings(client, rows)
        embedded += len(rows)
        logger.info(
            "embedded %d papers (batch of %d, total %d)",
            len(rows),
            len(rows),
            embedded,
        )

    remaining = count_pending(client)
    logger.info(
        "embed complete: embedded=%d remaining_pending=%s",
        embedded,
        remaining if remaining is not None else "unknown",
    )
    return embedded


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="constellate-embed",
        description="Vectorise papers that have no embedding yet.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        metavar="N",
        help=f"papers per embed/write batch (default: {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        metavar="N",
        help=(
            f"max papers this run (default: {DEFAULT_LIMIT}); "
            "ignored when --backfill is set"
        ),
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="one-off mode: embed everything pending, no limit",
    )
    parser.add_argument(
        "--model",
        default=None,
        metavar="NAME",
        help=f"fastembed model name (default: $EMBEDDING_MODEL or {DEFAULT_MODEL_NAME})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report how many papers are pending without loading the model",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="logging verbosity (default: INFO)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    load_dotenv()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.batch_size < 1:
        logger.error("--batch-size must be >= 1")
        return 1
    if args.limit < 1 and not args.backfill:
        logger.error("--limit must be >= 1 (or use --backfill)")
        return 1

    model_name = (
        args.model
        or os.environ.get("EMBEDDING_MODEL", "").strip()
        or DEFAULT_MODEL_NAME
    )
    limit = None if args.backfill else args.limit

    try:
        client = create_supabase_client()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

    logger.info(
        "Constellate embed | model=%s | batch_size=%d | limit=%s | dry_run=%s",
        model_name,
        args.batch_size,
        "none (backfill)" if limit is None else limit,
        args.dry_run,
    )

    if args.dry_run:
        pending = count_pending(client)
        logger.info("dry run complete: pending=%s", pending)
        return 0

    try:
        embed_pending(
            client,
            model_name=model_name,
            batch_size=args.batch_size,
            limit=limit,
        )
    except Exception:
        logger.exception("embedding run failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
