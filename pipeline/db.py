"""Constellate — direct Postgres access (migrations, trends, naming).

The pipeline used to talk to Supabase only through PostgREST, which cannot run
DDL or aggregate in one round-trip. Stage 4 adds a direct connection:

    SUPABASE_DB_URL = the Supabase **Session pooler** connection string
    (Dashboard → Project Settings → Database → Connection string → Session
    pooler). URL-encode special characters in the password.

The URL is a secret: never log it, never echo it. Every log line here only
mentions the host (or nothing at all).
"""

from __future__ import annotations

import logging
import os
from urllib.parse import urlsplit

logger = logging.getLogger("constellate.db")

ENV_VAR = "SUPABASE_DB_URL"


def database_url() -> str:
    """Read SUPABASE_DB_URL from the environment, or raise a clear error.

    The value is returned verbatim to psycopg; it is never logged.
    """
    url = os.environ.get(ENV_VAR, "").strip()
    if not url:
        raise RuntimeError(
            f"{ENV_VAR} is not set. Add the Supabase Session pooler connection "
            "string to .env (and to GitHub Secrets for CI). URL-encode special "
            "characters in the password."
        )
    return url


def describe_database(url: str) -> str:
    """A safe one-line description of a connection string (host + db only)."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or "unknown-host"
        database = (parts.path or "").lstrip("/") or "unknown-db"
        port = parts.port
        return f"{host}:{port or 5432}/{database}"
    except ValueError:
        return "unparseable connection string"


def connect(url: str | None = None):
    """Open a psycopg connection to Supabase (autocommit off).

    The caller owns the connection and must close it. `autocommit` stays False
    so callers can wrap work in an explicit transaction.
    """
    import psycopg

    return psycopg.connect(url or database_url())
