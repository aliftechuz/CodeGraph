"""Integration tests for ``code_graph.resolver.ResolverLoader``.

Testcontainers-backed — a throwaway Postgres per module. Follows the same
fixture pattern as ``tests/test_pg_store.py``.

Given-When-Then structure per project convention (see CLAUDE.md).
"""

from __future__ import annotations

import pytest

from code_graph.schema import CodeNode, CodeRelationship


# ── Helpers ────────────────────────────────────────────────────────────────

async def _count_edges(pg_store, repo: str, rel_type: str) -> int:
    row = await pg_store.query(
        """
        SELECT count(*) AS cnt
        FROM edges e
        JOIN nodes n ON n.fqn = e.from_fqn
        WHERE n.repo = %(repo)s AND e.rel_type = %(rt)s
        """,
        {"repo": repo, "rt": rel_type},
    )
    return row[0]["cnt"]


async def _count_nodes(pg_store, repo: str) -> int:
    row = await pg_store.query(
        "SELECT count(*) AS cnt FROM nodes WHERE repo = %(repo)s",
        {"repo": repo},
    )
    return row[0]["cnt"]


async def _seed(pg_store):
    """Two repos with a mix of edge types for the reset_repo test."""
    repo_a = "resolver_repo_a"
    repo_b = "resolver_repo_b"

    nodes = [
        CodeNode(fqn=f"{repo_a}::src/a.php::FnA", name="FnA", label="Function",
                 repo=repo_a, file_path="src/a.php", language="php",
                 start_line=1, end_line=10),
        CodeNode(fqn=f"{repo_a}::src/a.php::FnAHelper", name="FnAHelper", label="Function",
                 repo=repo_a, file_path="src/a.php", language="php",
                 start_line=12, end_line=20),
        CodeNode(fqn=f"{repo_a}::src/a.php::ep", name="GET /a", label="Endpoint",
                 repo=repo_a, file_path="src/a.php", language="php",
                 start_line=30, end_line=30),
        CodeNode(fqn=f"{repo_b}::src/b.php::FnB", name="FnB", label="Function",
                 repo=repo_b, file_path="src/b.php", language="php",
                 start_line=1, end_line=10),
        CodeNode(fqn=f"{repo_b}::src/b.php::FnBHelper", name="FnBHelper", label="Function",
                 repo=repo_b, file_path="src/b.php", language="php",
                 start_line=12, end_line=20),
    ]
    rels = [
        CodeRelationship(
            from_fqn=f"{repo_a}::src/a.php::FnA",
            to_fqn=f"{repo_a}::src/a.php::FnAHelper",
            rel_type="CALLS",
        ),
        CodeRelationship(
            from_fqn=f"{repo_a}::src/a.php::ep",
            to_fqn=f"{repo_a}::src/a.php::FnA",
            rel_type="HANDLED_BY",
        ),
        CodeRelationship(
            from_fqn=f"{repo_a}::src/a.php::FnA",
            to_fqn=f"{repo_a}::src/a.php::FnAHelper",
            rel_type="IMPORTS",
        ),
        CodeRelationship(
            from_fqn=f"{repo_b}::src/b.php::FnB",
            to_fqn=f"{repo_b}::src/b.php::FnBHelper",
            rel_type="CALLS",
        ),
    ]
    await pg_store.upsert_nodes(nodes)
    await pg_store.upsert_relationships(rels)
    return repo_a, repo_b


# ── reset_repo ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio(loop_scope="module")
async def test_reset_repo_deletes_only_calls_and_handled_by_in_target_repo(pg_store):
    # Given: two repos seeded with a mix of CALLS, HANDLED_BY, IMPORTS edges
    from code_graph.resolver import ResolverLoader

    repo_a, repo_b = await _seed(pg_store)
    try:
        # Pre-condition sanity
        assert await _count_edges(pg_store, repo_a, "CALLS") == 1
        assert await _count_edges(pg_store, repo_a, "HANDLED_BY") == 1
        assert await _count_edges(pg_store, repo_a, "IMPORTS") == 1
        assert await _count_edges(pg_store, repo_b, "CALLS") == 1

        # When: reset_repo is called for repo_a
        loader = ResolverLoader(pg_store)
        await loader.reset_repo(repo_a)

        # Then: repo_a lost its CALLS + HANDLED_BY but kept IMPORTS and nodes
        assert await _count_edges(pg_store, repo_a, "CALLS") == 0
        assert await _count_edges(pg_store, repo_a, "HANDLED_BY") == 0
        assert await _count_edges(pg_store, repo_a, "IMPORTS") == 1
        assert await _count_nodes(pg_store, repo_a) == 3

        # And: repo_b is completely untouched
        assert await _count_edges(pg_store, repo_b, "CALLS") == 1
        assert await _count_nodes(pg_store, repo_b) == 2
    finally:
        await pg_store.clear_repo(repo_a)
        await pg_store.clear_repo(repo_b)
