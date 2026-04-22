"""Post-index resolver: link CALLS_HTTP edges to real PR A Endpoint nodes.

PR C emits Endpoint placeholders (marked with `placeholder = true`) keyed
by the caller-side path with variable slots collapsed to `{}`. PR A emits
real Endpoint nodes from `Route::*` declarations, keyed by the Laravel
route path, which usually carries an extra root prefix (e.g. `service-
scoring/`) supplied by the caller's `Http::baseUrl`, and keeps original
parameter names (`{client_id}` instead of `{}`).

Resolution strategy (two passes, executed in order):

  1. **Exact match.** `real_norm == ph.path` — perfect alignment. No
     prefix ambiguity, rewrite unconditionally.
  2. **Suffix match, single candidate.** `real_norm ENDS WITH '/' +
     ph.path` and exactly one real endpoint matches. Rewrite.

Any placeholder with *multiple* suffix candidates is left intact and
logged as ambiguous. Creating two CALLS_HTTP edges for one source call
would fan-out the graph with a false branch — worse than an unresolved
placeholder, which a human can spot.

Requires the APOC plugin (`apoc.text.regreplace`) — docker-compose ships
it by default. If APOC isn't present, the resolver logs a warning and
returns zero without raising.
"""
from __future__ import annotations

import logging

from .neo4j_store import Neo4jStore

log = logging.getLogger("code_graph.http_resolver")


# Back-compat: older graphs emitted placeholders without the `placeholder`
# property and relied on `http_method IS NULL` as the distinguisher.
# Run this once per resolver invocation so reindex is safe on stale data.
MIGRATE_PLACEHOLDER_FLAG = """
MATCH (ph:Endpoint)
WHERE ph.http_method IS NULL AND ph.placeholder IS NULL
SET ph.placeholder = true
RETURN count(ph) AS migrated
"""

EXACT_REWRITE_CYPHER = """
MATCH (caller)-[r:CALLS_HTTP]->(ph:Endpoint)
WHERE ph.placeholder = true
MATCH (real:Endpoint {repo: ph.repo})
WHERE coalesce(real.placeholder, false) = false
  AND real.http_method = ph.method
WITH caller, r, ph, real,
     apoc.text.regreplace(real.path, '\\\\{[^}]+\\\\}', '{}') AS real_norm
WHERE real_norm = ph.path
MERGE (caller)-[r2:CALLS_HTTP {target_repo: ph.repo, method: ph.method, path: real.path}]->(real)
SET r2.resolved = true,
    r2.match = 'exact',
    r2.placeholder_path = ph.path
DELETE r
RETURN count(r2) AS rewritten
"""

# Suffix match. Only rewrite when exactly one real endpoint suffix-matches,
# otherwise we'd split a single caller into N phantom branches.
SUFFIX_REWRITE_CYPHER = """
MATCH (caller)-[r:CALLS_HTTP]->(ph:Endpoint)
WHERE ph.placeholder = true
MATCH (real:Endpoint {repo: ph.repo})
WHERE coalesce(real.placeholder, false) = false
  AND real.http_method = ph.method
WITH caller, r, ph, real,
     apoc.text.regreplace(real.path, '\\\\{[^}]+\\\\}', '{}') AS real_norm
WHERE real_norm ENDS WITH '/' + ph.path
WITH caller, r, ph, collect(real) AS candidates
WHERE size(candidates) = 1
WITH caller, r, ph, candidates[0] AS real
MERGE (caller)-[r2:CALLS_HTTP {target_repo: ph.repo, method: ph.method, path: real.path}]->(real)
SET r2.resolved = true,
    r2.match = 'suffix',
    r2.placeholder_path = ph.path
DELETE r
RETURN count(r2) AS rewritten
"""

# Debug visibility: list placeholders that remain after both rewrite passes.
# Returned to the caller so demo-time "why is the arrow missing?" is a log
# line, not a manual Cypher session.
AMBIGUOUS_CYPHER = """
MATCH (ph:Endpoint)
WHERE ph.placeholder = true
OPTIONAL MATCH (real:Endpoint {repo: ph.repo})
WHERE coalesce(real.placeholder, false) = false
  AND real.http_method = ph.method
  AND (real.path = ph.path
       OR apoc.text.regreplace(real.path, '\\\\{[^}]+\\\\}', '{}') ENDS WITH '/' + ph.path)
WITH ph, collect(real.path) AS candidates
RETURN ph.repo AS repo, ph.method AS method, ph.path AS path,
       size(candidates) AS n_candidates,
       candidates[..5] AS sample
ORDER BY n_candidates DESC, path
"""

CLEANUP_CYPHER = """
MATCH (ph:Endpoint)
WHERE ph.placeholder = true
  AND NOT (ph)<-[:CALLS_HTTP]-()
DETACH DELETE ph
RETURN count(ph) AS removed
"""


async def _run_count(store: Neo4jStore, cypher: str, key: str) -> int:
    rows = await store.query(cypher)
    return rows[0][key] if rows else 0


async def resolve_http_edges(store: Neo4jStore) -> dict[str, int]:
    """Rewrite CALLS_HTTP placeholders onto real PR A endpoints.

    Returns {"rewritten_exact": X, "rewritten_suffix": Y, "ambiguous": Z,
    "removed": M}. Safe to rerun — all writes are MERGE/DELETE idempotent.
    """
    try:
        migrated = await _run_count(store, MIGRATE_PLACEHOLDER_FLAG, "migrated")
        if migrated:
            log.info("HTTP resolver: migrated %d legacy placeholders", migrated)
        rewritten_exact = await _run_count(store, EXACT_REWRITE_CYPHER, "rewritten")
        rewritten_suffix = await _run_count(store, SUFFIX_REWRITE_CYPHER, "rewritten")
    except Exception as exc:  # noqa: BLE001
        log.warning("HTTP resolver skipped (APOC likely missing): %s", exc)
        return {
            "rewritten_exact": 0, "rewritten_suffix": 0,
            "ambiguous": 0, "removed": 0,
        }

    ambiguous_rows = await store.query(AMBIGUOUS_CYPHER)
    ambiguous = len(ambiguous_rows)
    for row in ambiguous_rows:
        if row["n_candidates"] == 0:
            log.debug(
                "HTTP resolver: no match for %s %s /%s in repo=%s",
                row["method"], "", row["path"], row["repo"],
            )
        else:
            log.warning(
                "HTTP resolver: ambiguous %s /%s in repo=%s — %d candidates: %s",
                row["method"], row["path"], row["repo"],
                row["n_candidates"], row["sample"],
            )

    removed = await _run_count(store, CLEANUP_CYPHER, "removed")
    log.info(
        "HTTP resolver: exact=%d suffix=%d ambiguous=%d placeholders_removed=%d",
        rewritten_exact, rewritten_suffix, ambiguous, removed,
    )
    return {
        "rewritten_exact": rewritten_exact,
        "rewritten_suffix": rewritten_suffix,
        "ambiguous": ambiguous,
        "removed": removed,
    }
