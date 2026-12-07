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
| Trends (Stage 4) | SQL + Python scoring | Cheap, fully free |
| Frontend (Stage 5) | Next.js on Vercel | Free tier, React ecosystem |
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
│   └── tests/             # pytest tests (no network, no DB)
├── web/                   # Next.js frontend (Stage 5)
├── docs/                  # PRD, architecture, data schema
├── supabase/
│   └── schema.sql         # full DB schema, idempotent, run in SQL editor
└── .github/workflows/     # GitHub Actions (daily ingest, etc.)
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
| 4 | Trends | Score constellations over time, trending topics | ⬜ not started |
| 5 | Map UI | Next.js interactive star-map on Vercel | ⬜ not started |
| 6 | Digest + Telegram | Weekly LLM digest via Gemini/Groq → Telegram | ⬜ not started |
| 7 | Polish and deploy | Docs, README polish, end-to-end deploy check | ⬜ not started |

Rules: stages are done **in order**; do not start stage *N+1* until the user says so.

## Current status

**Stage 3 — complete. Stage 4 — not started (waiting for the user's go-ahead).**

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
    abstracts → top 3–4 terms; `generate_topic_name()` is the **LLM naming
    hook** for Stage 4/6 (keep the `(terms) -> str` signature)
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
    embed → cluster, with `min_cluster_size` / `min_samples` / `top_keywords` /
    `dry_run` inputs
  - **Verified live (dry-run):** 3423 papers → **28 clusters, 40.5% noise**
    (min 17 / median 42 / max 302 papers), keywords sensible (e.g. "molecular,
    crystal, protein", "road, lane, vehicle, lidar"), preview PNG rendered,
    exit code 0
- **Housekeeping:** commits pushed to `origin/main` with GitHub noreply emails
  (after GH007 blocked the push); real credentials live only in git-ignored
  `.env` — a secret was caught in `.env.example` and removed before any push.
  User's untracked `docs/assets/*.svg` work left untouched.

**Test suite:** 135 passing (67 ingest + 21 embed + 47 cluster), no network/DB
in tests. The split tests use synthetic blobs; because HDBSCAN with
`min_samples=3` shatters almost any blob, the "single blob does not split" case
stubs the clusterer instead of relying on a lucky dataset.

**Outstanding manual steps:**

1. GitHub Secrets `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`
   (repo → Settings → Secrets and variables → Actions) — without them the
   scheduled Actions fail. (Project, schema, GRANTs, local `.env`, full embed
   backfill are done.)
2. ~~Re-run `supabase/schema.sql` for the `map_x`/`map_y` columns~~ — **done**;
   both columns verified present, so `pipeline.cluster` can write.
3. **Run `supabase/schema.sql` again for `topics.parent_topic_id`** (or just
   its `alter table topics add column if not exists parent_topic_id ...` and
   index lines). Required before a real (non-`--dry-run`) clustering run can
   write split children; dry runs work without it.

**Stage 3 tuning (live):** `--min-samples` / `--umap-neighbors` flags added.
On 12,555 papers, `min_cluster_size=15 min_samples=3` gave **160 clusters,
35.7% noise** (vs 43.8% at the old HDBSCAN default) and was written to the DB:
160 rows in `topics`, 8,069 papers with `topic_id`, 12,555 with `map_x`.
`weekly_cluster.yml` now defaults to `min_cluster_size=15 min_samples=3`.
Preview PNGs for every sweep live in `docs/assets/cluster_preview*.png`.

**Second-level split (dry-run only so far):** with `--split-threshold 250` the
same settings split the two largest topics — 561 papers → 18 children (127
noise left on the parent) and 395 → 11 children (117 noise) — for **189 topics,
35.7% noise, max topic 218**. `min_samples=3` is permissive enough that big
topics fragment into many small (10–100 paper) children; raise `min_samples`
if that is too fine-grained. The split has **not** been written to the DB: the
`topics.parent_topic_id` migration below must be applied first.

**Next:** Stage 4 (Trends) — blocked on the user's explicit go-ahead.
