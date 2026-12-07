"""Constellate — Stage 4: name topics with Gemini (free tier).

`cluster.py` produces keyword labels ("crystal, protein, molecules"). This step
turns each into a short human name and a one-sentence description, using the
keywords, ~10 sample paper titles and (for split children) the parent topic's
name. It keeps the keyword label in `topics.keywords` so nothing is lost.

Naming is cached and cheap on a re-run:

* a topic is sent to the model only when it has no LLM name yet, or when its
  keyword list changed a lot (Jaccard overlap below
  `KEYWORD_CHANGE_THRESHOLD`). `keywords_hash` short-circuits an unchanged list;
* `--skip-llm` refreshes the stored keywords/hashes without any API calls.

Fallbacks (never crash the pipeline): a missing API key, a failed request, an
HTTP 429 that outlives the retries, or invalid JSON all leave the keyword label
in place. 429s are retried with exponential backoff, and calls are spaced by
`CALL_DELAY_SECONDS` to stay inside the free-tier rate limit.

After naming, sibling topics (same `parent_topic_id`) whose new names are
near-identical are printed so they can be disambiguated on the next run.

Usage:
    python -m pipeline.naming --dry-run   # plan only: who would be named
    python -m pipeline.naming             # name + write
    python -m pipeline.naming --skip-llm  # keywords/hashes only

Secrets (never hardcode): GEMINI_API_KEY, SUPABASE_DB_URL.
Config: GEMINI_MODEL (default `gemini-3.5-flash-lite`; `gemini-2.0-flash` is
no longer served, and the full `gemini-3.5-flash` free tier allows only ~20
requests per day — not enough to name a corpus).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Callable, Iterable, Mapping, Sequence

import httpx
from dotenv import load_dotenv

from pipeline.db import database_url, describe_database

logger = logging.getLogger("constellate.naming")

# --- Gemini -----------------------------------------------------------------
GEMINI_ENDPOINT = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
MODEL_ENV_VAR = "GEMINI_MODEL"
API_KEY_ENV_VAR = "GEMINI_API_KEY"
REQUEST_TIMEOUT_SECONDS = 30.0
# Free tier allows 15 requests/minute; ~8 s between calls leaves headroom.
# The lite model returns sporadic 503s under load, so retries are generous.
CALL_DELAY_SECONDS = 8.0
MAX_ATTEMPTS = 8
RETRY_BASE_SECONDS = 15.0
RETRY_MAX_SECONDS = 60.0

# --- Naming -----------------------------------------------------------------
SAMPLE_TITLES = 10
KEYWORD_CHANGE_THRESHOLD = 0.5   # Jaccard below this = "changed a lot"
MAX_NAME_CHARS = 80
MAX_DESCRIPTION_CHARS = 300
SIBLING_SIMILARITY = 0.8         # difflib ratio to report as near-identical

NameFn = Callable[[Mapping[str, Any], Sequence[str]], tuple[str, str]]


class QuotaExhausted(RuntimeError):
    """The free-tier daily quota is gone; retrying today cannot help."""


# ---------------------------------------------------------------------------
# Pure helpers (no I/O — unit tested)
# ---------------------------------------------------------------------------


def keywords_hash(keywords: Sequence[str]) -> str:
    """Stable hash of a keyword list (order- and case-insensitive)."""
    normalised = sorted({term.strip().lower() for term in keywords if term.strip()})
    return hashlib.sha256("\n".join(normalised).encode("utf-8")).hexdigest()


def keyword_overlap(old: Sequence[str], new: Sequence[str]) -> float:
    """Jaccard overlap of two keyword sets (1.0 identical, 0.0 disjoint)."""
    left = {term.strip().lower() for term in old if term.strip()}
    right = {term.strip().lower() for term in new if term.strip()}
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def topic_keywords(topic: Mapping[str, Any]) -> list[str]:
    """The topic's keyword label: the stored list, or its legacy name split."""
    stored = topic.get("keywords")
    if stored:
        return [str(term).strip() for term in stored if str(term).strip()]
    # Rows named before Stage 4 kept the c-TF-IDF label in `name`.
    return [term.strip() for term in str(topic.get("name") or "").split(",") if term.strip()]


def needs_naming(topic: Mapping[str, Any], new_keywords: Sequence[str]) -> bool:
    """Should this topic be sent to the LLM at all?

    Yes when it has no LLM name yet, or when its keywords changed a lot since
    the name was generated. A hash match means nothing changed; a different
    hash with enough keyword overlap is a normal weekly drift, not a rename.
    """
    if topic.get("name_source") != "llm":
        return True
    stored_hash = topic.get("keywords_hash")
    if stored_hash and stored_hash == keywords_hash(new_keywords):
        return False
    old_keywords = topic_keywords({**topic, "name": None})
    if not old_keywords:
        return True
    return keyword_overlap(old_keywords, new_keywords) < KEYWORD_CHANGE_THRESHOLD


def build_prompt(
    keywords: Sequence[str],
    sample_titles: Sequence[str],
    parent_name: str | None = None,
) -> str:
    """The instruction sent to Gemini. JSON out, short honest names."""
    keyword_line = ", ".join(keywords) if keywords else "(none)"
    titles = "\n".join(f"- {title}" for title in sample_titles if title) or "- (none)"
    parent_line = (
        f'\nThese papers are a sub-topic of the parent topic "{parent_name}". '
        "Give this sub-topic a name that is clearly distinct from its siblings "
        "under the same parent.\n"
        if parent_name
        else ""
    )
    return (
        "You name research topics in a map of arXiv papers (cs.LG, cs.CL, "
        "cs.CV, cs.AI).\n"
        f"Keywords from the topic's papers: {keyword_line}\n"
        f"Sample paper titles:\n{titles}\n"
        f"{parent_line}\n"
        "Respond with JSON only, no markdown, in this shape:\n"
        '{"name": "...", "description": "..."}\n'
        "Rules:\n"
        "- name: 2 to 5 words, Title Case, specific, under 60 characters.\n"
        "- description: one sentence, under 30 words, saying what the work is "
        "about.\n"
        "- Do not invent acronyms that are not in the keywords.\n"
        "- If the papers are a mixed bag with no shared method, use an honest "
        'general name such as "General LLM Evaluation" rather than a false '
        "specialisation.\n"
        "- Always answer in English."
    )


def parse_name_response(text: str) -> tuple[str, str]:
    """Extract (name, description) from the model's JSON, or raise ValueError.

    Tolerates a fenced code block or surrounding prose by extracting the first
    JSON object; anything that is not an object with two non-empty strings is
    invalid.
    """
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end <= start:
        raise ValueError(f"no JSON object in model response: {text[:200]!r}")
    try:
        payload = json.loads(raw[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON from model: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("model response JSON is not an object")
    name = str(payload.get("name") or "").strip()
    description = str(payload.get("description") or "").strip()
    if not name or not description:
        raise ValueError("model response is missing name or description")
    return name[:MAX_NAME_CHARS], description[:MAX_DESCRIPTION_CHARS]


def near_identical_pairs(
    topics: Iterable[Mapping[str, Any]], threshold: float = SIBLING_SIMILARITY
) -> list[tuple[str, str, float]]:
    """Sibling topics whose names are near-identical (same parent only).

    `topics` rows need `id`, `name` and `parent_topic_id`. Returns
    `(name_a, name_b, ratio)` sorted by ratio desc then name.
    """
    siblings: dict[Any, list[Mapping[str, Any]]] = {}
    for topic in topics:
        siblings.setdefault(topic.get("parent_topic_id"), []).append(topic)

    pairs: list[tuple[str, str, float]] = []
    for group in siblings.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                name_a = str(group[i].get("name") or "")
                name_b = str(group[j].get("name") or "")
                if not name_a or not name_b:
                    continue
                ratio = SequenceMatcher(None, name_a.lower(), name_b.lower()).ratio()
                if ratio >= threshold:
                    pairs.append((name_a, name_b, ratio))
    pairs.sort(key=lambda item: (-item[2], item[0], item[1]))
    return pairs


@dataclass
class NamingPlan:
    """What a naming run would do / did do."""

    updates: list[dict[str, Any]] = field(default_factory=list)
    failures: list[tuple[int, str]] = field(default_factory=list)
    skipped_cached: int = 0
    called: int = 0
    processed: int = 0
    quota_exhausted: bool = False


def plan_names(
    topics: Sequence[Mapping[str, Any]],
    namer: NameFn | None,
    *,
    skip_llm: bool = False,
    delay: float = CALL_DELAY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    on_update: Callable[[Mapping[str, Any]], None] | None = None,
) -> NamingPlan:
    """Decide and (unless skipped) fetch a name for every topic.

    `namer(topic, keywords)` returns `(name, description)` or raises; a raise
    is logged and the keyword label is kept. When given, `on_update` is called
    for each result so a long run can persist incrementally and resume after
    an interruption (cached topics are skipped next time).
    """
    plan = NamingPlan()
    for position, topic in enumerate(topics):
        plan.processed = position + 1
        keywords = topic_keywords(topic)
        if not keywords:
            continue
        digest = keywords_hash(keywords)
        update: dict[str, Any] = {
            "id": topic["id"],
            "keywords": keywords,
            "keywords_hash": digest,
        }

        if not needs_naming(topic, keywords):
            plan.skipped_cached += 1
            # Only refresh the hash if the list drifted but stayed similar.
            if topic.get("keywords_hash") != digest:
                plan.updates.append(update)
                if on_update:
                    on_update(update)
            continue

        if skip_llm or namer is None:
            # Keeps the keyword label; still stores the label + hash.
            plan.updates.append(update)
            if on_update:
                on_update(update)
            continue

        try:
            name, description = namer(topic, keywords)
            if not name or not description:
                raise ValueError("empty name or description")
        except QuotaExhausted as exc:
            # Not transient: stop calling and leave the rest unnamed for a
            # later run instead of burning retries on every remaining topic.
            logger.warning(
                "%s — stopping after %d topics; the rest keep keyword labels",
                exc, plan.called,
            )
            plan.quota_exhausted = True
            plan.updates.append(update)
            if on_update:
                on_update(update)
            break
        except Exception as exc:  # noqa: BLE001 — a bad name must never kill the run
            logger.warning(
                "naming failed for topic %s (%s) — keeping keyword label",
                topic["id"], exc,
            )
            plan.failures.append((int(topic["id"]), str(exc)[:200]))
            plan.updates.append(update)
            if on_update:
                on_update(update)
            continue

        update.update(
            {
                "name": name[:MAX_NAME_CHARS],
                "description": description[:MAX_DESCRIPTION_CHARS],
                "name_source": "llm",
            }
        )
        topic = {**topic, "name": name, "keywords": keywords}
        plan.updates.append(update)
        if on_update:
            on_update(update)
        plan.called += 1
        if delay > 0 and position < len(topics) - 1:
            sleep(delay)
    return plan


# ---------------------------------------------------------------------------
# I/O: Gemini REST
# ---------------------------------------------------------------------------


def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
    """Backoff for a retry: Retry-After when sent, else exponential."""
    if response is not None:
        header = response.headers.get("retry-after")
        if header:
            try:
                return min(max(float(header), 1.0), RETRY_MAX_SECONDS)
            except ValueError:
                pass
    return min(RETRY_BASE_SECONDS * (2**attempt), RETRY_MAX_SECONDS)


def call_gemini(
    keywords: Sequence[str],
    sample_titles: Sequence[str],
    parent_name: str | None,
    *,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, str]:
    """One naming call, with retries on 429 / 5xx / network errors.

    The API key travels in a header, never the URL, so it cannot leak into an
    exception message or an access log we print.
    """
    prompt = build_prompt(keywords, sample_titles, parent_name)
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.2,
            "maxOutputTokens": 300,
        },
    }
    url = GEMINI_ENDPOINT.format(model=model)
    headers = {"x-goog-api-key": api_key, "content-type": "application/json"}
    owned = client is None
    http = client or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS)

    try:
        for attempt in range(MAX_ATTEMPTS):
            response: httpx.Response | None = None
            try:
                response = http.post(url, headers=headers, json=body)
            except httpx.HTTPError as exc:
                if attempt == MAX_ATTEMPTS - 1:
                    raise RuntimeError(f"Gemini request failed: {exc}") from exc
                sleep(_retry_delay(None, attempt))
                continue

            if response.status_code == 429 and "per day" in response.text.lower():
                raise QuotaExhausted("Gemini free-tier daily quota exhausted")

            if response.status_code == 429 or response.status_code >= 500:
                if attempt == MAX_ATTEMPTS - 1:
                    raise RuntimeError(
                        f"Gemini returned HTTP {response.status_code} "
                        f"after {MAX_ATTEMPTS} attempts"
                    )
                wait = _retry_delay(response, attempt)
                logger.warning(
                    "Gemini HTTP %d — retrying in %.0fs", response.status_code, wait
                )
                sleep(wait)
                continue

            if response.status_code != 200:
                raise RuntimeError(f"Gemini returned HTTP {response.status_code}")

            payload = response.json()
            try:
                text = payload["candidates"][0]["content"]["parts"][0]["text"]
            except (KeyError, IndexError, TypeError) as exc:
                raise RuntimeError("Gemini response has no text part") from exc
            return parse_name_response(text)
    finally:
        if owned:
            http.close()

    raise RuntimeError("Gemini call exhausted its attempts")  # pragma: no cover


def make_namer(
    api_key: str | None,
    model: str = DEFAULT_GEMINI_MODEL,
    *,
    client: httpx.Client | None = None,
) -> NameFn | None:
    """A `namer` closure bound to one API key, or None when there is no key."""
    if not api_key:
        return None

    def namer(topic: Mapping[str, Any], keywords: Sequence[str]) -> tuple[str, str]:
        return call_gemini(
            keywords,
            topic.get("sample_titles") or [],
            topic.get("parent_name"),
            api_key=api_key,
            model=model,
            client=client,
        )

    return namer


# ---------------------------------------------------------------------------
# I/O: Postgres
# ---------------------------------------------------------------------------


def load_topics(conn: Any) -> list[dict[str, Any]]:
    """Topics plus parent name, current keywords and the naming cache state."""
    with conn.cursor() as cur:
        cur.execute(
            """
            select t.id, t.name, t.keywords, t.keywords_hash, t.name_source,
                   t.parent_topic_id, parent.name
            from topics t
            left join topics parent on parent.id = t.parent_topic_id
            order by t.id
            """
        )
        rows = cur.fetchall()
    return [
        {
            "id": int(row[0]),
            "name": row[1],
            "keywords": row[2],
            "keywords_hash": row[3],
            "name_source": row[4],
            "parent_topic_id": row[5],
            "parent_name": row[6],
        }
        for row in rows
    ]


def load_sample_titles(
    conn: Any, topics: Sequence[Mapping[str, Any]], limit: int = SAMPLE_TITLES
) -> dict[int, list[str]]:
    """The most recent `limit` titles per topic (for the naming prompt)."""
    ids = [int(topic["id"]) for topic in topics]
    if not ids:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "select topic_id, title from papers "
            "where topic_id = any(%s) order by published_at desc",
            (ids,),
        )
        rows = cur.fetchall()
    samples: dict[int, list[str]] = {}
    for topic_id, title in rows:
        bucket = samples.setdefault(int(topic_id), [])
        if len(bucket) < limit and title:
            bucket.append(str(title))
    return samples


def write_names(conn: Any, updates: Sequence[Mapping[str, Any]]) -> int:
    """Persist naming updates; only the columns present in each row change."""
    if not updates:
        return 0
    with conn.cursor() as cur:
        for update in updates:
            fields = [key for key in update if key != "id"]
            assignments = ", ".join(f"{key} = %s" for key in fields)
            cur.execute(
                f"update topics set {assignments} where id = %s",
                [update[key] for key in fields] + [update["id"]],
            )
    conn.commit()
    return len(updates)


def run(*, dry_run: bool = False, skip_llm: bool = False) -> int:
    """Naming entry point. Returns a process exit code."""
    try:
        url = database_url()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

    api_key = os.environ.get(API_KEY_ENV_VAR, "").strip()
    model = os.environ.get(MODEL_ENV_VAR, "").strip() or DEFAULT_GEMINI_MODEL
    if not skip_llm and not api_key:
        logger.warning(
            "%s is not set — keeping keyword labels (use --skip-llm to "
            "refresh keywords without this warning)",
            API_KEY_ENV_VAR,
        )

    from pipeline.db import connect

    logger.info("connecting to %s", describe_database(url))
    with connect(url) as conn:
        topics = load_topics(conn)
        samples = load_sample_titles(conn, topics)

    for topic in topics:
        topic["sample_titles"] = samples.get(topic["id"], [])

    namer = None if skip_llm else make_namer(api_key, model)

    # Persist each topic as soon as it is named, so an interrupted run keeps
    # its progress and the next run resumes from the cache.
    writer = None if dry_run else connect(url)

    def persist(update: Mapping[str, Any]) -> None:
        if writer is not None:
            write_names(writer, [update])

    try:
        plan = plan_names(topics, namer, skip_llm=skip_llm, on_update=persist)
    finally:
        if writer is not None:
            writer.close()

    logger.info(
        "naming plan: %d topics | %d called | %d cached | %d failures | "
        "model=%s",
        len(topics), plan.called, plan.skipped_cached,
        len(plan.failures), model,
    )
    if plan.quota_exhausted:
        logger.warning(
            "Gemini daily quota ran out mid-run; %d topics keep keyword "
            "labels and will be named on the next run",
            len(topics) - plan.processed,
        )

    # Apply in memory so the sibling check sees the final names.
    final = {topic["id"]: dict(topic) for topic in topics}
    for update in plan.updates:
        final[update["id"]].update(update)
    pairs = near_identical_pairs(final.values())
    if pairs:
        logger.info("sibling topics with near-identical names:")
        for name_a, name_b, ratio in pairs:
            logger.info("  %.2f  %r ~ %r", ratio, name_a, name_b)
    else:
        logger.info("sibling check: no near-identical names")

    if dry_run:
        logger.info("dry run — no database writes")
        return 0

    logger.info(
        "named %d topics (%d LLM calls, %d kept keyword labels after failures)",
        len(plan.updates), plan.called, len(plan.failures),
    )
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="constellate-naming",
        description="Name topics with Gemini, with caching and safe fallbacks.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="plan the run (including API calls) without writing to the database",
    )
    parser.add_argument(
        "--skip-llm",
        action="store_true",
        help="no API calls — only store keywords + hashes",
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
    try:
        return run(dry_run=args.dry_run, skip_llm=args.skip_llm)
    except Exception:
        logger.exception("naming run failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
