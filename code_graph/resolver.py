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
from collections.abc import Iterable

from .pg_store import PgStore
from .schema import HandlerIntent

log = logging.getLogger("code_graph.resolver")


class ResolverLoader:
    """Apply PHPStan-resolved calls and handler-intent records to the graph.

    One instance wraps a live :class:`PgStore`. Methods are async because the
    underlying store is.
    """

    def __init__(self, store: PgStore):
        self._store = store

    async def reset_repo(self, repo: str) -> None:
        """Purge all resolver-produced artefacts for ``repo``.

        Deletes:

        * ``CALLS`` + ``HANDLED_BY`` edges that originate in ``repo``. Matches
          by either the ``from_fqn`` node's ``repo`` column (normal case) OR
          the ``from_fqn`` FQN prefix (catches orphan edges whose source node
          no longer exists in ``nodes`` — e.g. historical records from
          phantom callers like inherited ``Model::boot`` methods).
        * ``Unresolved`` nodes owned by ``repo``. They are produced from
          scratch on every resolver pass, so lingering ones from a previous
          run (especially with a different FQN format) would accumulate
          otherwise.

        IMPORTS and other edge types survive the reset. Called before a full
        rebuild of resolved edges for a single repository so the load is
        idempotent and self-healing.
        """
        fqn_prefix = f"{repo}::%"
        async with self._store._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    DELETE FROM edges
                    WHERE rel_type IN ('CALLS', 'HANDLED_BY')
                      AND (
                           from_fqn IN (SELECT fqn FROM nodes WHERE repo = $1)
                           OR from_fqn LIKE $2
                      )
                    """,
                    repo, fqn_prefix,
                )
                await conn.execute(
                    "DELETE FROM nodes WHERE label = 'Unresolved' AND repo = $1",
                    repo,
                )
        log.info("Reset CALLS + HANDLED_BY edges and Unresolved nodes for repo %s", repo)

    async def load_handlers(
        self,
        repo: str,
        intents: Iterable[HandlerIntent],
    ) -> None:
        """Emit real ``HANDLED_BY`` edges (or ``Unresolved`` markers) for each intent.

        For every :class:`HandlerIntent`:

        * Look up a ``Function`` node in ``repo`` whose fqn ends with
          ``::<short-class>::<method>`` — the short class name is the last
          ``\\``-separated segment of ``target_class_fqn``. If exactly one
          Function matches, emit ``Endpoint --HANDLED_BY--> Function``.
        * Otherwise attach the endpoint to an ``Unresolved`` node so the
          resolver coverage is observable. The reason property is
          ``handler_target_missing`` when no Function matches.
        """
        intents = list(intents)
        if not intents:
            return

        async with self._store._pool.acquire() as conn:
            async with conn.transaction():
                for intent in intents:
                    short_class = intent.target_class_fqn.rsplit("\\", 1)[-1]
                    fqn_suffix = f"%::{short_class}::{intent.target_method}"

                    row = await conn.fetchrow(
                        """
                        SELECT fqn
                        FROM nodes
                        WHERE repo = $1
                          AND label = 'Function'
                          AND name = $2
                          AND fqn LIKE $3
                        LIMIT 2
                        """,
                        repo, intent.target_method, fqn_suffix,
                    )

                    if row is not None:
                        await conn.execute(
                            """
                            INSERT INTO edges (from_fqn, to_fqn, rel_type, props)
                            VALUES ($1, $2, 'HANDLED_BY', '{}'::jsonb)
                            ON CONFLICT (from_fqn, to_fqn, rel_type) DO NOTHING
                            """,
                            intent.endpoint_fqn, row["fqn"],
                        )
                        continue

                    unresolved_fqn = (
                        f"unresolved::handler::{repo}::"
                        f"{intent.target_class_fqn}::{intent.target_method}"
                    )
                    await conn.execute(
                        """
                        INSERT INTO nodes (fqn, label, name, repo, file_path, language, props)
                        VALUES ($1, 'Unresolved', $2, $3, $4, 'php', $5::jsonb)
                        ON CONFLICT (fqn) DO UPDATE SET
                            props = EXCLUDED.props
                        """,
                        unresolved_fqn,
                        f"{intent.target_class_fqn}::{intent.target_method}",
                        repo,
                        intent.file_path,
                        '{"reason": "handler_target_missing"}',
                    )
                    await conn.execute(
                        """
                        INSERT INTO edges (from_fqn, to_fqn, rel_type, props)
                        VALUES ($1, $2, 'HANDLED_BY', '{}'::jsonb)
                        ON CONFLICT (from_fqn, to_fqn, rel_type) DO NOTHING
                        """,
                        intent.endpoint_fqn, unresolved_fqn,
                    )

        log.info("Loaded %d handler intents for repo %s", len(intents), repo)

    async def load_calls(
        self,
        repo: str,
        records: Iterable[dict],
    ) -> None:
        """Emit real ``CALLS`` edges (or ``Unresolved`` markers) from PHPStan records.

        Each record is a JSONL row produced by the PHPStan rule, of shape::

            {"from": <fqn>, "to": <fqn>, "kind": "call", "line": <int>}

        Unresolved rows carry a ``reason`` string instead of ``to``
        (``mixed_type``, ``union_type``, ``closure``, ``unknown_class``,
        ``dynamic_name``). For every record:

        * ``to`` points at an existing ``Function`` fqn → real ``CALLS`` edge.
        * ``to`` missing / no match → ``Unresolved`` node with ``reason`` prop
          plus ``CALLS`` edge to it, so coverage stays observable.
        """
        records = list(records)
        if not records:
            return

        skipped_phantom_caller = 0
        async with self._store._pool.acquire() as conn:
            async with conn.transaction():
                for rec in records:
                    caller = rec.get("from")
                    if not caller:
                        continue

                    # Skip records whose caller isn't a Function node in our graph
                    # (e.g. methods inherited from a parent class or trait that
                    # tree-sitter never extracted as a standalone Function).
                    # Emitting CALLS edges with such from_fqn would orphan them.
                    caller_exists = await conn.fetchval(
                        "SELECT 1 FROM nodes WHERE fqn = $1 AND label = 'Function' LIMIT 1",
                        caller,
                    )
                    if not caller_exists:
                        skipped_phantom_caller += 1
                        continue

                    target = rec.get("to")
                    if target:
                        exists = await conn.fetchval(
                            """
                            SELECT 1 FROM nodes
                            WHERE fqn = $1 AND label = 'Function' AND repo = $2
                            LIMIT 1
                            """,
                            target, repo,
                        )
                        if exists:
                            await conn.execute(
                                """
                                INSERT INTO edges (from_fqn, to_fqn, rel_type, props)
                                VALUES ($1, $2, 'CALLS', $3::jsonb)
                                ON CONFLICT (from_fqn, to_fqn, rel_type) DO NOTHING
                                """,
                                caller, target,
                                _json_props({"line": rec.get("line")}),
                            )
                            continue
                        reason = "unknown_target"
                    else:
                        reason = rec.get("reason") or "unknown"

                    target_label = rec.get("to_hint") or rec.get("name") or reason
                    # ``caller`` already starts with the repo prefix, so do not
                    # prepend ``{repo}::`` here — it would double the prefix
                    # (``unresolved::call::svc::svc::...``) in the stored FQN.
                    unresolved_fqn = f"unresolved::call::{caller}::{target_label}"
                    await conn.execute(
                        """
                        INSERT INTO nodes (fqn, label, name, repo, language, props)
                        VALUES ($1, 'Unresolved', $2, $3, 'php', $4::jsonb)
                        ON CONFLICT (fqn) DO UPDATE SET
                            props = EXCLUDED.props
                        """,
                        unresolved_fqn, target_label, repo,
                        _json_props({"reason": reason}),
                    )
                    await conn.execute(
                        """
                        INSERT INTO edges (from_fqn, to_fqn, rel_type, props)
                        VALUES ($1, $2, 'CALLS', $3::jsonb)
                        ON CONFLICT (from_fqn, to_fqn, rel_type) DO NOTHING
                        """,
                        caller, unresolved_fqn,
                        _json_props({"line": rec.get("line"), "reason": reason}),
                    )

        log.info(
            "Loaded %d call records for repo %s (skipped %d phantom-caller)",
            len(records) - skipped_phantom_caller, repo, skipped_phantom_caller,
        )


def _json_props(d: dict) -> str:
    import json
    return json.dumps({k: v for k, v in d.items() if v is not None})
