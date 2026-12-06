"""Constellate — Stage 1: ingest new arXiv papers into Supabase.

Fetches papers submitted inside a UTC day window from the arXiv Atom API for
the configured cs.* categories, parses them, dedupes by arXiv ID (version
insensitive) and upserts them into the Supabase `papers` table.

Usage:
    python -m pipeline.ingest                  # yesterday's papers (UTC)
    python -m pipeline.ingest --days-back 30   # backfill the last 30 days
    python -m pipeline.ingest --max-pages 200  # override the page cap
    python -m pipeline.ingest --dry-run        # fetch + report, no DB writes

The page cap defaults to 50 for a daily run and is raised automatically to
400 for multi-day backfills (unless --max-pages is given); hitting the cap
before the window start logs a truncation warning.

Secrets (never hardcode): SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

import feedparser
import httpx
from dotenv import load_dotenv

logger = logging.getLogger("constellate.ingest")

ARXIV_API_URL = "https://export.arxiv.org/api/query"
ARXIV_ABSTRACT_URL = "https://arxiv.org/abs/{arxiv_id}"
ARXIV_PDF_URL = "https://arxiv.org/pdf/{arxiv_id}"
DEFAULT_CATEGORIES: tuple[str, ...] = ("cs.LG", "cs.CL", "cs.CV", "cs.AI")

# arXiv asks clients to be gentle: one request every ~3 seconds.
REQUEST_DELAY_SECONDS = 3.0
PAGE_SIZE = 100                      # max_results per request
MAX_RETRIES = 3
RETRY_BASE_DELAY_SECONDS = 5.0       # 5s, 10s, 20s exponential backoff
MAX_PAGES = 50                       # default cap: 5000 papers per daily run
BACKFILL_MAX_PAGES = 400             # auto-raised cap for multi-day backfills
INSERT_CHUNK_SIZE = 500
HTTP_TIMEOUT_SECONDS = 30.0
RETRYABLE_STATUS_CODES = (429, 500, 502, 503, 504)

VERSION_SUFFIX_RE = re.compile(r"v\d+$")


# ---------------------------------------------------------------------------
# Pure helpers (no I/O — unit tested)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Paper:
    """A single arXiv paper as parsed from the Atom feed."""

    id: str                      # normalised arXiv ID, version stripped
    title: str
    abstract: str
    authors: tuple[str, ...]
    categories: tuple[str, ...]
    primary_category: str | None
    published_at: datetime        # first submission, UTC
    url: str
    pdf_url: str

    def to_row(self) -> dict[str, Any]:
        """Row payload for the `papers` table (embedding/topic_id excluded)."""
        return {
            "id": self.id,
            "title": self.title,
            "abstract": self.abstract,
            "authors": list(self.authors),
            "categories": list(self.categories),
            "primary_category": self.primary_category,
            "published_at": self.published_at.isoformat(),
            "url": self.url,
            "pdf_url": self.pdf_url,
        }


def normalize_arxiv_id(raw: str) -> str:
    """Reduce any arXiv identifier to its canonical, version-less form.

    'http://arxiv.org/abs/2401.12345v2' -> '2401.12345'
    '2401.12345v1'                      -> '2401.12345'
    'math.GT/0309136v1'                 -> 'math.GT/0309136'
    """
    value = raw.strip()
    for marker in ("/abs/", "/pdf/"):
        if marker in value:
            value = value.split(marker, 1)[1]
    return VERSION_SUFFIX_RE.sub("", value)


def collapse_whitespace(text: str) -> str:
    """Collapse all runs of whitespace (titles/abstracts are multi-line)."""
    return " ".join(text.split())


def build_search_query(categories: Sequence[str] = DEFAULT_CATEGORIES) -> str:
    """arXiv search_query matching any of the given categories."""
    return " OR ".join(f"cat:{category}" for category in categories)


def parse_entry(entry: Any) -> Paper | None:
    """Convert one feedparser entry into a Paper, or None if unusable."""
    raw_id = entry.get("id", "")
    if not raw_id:
        return None
    arxiv_id = normalize_arxiv_id(raw_id)
    if not arxiv_id:
        return None

    published_parsed = entry.get("published_parsed")
    if not published_parsed:
        return None
    published_at = datetime(*published_parsed[:6], tzinfo=timezone.utc)

    tags = tuple(
        tag.get("term", "").strip()
        for tag in entry.get("tags", [])
        if tag.get("term", "").strip()
    )
    primary_category: str | None = None
    primary = getattr(entry, "arxiv_primary_category", None)
    if isinstance(primary, dict) and primary.get("term"):
        primary_category = primary["term"]
    elif tags:
        primary_category = tags[0]

    authors = tuple(
        collapse_whitespace(author.get("name", ""))
        for author in entry.get("authors", [])
        if author.get("name")
    )

    return Paper(
        id=arxiv_id,
        title=collapse_whitespace(entry.get("title", "")),
        abstract=collapse_whitespace(entry.get("summary", "")),
        authors=authors,
        categories=tags,
        primary_category=primary_category,
        published_at=published_at,
        url=ARXIV_ABSTRACT_URL.format(arxiv_id=arxiv_id),
        pdf_url=ARXIV_PDF_URL.format(arxiv_id=arxiv_id),
    )


def parse_feed(raw_xml: str) -> list[Paper]:
    """Parse an arXiv Atom response body into papers."""
    feed = feedparser.parse(raw_xml)
    if not feed.entries:
        detail = getattr(feed, "bozo_exception", "unknown parse error")
        raise ValueError(f"Could not parse arXiv response: {detail}")
    papers: list[Paper] = []
    for entry in feed.entries:
        paper = parse_entry(entry)
        if paper is not None:
            papers.append(paper)
    return papers


def filter_by_window(
    papers: Sequence[Paper], window_start: datetime, window_end: datetime
) -> list[Paper]:
    """Keep papers with window_start <= published_at < window_end."""
    return [
        paper
        for paper in papers
        if window_start <= paper.published_at < window_end
    ]


def dedupe(papers: Sequence[Paper]) -> tuple[list[Paper], int]:
    """Dedupe by arXiv ID, keeping the first occurrence.

    Returns (unique_papers, skipped_count).
    """
    seen: set[str] = set()
    unique: list[Paper] = []
    skipped = 0
    for paper in papers:
        if paper.id in seen:
            skipped += 1
            continue
        seen.add(paper.id)
        unique.append(paper)
    return unique, skipped


def compute_window(
    days_back: int, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """UTC window [midnight N days ago, midnight today).

    days_back=1 -> yesterday only, so consecutive runs never overlap.
    """
    if days_back < 1:
        raise ValueError("days_back must be >= 1")
    now = now or datetime.now(timezone.utc)
    end = now.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start = end - timedelta(days=days_back)
    return start, end


def resolve_max_pages(days_back: int, max_pages: int | None = None) -> int:
    """Pick the page cap for this run.

    An explicit `--max-pages` always wins. Otherwise a multi-day backfill
    raises the cap automatically: at ~440 papers/day across the four cs.*
    categories and 100 papers per page, a 28-day window needs ~124 pages and
    would silently truncate at the daily cap of 50.
    """
    if max_pages is not None:
        return max_pages
    return BACKFILL_MAX_PAGES if days_back > 1 else MAX_PAGES


# ---------------------------------------------------------------------------
# I/O: arXiv HTTP
# ---------------------------------------------------------------------------


def fetch_page(
    client: httpx.Client, query: str, start: int, page_size: int = PAGE_SIZE
) -> str:
    """GET one page of results, retrying transient failures with backoff."""
    params = {
        "search_query": query,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "start": str(start),
        "max_results": str(page_size),
    }
    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        response: httpx.Response | None = None
        try:
            response = client.get(
                ARXIV_API_URL, params=params, timeout=HTTP_TIMEOUT_SECONDS
            )
        except httpx.HTTPError as exc:
            last_error = exc
        else:
            if response.status_code == 200:
                return response.text
            last_error = httpx.HTTPStatusError(
                f"HTTP {response.status_code} from arXiv",
                request=response.request,
                response=response,
            )
            if response.status_code not in RETRYABLE_STATUS_CODES:
                response.raise_for_status()
        delay = RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1))
        logger.warning(
            "arXiv request failed (attempt %d/%d): %s — retrying in %.0fs",
            attempt,
            MAX_RETRIES,
            last_error,
            delay,
        )
        if attempt < MAX_RETRIES:
            time.sleep(delay)
    raise RuntimeError(
        f"arXiv request failed after {MAX_RETRIES} attempts: {last_error}"
    )


def fetch_papers_in_window(
    window_start: datetime,
    window_end: datetime,
    categories: Sequence[str] = DEFAULT_CATEGORIES,
    *,
    client: httpx.Client | None = None,
    delay: float = REQUEST_DELAY_SECONDS,
    max_pages: int = MAX_PAGES,
) -> list[Paper]:
    """Fetch all papers submitted in [window_start, window_end).

    Results arrive sorted by submission date descending, so paging stops as
    soon as a page contains an entry older than the window.

    `max_pages` caps how many pages are fetched (a safety net against an
    unbounded loop). If the cap is hit before the window start is reached the
    result is truncated, which is logged as a warning — a backfill should
    raise the cap (see `resolve_max_pages`).
    """
    query = build_search_query(categories)
    owns_client = client is None
    if owns_client:
        client = httpx.Client(
            headers={"User-Agent": "constellate/1.0 (daily arXiv ingest)"},
            follow_redirects=True,
        )

    collected: list[Paper] = []
    cap_hit = False
    try:
        start = 0
        pages = 0
        while pages < max_pages:
            raw_xml = fetch_page(client, query, start)
            entries = parse_feed(raw_xml)
            if not entries:
                break
            collected.extend(entries)
            pages += 1
            logger.info(
                "fetched page %d (start=%d, entries=%d)", pages, start, len(entries)
            )
            # Sorted descending: stop once we pass the window.
            if any(paper.published_at < window_start for paper in entries):
                break
            if len(entries) < PAGE_SIZE:
                break
            start += PAGE_SIZE
            if delay:
                time.sleep(delay)
        else:
            # Loop ended by exhausting the cap, not by reaching the window:
            # everything older than this point is missing from `collected`.
            cap_hit = True
    finally:
        if owns_client:
            client.close()

    if cap_hit:
        logger.warning(
            "hit the %d-page cap after fetching %d papers WITHOUT reaching "
            "the window start %s — this window is truncated (older papers "
            "are missing). Re-run with a higher --max-pages (backfills "
            "auto-raise it to %d), or narrow --days-back.",
            max_pages,
            len(collected),
            window_start.isoformat(),
            BACKFILL_MAX_PAGES,
        )

    in_window = filter_by_window(collected, window_start, window_end)
    logger.info(
        "arXiv returned %d entries, %d inside window [%s, %s)",
        len(collected),
        len(in_window),
        window_start.isoformat(),
        window_end.isoformat(),
    )
    return in_window


# ---------------------------------------------------------------------------
# I/O: Supabase
# ---------------------------------------------------------------------------


def create_supabase_client() -> Any:
    """Build a Supabase client from environment variables."""
    url = os.environ.get("SUPABASE_URL", "").strip()
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not url or not key:
        raise RuntimeError(
            "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set "
            "(copy .env.example to .env, or add them as GitHub Secrets). "
            "Use --dry-run to fetch without writing."
        )
    from supabase import create_client

    return create_client(url, key)


def fetch_existing_ids(client: Any, ids: Sequence[str]) -> set[str]:
    """Return the subset of `ids` already present in the papers table."""
    existing: set[str] = set()
    unique_ids = list(dict.fromkeys(ids))
    for offset in range(0, len(unique_ids), INSERT_CHUNK_SIZE):
        chunk = unique_ids[offset : offset + INSERT_CHUNK_SIZE]
        response = (
            client.table("papers").select("id").in_("id", chunk).execute()
        )
        existing.update(row["id"] for row in (response.data or []))
    return existing


def insert_papers(client: Any, papers: Sequence[Paper]) -> int:
    """Upsert papers keyed on id.

    The payload omits `embedding` (and `topic_id`), so Postgres leaves those
    columns untouched on conflict — re-ingesting never wipes Stage 2/3 work.
    """
    rows = [paper.to_row() for paper in papers]
    inserted = 0
    for offset in range(0, len(rows), INSERT_CHUNK_SIZE):
        chunk = rows[offset : offset + INSERT_CHUNK_SIZE]
        client.table("papers").upsert(chunk, on_conflict="id").execute()
        inserted += len(chunk)
    return inserted


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="constellate-ingest",
        description="Fetch new arXiv papers and upsert them into Supabase.",
    )
    parser.add_argument(
        "--days-back",
        type=int,
        default=1,
        metavar="N",
        help="how many UTC days back to fetch, starting today (default: 1 = yesterday)",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        metavar="N",
        help=(
            "max arXiv API pages to fetch (100 papers each; default: "
            f"{MAX_PAGES} for a daily run, {BACKFILL_MAX_PAGES} when "
            "--days-back > 1). A warning is logged if the cap truncates the window."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and report counts without writing to Supabase",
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

    if args.days_back < 1:
        logger.error("--days-back must be >= 1")
        return 1
    if args.max_pages is not None and args.max_pages < 1:
        logger.error("--max-pages must be >= 1")
        return 1

    window_start, window_end = compute_window(args.days_back)
    max_pages = resolve_max_pages(args.days_back, args.max_pages)
    logger.info(
        "Constellate ingest | window [%s, %s) | categories=%s | max_pages=%d | dry_run=%s",
        window_start.isoformat(),
        window_end.isoformat(),
        ",".join(DEFAULT_CATEGORIES),
        max_pages,
        args.dry_run,
    )

    # Fail fast on missing secrets before spending time on arXiv requests.
    client: Any = None
    if not args.dry_run:
        try:
            client = create_supabase_client()
        except RuntimeError as exc:
            logger.error("%s", exc)
            return 1

    papers = fetch_papers_in_window(window_start, window_end, max_pages=max_pages)
    unique, duplicate_count = dedupe(papers)

    if client is None:
        logger.info(
            "dry run complete: fetched=%d unique=%d duplicates=%d inserted=0",
            len(papers),
            len(unique),
            duplicate_count,
        )
        return 0

    existing_ids = fetch_existing_ids(client, [paper.id for paper in unique])
    to_insert = [paper for paper in unique if paper.id not in existing_ids]
    inserted = insert_papers(client, to_insert) if to_insert else 0
    already_in_db = len(unique) - inserted
    skipped = duplicate_count + already_in_db

    logger.info(
        "Constellate ingest complete: fetched=%d inserted=%d skipped=%d "
        "(duplicates=%d, already_in_db=%d)",
        len(papers),
        inserted,
        skipped,
        duplicate_count,
        already_in_db,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
