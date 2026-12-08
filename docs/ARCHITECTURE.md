# Constellate — Architecture

## Data flow

```mermaid
flowchart TD
    subgraph sched["GitHub Actions (free tier)"]
        ING["ingest.py<br/>daily 04:20 UTC<br/>Stage 1"]
        EMB["embed.py<br/>Stage 2"]
        CLU["cluster.py<br/>Stage 3"]
        TRD["trends.py<br/>Stage 4"]
        DIG["digest.py<br/>weekly cron<br/>Stage 6"]
    end

    ARXIV[("arXiv Atom API<br/>cs.LG · cs.CL · cs.CV · cs.AI")]
    SB[("Supabase<br/>Postgres + pgvector")]
    WEB["Constellate star-map<br/>Next.js on Vercel<br/>Stage 5"]
    LLM["Gemini / Groq<br/>free API"]
    TG["Telegram<br/>digest channel"]

    ARXIV -->|"HTTP, 3 s delay, retries, one day chunk at a time"| ING
    ING -->|"upsert each day by arXiv id"| SB
    SB -->|"papers with null embedding"| EMB
    EMB -->|"vector(384)"| SB
    SB -->|"recent embedded papers"| CLU
    CLU -->|"topic_id + topics"| SB
    SB -->|"counts over time"| TRD
    TRD -->|"trend_score"| SB
    SB -->|"publishable key + RLS:<br/>topics, topic_weekly, papers_public, search_papers()"| WEB
    SB -->|"this week's papers matching interests"| DIG
    DIG -->|"prompt"| LLM
    LLM -->|"digest markdown"| TG
```

Stage 0 (this document, schema, config) feeds everything; Stages 0–5 are built
and verified, stages 6–7 are not — see the status table in `AGENTS.md`.

## Components

| Component | Runs | Trigger | Writes |
|---|---|---|---|
| `pipeline/ingest.py` | GitHub Actions / local | daily cron, manual | `papers` |
| `pipeline/embed.py` (Stage 2) | GitHub Actions / local | after ingest | `papers.embedding` |
| `pipeline/cluster.py` (Stage 3) | GitHub Actions / local | weekly after embed | `topics`, `papers.topic_id`, `papers.map_x/map_y` |
| `pipeline/migrate.py` | GitHub Actions / local | before each pipeline run | applies `supabase/schema.sql` |
| `pipeline/trends.py` (Stage 4) | GitHub Actions / local | after cluster | `topics.trend_score`, `topics.trend_label`, `topic_weekly` |
| `pipeline/naming.py` (Stage 4) | GitHub Actions / local | after trends | `topics.name`, `description`, `keywords`, `keywords_hash` |
| `web/` (Stage 5) | Vercel / local dev | on push | none (read-only, publishable key) |
| `pipeline/digest.py` (Stage 6) | GitHub Actions | weekly cron | none (Telegram out) |

## Tech choices and why

| Choice | Alternatives considered | Why this |
|---|---|---|
| **arXiv Atom API** | scraping listings, third-party mirrors | Official, free, no key, supports `sortBy=submittedDate` + `start/max_results` pagination |
| **`httpx` + `feedparser`** | `requests` + regex, `arxiv` package | `httpx` gives timeouts/retries cleanly; `feedparser` is the robust Atom parser; avoids a niche dependency |
| **Supabase (Postgres + pgvector)** | Pinecone, Chroma, Weaviate, plain Postgres | Free tier, relational + vector in one place, SQL for trends, REST for the UI, no extra vendor |
| **`vector(384)` + fastembed `BAAI/bge-small-en-v1.5`** | sentence-transformers/PyTorch, OpenAI/Gemini embeddings, 768-dim models | ONNX runtime only — no PyTorch (~2 GB), fast on CPU, free, runs locally; 384 dims keep the HNSW index small; API embeddings would cost money and add a key |
| **UMAP + HDBSCAN** | k-means, HDBSCAN on raw vectors, LLM labelling | Density-based: no k to tune, natural noise handling, UMAP makes clustering + visualisation consistent; all local/free |
| **Python 3.11 pipeline as scripts** | Airflow, Prefect, Dagster | Orchestration is a couple of cron jobs — a workflow engine is a heavy dependency we were told to avoid |
| **GitHub Actions** | cron on a VPS, paid schedulers | Free for public repos, secrets handling built in, manual `workflow_dispatch` for backfills |
| **Next.js on Vercel** | SvelteKit, plain HTML, Streamlit | Required by spec; free tier, SSR for fast first paint, easy env var plumbing |
| **Canvas + `d3-zoom`** | SVG per point, deck.gl | 12,500 DOM nodes would crawl; a canvas draws the whole sky in a few batches, while `d3-zoom` gives wheel/pinch pan and zoom with inertia for ~10 kB instead of a WebGL framework |
| **Gemini *or* Groq free API** | OpenAI, local LLM | Free tiers only per constraints; both have generous free quotas; a single adapter keeps the swap cheap |
| **Telegram Bot API** | email, Slack, Discord | Free, no approval flow, simple `sendMessage`, good mobile UX for a weekly digest |
| **Dedupe by normalised arXiv ID** | dedupe by title hash | arXiv IDs are stable; version suffixes (`v1`, `v2`) are stripped so revisions don't create duplicate rows |

## Reliability rules

- **Rate limiting:** one arXiv request every 3 s plus a 5 s pause between day
  chunks. Transient failures (HTTP 429/500/502/503/504 and timeouts) retry up
  to 6 attempts: a `Retry-After` header is honoured when arXiv sends one,
  otherwise the delay starts at 60 s and doubles to a 5-minute ceiling. Any
  other status fails immediately.
- **Day-chunked pagination:** the window is fetched one UTC day at a time with
  `submittedDate:[YYYYMMDDHHMM TO YYYYMMDDHHMM]`, so a query never pages deep
  into one result set — deep `start` offsets are what produced arXiv HTTP 500s
  on backfills. Inside a chunk: `max_results=100`, stop when a page contains an
  entry older than the chunk (results are sorted descending) or when a page is
  short; the per-chunk page cap (`--max-pages`, default 50, auto-raised to 400
  for multi-day ranges) logs a truncation warning if it stops the run before
  the chunk start.
- **Checkpointed writes:** each chunk is upserted as soon as it is fetched, so
  a mid-run failure loses at most one day instead of the whole window.
- **Empty vs broken responses:** a well-formed Atom feed with zero entries
  (`totalResults` 0) is a successful empty day — logged as "no papers for this
  day" and continued. A body that is not a usable feed (an HTML error page
  served with HTTP 200, a truncated body, or arXiv's single-entry error feed)
  is logged with its HTTP status, content-type and the first 300 characters of
  the body, then retried on the same backoff schedule as a transient error.
- **Idempotency:** all writes are keyed on `papers.id`; re-running a day's
  ingest changes nothing (upsert without touching `embedding`, so Stage 2 work
  survives).
- **Second-level split:** any cluster larger than `--split-threshold`
  (default 250 papers) is re-clustered on its own embeddings with a fresh UMAP
  (10-dim) + HDBSCAN (`min_cluster_size=10`, `min_samples=3`, fixed
  `random_state`). Two or more sub-clusters replace the parent as child topics
  (`topics.parent_topic_id`); the sub-run's noise papers stay on the parent so
  no paper is lost, and a run that finds fewer than two sub-clusters leaves the
  parent untouched. Children are matched by centroid like every other topic, so
  ids stay stable across weeks.
- **Keyword quality:** a term must appear in at least 5 papers of a cluster to
  be used in its name, which stops one-paper acronyms from naming a large
  topic; a cluster too small to meet the filter falls back to its unfiltered
  ranking instead of losing its name.
- **Embedding idempotency:** Stage 2 only selects rows where
  `embedding IS NULL`, so daily runs process exactly the papers ingest just
  added, and `--backfill` can be re-run safely at any time.
- **Failure behaviour:** a failed day is logged and skipped so the remaining
  chunks still run; the run then exits non-zero listing the failed days, so
  GitHub Actions marks it failed and a re-run with `--since`/`--until` repairs
  exactly those days.
- **Migrations:** `pipeline/migrate.py` applies `supabase/schema.sql` in one
  transaction over `SUPABASE_DB_URL` (Session pooler). The schema is additive
  and idempotent, so the file itself is the migration; destructive statements
  are rejected by the script before anything executes.
- **Trends over complete weeks only:** papers are bucketed into Monday–Sunday
  UTC weeks. The first week is partial unless the corpus starts on a Monday,
  and the latest week is partial if it has not elapsed or the corpus stops
  before its Sunday — partial weeks are excluded rather than counted as a drop.
  The score compares **shares of each week's papers** (not raw counts, since the
  corpus itself grew 47% over three weeks): `(latest_share + P) / (prior_share +
  P) - 1` with `P = 5 / mean weekly total`; topics under 20 papers are labelled
  `too small` instead of scored.
- **LLM naming is optional and cached:** Gemini is called only for topics with
  no LLM name or substantially changed keywords, with a delay between calls and
  exponential backoff on 429. A missing key, failed call or invalid JSON keeps
  the keyword label — naming never fails the pipeline.
- **No secrets in code:** everything comes from env vars / GitHub Secrets.
- **Unique topic names:** a name that clashes is re-requested once with the
  clash as context and otherwise disambiguated deterministically, so the map
  never shows two identical constellations.

## Frontend (Stage 5)

`web/` is a Next.js App Router app (TypeScript) with no server-side data
access: the browser talks to Supabase with the **publishable key**, and RLS is
the authorisation boundary.

- **Data loading** — `lib/data.ts` pages `papers_public` in 1,000-row requests
  (~13 requests for 12,500 papers) and caches the corpus in a module-level
  promise, so panels, filters and search never refetch it. `topics` and
  `topic_weekly` are small single requests.
- **Rendering** — one `<canvas>` with `d3-zoom` for pan/pinch/zoom. Stars are
  batched by topic and twinkle phase; ~760 `fillStyle` changes per frame draw
  the whole sky, instead of 12,500 DOM nodes. Unclustered papers are a single
  faint group. Device pixel ratio is capped at 2.
- **Labels** — topic centroids are projected to screen space and placed
  greedily by paper count in `lib/labels.ts`: ~18 names zoomed out, up to 110
  when zoomed in, and any label that would overlap one already placed is
  dropped. Children of a split inherit their parent's hue.
- **Panels** — a side panel (bottom sheet on mobile) shows either the trending
  list, a topic (description, trend + sparkline, latest papers) or a paper
  (authors, abstract, arXiv link, topic). Clicking a trending topic flies the
  map to its centroid; search results fly to their star and ring it.
- **Search** — debounced `search_papers` RPC, keyboard-navigable listbox.
- **Accessibility** — every control is a button/input with an accessible name,
  the canvas is focusable (arrows pan, +/- zoom, 0 resets), the sparkline and
  canvas expose text alternatives, and `prefers-reduced-motion` disables the
  twinkle and the fly-to animation.
- **Tests/CI** — `vitest` covers the pure data-shaping (`lib/stars.ts`) and
  label-collision (`lib/labels.ts`) logic; `.github/workflows/web.yml` runs
  lint, typecheck and tests.

## Security

- The service role key and `SUPABASE_DB_URL` are server-side only (pipeline +
  Actions). They are never imported into `web/`.
- RLS is enabled on every table; the service role bypasses it. The star-map
  uses the publishable key, which can **SELECT** only `topics`, `topic_weekly`
  and the `papers_public` view, plus execute `search_papers`. All write
  privileges are revoked from `anon`/`authenticated`, including future tables.
- `.env` is git-ignored; `.env.example` and `web/.env.example` contain names
  only.
