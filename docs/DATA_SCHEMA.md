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
| `search_vector` | `tsvector` generated | `to_tsvector('english', title || abstract)`, kept in sync by Postgres (Stage 5) |
| `created_at` | `timestamptz` | Row insert time |
| `updated_at` | `timestamptz` | Last upsert |

Indexes:

- **HNSW** on `embedding` (`vector_cosine_ops`) — fast k-NN for the star-map and
  for assigning new papers to topics.
- **B-tree** on `published_at` — window queries for trends and digests.
- **B-tree** on `topic_id` — per-topic star grouping.
- **GIN** on `categories` — filter by `cs.LG` etc.
- **GIN** on `search_vector` — ranked full-text search for the star-map.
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
| `name` | `text` not null | Short name: the LLM name once Stage 4 has run, otherwise the keyword label |
| `description` | `text` | One-sentence LLM description of the cluster |
| `keywords` | `text[]` | The c-TF-IDF keyword label the name was derived from (never overwritten by naming) |
| `keywords_hash` | `text` | SHA-256 of `keywords`; lets naming skip unchanged topics |
| `name_source` | `text` not null | `llm` or `keywords` — cluster never overwrites an LLM name |
| `centroid` | `vector(384)` | Mean embedding of member papers |
| `paper_count` | `int` | Member papers |
| `trend_score` | `double precision` nullable | Stage 4 momentum score; NULL for a topic below `MIN_TREND_PAPERS` (see below) |
| `trend_label` | `text` | `rising`, `stable`, `fading` or `too small` (Stage 4) |
| `first_seen_at` | `timestamptz` | When the cluster first appeared |
| `last_computed_at` | `timestamptz` | Last time count/score were refreshed |
| `created_at` | `timestamptz` | |
| `parent_topic_id` | `bigint` FK → `topics.id`, nullable | Set on a sub-topic created by the second-level split; null for top-level topics |

Indexes: B-tree on `trend_score` (map ordering) and on `parent_topic_id`
(grouping sub-topics on the map), unique on `slug`.

### Trend score (Stage 4)

`pipeline/trends.py` buckets every clustered paper into ISO weeks starting
Monday 00:00 UTC (`papers.published_at`), then compares the latest **complete**
week with the average of the earlier complete weeks.

arXiv itself is growing, so the score uses each topic's **share of that week's
papers** rather than raw counts. Weekly totals went 2,536 → 3,287 → 3,723
(+47%) over the first three complete weeks; raw counts marked 47 topics
"rising" and only 8 "fading", which was mostly the corpus growing. Shares make
"rising" mean *growing faster than arXiv overall* (21 rising / 23 fading):

```
share(week) = topic papers that week / clustered papers that week
prior       = mean(share of the earlier complete weeks)
latest      = share in the latest complete week
score       = (latest + P) / (prior + P) - 1
P           = 5 / mean weekly clustered total
```

`P` is the same five papers' worth of smoothing as before, expressed as a share
of the average week, so a 1 → 3 paper move in a ~600-paper week is +0.33 rather
than +2.0, while a genuine 40 → 60 rise still stands out. Shares use the
clustered total (papers with a `topic_id`), so every week's shares sum to 1.
Labels: `rising` at score ≥ +0.25, `fading` at ≤ −0.25, otherwise `stable`. A
topic with fewer than **20** papers in the complete window is not scored at
all: `trend_score` is NULL and `trend_label` is `too small`.

`topic_weekly` keeps raw counts: they are what the sparklines and the topic
list show.

**Partial weeks are excluded, never treated as a drop.** The first week is
partial unless the corpus starts exactly on a Monday; the latest week is
partial when it has not fully elapsed, or when the corpus stops before that
week's Sunday (ingest lag, a break). A trailing week cut off on Wednesday would
otherwise make every topic look like it was fading.

### Naming (Stage 4)

`pipeline/naming.py` sends the keyword label, ~10 recent paper titles and (for
split children) the parent topic's name to Gemini, and stores a 2–5 word name
plus a one-sentence description. The keyword label moves to `keywords`, so a
failed call, a missing API key or invalid JSON simply leaves the keyword label
in `name`. A topic is only re-sent when it has no LLM name yet or its keywords
changed a lot (Jaccard overlap below 0.5); `keywords_hash` short-circuits
unchanged lists, so a weekly re-run does not re-call the API for every topic.

Names are unique. If a generated name is already used by another topic the
model is asked once more with that name as context; if it still clashes the
name is deterministically disambiguated (`"Medical Imaging and Reconstruction
(ct)"`). Duplicate names left by an earlier run are repaired on the next naming
run — the largest topic keeps the name and the others are renamed — and a final
pass guarantees uniqueness even when the API is unavailable.

### `topic_weekly`

Per-topic paper counts per week, written by Stage 4 for sparklines and the
star-map's trend filters.

| Column | Type | Notes |
|---|---|---|
| `topic_id` | `bigint` FK → `topics`, PK part | Deleted with its topic (`on delete cascade`) |
| `week_start` | `date`, PK part | Monday 00:00 UTC |
| `paper_count` | `int` | Papers in that topic published that week |

Primary key `(topic_id, week_start)`; index on `week_start desc`. Rows for
weeks outside the current complete window are removed on every trends run.

A topic with more than `--split-threshold` papers (default 250) is re-clustered
on its own embeddings; if that finds two or more sub-clusters they become child
topics pointing at the parent, while the papers the sub-run calls noise stay on
the parent. Children carry their own centroid, keywords and `paper_count`, and
take part in the same centroid matching as any other topic, so their ids stay
stable week to week too.

## Public read access (Stage 5)

The star-map ships the publishable (anon) key in the browser, so the anon role
is treated as untrusted. `schema.sql` gives it exactly three read surfaces:

| Object | anon access | Notes |
|---|---|---|
| `topics` | `select` | Policy `topics_public_read`, `using (true)` |
| `topic_weekly` | `select` | Policy `topic_weekly_public_read`, `using (true)` |
| `papers_public` (view) | `select` | `id, title, abstract, authors, primary_category, published_at, url, topic_id, map_x, map_y` — no `embedding`, no `search_vector` |
| `papers`, `user_interests` | none | `select` revoked; RLS on with no policy |

`revoke all` removes insert/update/delete/truncate on every table and sequence
from `anon` and `authenticated`, and `alter default privileges` keeps future
tables closed. Privileges are part of the boundary, not just RLS policies.

The view runs with its owner's rights because the owner (`postgres`) owns
`papers` and is not subject to RLS; `papers` itself is not granted to `anon`, so
the view's column list is the whole public surface. It is a view with `select`
only granted, so it cannot be written through.

### `search_papers(query text, max_results int)`

A `stable`, `security definer` SQL function (search path pinned to `public`)
that anon can execute through PostgREST (`POST /rpc/search_papers`). It joins
`papers_public` to `papers` for the `search_vector`, ranks with
`ts_rank`, and returns at most 100 rows of the public columns plus `rank`.
`websearch_to_tsquery` accepts user-style queries (`"graph neural" -survey`).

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

- Stage 6 may add `digests` (sent digest archive) — additive, not required for v1.

## Migrations

`python -m pipeline.migrate` applies `supabase/schema.sql` with `psycopg` over
`SUPABASE_DB_URL`, in a single transaction. The file is idempotent, so applying
it is also the migration: a new `add column if not exists` lands by re-running
the script. The daily and weekly workflows run it before their own steps, and
`.github/workflows/migrate.yml` applies it on demand. Destructive statements
(`drop table`, `truncate`, unconditional `delete`) are rejected by the script.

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
