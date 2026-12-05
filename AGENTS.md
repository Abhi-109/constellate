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
| Embeddings (Stage 2) | sentence-transformers `all-MiniLM-L6-v2` (384-dim) | Runs locally, free, small |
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
| 1 | Ingest | `pipeline/ingest.py`, tests, daily GitHub Action | ⬜ not started |
| 2 | Embed | Vectorise abstracts into `papers.embedding vector(384)` | ⬜ not started |
| 3 | Cluster | UMAP + HDBSCAN → `topics`, link papers | ⬜ not started |
| 4 | Trends | Score constellations over time, trending topics | ⬜ not started |
| 5 | Map UI | Next.js interactive star-map on Vercel | ⬜ not started |
| 6 | Digest + Telegram | Weekly LLM digest via Gemini/Groq → Telegram | ⬜ not started |
| 7 | Polish and deploy | Docs, README polish, end-to-end deploy check | ⬜ not started |

Rules: stages are done **in order**; do not start stage *N+1* until the user says so.

## Current status

**Stage 0 — complete. Stage 1 — not started.**

Done:

- **Stage 0 — Setup and docs**
  - Folder structure: `/pipeline`, `/web`, `/docs`, `/supabase`, `/.github/workflows`
  - `README.md` (problem, features, architecture, setup), `docs/PRD.md`,
    `docs/ARCHITECTURE.md` (Mermaid data flow), `docs/DATA_SCHEMA.md`
  - `supabase/schema.sql` — `papers` (id, title, abstract, authors, categories,
    published_at, url, embedding `vector(384)`), `topics`, `user_interests`,
    HNSW index, RLS enabled on all tables
  - `.gitignore`, `.env.example`, `requirements.txt`, `LICENSE` (MIT)
  - `web/.gitkeep` placeholder for the Stage 5 Next.js app

**Next:** Stage 1 (Ingest) — start when the user says so.
