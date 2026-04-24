"""Smoke + integration tests for PgStore.

Each test depends on the module-scoped ``pg_store`` fixture (fresh container).
Tests clean up after themselves via ``clear_repo`` so they can share a DB.
"""

from __future__ import annotations

import pytest

from code_graph.schema import CodeNode, CodeRelationship


@pytest.mark.asyncio(loop_scope="module")
async def test_schema_is_idempotent(pg_store):
    # connect() already ran once in the fixture; running it again must not error.
    await pg_store.connect()


@pytest.mark.asyncio(loop_scope="module")
async def test_upsert_and_query_nodes(pg_store):
    repo = "test_repo_nodes"
    nodes = [
        CodeNode(fqn=f"{repo}::src/a.py::ClassA", name="ClassA", label="Class",
                 repo=repo, file_path="src/a.py", start_line=1, end_line=10, language="python"),
        CodeNode(fqn=f"{repo}::src/a.py::fn_a", name="fn_a", label="Function",
                 repo=repo, file_path="src/a.py", start_line=12, end_line=20, language="python"),
    ]
    await pg_store.upsert_nodes(nodes)

    result = await pg_store.query(
        "SELECT count(*) AS cnt FROM nodes WHERE repo = %(r)s",
        {"r": repo},
    )
    assert result[0]["cnt"] == 2

    # Idempotency: upsert again, count should stay the same.
    await pg_store.upsert_nodes(nodes)
    result = await pg_store.query(
        "SELECT count(*) AS cnt FROM nodes WHERE repo = %(r)s",
        {"r": repo},
    )
    assert result[0]["cnt"] == 2

    await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_upsert_relationships_creates_placeholders(pg_store):
    repo = "test_repo_rels"
    caller = CodeNode(fqn=f"{repo}::src/a.py::caller", name="caller",
                     label="Function", repo=repo, file_path="src/a.py",
                     start_line=1, end_line=5, language="python")
    await pg_store.upsert_nodes([caller])

    rels = [
        CodeRelationship(from_fqn=caller.fqn, to_fqn="call::unknown_target",
                        rel_type="CALLS"),
    ]
    await pg_store.upsert_relationships(rels)

    edges = await pg_store.query(
        "SELECT count(*) AS cnt FROM edges WHERE from_fqn = %(f)s",
        {"f": caller.fqn},
    )
    assert edges[0]["cnt"] == 1

    # Placeholder node was created for the unknown target.
    target = await pg_store.query(
        "SELECT label FROM nodes WHERE fqn = %(t)s",
        {"t": "call::unknown_target"},
    )
    assert target and target[0]["label"] == "Unknown"

    await pg_store.clear_repo(repo)
    # Clean up orphan placeholder.
    await pg_store.query("DELETE FROM nodes WHERE fqn = 'call::unknown_target'")


@pytest.mark.asyncio(loop_scope="module")
async def test_clear_file_removes_nodes_and_edges(pg_store):
    repo = "test_repo_clearfile"
    file_path = "src/b.py"
    fn = CodeNode(fqn=f"{repo}::{file_path}::fn_b", name="fn_b",
                 label="Function", repo=repo, file_path=file_path,
                 start_line=1, end_line=5, language="python")
    await pg_store.upsert_nodes([fn])
    await pg_store.upsert_relationships([
        CodeRelationship(from_fqn=fn.fqn, to_fqn="call::target", rel_type="CALLS"),
    ])

    await pg_store.clear_file(file_path, repo)

    result = await pg_store.query(
        "SELECT count(*) AS cnt FROM nodes WHERE repo = %(r)s AND file_path = %(p)s",
        {"r": repo, "p": file_path},
    )
    assert result[0]["cnt"] == 0

    # Edges from that file also gone.
    rel = await pg_store.query(
        "SELECT count(*) AS cnt FROM edges WHERE from_fqn LIKE %(p)s",
        {"p": f"{repo}::{file_path}::%"},
    )
    assert rel[0]["cnt"] == 0


@pytest.mark.asyncio(loop_scope="module")
async def test_get_stats(pg_store):
    repo = "test_repo_stats"
    await pg_store.upsert_nodes([
        CodeNode(fqn=f"{repo}::a", name="a", label="Class", repo=repo),
        CodeNode(fqn=f"{repo}::b", name="b", label="Class", repo=repo),
        CodeNode(fqn=f"{repo}::f", name="f", label="Function", repo=repo),
    ])
    stats = await pg_store.get_stats()
    assert stats["Class"] >= 2
    assert stats["Function"] >= 1
    assert "total_relationships" in stats

    await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_search_code_finds_by_partial_name(pg_store):
    repo = "test_repo_search"
    await pg_store.upsert_nodes([
        CodeNode(fqn=f"{repo}::ClientService", name="ClientService",
                label="Class", repo=repo, file_path="x.py", language="python"),
        CodeNode(fqn=f"{repo}::OrderService", name="OrderService",
                label="Class", repo=repo, file_path="y.py", language="python"),
    ])
    results = await pg_store.search_code("Client")
    names = {r["name"] for r in results}
    assert "ClientService" in names

    await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_list_services_returns_repos(pg_store):
    repo = "test_repo_list"
    await pg_store.upsert_nodes([
        CodeNode(fqn=f"{repo}::a.py", name="a.py", label="File", repo=repo,
                file_path="a.py", language="python"),
    ])
    services = await pg_store.list_services()
    repos = {s["repo"] for s in services}
    assert repo in repos

    await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_find_callers(pg_store):
    repo = "test_repo_callers"
    caller = CodeNode(fqn=f"{repo}::caller", name="doWork",
                     label="Function", repo=repo, file_path="x.py",
                     start_line=10)
    callee = CodeNode(fqn=f"{repo}::callee", name="helper",
                     label="Function", repo=repo, file_path="y.py",
                     start_line=5)
    await pg_store.upsert_nodes([caller, callee])
    await pg_store.upsert_relationships([
        CodeRelationship(from_fqn=caller.fqn, to_fqn=callee.fqn, rel_type="CALLS"),
    ])

    results = await pg_store.find_callers("helper")
    assert any(r["caller_name"] == "doWork" for r in results)

    await pg_store.clear_repo(repo)


@pytest.mark.asyncio(loop_scope="module")
async def test_find_callers_matches_class_name_segment_in_fqn(pg_store):
    # Given: a caller → callee where the callee's FQN contains the class name
    # as a middle segment (e.g. ``...::FindApplicationByIdUseCase::execute``).
    # The ``nodes.name`` column only stores the short method (``execute``), so
    # matching by ``name`` alone would never return this row when the user
    # queries by class. find_callers must also match on the FQN segments.
    repo = "test_repo_find_callers_class"
    caller = CodeNode(
        fqn=f"{repo}::app/Foo.php::Foo::handle", name="handle",
        label="Function", repo=repo, file_path="app/Foo.php", start_line=1,
    )
    callee = CodeNode(
        fqn=f"{repo}::app/UseCase.php::FindApplicationByIdUseCase::execute",
        name="execute",
        label="Function", repo=repo, file_path="app/UseCase.php", start_line=1,
    )
    await pg_store.upsert_nodes([caller, callee])
    await pg_store.upsert_relationships([
        CodeRelationship(from_fqn=caller.fqn, to_fqn=callee.fqn, rel_type="CALLS"),
    ])
    try:
        # When: the user asks for callers by class name
        results = await pg_store.find_callers("FindApplicationByIdUseCase")

        # Then: the caller is returned
        assert any(r["caller_fqn"] == caller.fqn for r in results), (
            f"Expected caller {caller.fqn} in results, got {results}"
        )
    finally:
        await pg_store.clear_repo(repo)
