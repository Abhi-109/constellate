"""Constellate — Stage 1: ingest new arXiv papers into Supabase.

Fetches papers submitted inside a UTC window from the arXiv Atom API for the
configured cs.* categories, parses them, dedupes by arXiv ID (version
insensitive) and upserts them into the Supabase `papers` table.

The window is fetched one UTC day at a time with a `submittedDate` range
query, so a backfill never has to page deep into a single result set (the
cause of arXiv HTTP 500s at large `start` offsets). Each day is upserted as
soon as it is fetched, so a mid-run failure loses at most one day; failed
days are reported at the end and the process exits non-zero so a re-run can
target exactly those days.

Usage:
    python -m pipeline.ingest                  # yesterday's papers (UTC)
    python -m pipeline.ingest --days-back 30   # backfill the last 30 days
    python -m pipeline.ingest --since 2026-11-08 --until 2026-11-30
    python -m pipeline.ingest --max-pages 200  # override the per-day page cap
    python -m pipeline.ingest --dry-run        # fetch + report, no DB writes

--since/--until are inclusive dates (UTC); --days-back still works as before
and fills whichever side of the range is not given. The page cap applies per
day (default 50, raised to 400 for multi-day runs unless --max-pages is
given); hitting it before the day is exhausted logs a truncation warning.

Transients (HTTP 429/500/503, timeouts) are retried up to 6 attempts,
honouring `Retry-After` when arXiv sends it, otherwise backing off 60 s and
doubling to a 5-minute ceiling. A 5 s pause separates day chunks.

A well-formed feed with zero results is a successful empty day (logged, not
failed); a body that is not a usable feed is logged with its HTTP status,
content-type and first 300 characters, then retried like a transient error.

Secrets (never hardcode): SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Sequence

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
CHUNK_PAUSE_SECONDS = 5.0            # pause between day chunks
PAGE_SIZE = 100                      # max_results per request
MAX_ATTEMPTS = 6                     # tries per page request (429/5xx/timeout)
RETRY_BASE_DELAY_SECONDS = 60.0      # 60s, 120s, 240s ... then the ceiling
RETRY_MAX_DELAY_SECONDS = 300.0      # 5-minute ceiling
MAX_PAGES = 50                       # default cap: 5000 papers per day-chunk
BACKFILL_MAX_PAGES = 400             # auto-raised cap for multi-day backfills
INSERT_CHUNK_SIZE = 500
# arXiv regularly takes 40-60s per page when it is under load; a shorter read
# timeout turns every page into a pointless retry storm.
HTTP_TIMEOUT_SECONDS = 60.0
RETRYABLE_STATUS_CODES = (429, 500, 502, 503, 504)

VERSION_SUFFIX_RE = re.compile(r"v\d+$")


class FeedParseError(RuntimeError):
    """arXiv answered with a body that is not a usable Atom feed.

    Treated like any other transient failure (logged and retried); the message
    always carries the HTTP status, content-type and the first 300 characters
    of the body so a bad response can be diagnosed from the run log alone.
    """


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


def format_arxiv_timestamp(value: datetime) -> str:
    """Format a UTC datetime the way arXiv's submittedDate range wants it."""
    return value.strftime("%Y%m%d%H%M")


def build_day_query(
    chunk_start: datetime,
    chunk_end: datetime,
    categories: Sequence[str] = DEFAULT_CATEGORIES,
) -> str:
    """Category filter + submittedDate range for one day chunk.

    arXiv treats both range bounds as inclusive, so the upper bound is the
    chunk's end minute: a paper submitted right on the boundary comes back
    from both neighbouring chunks (deduped by id) rather than being lost.
    `filter_by_window` then clips each chunk to [start, end).
    """
    categories_query = build_search_query(categories)
    start_ts = format_arxiv_timestamp(chunk_start)
    end_ts = format_arxiv_timestamp(chunk_end)
    return f"({categories_query}) AND submittedDate:[{start_ts} TO {end_ts}]"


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


def describe_response(
    body: str, status_code: int | None = None, content_type: str | None = None
) -> str:
    """HTTP status, content-type and the first 300 characters of `body`.

    Always part of a parse-failure message: an arXiv run log has to be enough
    to tell an HTML error page from an empty feed without a second request.
    """
    parts: list[str] = []
    if status_code is not None:
        parts.append(f"HTTP {status_code}")
    if content_type:
        parts.append(f"content-type {content_type}")
    parts.append(f"body[:300]={body[:300]!r}")
    return ", ".join(parts)


def arxiv_error_message(feed: Any) -> str | None:
    """The message of arXiv's single-entry error feed, or None if not one.

    arXiv documents errors as a normal Atom feed holding exactly one entry
    whose id is `http://arxiv.org/api/errors#<code>` and whose `<summary>`
    holds the human-readable explanation.
    """
    for entry in feed.entries:
        entry_id = str(entry.get("id", ""))
        title = str(entry.get("title", "")).strip().lower()
        if "arxiv.org/api/errors" in entry_id or (
            title == "error" and not entry.get("published_parsed")
        ):
            return (
                collapse_whitespace(str(entry.get("summary", "")))
                or "arXiv reported an error"
            )
    return None


def parse_feed(
    raw_xml: str,
    *,
    status_code: int | None = None,
    content_type: str | None = None,
) -> list[Paper]:
    """Parse an arXiv Atom response body into papers.

    A well-formed feed with zero entries (arXiv reports `totalResults` 0) is a
    valid empty result, not a parse failure. Everything else that is not a
    usable feed — an HTML error page served with HTTP 200, a truncated body,
    or arXiv's error-entry feed — raises `FeedParseError` with the status,
    content-type and body prefix attached, so the caller can log it and retry.
    """
    feed = feedparser.parse(raw_xml)
    detail = describe_response(raw_xml, status_code, content_type)

    if feed.entries:
        error = arxiv_error_message(feed)
        if error is not None:
            raise FeedParseError(f"arXiv returned an error feed: {error} ({detail})")
        papers = [
            paper
            for entry in feed.entries
            if (paper := parse_entry(entry)) is not None
        ]
        if papers:
            return papers
        first = feed.entries[0]
        raise FeedParseError(
            f"feed held {len(feed.entries)} entries but none were usable papers "
            f"(first entry title={first.get('title', '')!r}, "
            f"summary={str(first.get('summary', ''))[:200]!r}) ({detail})"
        )

    if feed.version:
        # Recognised Atom/RSS feed with no entries: arXiv found nothing here.
        return []
    raise FeedParseError(f"response is not a recognisable feed ({detail})")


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


def parse_iso_date(raw: str) -> datetime:
    """argparse type: 'YYYY-MM-DD' -> midnight UTC."""
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"expected a date as YYYY-MM-DD, got {raw!r}"
        ) from exc
    return parsed.replace(tzinfo=timezone.utc)


def resolve_window(
    days_back: int = 1,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Resolve the CLI range into a half-open UTC window [start, end).

    `since` / `until` are inclusive dates: `--since 2026-11-08 --until
    2026-11-30` becomes [2026-11-08, 2026-12-01). A missing side falls back
    to the usual default — today (exclusive) when only `--since` is given,
    `days_back` counting back from `--until + 1 day` when only `--until` is.
    With neither flag the window is exactly `compute_window(days_back)`, so
    the daily run behaves as before.
    """
    if days_back < 1:
        raise ValueError("days_back must be >= 1")
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    if since is None and until is None:
        return compute_window(days_back, now=now)
    if until is None:
        start, end = since, today
    elif since is None:
        end = until + timedelta(days=1)
        start = end - timedelta(days=days_back)
    else:
        start, end = since, until + timedelta(days=1)

    if start >= end:
        raise ValueError(
            f"empty date range: {start.date().isoformat()} is not before "
            f"{(end - timedelta(days=1)).date().isoformat()} — check "
            "--since/--until (both are inclusive, --since must be in the past)"
        )
    return start, end


def day_chunks(
    window_start: datetime, window_end: datetime
) -> list[tuple[datetime, datetime]]:
    """Split [window_start, window_end) into consecutive <=1-day chunks.

    Each chunk is queried with its own `submittedDate` range (~5 pages of
    results), so a backfill never pages deep into one result set — the
    situation that produced arXiv HTTP 500s at large `start` offsets.

    Chunks are one-day slices measured from `window_start`; every CLI path
    passes a midnight-aligned window, so in practice each chunk is exactly
    one UTC calendar day.
    """
    if window_start >= window_end:
        raise ValueError("window_start must be before window_end")
    chunks: list[tuple[datetime, datetime]] = []
    cursor = window_start
    while cursor < window_end:
        chunk_end = min(cursor + timedelta(days=1), window_end)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end
    return chunks


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds."""
    if not value:
        return None
    text = value.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """Seconds to wait before retry `attempt` (1-based).

    A Retry-After header from arXiv (the usual 429 response) is honoured
    verbatim; otherwise back off RETRY_BASE_DELAY_SECONDS, doubling per
    attempt up to RETRY_MAX_DELAY_SECONDS.
    """
    parsed = parse_retry_after(retry_after)
    if parsed is not None:
        return parsed
    return min(
        RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1)),
        RETRY_MAX_DELAY_SECONDS,
    )


# ---------------------------------------------------------------------------
# I/O: arXiv HTTP
# ---------------------------------------------------------------------------


def fetch_page(
    client: httpx.Client, query: str, start: int, page_size: int = PAGE_SIZE
) -> list[Paper]:
    """GET one page of results, parse it, and retry transient failures.

    Each attempt is one request plus one parse. Retried up to MAX_ATTEMPTS:
    HTTP 429 (honouring `Retry-After` when present), 500/502/503/504,
    transport timeouts, and HTTP 200 responses whose body is not a usable
    Atom feed (logged with status, content-type and body[:300]). Any other
    status fails immediately.
    """
    params = {
        "search_query": query,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "start": str(start),
        "max_results": str(page_size),
    }
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response: httpx.Response | None = None
        try:
            response = client.get(
                ARXIV_API_URL, params=params, timeout=HTTP_TIMEOUT_SECONDS
            )
        except httpx.HTTPError as exc:
            last_error = exc
        else:
            if response.status_code == 200:
                try:
                    return parse_feed(
                        response.text,
                        status_code=response.status_code,
                        content_type=response.headers.get("content-type", ""),
                    )
                except FeedParseError as exc:
                    # Not a feed (HTML error page, error-entry feed, ...):
                    # keep it as this attempt's error and back off below.
                    last_error = exc
            else:
                last_error = httpx.HTTPStatusError(
                    f"HTTP {response.status_code} from arXiv",
                    request=response.request,
                    response=response,
                )
                if response.status_code not in RETRYABLE_STATUS_CODES:
                    response.raise_for_status()
        if attempt >= MAX_ATTEMPTS:
            break
        retry_after = (
            response.headers.get("Retry-After") if response is not None else None
        )
        delay = retry_delay(attempt, retry_after)
        logger.warning(
            "arXiv request failed (attempt %d/%d): %s — retrying in %.0fs",
            attempt,
            MAX_ATTEMPTS,
            last_error,
            delay,
        )
        time.sleep(delay)
    raise RuntimeError(
        f"arXiv request failed after {MAX_ATTEMPTS} attempts: {last_error}"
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

    The range is expressed as a `submittedDate` query (see `build_day_query`),
    and results arrive sorted by submission date descending, so paging stops
    as soon as a page contains an entry older than the window. A page holding
    a well-formed feed with zero entries ends the loop: an empty chunk is a
    result, not a failure (see `parse_feed`).

    `max_pages` caps how many pages are fetched for this window (a safety net
    against an unbounded loop). If the cap is hit before the window start is
    reached the result is truncated, which is logged as a warning — one day
    should never need more than a handful of pages, so a hit means a higher
    `--max-pages` is required (see `resolve_max_pages`).
    """
    query = build_day_query(window_start, window_end, categories)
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
            # fetch_page parses as it goes and retries unusable bodies, so an
            # empty list here means arXiv genuinely has nothing in this chunk.
            page_papers = fetch_page(client, query, start)
            if not page_papers:
                break
            collected.extend(page_papers)
            pages += 1
            logger.info(
                "fetched page %d (start=%d, entries=%d)",
                pages,
                start,
                len(page_papers),
            )
            # Sorted descending: stop once we pass the window.
            if any(paper.published_at < window_start for paper in page_papers):
                break
            if len(page_papers) < PAGE_SIZE:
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
            "hit the %d-page cap for chunk [%s, %s) after fetching %d papers "
            "WITHOUT reaching the chunk start — this day is truncated (older "
            "papers are missing). Re-run it with a higher --max-pages "
            "(backfills auto-raise it to %d), or narrow the date range.",
            max_pages,
            window_start.isoformat(),
            window_end.isoformat(),
            len(collected),
            BACKFILL_MAX_PAGES,
        )

    in_window = filter_by_window(collected, window_start, window_end)
    logger.info(
        "arXiv returned %d entries for [%s, %s), %d inside the chunk",
        len(collected),
        window_start.isoformat(),
        window_end.isoformat(),
        len(in_window),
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
# Chunked ingest
# ---------------------------------------------------------------------------


@dataclass
class IngestStats:
    """Counters accumulated across every day chunk of one run."""

    fetched: int = 0
    unique: int = 0
    duplicates: int = 0
    inserted: int = 0
    already_in_db: int = 0
    failed_days: list[str] = field(default_factory=list)


def ingest_chunks(
    chunks: Sequence[tuple[datetime, datetime]],
    *,
    client: Any | None,
    max_pages: int,
    delay: float = REQUEST_DELAY_SECONDS,
    chunk_pause: float = CHUNK_PAUSE_SECONDS,
    fetch: Callable[..., list[Paper]] = fetch_papers_in_window,
) -> IngestStats:
    """Fetch each day chunk, upserting it as soon as it arrives.

    Progress is committed per chunk, so a failure loses at most one day's
    data instead of the whole window. A chunk that fails (arXiv error after
    all retries, or a Supabase error) is logged and skipped so the remaining
    days still run; its date is collected in `stats.failed_days` and the
    caller exits non-zero — a re-run then repairs exactly those days, because
    the upserts are idempotent.

    A short pause separates chunks to stay well inside arXiv's rate limits.
    `client=None` means a dry run: fetch and count, write nothing.
    """
    stats = IngestStats()
    with httpx.Client(
        headers={"User-Agent": "constellate/1.0 (daily arXiv ingest)"},
        follow_redirects=True,
    ) as http_client:
        for index, (chunk_start, chunk_end) in enumerate(chunks):
            # Pause between chunks (also after a failed one) so a retry-heavy
            # run stays well inside arXiv's rate limits.
            if index and chunk_pause:
                time.sleep(chunk_pause)
            day = chunk_start.date().isoformat()
            try:
                papers = fetch(
                    chunk_start,
                    chunk_end,
                    client=http_client,
                    delay=delay,
                    max_pages=max_pages,
                )
            except Exception as exc:  # noqa: BLE001 — one bad day must not kill the run
                logger.error("day %s failed to fetch: %s", day, exc)
                stats.failed_days.append(day)
                continue

            if not papers:
                # arXiv answered with a valid feed and no results — an empty
                # day is a result, not a failure.
                logger.info("no papers for this day (%s)", day)
                continue

            unique, duplicate_count = dedupe(papers)
            stats.fetched += len(papers)
            stats.unique += len(unique)
            stats.duplicates += duplicate_count

            if client is None:
                logger.info(
                    "day %s (dry run): fetched=%d unique=%d duplicates=%d "
                    "inserted=0",
                    day,
                    len(papers),
                    len(unique),
                    duplicate_count,
                )
            else:
                try:
                    existing_ids = fetch_existing_ids(
                        client, [paper.id for paper in unique]
                    )
                    to_insert = [
                        paper for paper in unique if paper.id not in existing_ids
                    ]
                    inserted = insert_papers(client, to_insert) if to_insert else 0
                except Exception as exc:  # noqa: BLE001 — retryable on the next run
                    logger.error("day %s failed to upsert: %s", day, exc)
                    stats.failed_days.append(day)
                    continue
                stats.inserted += inserted
                stats.already_in_db += len(unique) - inserted
                logger.info(
                    "day %s complete: fetched=%d unique=%d inserted=%d "
                    "skipped=%d (duplicates=%d, already_in_db=%d)",
                    day,
                    len(papers),
                    len(unique),
                    inserted,
                    duplicate_count + len(unique) - inserted,
                    duplicate_count,
                    len(unique) - inserted,
                )
    return stats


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
        "--since",
        type=parse_iso_date,
        default=None,
        metavar="YYYY-MM-DD",
        help=(
            "first UTC day to fetch, inclusive (default: --days-back days "
            "before --until, or before today)"
        ),
    )
    parser.add_argument(
        "--until",
        type=parse_iso_date,
        default=None,
        metavar="YYYY-MM-DD",
        help=(
            "last UTC day to fetch, inclusive (default: yesterday, so a daily "
            "run still covers exactly yesterday)"
        ),
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        metavar="N",
        help=(
            "max arXiv API pages per day chunk (100 papers each; default: "
            f"{MAX_PAGES} for a daily run, {BACKFILL_MAX_PAGES} when the "
            "range covers more than one day). A warning is logged if the cap "
            "truncates a day."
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
    try:
        window_start, window_end = resolve_window(
            args.days_back, since=args.since, until=args.until
        )
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    chunks = day_chunks(window_start, window_end)
    max_pages = resolve_max_pages(len(chunks), args.max_pages)
    logger.info(
        "Constellate ingest | window [%s, %s) | %d day chunk(s) | categories=%s "
        "| max_pages=%d per chunk | dry_run=%s",
        window_start.isoformat(),
        window_end.isoformat(),
        len(chunks),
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

    stats = ingest_chunks(chunks, client=client, max_pages=max_pages)

    if stats.failed_days:
        logger.error(
            "Constellate ingest: %d/%d day(s) failed and were NOT written: %s "
            "— re-run with --since <day> --until <day> to fix just those.",
            len(stats.failed_days),
            len(chunks),
            ", ".join(stats.failed_days),
        )

    if client is None:
        logger.info(
            "dry run complete: days=%d fetched=%d unique=%d duplicates=%d "
            "inserted=0",
            len(chunks),
            stats.fetched,
            stats.unique,
            stats.duplicates,
        )
    else:
        logger.info(
            "Constellate ingest complete: days=%d fetched=%d inserted=%d "
            "skipped=%d (duplicates=%d, already_in_db=%d)",
            len(chunks),
            stats.fetched,
            stats.inserted,
            stats.duplicates + stats.already_in_db,
            stats.duplicates,
            stats.already_in_db,
        )
    return 1 if stats.failed_days else 0


if __name__ == "__main__":
    sys.exit(main())
