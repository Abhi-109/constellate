# Constellate — Data Schema

Canonical DDL lives in [`supabase/schema.sql`](../supabase/schema.sql).
This document explains the *why*; the SQL file is what you run.

Database: **Supabase (Postgres 15+) with pgvector**.

## Conventions

- **Primary keys:** `papers.id` is the normalised arXiv ID (version stripped),
  e.g. `2401.12345` or `hep-th/9901001`. Surrogate keys are `bigint
  generated always as identity`.
- **Timestamps:** `timestamptz`, UTC. Defaults are `now()`.
- **Arrays:** `text[]` for authors and categories (PostgREST accepts JSON arrays
  on write).
- **Embeddings:** `vector(384)` — `BAAI/bge-small-en-v1.5` via fastembed
  (ONNX, no PyTorch) (Stage 2). NULL until the paper is embedded.
- **All tables have RLS enabled.** The pipeline writes with the service role
  key (bypasses RLS). Public/anon access is added in Stage 5 if needed.
- Every statement is idempotent (`create ... if not exists`,
  `alter ... add column if not exists`), so re-running
  [`supabase/schema.sql`](../supabase/schema.sql) on an existing database is
  safe and applies any later additive migration (e.g. Stage 3's
  `papers.map_x` / `papers.map_y`).

## Entity relationship

```mermaid
erDiagram
    papers }o--|| topics : "topic_id (nullable until Stage 3)"
    user_interests }o--|| auth_users : "user_id"
```

## `papers`

One row per arXiv paper. Written by Stage 1 (ingest), enriched by Stage 2
(embedding) and Stage 3 (topic link + star-map coordinates).

| Column | Type | Notes |
|---|---|---|
| `id` | `text` PK | Normalised arXiv ID, version stripped |
| `title` | `text` not null | Whitespace-collapsed |
| `abstract` | `text` | Whitespace-collapsed; embedding source |
| `authors` | `text[]` | Ordered as on arXiv |
| `categories` | `text[]` | All arXiv categories of the paper |
| `primary_category` | `text` | `arxiv_primary_category` |
| `published_at` | `timestamptz` not null | First submission date (UTC) |
| `url` | `text` not null | `https://arxiv.org/abs/<id>` |
| `pdf_url` | `text` | `https://arxiv.org/pdf/<id>` |
| `embedding` | `vector(384)` | NULL until Stage 2 |
| `topic_id` | `bigint` FK → `topics` | NULL until Stage 3 (NULL = unclustered/noise) |
| `map_x` / `map_y` | `double precision` | 2-dim UMAP star-map position (Stage 3) |
| `created_at` | `timestamptz` | Row insert time |
| `updated_at` | `timestamptz` | Last upsert |

Indexes:

- **HNSW** on `embedding` (`vector_cosine_ops`) — fast k-NN for the star-map and
  for assigning new papers to topics.
- **B-tree** on `published_at` — window queries for trends and digests.
- **B-tree** on `topic_id` — per-topic star grouping.
- **GIN** on `categories` — filter by `cs.LG` etc.
- **B-tree** on `created_at` — "what landed recently" queries.

Ingest upserts `on conflict (id) do update` **without** the `embedding` column,
so re-running ingest never wipes Stage 2's work.

Stage 3 writes `topic_id`, `map_x` and `map_y` the same way: the upsert payload
re-sends only the NOT NULL columns (`title`, `published_at`, `url`) plus those
three fields, so `embedding`, `abstract`, `authors` and the rest are preserved
(PostgREST updates only the columns present in the payload).

## `topics`

One row per constellation (cluster). Written by Stage 3, scored by Stage 4.

| Column | Type | Notes |
|---|---|---|
| `id` | `bigint` identity PK | |
| `slug` | `text` unique | URL-safe, e.g. `diffusion-models` |
| `name` | `text` not null | Human label, e.g. "Diffusion Models" |
| `description` | `text` | Short LLM-written summary of the cluster |
| `centroid` | `vector(384)` | Mean embedding of member papers |
| `paper_count` | `int` | Member papers |
| `trend_score` | `double precision` | Stage 4 momentum score (higher = hotter) |
| `first_seen_at` | `timestamptz` | When the cluster first appeared |
| `last_computed_at` | `timestamptz` | Last time count/score were refreshed |
| `created_at` | `timestamptz` | |
| `parent_topic_id` | `bigint` FK → `topics.id`, nullable | Set on a sub-topic created by the second-level split; null for top-level topics |

Indexes: B-tree on `trend_score` (map ordering) and on `parent_topic_id`
(grouping sub-topics on the map), unique on `slug`.

A topic with more than `--split-threshold` papers (default 250) is re-clustered
on its own embeddings; if that finds two or more sub-clusters they become child
topics pointing at the parent, while the papers the sub-run calls noise stay on
the parent. Children carry their own centroid, keywords and `paper_count`, and
take part in the same centroid matching as any other topic, so their ids stay
stable week to week too.

## `user_interests`

Who wants what in the weekly digest. One row per user for v1.

| Column | Type | Notes |
|---|---|---|
| `id` | `bigint` identity PK | |
| `user_id` | `uuid` FK → `auth.users` | Supabase auth user |
| `interests` | `text[]` | Topic slugs / free-text areas, e.g. `{rag,agents}` |
| `keywords` | `text[]` | Extra match keywords for the digest |
| `active` | `boolean` | Inactive rows are ignored by the digest |
| `created_at` / `updated_at` | `timestamptz` | |

Unique on `user_id` — one interests row per user.

## Reserved for later stages

Nothing else is created now; these columns/tables are deliberately deferred:

- Stage 4 may add `topics.trend_history jsonb` if a simple `trend_score` proves
  insufficient (will be an additive migration).
- Stage 6 may add `digests` (sent digest archive) — additive, not required for v1.

## Useful queries

```sql
-- papers with no embedding yet (Stage 2 work queue)
select count(*) from papers where embedding is null;

-- hottest topics for the map
select slug, name, paper_count, trend_score
from topics
order by trend_score desc
limit 20;

-- this week's papers (UTC)
select id, title, url
from papers
where published_at >= date_trunc('week', now())
order by published_at desc;
```
