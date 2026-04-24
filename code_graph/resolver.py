"""Resolver loader — ingests PHPStan call/handler resolution into the graph.

The tree-sitter parser emits placeholder ``CALLS`` and ``HANDLED_BY`` edges
pointing at literal strings (``call::foo`` / ``handler::Class::method``). This
module provides the opt-in alternative: after PHPStan has produced a JSONL
stream of resolved calls and after the Laravel route extractor has produced a
list of :class:`HandlerIntent` records, :class:`ResolverLoader` replaces the
placeholders with real edges pointing at ``Function`` nodes already in the
graph. Anything still unresolvable becomes an ``Unresolved`` node with a
``reason`` property so we can observe coverage over time.

Phase 2 exposes only ``reset_repo``. Further methods — ``load_calls`` and
``load_handlers`` — follow in later phases.
"""

from __future__ import annotations

import logging

from .pg_store import PgStore

log = logging.getLogger("code_graph.resolver")


class ResolverLoader:
    """Apply PHPStan-resolved calls and handler-intent records to the graph.

    One instance wraps a live :class:`PgStore`. Methods are async because the
    underlying store is.
    """

    def __init__(self, store: PgStore):
        self._store = store

    async def reset_repo(self, repo: str) -> None:
        """Delete all ``CALLS`` and ``HANDLED_BY`` edges that originate in ``repo``.

        Scopes by the ``from_fqn`` node's ``repo`` column so IMPORTS and other
        edge types survive the reset. Called before a full rebuild of resolved
        edges for a single repository so the load is idempotent.
        """
        async with self._store._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    DELETE FROM edges
                    WHERE rel_type IN ('CALLS', 'HANDLED_BY')
                      AND from_fqn IN (SELECT fqn FROM nodes WHERE repo = $1)
                    """,
                    repo,
                )
        log.info("Reset CALLS + HANDLED_BY edges for repo %s", repo)
