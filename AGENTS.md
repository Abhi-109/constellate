# AGENTS.md — Constellate

Single source of truth for anyone (human or AI agent) working on **Constellate**.
Read this first. Keep the "Current status" section up to date after every stage.

## Project summary

Constellate maps the night sky of research. A daily pipeline pulls new arXiv papers,
embeds them, clusters them into topics with UMAP + HDBSCAN, and shows trends on an
interactive star-map. An LLM sends a weekly digest matched to your interests.

- **Project name:** Constellate (always capitalised in prose/UI)
- **Repo name:** `constellate`
- The name must appear in the README, docs, package names and the UI.

## Stack

| Layer | Choice | Why |
|---|---|---|
| Pipeline | Python 3.11 | Required by spec; rich ML ecosystem |
| Ingest | arXiv Atom API via `httpx` + `feedparser` | Official, free, no key needed |
| Database | Supabase (Postgres + pgvector) | Free tier, vector search built in |
| Embeddings (Stage 2) | fastembed + `BAAI/bge-small-en-v1.5` (384-dim, ONNX) | No PyTorch, fast CPU inference, free |
| Clustering (Stage 3) | UMAP + HDBSCAN | Density-based, no k needed, handles noise |
| Trends (Stage 4) | SQL (`psycopg`) + Python scoring | Cheap, fully free |
| LLM topic names (Stage 4) | Gemini free API via plain `httpx` | No SDK dependency; free tier |
| Migrations (Stage 4) | `psycopg` + idempotent `schema.sql` | One transaction, no manual SQL editor |
| Frontend (Stage 5) | Next.js App Router + TS, canvas + `d3-zoom` | Free tier on Vercel; 12.5k points need canvas, not SVG |
| Public read access (Stage 5) | RLS policies + `papers_public` view + `search_papers` RPC | Publishable key only; embeddings stay private |
| LLM (Stage 6) | Gemini **or** Groq free API | Free tiers only |
| Delivery (Stage 6) | Telegram Bot API | Free |
| CI/CD | GitHub Actions | Free for public repos |

## Folder structure

```
constellate/
├── AGENTS.md              # this file — project contract + status
├── README.md              # public-facing overview
├── requirements.txt       # Python 3.11 pipeline deps
├── .env.example           # every env var the project reads (no values)
├── LICENSE                # MIT
├── pipeline/              # Python 3.11 pipeline
│   ├── ingest.py          # Stage 1: fetch + dedupe + upsert arXiv papers
│   ├── embed.py           # Stage 2: vectorise title+abstract into pgvector
│   ├── cluster.py         # Stage 3: UMAP + HDBSCAN → topics + map coords
│   ├── trends.py          # Stage 4: weekly counts + trend score/label
│   ├── naming.py          # Stage 4: Gemini topic names (cached)
│   ├── migrate.py         # applies supabase/schema.sql (psycopg, 1 txn)
│   ├── db.py              # SUPABASE_DB_URL → psycopg connection
│   └── tests/             # pytest tests (no network, no DB)
├── web/                   # Next.js star-map (Stage 5)
│   ├── app/               # App Router page, layout, night-sky theme
│   ├── components/        # canvas map, panels, search, filters, header
│   ├── lib/               # Supabase client, paged loading, pure helpers + tests
│   └── .env.example       # NEXT_PUBLIC_SUPABASE_URL / _PUBLISHABLE_KEY
├── docs/                  # PRD, architecture, data schema
├── supabase/
│   └── schema.sql         # full DB schema, idempotent, applied by migrate.py
└── .github/workflows/     # ingest/cluster/migrate schedules + web CI
```

## Coding conventions

- **Python 3.11** with type hints on all function signatures.
- **Separate logic from I/O.** Pure functions (parse, dedupe, filter, score) are
  unit-testable without network or DB; side effects (HTTP, Supabase) live in thin
  wrappers. Tests must never hit the network or a real database.
- **Logging** via the `logging` module (`constellate.*` loggers). Every run logs
  counts: fetched / inserted / skipped (and why).
- **Secrets:** only via environment variables (and GitHub Secrets in CI). Never
  hardcode, never commit `.env`. When a new variable is introduced, add it to
  `.env.example` in the same commit.
- **SQL** lives only in `supabase/schema.sql` and must be idempotent
  (`create table if not exists ...`).
- **Commits:** small, after every step, imperative and scoped, e.g.
  `Stage 1: add arXiv ingest with retries and dedupe`.
- **Dependencies:** keep minimal. **Ask before adding any paid service or heavy
  dependency.**
- **Docs:** update `docs/*` when behaviour or schema changes; update
  **Current status** in this file after every stage.

## Hard constraints

1. Free tiers only: GitHub Actions, Supabase (Postgres + pgvector), Vercel,
   Gemini or Groq free API. **Ask before adding any paid service.**
2. Python 3.11 for the pipeline; Next.js for the frontend.
3. Secrets only via environment variables and GitHub Secrets. Never hardcode keys.
   Provide `.env.example`.
4. Small commits after every step with clear messages.
5. Ask before adding any paid service or heavy dependency.

## Stage plan

| Stage | Name | Scope | Status |
|---|---|---|---|
| 0 | Setup and docs | Folders, README, PRD, architecture, schema, config | ✅ complete |
| 1 | Ingest | `pipeline/ingest.py`, tests, daily GitHub Action | ✅ complete |
| 2 | Embed | Vectorise abstracts into `papers.embedding vector(384)` | ✅ complete |
| 3 | Cluster | UMAP + HDBSCAN → `topics`, link papers | ✅ complete |
| 4 | Trends + LLM names | Weekly trend scores, Gemini topic names, auto migrations | ✅ complete |
| 5 | Map UI | Next.js interactive star-map on Vercel | ✅ complete |
| 6 | Digest + Telegram | Weekly LLM digest via Gemini/Groq → Telegram | ⬜ not started |
| 7 | Polish and deploy | Docs, README polish, end-to-end deploy check | ⬜ not started |

Rules: stages are done **in order**; do not start stage *N+1* until the user says so.

## Current status

**Stage 5 — complete. Stage 6 — not started (waiting for the user's go-ahead).**

Done:

- **Stage 0 — Setup and docs**
  - Folder structure: `/pipeline`, `/web`, `/docs`, `/supabase`, `/.github/workflows`
  - `README.md` (problem, features, architecture, setup), `docs/PRD.md`,
    `docs/ARCHITECTURE.md` (Mermaid data flow), `docs/DATA_SCHEMA.md`
  - `supabase/schema.sql` — `papers` (id, title, abstract, authors, categories,
    published_at, url, embedding `vector(384)`), `topics`, `user_interests`,
    HNSW index, RLS enabled, GRANTs for `service_role`
  - `.gitignore`, `.env.example`, `requirements.txt`, `LICENSE` (MIT)
- **Stage 1 — Ingest** (`pipeline/ingest.py`)
  - arXiv fetch for `cs.LG, cs.CL, cs.CV, cs.AI`; **one UTC day chunk at a
    time** with `submittedDate:[YYYYMMDDHHMM TO YYYYMMDDHHMM]` (~5 pages per
    chunk), so a backfill never pages deep into one result set — deep `start`
    offsets were producing arXiv HTTP 500s on 28-day backfills
  - **Each chunk is upserted as soon as it is fetched** (progress is
    checkpointed; a failure loses at most one day), with a 5 s pause between
    chunks
  - Retries: up to 6 attempts on 429/500/502/503/504 and timeouts, honouring
    `Retry-After` when arXiv sends it, otherwise 60 s doubling to a 5-minute
    ceiling; 60 s read timeout (arXiv needs 40-60 s under load); any other
    status fails immediately
  - A chunk that still fails is logged and skipped so the remaining days run;
    the process then exits non-zero listing the failed days, and a re-run with
    `--since`/`--until` repairs exactly those
  - **Empty vs broken responses:** a well-formed Atom feed with zero entries
    (`totalResults` 0) is a successful empty day — logged `no papers for this
    day (YYYY-MM-DD)`, never a failure; a body that is not a usable feed
    (HTML error page served with HTTP 200, truncated body, or arXiv's
    single-entry error feed) raises `FeedParseError` carrying the HTTP status,
    content-type and `body[:300]`, is logged and retried on the same backoff
    schedule as a transient error (`fetch_page` parses inside its retry loop)
  - Per-chunk `--max-pages` cap (default 50, auto-raised to 400 when the range
    spans more than one day) with a truncation warning, version-insensitive
    dedupe by arXiv ID, idempotent upsert that never touches
    `embedding`/`topic_id`
  - `--days-back N`, `--since YYYY-MM-DD`, `--until YYYY-MM-DD` (both dates
    inclusive; `--days-back` behaves exactly as before), `--max-pages N`,
    `--dry-run`, fails fast on missing secrets
  - `daily_ingest.yml` inputs: `days_back`, `since`, `until`, `max_pages`
    (blank = auto), `backfill`; `timeout-minutes: 180`
  - Verified live against the real DB: exit 0, 591 papers, idempotent re-run
    reported `inserted=0 skipped=591 (already_in_db=591)`
  - **Verified live after the day-chunk rework:** a 1-day dry-run fetched 812
    papers while recovering from a real arXiv 429 (60 s backoff) and a 503
    (`Retry-After: 0` honoured); a 2-day real run walked 2 chunks with the 5 s
    pause, checked 1554 papers against the DB and exited 0
- **Stage 2 — Embed** (`pipeline/embed.py`)
  - fastembed + `BAAI/bge-small-en-v1.5` (384-dim, ONNX/CPU, **no PyTorch** —
    chosen by the user over sentence-transformers)
  - embeds `title + abstract` in batches of 64, only rows where
    `embedding IS NULL` (oldest first); default cap 500/run; `--backfill` loops
    until the queue is empty; `--dry-run` reports the pending count
  - rejects NaN/Inf and wrong-dimension vectors; guard against non-persisting writes
  - **Bug found and fixed live:** a `{id, embedding}`-only upsert failed with
    `23502` because Postgres validates NOT NULL on the incoming tuple *before*
    `ON CONFLICT` resolves — the payload now re-sends `title`, `published_at`,
    `url`; regression test in `test_embed.py`
  - Daily workflow: tests → ingest → embed steps, `actions/cache` for the model,
    `workflow_dispatch` boolean `backfill` input for one-off runs
  - **Verified live:** full backfill against the real DB → **3423/3423 papers
    embedded, 0 pending, samples all dim=384** (resumable — continued cleanly
    after a mid-run server restart)
- **Stage 3 — Cluster** (`pipeline/cluster.py`)
  - Loads every embedded paper (paginated past PostgREST's 1000-row cap),
    parses the `vector` column PostgREST returns as a string
  - **UMAP twice with `random_state=42`** (reproducible): →10 dims for
    clustering, →2 dims for `map_x`/`map_y`; `metric="cosine"` to match how
    embeddings are compared elsewhere
  - **HDBSCAN** on the 10-dim output; label `-1` = noise → "unclustered",
    keeps map coordinates but `topic_id = NULL`
  - **Stable topic IDs:** new cluster centroids are matched to existing topics
    by cosine similarity (greedy, each topic used once, default threshold 0.6),
    so a topic keeps its `id` week to week; unmatched clusters become new
    topics, orphaned topics get `paper_count = 0`
  - **Labels:** c-TF-IDF (class-based TF-IDF, `sublinear_tf`) over titles +
    abstracts → top 3–4 terms, stored in `topics.keywords`; Stage 4's
    `pipeline/naming.py` replaces the displayed name with a Gemini name
  - **Schema migration:** `papers.map_x` / `papers.map_y` (`double precision`)
    added to `schema.sql` as `add column if not exists` (table-level GRANTs
    already cover new columns — no grant re-run needed)
  - **Safe writes (proven live):** papers are upserted with only
    `title`/`published_at`/`url` + `topic_id`/`map_x`/`map_y`; PostgREST
    updates only the columns present, so `embedding`/`abstract`/`authors` are
    preserved (verified: embedding byte-identical after an omitting upsert)
  - `--dry-run` prints clusters, sizes, noise % and per-cluster keywords and
    saves `docs/assets/cluster_preview.png`, writing nothing to the database
  - **Tuning flags:** `--min-samples` (HDBSCAN density; unset = HDBSCAN
    default) and `--umap-neighbors` (both reductions). Both default to the
    previous behaviour.
  - **Second-level split:** every topic above `--split-threshold` papers
    (default 250) is re-clustered on its own embeddings — fresh UMAP 10-dim +
    HDBSCAN (`min_cluster_size=10`, `min_samples=3`, fixed `random_state`).
    Two or more sub-clusters replace the parent as child topics; the sub-run's
    noise stays on the parent (which keeps the label it had for its full
    membership); fewer than two children leaves the parent untouched.
    `topics.parent_topic_id` links children to the parent for map grouping.
  - **Keyword quality:** a term must appear in ≥5 papers of the cluster
    (`DEFAULT_MIN_TERM_PAPERS`), so one-paper acronyms no longer name topics;
    tiny clusters fall back to their unfiltered ranking.
  - Weekly workflow (`weekly_cluster.yml`, Mon 05:00 UTC + dispatch): tests →
    migrate → embed → cluster → trends → naming, with `min_cluster_size` /
    `min_samples` / `top_keywords` / `dry_run` / `skip_llm` inputs
  - **Verified live (dry-run):** 3423 papers → **28 clusters, 40.5% noise**
    (min 17 / median 42 / max 302 papers), keywords sensible (e.g. "molecular,
    crystal, protein", "road, lane, vehicle, lidar"), preview PNG rendered,
    exit code 0
- **Stage 4 — Migrations, trends, LLM names**
  - **Automatic migrations:** `pipeline/migrate.py` applies `supabase/schema.sql`
    over `SUPABASE_DB_URL` (Session pooler) with `psycopg`, in **one
    transaction**; a statement-level scanner respects `$$` function bodies and
    quoted semicolons; `drop table` / `truncate` / unconditional `delete` are
    rejected before execution; the URL is never logged. `--dry-run` parses and
    safety-checks without connecting. Steps added at the start of
    `daily_ingest.yml` and `weekly_cluster.yml`, plus a manual-only
    `migrate.yml`. No more asking the user to run SQL.
  - **`psycopg[binary]`** added (approved); Gemini is called with plain
    `httpx`, no SDK.
  - **Trends (`pipeline/trends.py`):** `topic_weekly (topic_id, week_start,
    paper_count)` + `topics.trend_label`; `trend_score` is now nullable.
    Weeks are Monday 00:00 UTC. Partial weeks are excluded, never a drop: the
    first week unless the corpus starts exactly on a Monday, and the latest
    week unless it has fully elapsed **and** the corpus reaches that week's
    Sunday. Score = `(latest + 5) / (mean(earlier) + 5) - 1`; labels at
    ±0.25; `MIN_TREND_PAPERS = 20` topics get NULL score / "too small".
    `--dry-run` prints top 10 rising/fading with weekly counts and the
    too-small count.
  - **Naming (`pipeline/naming.py`):** Gemini REST (`GEMINI_MODEL`, default
    `gemini-3.5-flash-lite`; `gemini-2.0-flash` is no longer served) from
    keywords + ~10 recent titles + parent name;
    JSON name (2–5 words) + one-sentence description stored in
    `topics.name` / `topics.description`, keyword label kept in
    `topics.keywords`. Distinct sibling names requested; mixed-bag topics get
    honest general names. Cache: `keywords_hash` skips unchanged lists, and a
    new hash only triggers a call when keyword Jaccard overlap is < 0.5;
    `--skip-llm` refreshes keywords without API calls. 8 s between calls,
    exponential backoff on 429/503 (honours `Retry-After`), and a circuit
    breaker: a "per day" 429 stops the run cleanly instead of retrying every
    remaining topic. Each topic is persisted as soon as it is named, so an
    interrupted run resumes from the cache. Missing key, failure or invalid
    JSON keeps the keyword label. Sibling names with difflib ratio ≥ 0.8 are
    printed.
  - **Verified live:** migration applied (33 statements, one transaction);
    trends wrote 567 weekly counts (3 complete weeks: Nov 9, 16, 23) with
    **47 rising / 8 fading / 53 stable / 81 too small**; naming wrote **189
    names + descriptions**, 0 failures, and printed 4 near-identical sibling
    pairs. Free-tier reality: `gemini-2.0-flash` is retired (404),
    `gemini-3.5-flash` allows ~20 requests/day, `gemini-3.5-flash-lite` 500/day
    — the default. `GEMINI_MODEL` overrides it.
  - `cluster.py` now writes `keywords` / `keywords_hash` / `name_source` and
    **never overwrites an LLM name** on later runs.
  - Weekly workflow runs tests → migrate → embed → cluster → trends → naming
    with `GEMINI_API_KEY` / `SUPABASE_DB_URL` passed from secrets.
- **Stage 5 — Map UI + public read access**
  - **Trend fairness (live check):** weekly clustered totals were 1,618 →
    2,108 → 2,413 (**+49%**, and +47% over all papers), well past the 15%
    threshold, so `trend_score` now compares each topic's **share of that
    week's papers**: `(latest_share + P) / (prior_share + P) - 1` with
    `P = 5 / mean weekly total`. Same ±0.25 thresholds, same 20-paper minimum,
    same complete-week rules. Live result: **21 rising / 23 fading / 23
    stable / 81 too small** (was 47/8/53/81, mostly corpus growth). `--dry-run`
    now prints each week's share next to the count.
  - **Unique names:** a generated name already in use is re-requested once
    with the clash as context (`avoid_name` in the prompt); if it still
    clashes it is deterministically disambiguated (`"<name> (<keyword>)"`, then
    `(2)`, `(3)`…). Existing duplicates are repaired on the next naming run
    (largest topic keeps the name), and a final pass guarantees uniqueness even
    with no API key. Live fix: topic 17 became **"Medical Imaging and
    Reconstruction (ct)"**; Gemini's daily quota was still spent, so the
    deterministic path did it.
  - **RLS read boundary** (`schema.sql`, idempotent): policies
    `topics_public_read` and `topic_weekly_public_read` for `anon`;
    `papers_public` view (id, title, abstract, authors, primary_category,
    published_at, url, topic_id, map_x, map_y — no embedding, no
    search_vector); `revoke all` on every table/sequence for
    anon/authenticated plus `alter default privileges` so future tables start
    closed. `user_interests` and `papers` stay unreadable. The view runs as its
    owner and `papers` is not granted, so its column list is the whole public
    surface.
  - **Search:** generated `papers.search_vector tsvector` + GIN index, and
    `search_papers(query, max_results)` — `stable`, `security definer`, search
    path pinned, returns the public columns + `rank`, capped at 100 rows.
  - **Verified live as the `anon` role:** `papers_public` 12,555 rows, `topics`
    189, `topic_weekly` 567, `search_papers('diffusion models', 10)` = 10 hits;
    `papers`, `user_interests` select and all insert/update/delete attempts
    were denied by privilege. Migration: **55 statements, one transaction**.
  - **Web app (`web/`):** Next.js 15 App Router + TS, publishable key only.
    Paged `papers_public` fetch (1000/row pages, ~13 requests) cached in a
    module promise; topics + topic_weekly in single requests. Canvas rendering
    with `d3-zoom` (pan/pinch/wheel), stars batched by topic + twinkle phase,
    unclustered papers one faint group, optional twinkle (off under
    `prefers-reduced-motion`). Zoom-dependent labels (~18 zoomed out → 110 in)
    with greedy collision avoidance and parent-hue families. Paper panel,
    topic panel (description, trend + sparkline, latest papers), trending
    panel with fly-to, `search_papers` search box, date-range + primary-category
    filters, header with tagline/GitHub/last-updated, loading + error states,
    keyboard-operable canvas (arrows/+/-/0) and reduced-motion support.
  - **Web checks:** `vitest` 24 tests on the pure data-shaping and label
    collision logic; `npm run lint` / `npm run typecheck` clean;
    `npm run build` succeeds (196 kB first load). `.github/workflows/web.yml`
    runs install → lint → typecheck → test on `web/**` changes.
- **Housekeeping:** commits pushed to `origin/main` with GitHub noreply emails
  (after GH007 blocked the push); real credentials live only in git-ignored
  `.env` — a secret was caught in `.env.example` and removed before any push.
  User's untracked `docs/assets/*.svg` work left untouched.

**Test suite:** 213 Python tests passing (67 ingest + 21 embed + 47 cluster +
28 trends + 36 naming + 14 migrate), no network/DB in tests (Gemini and
psycopg are mocked). **24 web tests** (18 data shaping + 6 labels) run with
`npx vitest`; lint, typecheck and `next build` are clean. 237 total. The split tests use synthetic blobs; because HDBSCAN with
`min_samples=3` shatters almost any blob, the "single blob does not split" case
stubs the clusterer instead of relying on a lucky dataset.

**Outstanding manual steps:**

1. GitHub Secrets `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`,
   `SUPABASE_DB_URL` and `GEMINI_API_KEY` (repo → Settings → Secrets and
   variables → Actions) — without them the scheduled Actions fail.
2. Nothing else in the database: Stage 5's policies, view, search column and
   RPC are applied by `python -m pipeline.migrate` (run automatically by the
   workflows).
3. **Vercel (not done — user asked not to deploy):** import the repo, set
   **Root Directory** to `web`, add `NEXT_PUBLIC_SUPABASE_URL` and
   `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY` (the anon/publishable key — never the
   service key) for Production and Preview.
4. For local web runs, `web/.env.local` needs the same two values
   (`web/.env.example`). No publishable key is stored in this repo.

**Stage 3 tuning (live):** `--min-samples` / `--umap-neighbors` flags added.
On 12,555 papers, `min_cluster_size=15 min_samples=3` gave **160 clusters,
35.7% noise** before the split. `weekly_cluster.yml` defaults to
`min_cluster_size=15 min_samples=3`. Preview PNGs live in
`docs/assets/cluster_preview*.png`.

**Second-level split (written to the DB):** `--split-threshold 250` split the
two largest topics — 561 papers → 18 children (127 noise left on the parent)
and 395 → 11 children (117 noise) — for **189 topics, 35.7% noise, max topic
218**; 29 child rows carry `parent_topic_id`. `min_samples=3` is permissive
enough that big topics fragment into many small (10–100 paper) children; raise
`min_samples` if that is too fine-grained. Both split parents matched their
existing rows, so only the 29 children were inserted.

**Known free-tier limit:** the Gemini lite model allows 500 generateContent
requests per day for this key. Retries count against it, so a full corpus
re-name cannot always finish in one day; the cache + incremental writes make
the next run continue where the quota stopped (remaining topics keep keyword
labels meanwhile).

**Next:** Stage 6 (weekly digest + Telegram) — blocked on the user's explicit
go-ahead.
