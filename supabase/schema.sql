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
-- Row Level Security — enabled on every table.
-- The pipeline writes with the service_role key, which bypasses RLS.
-- No policies are defined yet: anon/authenticated have no access until the
-- star-map (Stage 5) decides whether to use a read-only policy or server-side
-- fetching. Add policies here when that stage lands.
-- ----------------------------------------------------------------------------
alter table papers enable row level security;
alter table topics enable row level security;
alter table topic_weekly enable row level security;
alter table user_interests enable row level security;

-- ----------------------------------------------------------------------------
-- Grants — the pipeline connects as service_role, which bypasses RLS but still
-- needs table privileges (Supabase's default privileges do not always apply to
-- tables created from the SQL editor). Idempotent.
-- No grants for anon/authenticated yet: RLS has no policies, so they get no
-- access. Stage 5 decides read access for the star-map.
-- ----------------------------------------------------------------------------
grant usage on schema public to service_role;
grant select, insert, update, delete on all tables in schema public to service_role;
grant usage, select on all sequences in schema public to service_role;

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
