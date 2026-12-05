# Constellate — Product Requirements Document

## Goals

1. **See the shape of the field.** Turn the daily flood of new arXiv ML papers
   into a small set of named topics ("constellations") that a human can scan.
2. **Spot what is rising.** Score topic momentum so genuinely trending areas
   surface above noise.
3. **Read only what matters.** Deliver a weekly LLM digest of papers matched to
   the user's stated interests, straight to Telegram.
4. **Run for free.** The whole system must operate within free tiers:
   GitHub Actions, Supabase, Vercel, Gemini/Groq free API.

## Users

| Persona | Need |
|---|---|
| **ML researcher / grad student** | Keep up with cs.LG/cs.CL/cs.CV/cs.AI without doom-scrolling arXiv listings. |
| **Curious engineer** | Wants a glanceable map of what the field is doing this week, not 400 abstracts. |
| **The owner (primary user)** | Wants a personal, interest-filtered weekly digest delivered automatically. |

Primary user for v1: the owner. The UI is built for one person first, generalised later.

## Features (v1)

| # | Feature | Stage | Notes |
|---|---|---|---|
| F1 | Daily ingest of new arXiv papers for `cs.LG, cs.CL, cs.CV, cs.AI` | 1 | Rate-limited, retried, paginated, deduped by arXiv ID, idempotent upsert, `--days-back` backfill |
| F2 | 384-dim embedding per paper abstract | 2 | pgvector `vector(384)` |
| F3 | Clustering into topics via UMAP + HDBSCAN | 3 | No pre-set k; noise points stay unclustered |
| F4 | Trend scoring per topic over time | 4 | Growth of a cluster week over week |
| F5 | Interactive star-map UI | 5 | Papers = stars, topics = constellations; hosted on Vercel |
| F6 | Weekly LLM digest of interest-matched papers | 6 | Gemini or Groq free API → Telegram |
| F7 | Scheduled automation | 1, 6 | Daily ingest cron, weekly digest cron, both on GitHub Actions |

## Non-goals (v1)

- **No paid infrastructure.** No paid API tiers, no paid hosting, no paid
  vector DBs. Anything paid requires explicit approval.
- **No full-text ingestion.** Abstracts only (PDF parsing is out of scope).
- **No auth / multi-tenancy.** Single user; `user_interests` exists so the
  schema can grow, but there is no login in v1.
- **No real-time streaming.** Batch, on a schedule.
- **No recommendation model.** Interest matching is embeddings + LLM prompting,
  not a trained model.
- **No mobile app.** Responsive web only.
- **Not a search engine.** The map is for browsing trends, not ad-hoc queries.

## Success metrics

| Metric | Target | How measured |
|---|---|---|
| Ingest reliability | ≥ 99% of scheduled daily runs succeed (excluding user config errors) | GitHub Actions run history |
| Ingest completeness | 0 duplicate rows by arXiv ID; every paper in the window is stored | `select count(*), count(distinct id) from papers` |
| Freshness | Yesterday's papers are in the DB by 05:00 UTC | Run timestamps |
| Cluster quality | ≥ 80% of embedded papers assigned to a topic (noise < 20%) | Stage 3 run report |
| Map usefulness | Owner opens the map ≥ 1×/week and finds ≥ 1 topic worth reading | Self-reported |
| Digest usefulness | Owner reads ≥ 3 papers from the digest each week | Self-reported |
| Cost | $0 across all services | Billing dashboards stay free-tier |

## Constraints

- Free tiers only (GitHub Actions, Supabase, Vercel, Gemini/Groq).
- Pipeline: Python 3.11. Frontend: Next.js.
- Secrets only via environment variables / GitHub Secrets; `.env.example` required.
- Small commits after every step.

## Out-of-scope for this document

UI copy, visual design and detailed API contracts live in `docs/ARCHITECTURE.md`
and `docs/DATA_SCHEMA.md`.
