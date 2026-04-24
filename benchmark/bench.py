"""Neo4j vs Postgres bench for CodeGraph.

Linear script — read top to bottom:
    1. Parse one repo via code_graph.parser → in-memory nodes/edges lists.
    2. Load into Postgres (COPY).
    3. Load into Neo4j (UNWIND MERGE with :Node super-label + fqn index).
    4. Run 4 domain queries × 100 iterations on each backend.
    5. Print a comparison table + dump raw numbers to results.json.

Run:
    docker compose -f benchmark/docker-compose.yml up -d
    uv run benchmark/bench.py /path/to/service-application

Deps (add to pyproject.toml):
    asyncpg, neo4j, tree-sitter, tree-sitter-language-pack
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

# Make `code_graph` importable when running as `uv run benchmark/bench.py ...`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from code_graph.indexer import Indexer  # noqa: E402
from code_graph.languages import EXTENSION_TO_LANGUAGE, SKIP_DIRS  # noqa: E402
from code_graph.parser import detect_language, parse_file  # noqa: E402
from code_graph.schema import CodeNode, CodeRelationship  # noqa: E402

# ── Config ───────────────────────────────────────────────────────────────────
PG_DSN = "postgresql://bench:bench@localhost:15432/bench"
NEO4J_URI = "bolt://localhost:17687"
NEO4J_AUTH = ("neo4j", "bench")

WARMUP_RUNS = 3
MEASURE_RUNS = 100

# ── 4 domain queries — paired SQL / Cypher ───────────────────────────────────
# Keep queries simple and comparable. No fancy CTEs unless necessary.
QUERIES = {
    "Q1_cross_repo_calls": {
        "desc": "Functions calling anything (proxy for cross-repo edges)",
        "sql": """
            SELECT n.repo, COUNT(*) AS call_count
            FROM nodes n
            JOIN edges e ON e.from_fqn = n.fqn
            WHERE e.rel_type = 'CALLS' AND n.label = 'Function'
            GROUP BY n.repo
            ORDER BY call_count DESC
            LIMIT 50;
        """,
        "cypher": """
            MATCH (f:Function)-[:CALLS]->()
            RETURN f.repo AS repo, count(*) AS call_count
            ORDER BY call_count DESC
            LIMIT 50
        """,
    },
    "Q2_aggregation_endpoints": {
        "desc": "Endpoints grouped by HTTP method (aggregation + filter)",
        "sql": """
            SELECT props->>'http_method' AS method, COUNT(*) AS cnt
            FROM nodes
            WHERE label = 'Endpoint'
            GROUP BY props->>'http_method'
            ORDER BY cnt DESC;
        """,
        "cypher": """
            MATCH (ep:Endpoint)
            RETURN ep.http_method AS method, count(*) AS cnt
            ORDER BY cnt DESC
        """,
    },
    "Q3_path_5_hops": {
        "desc": "Path of CALLS edges up to 5 hops from any Endpoint — Neo4j's sweet spot",
        "sql": """
            WITH RECURSIVE chain AS (
                SELECT from_fqn, to_fqn, 1 AS depth
                FROM edges WHERE rel_type = 'CALLS'
                UNION ALL
                SELECT c.from_fqn, e.to_fqn, c.depth + 1
                FROM chain c
                JOIN edges e ON e.from_fqn = c.to_fqn AND e.rel_type = 'CALLS'
                WHERE c.depth < 5
            )
            SELECT from_fqn, COUNT(DISTINCT to_fqn) AS reachable
            FROM chain
            GROUP BY from_fqn
            ORDER BY reachable DESC
            LIMIT 20;
        """,
        "cypher": """
            MATCH (f:Function)-[:CALLS*1..5]->(g)
            RETURN f.fqn AS from_fqn, count(DISTINCT g) AS reachable
            ORDER BY reachable DESC
            LIMIT 20
        """,
    },
    "Q4_fuzzy_search_by_name": {
        "desc": "Fuzzy name search — common dev navigation query",
        "sql": """
            SELECT fqn, name, label, file_path
            FROM nodes
            WHERE name ILIKE '%Client%'
            LIMIT 100;
        """,
        "cypher": """
            MATCH (n) WHERE n.name CONTAINS 'Client'
            RETURN n.fqn AS fqn, n.name AS name, labels(n) AS label, n.file_path AS file_path
            LIMIT 100
        """,
    },
}


# ── Phase 1 — Parse repo ─────────────────────────────────────────────────────


def parse_repo(repo_path: Path) -> tuple[list[CodeNode], list[CodeRelationship]]:
    """Walk repo, parse every supported source file, collect nodes/edges in memory."""
    repo = repo_path.name
    nodes: list[CodeNode] = [
        CodeNode(fqn=f"repo::{repo}", name=repo, label="Repository", repo=repo)
    ]
    edges: list[CodeRelationship] = []

    files_parsed = 0
    files_skipped = 0

    for fpath in _walk(repo_path):
        if detect_language(str(fpath)) is None:
            files_skipped += 1
            continue
        try:
            src = fpath.read_bytes()
        except OSError:
            files_skipped += 1
            continue
        result = parse_file(str(fpath), repo, src)
        if result is None:
            files_skipped += 1
            continue
        rel_path = str(fpath.relative_to(repo_path))
        for n in result.nodes:
            if n.file_path == str(fpath):
                n.file_path = rel_path
        for e in result.relationships:
            if str(fpath) in e.from_fqn:
                e.from_fqn = e.from_fqn.replace(str(fpath), rel_path)
            if str(fpath) in e.to_fqn:
                e.to_fqn = e.to_fqn.replace(str(fpath), rel_path)
        nodes.extend(result.nodes)
        edges.extend(result.relationships)
        files_parsed += 1

    print(f"[parse] files: {files_parsed} parsed, {files_skipped} skipped")
    print(f"[parse] nodes: {len(nodes)}, edges: {len(edges)}")
    return nodes, edges


def _walk(root: Path):
    import os

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            if Path(fname).suffix.lower() in EXTENSION_TO_LANGUAGE:
                yield Path(dirpath) / fname


# ── Phase 2 — Postgres load ──────────────────────────────────────────────────

PG_SCHEMA = """
CREATE EXTENSION IF NOT EXISTS pg_trgm;

DROP TABLE IF EXISTS edges;
DROP TABLE IF EXISTS nodes;

CREATE TABLE nodes (
    fqn        TEXT PRIMARY KEY,
    label      TEXT NOT NULL,
    name       TEXT NOT NULL,
    repo       TEXT,
    file_path  TEXT,
    start_line INT,
    end_line   INT,
    language   TEXT,
    props      JSONB NOT NULL DEFAULT '{}'
);

CREATE INDEX idx_nodes_label_repo ON nodes(label, repo);
CREATE INDEX idx_nodes_name_trgm  ON nodes USING gin(name gin_trgm_ops);
CREATE INDEX idx_nodes_props      ON nodes USING gin(props);

CREATE TABLE edges (
    from_fqn  TEXT NOT NULL,
    to_fqn    TEXT NOT NULL,
    rel_type  TEXT NOT NULL,
    props     JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (from_fqn, to_fqn, rel_type)
);

CREATE INDEX idx_edges_to_type   ON edges(to_fqn, rel_type);
CREATE INDEX idx_edges_from_type ON edges(from_fqn, rel_type);
"""


async def load_postgres(nodes: list[CodeNode], edges: list[CodeRelationship]) -> float:
    import asyncpg

    conn = await asyncpg.connect(PG_DSN)
    try:
        t0 = time.monotonic()
        await conn.execute(PG_SCHEMA)

        # Deduplicate by primary key — parser may emit duplicates across files.
        seen_nodes: dict[str, CodeNode] = {}
        for n in nodes:
            seen_nodes[n.fqn] = n
        node_rows = [
            (
                n.fqn,
                n.label,
                n.name,
                n.repo,
                n.file_path,
                n.start_line,
                n.end_line,
                n.language,
                json.dumps(n.properties),
            )
            for n in seen_nodes.values()
        ]
        await conn.copy_records_to_table(
            "nodes",
            records=node_rows,
            columns=[
                "fqn",
                "label",
                "name",
                "repo",
                "file_path",
                "start_line",
                "end_line",
                "language",
                "props",
            ],
        )

        seen_edges: dict[tuple[str, str, str], CodeRelationship] = {}
        for e in edges:
            seen_edges[(e.from_fqn, e.to_fqn, e.rel_type)] = e
        edge_rows = [
            (e.from_fqn, e.to_fqn, e.rel_type, json.dumps(e.properties))
            for e in seen_edges.values()
        ]
        await conn.copy_records_to_table(
            "edges",
            records=edge_rows,
            columns=["from_fqn", "to_fqn", "rel_type", "props"],
        )

        await conn.execute("ANALYZE nodes; ANALYZE edges;")
        elapsed = time.monotonic() - t0
        print(f"[pg] loaded {len(node_rows)} nodes, {len(edge_rows)} edges in {elapsed:.2f}s")
        return elapsed
    finally:
        await conn.close()


# ── Phase 3 — Neo4j load ─────────────────────────────────────────────────────


async def load_neo4j(nodes: list[CodeNode], edges: list[CodeRelationship]) -> float:
    from neo4j import AsyncGraphDatabase

    driver = AsyncGraphDatabase.driver(NEO4J_URI, auth=NEO4J_AUTH)
    try:
        t0 = time.monotonic()
        async with driver.session() as s:
            await s.run("MATCH (n) DETACH DELETE n")
            await s.run("CREATE INDEX node_fqn IF NOT EXISTS FOR (n:Node) ON (n.fqn)")

            # Nodes — :Node super-label + per-type label via SET.
            by_label: dict[str, list[dict]] = {}
            for n in nodes:
                by_label.setdefault(n.label, []).append(n.to_dict())
            for label, items in by_label.items():
                await s.run(
                    f"""
                    UNWIND $items AS item
                    MERGE (n:Node {{fqn: item.fqn}})
                    SET n:{label}, n += item
                    """,
                    items=items,
                )

            # Edges — MERGE on :Node so index is used.
            by_type: dict[str, list[dict]] = {}
            for e in edges:
                by_type.setdefault(e.rel_type, []).append(e.to_dict())
            for rel_type, items in by_type.items():
                await s.run(
                    f"""
                    UNWIND $items AS item
                    MERGE (a:Node {{fqn: item.from_fqn}})
                    MERGE (b:Node {{fqn: item.to_fqn}})
                    MERGE (a)-[r:{rel_type}]->(b)
                    SET r += item
                    """,
                    items=items,
                )
        elapsed = time.monotonic() - t0
        print(f"[neo4j] loaded {len(nodes)} nodes, {len(edges)} edges in {elapsed:.2f}s")
        return elapsed
    finally:
        await driver.close()


# ── Phase 4 — Run queries ────────────────────────────────────────────────────


async def bench_pg() -> dict[str, dict[str, float]]:
    import asyncpg

    conn = await asyncpg.connect(PG_DSN)
    results: dict[str, dict[str, float]] = {}
    try:
        for qid, q in QUERIES.items():
            sql = q["sql"]
            # Warmup
            for _ in range(WARMUP_RUNS):
                await conn.fetch(sql)
            # Measure
            samples = []
            for _ in range(MEASURE_RUNS):
                t = time.monotonic()
                await conn.fetch(sql)
                samples.append((time.monotonic() - t) * 1000)
            results[qid] = _stats(samples)
    finally:
        await conn.close()
    return results


async def bench_neo4j() -> dict[str, dict[str, float]]:
    from neo4j import AsyncGraphDatabase

    driver = AsyncGraphDatabase.driver(NEO4J_URI, auth=NEO4J_AUTH)
    results: dict[str, dict[str, float]] = {}
    try:
        async with driver.session() as s:
            for qid, q in QUERIES.items():
                cypher = q["cypher"]
                for _ in range(WARMUP_RUNS):
                    r = await s.run(cypher)
                    await r.consume()
                samples = []
                for _ in range(MEASURE_RUNS):
                    t = time.monotonic()
                    r = await s.run(cypher)
                    await r.consume()
                    samples.append((time.monotonic() - t) * 1000)
                results[qid] = _stats(samples)
    finally:
        await driver.close()
    return results


def _stats(samples: list[float]) -> dict[str, float]:
    samples.sort()
    return {
        "p50_ms": round(statistics.median(samples), 2),
        "p95_ms": round(samples[int(len(samples) * 0.95)], 2),
        "p99_ms": round(samples[int(len(samples) * 0.99)], 2),
        "min_ms": round(min(samples), 2),
        "max_ms": round(max(samples), 2),
    }


# ── Main ─────────────────────────────────────────────────────────────────────


async def main(repo_path: Path, skip_load: bool):
    if not skip_load:
        nodes, edges = parse_repo(repo_path)
        t_pg_load = await load_postgres(nodes, edges)
        t_n4j_load = await load_neo4j(nodes, edges)
    else:
        nodes = edges = None  # type: ignore
        t_pg_load = t_n4j_load = None

    print("\n[bench] running queries (warmup=%d, measure=%d)..." % (WARMUP_RUNS, MEASURE_RUNS))
    pg_results = await bench_pg()
    n4j_results = await bench_neo4j()

    # Print comparison
    print("\n" + "=" * 80)
    print(f"{'Query':<28} {'Postgres p50/p95':<22} {'Neo4j p50/p95':<22} {'Winner':<10}")
    print("=" * 80)
    for qid in QUERIES:
        pg = pg_results[qid]
        n4j = n4j_results[qid]
        winner = "pg" if pg["p95_ms"] < n4j["p95_ms"] else "neo4j"
        pg_str = f"{pg['p50_ms']:.1f} / {pg['p95_ms']:.1f} ms"
        n4j_str = f"{n4j['p50_ms']:.1f} / {n4j['p95_ms']:.1f} ms"
        print(f"{qid:<28} {pg_str:<22} {n4j_str:<22} {winner:<10}")
    print("=" * 80)
    if t_pg_load and t_n4j_load:
        print(f"Load time — Postgres: {t_pg_load:.2f}s | Neo4j: {t_n4j_load:.2f}s")

    out = Path(__file__).parent / "results.json"
    out.write_text(
        json.dumps(
            {
                "repo": str(repo_path),
                "load_seconds": {"postgres": t_pg_load, "neo4j": t_n4j_load},
                "queries": {
                    qid: {"postgres": pg_results[qid], "neo4j": n4j_results[qid]}
                    for qid in QUERIES
                },
            },
            indent=2,
        )
    )
    print(f"\nraw results → {out}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("repo_path", type=Path, help="Path to the repository to parse")
    p.add_argument("--skip-load", action="store_true", help="Skip parse+load, only run queries")
    args = p.parse_args()

    if not args.repo_path.is_dir():
        print(f"not a directory: {args.repo_path}", file=sys.stderr)
        sys.exit(1)

    asyncio.run(main(args.repo_path, args.skip_load))
