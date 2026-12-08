# Constellate

> Constellate maps the night sky of research. A daily pipeline pulls new arXiv papers, embeds them, clusters them into topics with UMAP + HDBSCAN, and shows trends on an interactive star-map. An LLM sends a weekly digest matched to your interests.

<img src="docs/assets/hero-banner.svg" alt="Constellate — animated night-sky banner: constellation lines draw themselves into the title over a twinkling star field">

## The problem

arXiv publishes hundreds of new machine-learning papers every day. You cannot read
them all, and the daily flood makes it impossible to see which *topics* are heating
up versus which are one-off noise. Search gives you keywords; it does not give you
the shape of the field.

## Features

- **Daily ingest** — pulls yesterday's new papers for `cs.LG`, `cs.CL`, `cs.CV`
  and `cs.AI` from the arXiv API, one UTC day per chunk, with rate limiting,
  `Retry-After`-aware backoff and dedupe by arXiv ID. Each day is saved as soon
  as it is fetched; backfill with `--days-back` or an exact `--since`/`--until`
  range.
- **Embeddings** — every paper's title + abstract becomes a 384-dim vector
  (fastembed, `BAAI/bge-small-en-v1.5`) stored in Postgres (pgvector).
- **Constellations** — UMAP reduces the vectors and HDBSCAN clusters them into
  topics; each cluster is a "constellation" on the map.
- **Trending topics** — each topic's weekly **share of all papers** is scored,
  so "rising" means growing faster than arXiv itself, not just riding a growing
  corpus. Partial weeks are never counted as a drop, and topics under 20 papers
  are shown as "too small" instead of guessed at.
- **Star-map UI** — an interactive Next.js map where each paper is a star and
  each topic a constellation: pan, zoom, zoom-dependent topic labels, hover for
  a title, click for the abstract, topic panels with trend sparklines, ranked
  full-text search, and date/category filters.
- **Weekly digest** — an LLM (Gemini or Groq free tier) summarises the week's
  papers matched to your interests and sends them to you on Telegram.

<img src="docs/assets/constellation-cluster.svg" alt="One day of papers becomes three constellations: cs.CL, cs.CV and cs.LG clusters linked by neighbour lines, with HDBSCAN noise points in grey">

## Architecture

<img src="docs/assets/pipeline-flow.svg" alt="Constellate pipeline diagram: arXiv API to ingest.py to Supabase with pgvector, feeding embed, cluster and trends stages, which feed the Next.js star map and a weekly LLM digest on Telegram">

<details>
<summary>ASCII data-flow diagram</summary>

```
arXiv API ──▶ pipeline/ingest.py ──▶ Supabase (Postgres + pgvector)
                                        │
        ┌───────────────────────────────┼──────────────────────────────┐
        ▼                               ▼                              ▼
  embed (Stage 2)                cluster (Stage 3)              trends (Stage 4)
        │                               │                              │
        └───────────────────────────────┴──────────────┬───────────────┘
                                                       ▼
                                    Next.js star-map (Vercel)  +  weekly LLM digest → Telegram
```

</details>

Everything runs on free tiers: GitHub Actions (schedules), Supabase (database),
Vercel (hosting), Gemini/Groq free API (LLM). Full details live in
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Setup

### 1. Prerequisites

- Python **3.11** (the pipeline targets 3.11)
- Node.js 20+ (for the web app, Stage 5)
- A [Supabase](https://supabase.com) account (free tier)

### 2. Clone and install

```bash
git clone https://github.com/Abhi-109/constellate.git
cd constellate
python3.11 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 3. Create the Supabase project and run the schema

1. Create a new project at [supabase.com](https://supabase.com) (free tier).
2. Open **SQL Editor** and run the contents of [`supabase/schema.sql`](supabase/schema.sql).
3. Copy the **Project URL** and **service_role key** from
   **Project Settings → API**.

### 4. Configure secrets

```bash
cp .env.example .env
# then fill in .env — it is git-ignored
```

`.env.example` lists every variable the project reads. For CI, add the same
values as GitHub Secrets (`SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`) under
**Settings → Secrets and variables → Actions**. Never hardcode keys.

### 5. Run the pipeline

```bash
# fetch only, no database writes (safe first run)
python -m pipeline.ingest --dry-run

# insert yesterday's papers
python -m pipeline.ingest

# backfill the last 30 days (per-day page cap auto-raises 50 -> 400)
python -m pipeline.ingest --days-back 30
python -m pipeline.ingest --days-back 30 --max-pages 200   # override the cap

# exact date range (both dates inclusive, UTC)
python -m pipeline.ingest --since 2026-11-08 --until 2026-11-30

# vectorise papers that have no embedding yet (Stage 2)
python -m pipeline.embed              # up to 500 pending (daily)
python -m pipeline.embed --backfill   # one-off: everything pending

# apply the database schema (idempotent; one transaction)
python -m pipeline.migrate

# cluster embedded papers into topics (Stage 3)
python -m pipeline.cluster --dry-run  # report + preview PNG, no DB writes
python -m pipeline.cluster            # cluster and write topics + map coords

# score trends over complete weeks (Stage 4)
python -m pipeline.trends --dry-run   # top rising/fading, no DB writes
python -m pipeline.trends

# name topics with Gemini (Stage 4; cached, optional)
python -m pipeline.naming --dry-run
python -m pipeline.naming             # --skip-llm keeps keyword labels
```

Ingest/embed log counts (`fetched`, `inserted`, `skipped`, `pending`). Ingest
fetches one day at a time and saves each day before starting the next, so a
failure costs at most one day; failed days are listed at the end and the run
exits non-zero — re-run with `--since <day> --until <day>` to repair just
those. A day arXiv answers with an empty feed is logged as "no papers for this
day" and is not a failure; an unparseable response is logged with its HTTP
status, content-type and body prefix, then retried. Clustering
prints the number of clusters, sizes, noise % and each cluster's keywords, and
saves a scatter preview to [`docs/assets/cluster_preview.png`](docs/assets/cluster_preview.png).

### 6. Run the web app locally

The map is a read-only Next.js app that talks to Supabase with the
**publishable (anon) key** — never the service key.

```bash
cd web
cp .env.example .env.local     # fill in the two NEXT_PUBLIC_ values
npm install
npm run dev                    # http://localhost:3000
```

`npm run lint`, `npm run typecheck` and `npm test` are the checks CI runs.

### 7. Deploy the map on Vercel

1. Import the GitHub repo at [vercel.com/new](https://vercel.com/new).
2. Set **Root Directory** to `web` (Framework preset: Next.js).
3. Add environment variables for Production and Preview:
   `NEXT_PUBLIC_SUPABASE_URL` and `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY`
   (Project Settings → API → *publishable* / anon key).
4. Deploy. No build command changes are needed; Vercel free tier is enough.

Screenshots will follow once the map is live.

### 8. Tests

```bash
python -m pytest -q            # pipeline: 213 tests
cd web && npm test             # web: 24 data-shaping + label tests
```

Pipeline tests cover parsing, window filtering, dedupe, clustering, trend maths,
migrations and naming (with Gemini mocked). They never touch the network or the
database.

## Project structure

```
constellate/
├── AGENTS.md                 # project contract, conventions, stage status
├── README.md
├── requirements.txt          # Python 3.11 pipeline dependencies
├── .env.example              # every env var (no values)
├── LICENSE                   # MIT
├── pipeline/                 # Python 3.11 pipeline
│   ├── ingest.py             # Stage 1: arXiv ingest
│   ├── embed.py              # Stage 2: fastembed vectors
│   ├── cluster.py            # Stage 3: UMAP + HDBSCAN topics
│   ├── trends.py             # Stage 4: weekly trend scores
│   ├── naming.py             # Stage 4: Gemini topic names
│   ├── migrate.py            # applies supabase/schema.sql
│   └── tests/
├── web/                      # Next.js star-map (Stage 5)
│   ├── app/                  # App Router page, layout, theme
│   ├── components/           # canvas map, panels, search, filters, header
│   └── lib/                  # Supabase client, paged loading, pure helpers
├── docs/                     # PRD, architecture, data schema, README assets
├── supabase/schema.sql       # full database schema
└── .github/workflows/        # ingest/cluster schedules + web CI
```

<img src="docs/assets/divider.svg" alt="">

## Roadmap

| Stage | Name | Status |
|---|---|---|
| 0 | Setup and docs | ✅ |
| 1 | Ingest | ✅ |
| 2 | Embed | ✅ |
| 3 | Cluster (UMAP + HDBSCAN) | ✅ |
| 4 | Trends + LLM topic names | ✅ |
| 5 | Map UI | ✅ |
| 6 | Digest + Telegram | ⬜ |
| 7 | Polish and deploy | ⬜ |

See [`AGENTS.md`](AGENTS.md) for the current status and conventions.

<img src="docs/assets/divider.svg" alt="">

## License

[MIT](LICENSE)
