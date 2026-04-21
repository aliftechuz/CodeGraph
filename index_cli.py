"""First-time CLI index: `uv run index_cli.py <path> --name <name>`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys

from code_graph.http_resolver import resolve_http_edges
from code_graph.indexer import Indexer
from code_graph.neo4j_store import Neo4jStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("code_graph.index_cli")

NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "codegraph")


async def index_one(path: str, name: str | None, incremental: bool) -> dict:
    store = Neo4jStore(uri=NEO4J_URI, user=NEO4J_USER, password=NEO4J_PASSWORD)
    await store.connect()
    try:
        indexer = Indexer(store)
        stats = await indexer.index_repository(path, repo_name=name, incremental=incremental)
        stats["http_resolver"] = await resolve_http_edges(store)
        return stats
    finally:
        await store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Index a repository into CodeGraph")
    parser.add_argument("path", help="Absolute path to repo root")
    parser.add_argument("--name", default=None, help="Repo name (defaults to directory name)")
    parser.add_argument("--no-incremental", action="store_true", help="Full reindex, no incremental skip")
    args = parser.parse_args()

    if not os.path.isdir(args.path):
        print(f"Error: directory not found: {args.path}", file=sys.stderr)
        return 2

    stats = asyncio.run(index_one(args.path, args.name, incremental=not args.no_incremental))
    print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
