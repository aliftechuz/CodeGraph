"""Shared fixtures for CodeGraph pg tests.

Uses testcontainers to spin up a disposable PostgreSQL per test module.
"""

from __future__ import annotations

import pytest_asyncio
from testcontainers.postgres import PostgresContainer

from code_graph.pg_store import PgStore


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def pg_store():
    """Fresh Postgres container + PgStore, torn down at module end."""
    # Use pgvector image so pg_trgm + vector are available out of the box.
    container = PostgresContainer(
        image="pgvector/pgvector:pg16",
        username="test",
        password="test",
        dbname="test",
    )
    container.start()
    try:
        dsn = container.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        store = PgStore(dsn=dsn)
        await store.connect()
        try:
            yield store
        finally:
            await store.close()
    finally:
        container.stop()
