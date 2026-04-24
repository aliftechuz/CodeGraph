"""Integration tests for ``code_graph.resolver.ResolverLoader``.

Testcontainers-backed — a throwaway Postgres per module. Follows the same
fixture pattern as ``tests/test_pg_store.py``.

Given-When-Then structure per project convention (see CLAUDE.md).
"""

from __future__ import annotations

import pytest

from code_graph.schema import CodeNode, CodeRelationship, HandlerIntent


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


@pytest.mark.asyncio(loop_scope="module")
async def test_reset_repo_deletes_unresolved_nodes_for_target_repo(pg_store):
    # Given: a repo with an Unresolved node created by a previous resolver pass
    # (simulates the state the graph is in when load_calls / load_handlers
    # hit a target they could not resolve).
    from code_graph.resolver import ResolverLoader

    repo = "resolver_unresolved_cleanup"
    fn_fqn = f"{repo}::app/Foo.php::Foo::handle"
    unresolved_fqn = f"unresolved::call::{fn_fqn}::ghost"

    from code_graph.schema import CodeNode
    await pg_store.upsert_nodes([
        CodeNode(fqn=fn_fqn, name="handle", label="Function",
                 repo=repo, file_path="app/Foo.php", language="php",
                 start_line=1, end_line=5),
        CodeNode(fqn=unresolved_fqn, name="ghost", label="Unresolved",
                 repo=repo, language="php",
                 properties={"reason": "unknown_target"}),
    ])
    try:
        # Pre-condition: Unresolved exists
        rows = await pg_store.query(
            "SELECT count(*) AS cnt FROM nodes WHERE label='Unresolved' AND repo=%(r)s",
            {"r": repo},
        )
        assert rows[0]["cnt"] == 1

        # When: reset_repo is called
        await ResolverLoader(pg_store).reset_repo(repo)

        # Then: the Unresolved node is gone (resolver reruns are idempotent —
        # no stale nodes from previous passes may survive).
        rows = await pg_store.query(
            "SELECT count(*) AS cnt FROM nodes WHERE label='Unresolved' AND repo=%(r)s",
            {"r": repo},
        )
        assert rows[0]["cnt"] == 0

        # And: regular Function nodes are preserved
        rows = await pg_store.query(
            "SELECT count(*) AS cnt FROM nodes WHERE label='Function' AND repo=%(r)s",
            {"r": repo},
        )
        assert rows[0]["cnt"] == 1
    finally:
        await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_reset_repo_cleans_orphan_edges_with_matching_repo_prefix(pg_store):
    # Given: the repo has a normal Function node + a CALLS edge from that node,
    # AND an orphan CALLS edge whose from_fqn uses the repo prefix but does NOT
    # exist as a node (models the historical phantom-caller leftovers — methods
    # inherited from traits/parent classes that PHPStan saw but tree-sitter did
    # not extract as Function nodes).
    from code_graph.resolver import ResolverLoader

    repo = "resolver_orphan"
    real_caller = f"{repo}::app/Real.php::RealCaller::handle"
    phantom_caller = f"{repo}::app/Ghost.php::GhostModel::boot"
    callee = f"{repo}::app/Target.php::Target::hit"

    from code_graph.schema import CodeNode, CodeRelationship
    await pg_store.upsert_nodes([
        CodeNode(fqn=real_caller, name="handle", label="Function",
                 repo=repo, file_path="app/Real.php", language="php",
                 start_line=1, end_line=5),
        CodeNode(fqn=callee, name="hit", label="Function",
                 repo=repo, file_path="app/Target.php", language="php",
                 start_line=1, end_line=3),
    ])
    await pg_store.upsert_relationships([
        CodeRelationship(from_fqn=real_caller, to_fqn=callee, rel_type="CALLS"),
    ])
    # Direct-insert the orphan edge — no node exists for phantom_caller.
    async with pg_store._pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO edges (from_fqn, to_fqn, rel_type, props)
            VALUES ($1, $2, 'CALLS', '{}'::jsonb)
            ON CONFLICT DO NOTHING
            """,
            phantom_caller, callee,
        )

    try:
        # Pre-condition sanity: both edges exist
        async with pg_store._pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT count(*) FROM edges WHERE rel_type = 'CALLS' AND from_fqn LIKE $1",
                f"{repo}::%",
            )
            assert total == 2

        # When: reset_repo is called for this repo
        await ResolverLoader(pg_store).reset_repo(repo)

        # Then: BOTH edges are gone — the orphan must be cleaned even though
        # its from_fqn has no matching node. This is the Fix 2 regression.
        async with pg_store._pool.acquire() as conn:
            remaining = await conn.fetchval(
                "SELECT count(*) FROM edges WHERE rel_type = 'CALLS' AND from_fqn LIKE $1",
                f"{repo}::%",
            )
            assert remaining == 0, "reset_repo must cleanup orphan edges by repo prefix"
    finally:
        await pg_store.clear_repo(repo)
        async with pg_store._pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM edges WHERE from_fqn LIKE $1 OR to_fqn LIKE $1",
                f"{repo}::%",
            )


# ── load_handlers ──────────────────────────────────────────────────────────

async def _seed_handler_graph(pg_store, *, include_function: bool):
    """Seed an Endpoint + (optionally) a matching Function node for load_handlers tests."""
    repo = "resolver_handlers"
    endpoint_fqn = f"{repo}::routes/api.php::endpoint::POST::/users"
    class_fqn_graph = f"{repo}::app/Http/Controllers/UserController.php::UserController"
    method_fqn = f"{class_fqn_graph}::store"

    nodes = [
        CodeNode(
            fqn=endpoint_fqn, name="POST /users", label="Endpoint",
            repo=repo, file_path="routes/api.php", language="php",
            start_line=5, end_line=5,
            properties={"http_method": "POST", "path": "/users"},
        ),
    ]
    if include_function:
        nodes += [
            CodeNode(
                fqn=class_fqn_graph, name="UserController", label="Class",
                repo=repo, file_path="app/Http/Controllers/UserController.php",
                language="php", start_line=10, end_line=50,
            ),
            CodeNode(
                fqn=method_fqn, name="store", label="Function",
                repo=repo, file_path="app/Http/Controllers/UserController.php",
                language="php", start_line=20, end_line=30,
            ),
        ]
    await pg_store.upsert_nodes(nodes)
    return repo, endpoint_fqn, method_fqn


@pytest.mark.asyncio(loop_scope="module")
async def test_load_handlers_emits_real_edge_when_function_exists(pg_store):
    # Given: a repo containing an Endpoint and a matching Function node
    from code_graph.resolver import ResolverLoader

    repo, endpoint_fqn, method_fqn = await _seed_handler_graph(pg_store, include_function=True)
    try:
        intents = [HandlerIntent(
            endpoint_fqn=endpoint_fqn,
            target_class_fqn="App\\Http\\Controllers\\UserController",
            target_method="store",
            file_path="routes/api.php",
            line=5,
        )]

        # When: load_handlers runs on those intents
        loader = ResolverLoader(pg_store)
        await loader.load_handlers(repo, intents)

        # Then: one HANDLED_BY edge points from the Endpoint to the real Function fqn
        rows = await pg_store.query(
            """
            SELECT to_fqn FROM edges
            WHERE from_fqn = %(ep)s AND rel_type = 'HANDLED_BY'
            """,
            {"ep": endpoint_fqn},
        )
        assert len(rows) == 1
        assert rows[0]["to_fqn"] == method_fqn

        # And: no Unresolved node was created
        unresolved = await pg_store.query(
            "SELECT count(*) AS cnt FROM nodes WHERE label = 'Unresolved' AND repo = %(r)s",
            {"r": repo},
        )
        assert unresolved[0]["cnt"] == 0
    finally:
        await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_load_handlers_creates_unresolved_when_function_missing(pg_store):
    # Given: a repo containing only the Endpoint — the target Function is absent
    from code_graph.resolver import ResolverLoader

    repo, endpoint_fqn, _ = await _seed_handler_graph(pg_store, include_function=False)
    try:
        intents = [HandlerIntent(
            endpoint_fqn=endpoint_fqn,
            target_class_fqn="App\\Http\\Controllers\\GhostController",
            target_method="missing",
            file_path="routes/api.php",
            line=7,
        )]

        # When: load_handlers cannot resolve the target
        await ResolverLoader(pg_store).load_handlers(repo, intents)

        # Then: an Unresolved node exists with the handler_target_missing reason
        rows = await pg_store.query(
            """
            SELECT fqn, props->>'reason' AS reason
            FROM nodes
            WHERE label = 'Unresolved' AND repo = %(r)s
            """,
            {"r": repo},
        )
        assert len(rows) == 1
        assert rows[0]["reason"] == "handler_target_missing"
        assert "GhostController::missing" in rows[0]["fqn"]

        # And: the HANDLED_BY edge points at that Unresolved node
        edges = await pg_store.query(
            """
            SELECT to_fqn FROM edges
            WHERE from_fqn = %(ep)s AND rel_type = 'HANDLED_BY'
            """,
            {"ep": endpoint_fqn},
        )
        assert len(edges) == 1
        assert edges[0]["to_fqn"] == rows[0]["fqn"]
    finally:
        # Clean up: Unresolved node falls under repo, so clear_repo covers it
        await pg_store.clear_repo(repo)


# ── load_calls ─────────────────────────────────────────────────────────────

async def _seed_call_graph(pg_store, *, include_callee: bool):
    """Seed two Function nodes (caller + optional callee) for load_calls tests."""
    repo = "resolver_calls"
    caller_fqn = f"{repo}::app/Foo.php::FooService::handle"
    callee_fqn = f"{repo}::app/Bar.php::BarRepository::find"

    nodes = [
        CodeNode(
            fqn=caller_fqn, name="handle", label="Function",
            repo=repo, file_path="app/Foo.php", language="php",
            start_line=1, end_line=10,
        ),
    ]
    if include_callee:
        nodes.append(CodeNode(
            fqn=callee_fqn, name="find", label="Function",
            repo=repo, file_path="app/Bar.php", language="php",
            start_line=1, end_line=5,
        ))
    await pg_store.upsert_nodes(nodes)
    return repo, caller_fqn, callee_fqn


@pytest.mark.asyncio(loop_scope="module")
async def test_load_calls_emits_real_edge_when_callee_exists(pg_store):
    # Given: caller + callee Function nodes already exist, and a PHPStan record
    from code_graph.resolver import ResolverLoader

    repo, caller_fqn, callee_fqn = await _seed_call_graph(pg_store, include_callee=True)
    try:
        records = [{
            "from": caller_fqn,
            "to": callee_fqn,
            "kind": "call",
            "line": 12,
        }]

        # When: load_calls ingests the JSONL record
        await ResolverLoader(pg_store).load_calls(repo, records)

        # Then: a CALLS edge points from caller to callee
        rows = await pg_store.query(
            """
            SELECT to_fqn FROM edges
            WHERE from_fqn = %(f)s AND rel_type = 'CALLS'
            """,
            {"f": caller_fqn},
        )
        assert len(rows) == 1
        assert rows[0]["to_fqn"] == callee_fqn

        # And: no Unresolved node was created
        unresolved = await pg_store.query(
            "SELECT count(*) AS cnt FROM nodes WHERE label = 'Unresolved' AND repo = %(r)s",
            {"r": repo},
        )
        assert unresolved[0]["cnt"] == 0
    finally:
        await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_load_calls_creates_unresolved_for_mixed_type_reason(pg_store):
    # Given: caller exists but PHPStan could not infer the target type
    from code_graph.resolver import ResolverLoader

    repo, caller_fqn, _ = await _seed_call_graph(pg_store, include_callee=False)
    try:
        records = [{
            "from": caller_fqn,
            "reason": "mixed_type",
            "name": "doSomething",
            "line": 42,
        }]

        # When: load_calls processes the unresolved record
        await ResolverLoader(pg_store).load_calls(repo, records)

        # Then: an Unresolved node captures the reason
        rows = await pg_store.query(
            """
            SELECT fqn, props->>'reason' AS reason
            FROM nodes
            WHERE label = 'Unresolved' AND repo = %(r)s
            """,
            {"r": repo},
        )
        assert len(rows) == 1
        assert rows[0]["reason"] == "mixed_type"
        # And: the FQN does NOT repeat the repo prefix (caller already carries
        # it, so `unresolved::call::{repo}::{caller}::...` would produce
        # `unresolved::call::resolver_calls::resolver_calls::...` — a cosmetic
        # bug that confused trace_endpoint output downstream).
        assert f"::{repo}::{repo}::" not in rows[0]["fqn"]

        # And: a CALLS edge points from caller to that Unresolved node
        edges = await pg_store.query(
            """
            SELECT to_fqn FROM edges
            WHERE from_fqn = %(f)s AND rel_type = 'CALLS'
            """,
            {"f": caller_fqn},
        )
        assert len(edges) == 1
        assert edges[0]["to_fqn"] == rows[0]["fqn"]
    finally:
        await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_load_calls_marks_missing_target_as_unknown(pg_store):
    # Given: caller exists, PHPStan resolved a `to` that is NOT in the graph
    from code_graph.resolver import ResolverLoader

    repo, caller_fqn, _ = await _seed_call_graph(pg_store, include_callee=False)
    try:
        records = [{
            "from": caller_fqn,
            "to": f"{repo}::app/Ghost.php::GhostService::vanish",
            "kind": "call",
            "line": 17,
        }]

        # When: load_calls runs against a graph without the callee
        await ResolverLoader(pg_store).load_calls(repo, records)

        # Then: the caller gets a CALLS edge to an Unresolved node with unknown_target reason
        rows = await pg_store.query(
            """
            SELECT n.props->>'reason' AS reason
            FROM nodes n
            JOIN edges e ON e.to_fqn = n.fqn
            WHERE e.from_fqn = %(f)s AND e.rel_type = 'CALLS' AND n.label = 'Unresolved'
            """,
            {"f": caller_fqn},
        )
        assert len(rows) == 1
        assert rows[0]["reason"] == "unknown_target"
    finally:
        await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_load_calls_skips_records_whose_caller_is_not_in_graph(pg_store):
    # Given: only one real Function in the graph; PHPStan also emits calls from
    # an inherited method (e.g. Eloquent's Model::boot) that has no Function node.
    from code_graph.resolver import ResolverLoader

    repo, caller_fqn, callee_fqn = await _seed_call_graph(pg_store, include_callee=True)
    try:
        phantom_caller = f"{repo}::app/Foo.php::FooModel::boot"
        records = [
            {"from": caller_fqn, "to": callee_fqn, "kind": "call", "line": 3},
            {"from": phantom_caller, "to": callee_fqn, "kind": "call", "line": 99},
            {"from": phantom_caller, "reason": "mixed_type", "name": "save", "line": 100},
        ]

        # When: load_calls processes the batch
        await ResolverLoader(pg_store).load_calls(repo, records)

        # Then: only the real caller produced an edge — phantom_caller records dropped
        edges = await pg_store.query(
            "SELECT from_fqn, to_fqn FROM edges WHERE rel_type = 'CALLS'",
            {},
        )
        from_fqns = {r["from_fqn"] for r in edges}
        assert caller_fqn in from_fqns
        assert phantom_caller not in from_fqns

        # And: no Unresolved node was created for phantom_caller's mixed_type record
        unresolved = await pg_store.query(
            """
            SELECT fqn FROM nodes
            WHERE label = 'Unresolved' AND repo = %(r)s AND fqn LIKE %(p)s
            """,
            {"r": repo, "p": f"%{phantom_caller}%"},
        )
        assert unresolved == []
    finally:
        await pg_store.clear_repo(repo)
