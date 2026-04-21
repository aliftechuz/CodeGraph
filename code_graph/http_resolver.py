"""Post-index resolver: link CALLS_HTTP edges to real PR A Endpoint nodes.

PR C emits Endpoint placeholders keyed by the caller-side path (params
collapsed to `{}`). PR A emits Endpoint nodes keyed by the Laravel route
path, which usually has an extra root prefix (e.g. `service-scoring/`)
supplied by the caller's `Http::baseUrl`, and keeps original param names
(`{client_id}` instead of `{}`).

PR A endpoints carry an `http_method` property; PR C placeholders do not
(only top-level `method`). That's the marker we use to split the two.

This resolver scans CALLS_HTTP edges whose target is a PR C placeholder,
looks for a real endpoint in the same repo whose normalized path
(params → `{}`) *ends with* the placeholder path at a segment boundary,
rewrites the edge, and drops the placeholder node.

Requires the APOC plugin (`apoc.text.regreplace`) — docker-compose ships
it by default. If APOC isn't present, the resolver logs a warning and
returns 0 without raising.
"""
from __future__ import annotations

import logging

from .neo4j_store import Neo4jStore

log = logging.getLogger("code_graph.http_resolver")


# Two-phase query: add resolved edges, then remove placeholders.
# Kept as two queries instead of one so each phase can report its own count
# and failures are easier to localize.

REWRITE_CYPHER = """
MATCH (caller)-[r:CALLS_HTTP]->(ph:Endpoint)
WHERE ph.http_method IS NULL
MATCH (real:Endpoint {repo: ph.repo})
WHERE real.fqn <> ph.fqn
  AND real.http_method = ph.method
WITH caller, r, ph, real,
     apoc.text.regreplace(real.path, '\\\\{[^}]+\\\\}', '{}') AS real_norm
WHERE real_norm = ph.path OR real_norm ENDS WITH '/' + ph.path
MERGE (caller)-[r2:CALLS_HTTP {target_repo: ph.repo, method: ph.method, path: real.path}]->(real)
SET r2.resolved = true,
    r2.placeholder_path = ph.path
DELETE r
RETURN count(r2) AS rewritten
"""

CLEANUP_CYPHER = """
MATCH (ph:Endpoint)
WHERE ph.http_method IS NULL            // PR C placeholders only
  AND NOT (ph)<-[:CALLS_HTTP]-()
DETACH DELETE ph
RETURN count(ph) AS removed
"""


async def resolve_http_edges(store: Neo4jStore) -> dict[str, int]:
    """Rewrite CALLS_HTTP placeholders onto real PR A endpoints.

    Returns {"rewritten": N, "removed": M}. Safe to rerun.
    """
    try:
        rows = await store.query(REWRITE_CYPHER)
    except Exception as exc:  # noqa: BLE001
        log.warning("HTTP resolver skipped (APOC likely missing): %s", exc)
        return {"rewritten": 0, "removed": 0}

    rewritten = rows[0]["rewritten"] if rows else 0
    removed_rows = await store.query(CLEANUP_CYPHER)
    removed = removed_rows[0]["removed"] if removed_rows else 0
    log.info("HTTP resolver: rewrote %d edges, removed %d placeholders", rewritten, removed)
    return {"rewritten": rewritten, "removed": removed}
