-- ============================================================================
-- Constellate — Supabase schema (Stage 0)
-- ----------------------------------------------------------------------------
-- Run this file in the Supabase SQL editor (Dashboard → SQL Editor → New query).
-- Idempotent: safe to re-run. Postgres 15+ with the pgvector extension.
-- Docs: docs/DATA_SCHEMA.md
-- ============================================================================

create extension if not exists vector;

-- ----------------------------------------------------------------------------
-- topics — "constellations" (created first so papers can reference it)
-- Written by Stage 3 (cluster), scored by Stage 4 (trends).
-- ----------------------------------------------------------------------------
create table if not exists topics (
  id              bigint generated always as identity primary key,
  slug            text not null unique,
  name            text not null,
  description     text,
  centroid        vector(384),
  paper_count     integer not null default 0,
  trend_score     double precision not null default 0,
  first_seen_at   timestamptz,
  last_computed_at timestamptz,
  created_at      timestamptz not null default now()
);

create index if not exists topics_trend_score_idx on topics (trend_score desc);

-- Second-level split (Stage 3): a sub-topic created by re-clustering an
-- oversized parent points at that parent. Nullable: top-level topics have no
-- parent, and children outlive a parent that loses every paper to them.
alter table topics add column if not exists parent_topic_id bigint
  references topics(id) on delete set null;

create index if not exists topics_parent_topic_id_idx on topics (parent_topic_id);

-- Stage 4 — LLM naming + trends.
-- `name` is the short LLM name; `keywords` keeps the c-TF-IDF label it was
-- derived from (and names the topic when no LLM call happens).
-- `keywords_hash` / `name_source` make naming idempotent: only topics with no
-- LLM name yet, or with substantially changed keywords, are re-sent.
alter table topics add column if not exists keywords text[];
alter table topics add column if not exists keywords_hash text;
alter table topics add column if not exists name_source text not null default 'keywords';
alter table topics add column if not exists trend_label text;

-- A topic too small to score a trend gets a NULL score ("too small"),
-- so the Stage 0 NOT NULL default has to go. Idempotent.
alter table topics alter column trend_score drop not null;

-- ----------------------------------------------------------------------------
-- topic_weekly — per-topic paper counts per ISO week (Monday, UTC).
-- Written by Stage 4 (trends); the star-map reads it for sparklines.
-- ----------------------------------------------------------------------------
create table if not exists topic_weekly (
  topic_id    bigint not null references topics (id) on delete cascade,
  week_start  date not null,
  paper_count integer not null default 0,
  primary key (topic_id, week_start)
);

create index if not exists topic_weekly_week_start_idx
  on topic_weekly (week_start desc);

-- ----------------------------------------------------------------------------
-- papers — one row per arXiv paper.
-- Written by Stage 1 (ingest), embedding filled by Stage 2, topic by Stage 3.
-- id is the normalised arXiv ID with the version suffix stripped
-- (e.g. '2401.12345'), so revisions never create duplicate rows.
-- ----------------------------------------------------------------------------
create table if not exists papers (
  id                text primary key,
  title             text not null,
  abstract          text,
  authors           text[] not null default '{}',
  categories        text[] not null default '{}',
  primary_category  text,
  published_at      timestamptz not null,
  url               text not null,
  pdf_url           text,
  embedding         vector(384),
  topic_id          bigint references topics (id) on delete set null,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now()
);

-- Vector search (Stage 2+: star-map neighbours, topic assignment).
create index if not exists papers_embedding_hnsw_idx
  on papers using hnsw (embedding vector_cosine_ops);

-- Window queries for trends and digests.
create index if not exists papers_published_at_idx on papers (published_at desc);

-- Per-topic grouping on the map.
create index if not exists papers_topic_id_idx on papers (topic_id);

-- Filter by arXiv category ('cs.LG', ...).
create index if not exists papers_categories_idx on papers using gin (categories);

-- "What landed recently" queue checks.
create index if not exists papers_created_at_idx on papers (created_at desc);

-- ----------------------------------------------------------------------------
-- Stage 3 migration — star-map coordinates (UMAP 2-dim output).
-- add column if not exists makes this safe to re-run on an existing database.
-- NOTE: grants are table-level (see below), so new columns are automatically
-- covered by `grant ... on all tables in schema public to service_role` — no
-- re-run of the grants is required for these columns.
-- ----------------------------------------------------------------------------
alter table papers add column if not exists map_x double precision;
alter table papers add column if not exists map_y double precision;

-- ----------------------------------------------------------------------------
-- user_interests — what a user wants in the weekly digest (Stage 6).
-- One row per user in v1.
-- ----------------------------------------------------------------------------
create table if not exists user_interests (
  id          bigint generated always as identity primary key,
  user_id     uuid not null references auth.users (id) on delete cascade,
  interests   text[] not null default '{}',
  keywords    text[] not null default '{}',
  active      boolean not null default true,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  constraint user_interests_user_id_key unique (user_id)
);

-- ----------------------------------------------------------------------------
-- Full-text search (Stage 5): the star-map search box.
-- A stored generated column keeps the tsvector in sync with title/abstract.
-- to_tsvector(regconfig, text) is immutable, so it is allowed in a generated
-- column. The GIN index makes search_papers() a index scan, not a table scan.
-- ----------------------------------------------------------------------------
alter table papers add column if not exists search_vector tsvector
  generated always as (
    to_tsvector(
      'english',
      coalesce(title, '') || ' ' || coalesce(abstract, '')
    )
  ) stored;

create index if not exists papers_search_vector_idx
  on papers using gin (search_vector);

-- ----------------------------------------------------------------------------
-- Row Level Security — enabled on every table.
-- The pipeline writes with the service_role key, which bypasses RLS.
-- Stage 5 gives the public (anon) role read-only access to exactly three
-- things: `topics`, `topic_weekly` and the `papers_public` view. Everything
-- else — `papers` (embeddings), `user_interests` — stays closed.
-- ----------------------------------------------------------------------------
alter table papers enable row level security;
alter table topics enable row level security;
alter table topic_weekly enable row level security;
alter table user_interests enable row level security;

-- ----------------------------------------------------------------------------
-- Grants — the pipeline connects as service_role, which bypasses RLS but still
-- needs table privileges (Supabase's default privileges do not always apply to
-- tables created from the SQL editor). Idempotent.
-- ----------------------------------------------------------------------------
grant usage on schema public to service_role;
grant select, insert, update, delete on all tables in schema public to service_role;
grant usage, select on all sequences in schema public to service_role;

-- ----------------------------------------------------------------------------
-- Stage 5 — public read access for the star-map.
-- The web app ships a publishable (anon) key in the browser, so this role is
-- untrusted: read-only, and only over data that is safe to publish.
-- Every statement is idempotent (revoke/grant/create or replace/drop policy).
-- ----------------------------------------------------------------------------
grant usage on schema public to anon, authenticated;

-- anon/authenticated may never write, anywhere. Supabase's default privileges
-- grant broad table access to these roles and rely on RLS; privileges are
-- revoked explicitly so the grant is the boundary too, not just the policy.
revoke all on all tables in schema public from anon, authenticated;
revoke all on all sequences in schema public from anon, authenticated;
revoke select on papers from anon, authenticated;
revoke select on user_interests from anon, authenticated;

-- Future tables start closed as well (the pipeline's own role is unaffected).
alter default privileges in schema public
  revoke all on tables from anon, authenticated;

-- The only readable tables.
grant select on topics to anon, authenticated;
grant select on topic_weekly to anon, authenticated;

drop policy if exists topics_public_read on topics;
create policy topics_public_read on topics
  for select to anon, authenticated using (true);

drop policy if exists topic_weekly_public_read on topic_weekly;
create policy topic_weekly_public_read on topic_weekly
  for select to anon, authenticated using (true);

-- The star-map's paper feed: every column it needs, none of the embeddings.
-- The view runs with its owner's rights (the table owner is not subject to RLS
-- unless FORCE ROW LEVEL SECURITY is set) and `papers` itself is NOT granted
-- to anon, so the column list here is the whole public surface. It is a view,
-- and only SELECT is granted on it, so it cannot be written through.
create or replace view papers_public as
select
  id,
  title,
  abstract,
  authors,
  primary_category,
  published_at,
  url,
  topic_id,
  map_x,
  map_y
from papers;

comment on view papers_public is
  'Public read-only projection of papers for the Constellate star-map (no embeddings).';

revoke all on papers_public from anon, authenticated;
grant select on papers_public to anon, authenticated;

-- Ranked full-text search used by the search box. SECURITY DEFINER so it can
-- read `papers.search_vector` (not granted to anon), but it only ever returns
-- the papers_public columns plus a rank. `search_path` is pinned to public so
-- the definer rights cannot be redirected to another schema.
create or replace function search_papers(query text, max_results integer default 20)
returns table (
  id                text,
  title             text,
  abstract          text,
  authors           text[],
  primary_category  text,
  published_at      timestamptz,
  url               text,
  topic_id          bigint,
  map_x             double precision,
  map_y             double precision,
  rank              real
)
language sql
stable
security definer
set search_path = public, pg_temp
as $$
  with q as (select websearch_to_tsquery('english', query) as tsq)
  select
    pp.id,
    pp.title,
    pp.abstract,
    pp.authors,
    pp.primary_category,
    pp.published_at,
    pp.url,
    pp.topic_id,
    pp.map_x,
    pp.map_y,
    ts_rank(p.search_vector, q.tsq) as rank
  from papers_public pp
  join papers p on p.id = pp.id
  cross join q
  where p.search_vector @@ q.tsq
  order by rank desc, pp.published_at desc
  limit least(greatest(coalesce(max_results, 20), 1), 100)
$$;

comment on function search_papers(text, integer) is
  'Ranked full-text search over papers_public; returns at most 100 rows.';

revoke all on function search_papers(text, integer) from public;
grant execute on function search_papers(text, integer) to anon, authenticated;

-- Keep updated_at honest on manual edits (ingest sets it explicitly).
create or replace function set_updated_at() returns trigger as $$
begin
  new.updated_at = now();
  return new;
end;
$$ language plpgsql;

drop trigger if exists papers_set_updated_at on papers;
create trigger papers_set_updated_at
  before update on papers
  for each row execute function set_updated_at();

drop trigger if exists user_interests_set_updated_at on user_interests;
create trigger user_interests_set_updated_at
  before update on user_interests
  for each row execute function set_updated_at();
