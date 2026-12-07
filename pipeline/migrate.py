"""Constellate — apply supabase/schema.sql to the database.

The schema file is the single source of truth for the database and is fully
idempotent, so applying it is also the migration mechanism: every additive
change (`create table if not exists`, `add column if not exists`, ...) lands by
re-running this script. No more "run these lines in the SQL editor".

Usage:
    python -m pipeline.migrate                 # apply schema.sql
    python -m pipeline.migrate --schema PATH   # apply another SQL file
    python -m pipeline.migrate --dry-run       # parse + report, connect to nothing

The whole file runs in ONE transaction: either every statement applies or the
database is left untouched. The connection string is read from SUPABASE_DB_URL
and never printed.

Safety: destructive DDL/DML (drop table, truncate, delete without where) is
rejected before anything is executed — a schema change that needs one of those
must be discussed first.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from pathlib import Path
from typing import Iterator, Sequence

from dotenv import load_dotenv

from pipeline.db import database_url, describe_database

logger = logging.getLogger("constellate.migrate")

DEFAULT_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "supabase" / "schema.sql"

_FORBIDDEN_PATTERNS = (
    (re.compile(r"\bdrop\s+table\b", re.IGNORECASE), "drop table"),
    (re.compile(r"\btruncate\b", re.IGNORECASE), "truncate"),
)
_DELETE_RE = re.compile(r"\bdelete\s+from\b", re.IGNORECASE)
_WHERE_RE = re.compile(r"\bwhere\b", re.IGNORECASE)


def iter_statements(sql: str) -> Iterator[str]:
    """Split a SQL script into statements, respecting quotes and $$ bodies.

    A naive `sql.split(";")` breaks on `begin ... end;` inside a plpgsql
    dollar-quoted function body and on semicolons inside strings. This scanner
    tracks single-quoted strings, dollar-quotes ($tag$ ... $tag$) and both
    comment styles, and yields one statement per top-level semicolon.
    """
    buffer: list[str] = []
    index = 0
    length = len(sql)
    quote_tag: str | None = None       # open dollar-quote tag, e.g. "$$" or "$fn$"
    in_single = False

    while index < length:
        char = sql[index]

        if quote_tag is not None:
            if sql.startswith(quote_tag, index):
                buffer.append(quote_tag)
                index += len(quote_tag)
                quote_tag = None
                continue
            buffer.append(char)
            index += 1
            continue

        if in_single:
            buffer.append(char)
            if char == "'":
                # '' is an escaped quote inside a string, not the end.
                if index + 1 < length and sql[index + 1] == "'":
                    buffer.append("'")
                    index += 2
                    continue
                in_single = False
            index += 1
            continue

        # Line comment: skip to end of line (kept for the statement log).
        if sql.startswith("--", index):
            end = sql.find("\n", index)
            end = length if end == -1 else end
            buffer.append(sql[index:end])
            index = end
            continue

        # Block comment.
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            end = length if end == -1 else end + 2
            buffer.append(sql[index:end])
            index = end
            continue

        if char == "'":
            in_single = True
            buffer.append(char)
            index += 1
            continue

        if char == "$":
            match = re.match(r"\$[A-Za-z_]*\$", sql[index:])
            if match:
                quote_tag = match.group(0)
                buffer.append(quote_tag)
                index += len(quote_tag)
                continue

        if char == ";":
            statement = _strip_comments("".join(buffer)).strip()
            if statement:
                yield statement
            buffer = []
            index += 1
            continue

        buffer.append(char)
        index += 1

    trailing = _strip_comments("".join(buffer)).strip()
    if trailing:
        yield trailing


def _strip_comments(statement: str) -> str:
    """Remove `--` and `/* */` comments from a statement for inspection."""
    without_block = re.sub(r"/\*.*?\*/", " ", statement, flags=re.DOTALL)
    return "\n".join(
        line.split("--", 1)[0] for line in without_block.splitlines()
    )


def assert_safe(statement: str) -> None:
    """Reject destructive statements: they need a human decision first."""
    for pattern, label in _FORBIDDEN_PATTERNS:
        if pattern.search(statement):
            raise ValueError(f"refusing destructive statement ({label}): {statement[:120]}")
    if _DELETE_RE.search(statement) and not _WHERE_RE.search(statement):
        raise ValueError(
            f"refusing an unconditional delete: {statement[:120]}"
        )


def apply_sql(conn, sql: str) -> list[str]:
    """Execute every statement of `sql` in one transaction through `conn`.

    Accepts any object with psycopg's `execute`/`commit`/`rollback` surface
    (tests pass a fake). Returns the statements that were applied.
    """
    statements = list(iter_statements(sql))
    for statement in statements:
        assert_safe(statement)

    try:
        for statement in statements:
            summary = " ".join(statement.split())[:100]
            logger.info("applying: %s", summary)
            conn.execute(statement)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return statements


def run(schema_path: Path = DEFAULT_SCHEMA_PATH, *, dry_run: bool = False) -> int:
    """Apply the schema file. Returns a process exit code."""
    if not schema_path.is_file():
        logger.error("schema file not found: %s", schema_path)
        return 1
    sql = schema_path.read_text(encoding="utf-8")
    statements = list(iter_statements(sql))
    for statement in statements:
        try:
            assert_safe(statement)
        except ValueError as exc:
            logger.error("%s", exc)
            return 1
    if not statements:
        logger.error("schema file is empty: %s", schema_path)
        return 1

    logger.info(
        "%s: %d statements", schema_path.name, len(statements)
    )
    if dry_run:
        logger.info("dry run — parsed and safety-checked, no connection opened")
        return 0

    try:
        url = database_url()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

    logger.info("connecting to %s", describe_database(url))
    try:
        from pipeline.db import connect

        with connect(url) as conn:
            applied = apply_sql(conn, sql)
    except Exception:
        logger.exception("migration failed — the transaction was rolled back")
        return 1

    logger.info("migration applied: %d statements in one transaction", len(applied))
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="constellate-migrate",
        description="Apply supabase/schema.sql to the Supabase database.",
    )
    parser.add_argument(
        "--schema",
        default=str(DEFAULT_SCHEMA_PATH),
        metavar="PATH",
        help=f"SQL file to apply (default: {DEFAULT_SCHEMA_PATH.name})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="parse and safety-check the file without connecting",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    load_dotenv()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return run(Path(args.schema), dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
