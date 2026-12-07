"""Tests for pipeline/migrate.py — no database, no network."""

from __future__ import annotations

import pytest

from pipeline import migrate


class FakeConnection:
    """Records executed statements; can fail on a given statement index."""

    def __init__(self, fail_on: int | None = None) -> None:
        self.executed: list[str] = []
        self.committed = False
        self.rolled_back = False
        self.fail_on = fail_on

    def execute(self, statement: str) -> None:
        if self.fail_on is not None and len(self.executed) == self.fail_on:
            raise RuntimeError("boom")
        self.executed.append(statement)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


def test_iter_statements_splits_plain_statements() -> None:
    sql = "create table a (id int); create index b on a (id);"
    assert list(migrate.iter_statements(sql)) == [
        "create table a (id int)",
        "create index b on a (id)",
    ]


def test_iter_statements_keeps_dollar_quoted_function_whole() -> None:
    sql = """
    create or replace function f() returns trigger as $$
    begin
      new.updated_at = now();
      return new;
    end;
    $$ language plpgsql;
    create trigger t before update on x for each row execute function f();
    """
    statements = list(migrate.iter_statements(sql))
    assert len(statements) == 2
    assert "return new;" in statements[0]
    assert statements[1].startswith("create trigger")


def test_iter_statements_ignores_semicolons_inside_strings() -> None:
    sql = "insert into t (v) values ('a;b'); select 1;"
    statements = list(migrate.iter_statements(sql))
    assert len(statements) == 2
    assert "'a;b'" in statements[0]


def test_iter_statements_drops_comment_only_trailing_text() -> None:
    assert list(migrate.iter_statements("-- just a comment\n")) == []


def test_assert_safe_allows_additive_ddl() -> None:
    migrate.assert_safe("alter table topics add column if not exists x int")
    migrate.assert_safe("create table if not exists t (id int)")
    migrate.assert_safe("drop trigger if exists t on papers")


def test_assert_safe_rejects_destructive_statements() -> None:
    with pytest.raises(ValueError, match="drop table"):
        migrate.assert_safe("drop table topics")
    with pytest.raises(ValueError, match="truncate"):
        migrate.assert_safe("truncate topic_weekly")
    with pytest.raises(ValueError, match="unconditional delete"):
        migrate.assert_safe("delete from topic_weekly")
    # A delete WITH a where clause is fine (used by trends cleanup).
    migrate.assert_safe("delete from topic_weekly where week_start < '2026-01-01'")


def test_apply_sql_executes_in_order_and_commits() -> None:
    conn = FakeConnection()
    statements = migrate.apply_sql(conn, "select 1; select 2;")
    assert statements == ["select 1", "select 2"]
    assert conn.executed == ["select 1", "select 2"]
    assert conn.committed is True
    assert conn.rolled_back is False


def test_apply_sql_rolls_back_on_failure() -> None:
    conn = FakeConnection(fail_on=1)
    with pytest.raises(RuntimeError, match="boom"):
        migrate.apply_sql(conn, "select 1; select 2;")
    assert conn.committed is False
    assert conn.rolled_back is True


def test_apply_sql_refuses_before_executing_anything() -> None:
    conn = FakeConnection()
    with pytest.raises(ValueError):
        migrate.apply_sql(conn, "select 1; drop table papers;")
    assert conn.executed == []


def test_run_dry_run_parses_without_connecting(tmp_path, monkeypatch) -> None:
    schema = tmp_path / "schema.sql"
    schema.write_text("create table if not exists t (id int);", encoding="utf-8")
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    assert migrate.run(schema, dry_run=True) == 0


def test_run_rejects_destructive_schema(tmp_path) -> None:
    schema = tmp_path / "schema.sql"
    schema.write_text("drop table papers;", encoding="utf-8")
    assert migrate.run(schema, dry_run=True) == 1


def test_run_without_db_url_fails_clearly(tmp_path, monkeypatch, caplog) -> None:
    schema = tmp_path / "schema.sql"
    schema.write_text("select 1;", encoding="utf-8")
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    assert migrate.run(schema) == 1
    assert "SUPABASE_DB_URL is not set" in caplog.text


def test_repo_schema_parses_and_is_safe() -> None:
    """The real schema.sql must split cleanly and contain no destructive SQL."""
    sql = migrate.DEFAULT_SCHEMA_PATH.read_text(encoding="utf-8")
    statements = list(migrate.iter_statements(sql))
    assert len(statements) > 10
    for statement in statements:
        migrate.assert_safe(statement)
    joined = "\n".join(statements)
    for expected in (
        "create table if not exists topic_weekly",
        "alter table topics add column if not exists keywords",
        "alter table topics add column if not exists trend_label",
        "alter table topic_weekly enable row level security",
    ):
        assert expected in joined


def test_describe_database_hides_credentials() -> None:
    url = "postgresql://postgres.abc:secret@aws-0-eu.pooler.supabase.com:5432/postgres"
    described = migrate.describe_database(url)
    assert "secret" not in described
    assert "aws-0-eu.pooler.supabase.com" in described
