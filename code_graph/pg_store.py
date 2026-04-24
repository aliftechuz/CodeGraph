"""Async Postgres client for the code knowledge graph.

Mirror of the original ``Neo4jStore`` public API — same method names and
return shapes — so ``Indexer`` and ``main.py`` can depend on a single
``Store`` contract without caring about the backend.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import asyncpg

from .schema import CodeNode, CodeRelationship

log = logging.getLogger("code_graph.pg")

# Upper bound on fqn length — defends the B-tree primary keys.
# Parser occasionally emits huge fqns for minified JS bundles or call-names
# that embed a whole function body.
MAX_FQN_LEN = 500

_SCHEMA_SQL = (Path(__file__).parent / "schema.sql").read_text()


def _truncate_fqn(value: str) -> str:
    return value if len(value) <= MAX_FQN_LEN else value[:MAX_FQN_LEN]


class PgStore:
    """Async wrapper around asyncpg — same contract as Neo4jStore."""

    def __init__(self, dsn: str = "postgresql://codegraph:codegraph@localhost:5432/codegraph"):
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def connect(self):
        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=4)
        async with self._pool.acquire() as conn:
            await conn.execute(_SCHEMA_SQL)
        log.info("Connected to Postgres at %s", self._dsn.split("@", 1)[-1])

    async def close(self):
        if self._pool:
            await self._pool.close()
            self._pool = None

    # ── Writes ──────────────────────────────────────────────────────────────

    async def upsert_nodes(self, nodes: list[CodeNode]):
        """Batch upsert nodes via INSERT ... ON CONFLICT DO UPDATE."""
        if not nodes:
            return

        # Dedup by fqn (parser may emit duplicates across files) and truncate.
        seen: dict[str, CodeNode] = {}
        for n in nodes:
            n.fqn = _truncate_fqn(n.fqn)
            seen[n.fqn] = n

        rows = [
            (
                n.fqn,
                n.label,
                n.name,
                n.repo or None,
                n.file_path or None,
                n.start_line or 0,
                n.end_line or 0,
                n.language or None,
                json.dumps(n.properties),
            )
            for n in seen.values()
        ]

        async with self._pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO nodes (fqn, label, name, repo, file_path, start_line, end_line, language, props)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)
                ON CONFLICT (fqn) DO UPDATE SET
                    label      = EXCLUDED.label,
                    name       = EXCLUDED.name,
                    repo       = EXCLUDED.repo,
                    file_path  = EXCLUDED.file_path,
                    start_line = EXCLUDED.start_line,
                    end_line   = EXCLUDED.end_line,
                    language   = EXCLUDED.language,
                    props      = EXCLUDED.props
                """,
                rows,
            )

        by_label: dict[str, int] = {}
        for n in seen.values():
            by_label[n.label] = by_label.get(n.label, 0) + 1
        log.info("Upserted %d nodes across %d labels", len(seen), len(by_label))

    async def upsert_relationships(self, rels: list[CodeRelationship]):
        """Batch upsert edges. Target nodes may not exist yet — we MERGE placeholders."""
        if not rels:
            return

        # Dedup + truncate.
        seen: dict[tuple[str, str, str], CodeRelationship] = {}
        touched_fqns: set[str] = set()
        for r in rels:
            r.from_fqn = _truncate_fqn(r.from_fqn)
            r.to_fqn = _truncate_fqn(r.to_fqn)
            seen[(r.from_fqn, r.to_fqn, r.rel_type)] = r
            touched_fqns.add(r.from_fqn)
            touched_fqns.add(r.to_fqn)

        # Placeholder rows for any fqn not yet in nodes (mirrors Neo4jStore
        # behavior where MERGE creates a generic node if it doesn't exist).
        placeholder_rows = [
            (fqn, "Unknown", fqn.split("::")[-1][:200] or fqn[:200])
            for fqn in touched_fqns
        ]
        edge_rows = [
            (r.from_fqn, r.to_fqn, r.rel_type, json.dumps(r.properties))
            for r in seen.values()
        ]

        async with self._pool.acquire() as conn:
            async with conn.transaction():
                # Create placeholders only for unknown fqns (idempotent).
                await conn.executemany(
                    """
                    INSERT INTO nodes (fqn, label, name)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (fqn) DO NOTHING
                    """,
                    placeholder_rows,
                )
                await conn.executemany(
                    """
                    INSERT INTO edges (from_fqn, to_fqn, rel_type, props)
                    VALUES ($1, $2, $3, $4::jsonb)
                    ON CONFLICT (from_fqn, to_fqn, rel_type) DO UPDATE
                    SET props = EXCLUDED.props
                    """,
                    edge_rows,
                )

        by_type: dict[str, int] = {}
        for r in seen.values():
            by_type[r.rel_type] = by_type.get(r.rel_type, 0) + 1
        log.info("Upserted %d relationships across %d types", len(seen), len(by_type))

    async def clear_file(self, file_path: str, repo: str):
        """Delete all nodes (and their relationships via FK cascade) for a file."""
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                # Delete edges first (no FK, manual cleanup).
                await conn.execute(
                    """
                    DELETE FROM edges
                    WHERE from_fqn IN (
                        SELECT fqn FROM nodes WHERE file_path = $1 AND repo = $2
                    )
                    OR to_fqn IN (
                        SELECT fqn FROM nodes WHERE file_path = $1 AND repo = $2
                    )
                    """,
                    file_path, repo,
                )
                await conn.execute(
                    "DELETE FROM nodes WHERE file_path = $1 AND repo = $2",
                    file_path, repo,
                )

    async def clear_repo(self, repo: str):
        """Delete all nodes + edges for a repository."""
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    DELETE FROM edges
                    WHERE from_fqn IN (SELECT fqn FROM nodes WHERE repo = $1)
                       OR to_fqn   IN (SELECT fqn FROM nodes WHERE repo = $1)
                    """,
                    repo,
                )
                await conn.execute("DELETE FROM nodes WHERE repo = $1", repo)
        log.info("Cleared all data for repo %s", repo)

    # ── Reads ───────────────────────────────────────────────────────────────

    async def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        """Execute an arbitrary SQL query and return rows as list of dicts.

        Accepts either positional args ($1, $2, …) or named args (%(name)s).
        For MCP compatibility we rewrite %(name)s placeholders to $n and pass
        the values positionally in the order they first appear.
        """
        if params:
            sql, values = _bind_named(sql, params)
        else:
            values = ()
        async with self._pool.acquire() as conn:
            records = await conn.fetch(sql, *values)
        return [dict(r) for r in records]

    async def get_stats(self) -> dict:
        """Node counts by label + total edge count."""
        stats: dict[str, Any] = {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT label, count(*) AS cnt FROM nodes GROUP BY label ORDER BY label"
            )
            for r in rows:
                stats[r["label"]] = r["cnt"]
            rel = await conn.fetchval("SELECT count(*) FROM edges")
            stats["total_relationships"] = rel
        return stats

    async def find_callers(self, function_name: str) -> list[dict]:
        """All functions that call ``function_name`` (partial match).

        Matches on three surfaces so class names work as well as method names:

        * ``callee.name`` — short symbol name (method / function identifier).
        * ``callee.fqn``  — any ``::Name::`` segment or trailing ``::Name`` —
          covers class-name queries (e.g. ``FindApplicationByIdUseCase`` sits
          between file path and the ``execute`` method in the FQN).
        * ``props.callee_name`` on the edge — legacy placeholder metadata.
        """
        sql = """
            SELECT caller.fqn         AS caller_fqn,
                   caller.name        AS caller_name,
                   caller.file_path   AS file_path,
                   caller.start_line  AS line,
                   callee.name        AS callee_name,
                   callee.fqn         AS callee_fqn
            FROM edges e
            JOIN nodes caller ON caller.fqn = e.from_fqn
            JOIN nodes callee ON callee.fqn = e.to_fqn
            WHERE e.rel_type = 'CALLS'
              AND (callee.name ILIKE '%' || $1 || '%'
                   OR callee.fqn  ILIKE '%::' || $1 || '::%'
                   OR callee.fqn  ILIKE '%::' || $1
                   OR (e.props->>'callee_name') ILIKE '%' || $1 || '%')
            ORDER BY caller.file_path, caller.start_line
            LIMIT 500
        """
        return await self.query(sql.replace("$1", "%(name)s"), {"name": function_name})

    async def find_dependencies(self, service_name: str) -> list[dict]:
        """What a service imports (IMPORTS edges grouped by target)."""
        sql = """
            SELECT DISTINCT
                   dep.fqn                 AS dependency,
                   e.props->>'raw'         AS import_statement
            FROM edges e
            JOIN nodes f ON f.fqn = e.from_fqn AND f.label = 'File'
            JOIN nodes dep ON dep.fqn = e.to_fqn
            WHERE e.rel_type = 'IMPORTS' AND f.repo = %(name)s
            ORDER BY dep.fqn
            LIMIT 200
        """
        return await self.query(sql, {"name": service_name})

    async def trace_endpoint(self, path: str, method: str = "") -> list[dict]:
        """Trace an endpoint through HANDLED_BY + up to 5 hops of CALLS."""
        sql = """
            WITH RECURSIVE reachable AS (
                SELECT handler.fqn AS handler_fqn,
                       e.to_fqn    AS current_fqn,
                       1           AS depth
                FROM nodes ep
                JOIN edges h ON h.from_fqn = ep.fqn AND h.rel_type = 'HANDLED_BY'
                JOIN nodes handler ON handler.fqn = h.to_fqn AND handler.label = 'Function'
                LEFT JOIN edges e ON e.from_fqn = handler.fqn AND e.rel_type = 'CALLS'
                WHERE ep.label = 'Endpoint'
                  AND ep.file_path IS NOT NULL
                  AND (ep.props->>'path') ILIKE '%' || %(path)s || '%'
                  AND (%(method)s = '' OR (ep.props->>'http_method') = %(method)s)

                UNION ALL

                SELECT r.handler_fqn,
                       e.to_fqn,
                       r.depth + 1
                FROM reachable r
                JOIN edges e ON e.from_fqn = r.current_fqn AND e.rel_type = 'CALLS'
                WHERE r.depth < 5 AND r.current_fqn IS NOT NULL
            )
            SELECT ep.name                                AS endpoint,
                   handler.fqn                            AS handler,
                   handler.file_path                      AS handler_file,
                   array_agg(DISTINCT r.current_fqn)
                       FILTER (WHERE r.current_fqn IS NOT NULL)  AS call_chain
            FROM nodes ep
            JOIN edges h ON h.from_fqn = ep.fqn AND h.rel_type = 'HANDLED_BY'
            JOIN nodes handler ON handler.fqn = h.to_fqn
            LEFT JOIN reachable r ON r.handler_fqn = handler.fqn
            WHERE ep.label = 'Endpoint'
              AND (ep.props->>'path') ILIKE '%' || %(path)s || '%'
              AND (%(method)s = '' OR (ep.props->>'http_method') = %(method)s)
            GROUP BY ep.name, handler.fqn, handler.file_path
        """
        return await self.query(sql, {"path": path, "method": method})

    async def search_code(self, name: str) -> list[dict]:
        """Fuzzy entity search by name (trigram ILIKE)."""
        sql = """
            SELECT fqn, name,
                   ARRAY[label]  AS labels,
                   file_path,
                   start_line    AS line,
                   language,
                   repo
            FROM nodes
            WHERE name ILIKE '%' || %(name)s || '%'
            ORDER BY name
            LIMIT 50
        """
        return await self.query(sql, {"name": name})

    async def list_services(self) -> list[dict]:
        """One row per indexed repo: languages + file count."""
        sql = """
            SELECT repo,
                   array_agg(DISTINCT language) FILTER (WHERE language IS NOT NULL) AS languages,
                   count(*)  AS total_files
            FROM nodes
            WHERE label = 'File' AND repo IS NOT NULL
            GROUP BY repo
            ORDER BY repo
        """
        return await self.query(sql)


# ── Helpers ─────────────────────────────────────────────────────────────────


def _bind_named(sql: str, params: dict[str, Any]) -> tuple[str, tuple[Any, ...]]:
    """Translate ``%(name)s`` placeholders to asyncpg's ``$N`` form.

    Keeps the outer API stable (named params) while using asyncpg's fast
    positional binding underneath. Duplicate references share the same $N.
    """
    order: list[str] = []
    index_by_name: dict[str, int] = {}

    def _sub(match):
        key = match.group(1)
        if key not in index_by_name:
            order.append(key)
            index_by_name[key] = len(order)
        return f"${index_by_name[key]}"

    import re

    rewritten = re.sub(r"%\((\w+)\)s", _sub, sql)
    values = tuple(params[k] for k in order)
    return rewritten, values
