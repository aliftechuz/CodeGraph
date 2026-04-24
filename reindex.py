"""Re-index all previously indexed repositories (incremental)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys

from code_graph.indexer import Indexer
from code_graph.pg_store import PgStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("code_graph.reindex")

PG_DSN = os.getenv(
    "CODEGRAPH_PG_DSN",
    "postgresql://codegraph:codegraph@localhost:5432/codegraph",
)


async def reindex_all(resolve_types: bool = False):
    store = PgStore(dsn=PG_DSN)
    await store.connect()

    try:
        # Get all indexed repos and their filesystem paths from Postgres.
        repos = await store.query(
            """
            SELECT name,
                   props->>'url' AS path
            FROM nodes
            WHERE label = 'Repository'
            """
        )

        if not repos:
            log.info("No repositories indexed yet. Nothing to re-index.")
            return

        indexer = Indexer(store)
        for repo in repos:
            name = repo["name"]
            path = repo["path"]

            if not path or not os.path.isdir(path):
                log.warning("Skipping %s — path not found: %s", name, path)
                continue

            log.info("Re-indexing %s (%s)%s", name, path,
                     " [resolver]" if resolve_types else "")
            stats = await indexer.index_repository(
                path, repo_name=name, incremental=True, resolve_types=resolve_types,
            )
            log.info("  %s: %d indexed, %d skipped, %d errors",
                     name, stats["indexed"], stats["skipped"], stats["errors"])

        log.info("Re-index complete.")
    finally:
        await store.close()


if __name__ == "__main__":
    resolve_types = "--resolve-types" in sys.argv
    asyncio.run(reindex_all(resolve_types=resolve_types))
