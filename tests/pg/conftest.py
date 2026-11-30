"""PostgreSQL integration harness.

SAFETY: runs only when IGEN_PG_TEST_URL is set, and refuses anything except
host 127.0.0.1 and database `igen_pgtest` (the isolated test database). It never reads
`.env`/application settings for the connection, refuses the dev database name and port 55433,
builds the schema with Alembic (not create_all) and truncates only inside `igen_pgtest`.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[2]
ALLOWED_HOST = "127.0.0.1"
ALLOWED_DATABASE = "igen_pgtest"
FORBIDDEN_PORTS = {55433}


def validate_test_url(raw: str) -> str:
    url = make_url(raw)
    if url.drivername != "postgresql+asyncpg":
        raise RuntimeError("IGEN_PG_TEST_URL must use postgresql+asyncpg")
    if url.host != ALLOWED_HOST:
        raise RuntimeError(f"Refusing PostgreSQL test host {url.host!r}; only {ALLOWED_HOST}")
    if url.database != ALLOWED_DATABASE:
        raise RuntimeError(f"Refusing database {url.database!r}; only {ALLOWED_DATABASE}")
    if url.port in FORBIDDEN_PORTS:
        raise RuntimeError(f"Refusing port {url.port}: that is the development database")
    return raw


@pytest.fixture(scope="session")
def pg_url() -> str:
    raw = os.environ.get("IGEN_PG_TEST_URL")
    if not raw:
        pytest.skip("IGEN_PG_TEST_URL not set; PostgreSQL integration tests skipped")
    url = validate_test_url(raw)
    env = {**os.environ, "DATABASE_URL": url, "READER_SESSION_SECRET": "x" * 40}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, capture_output=True, text=True
    )
    if result.returncode != 0:
        raise RuntimeError(f"alembic upgrade failed on test database:\n{result.stderr[-2000:]}")
    return url


@pytest_asyncio.fixture
async def pg_factory(pg_url):
    engine = create_async_engine(pg_url)
    async with engine.begin() as connection:
        assert (await connection.scalar(text("SELECT current_database()"))) == ALLOWED_DATABASE
        tables = (
            await connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename <> 'alembic_version'")
            )
        ).scalars().all()
        if tables:
            await connection.execute(text("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE"))
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()
