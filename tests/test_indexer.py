"""Unit tests for ``code_graph.indexer.Indexer`` orchestration.

Behavioural tests — we stub out the store and parser so we can observe what
the indexer actually calls with. Exercises the ``resolve_types`` flag's
effect on ``parse_file`` kwargs.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest


class _FakeStore:
    """Minimal in-memory stand-in for PgStore — records calls, returns nothing."""

    def __init__(self):
        self.query = AsyncMock(return_value=[])
        self.upsert_nodes = AsyncMock()
        self.upsert_relationships = AsyncMock()
        self.clear_file = AsyncMock()


@pytest.mark.asyncio(loop_scope="function")
async def test_index_repository_default_parses_with_legacy_flags(tmp_path, monkeypatch):
    # Given: a repo with one PHP file — parse_file is patched to observe kwargs
    from code_graph import indexer as indexer_mod
    from code_graph.parser import FileParseResult

    (tmp_path / "app").mkdir()
    php_file = tmp_path / "app" / "Foo.php"
    php_file.write_text("<?php class Foo {}\n")

    captured_kwargs: list[dict] = []

    def fake_parse_file(file_path, repo, source=None, **kwargs):
        captured_kwargs.append(kwargs)
        return FileParseResult(file_path, "php", repo, "hash")

    monkeypatch.setattr(indexer_mod, "parse_file", fake_parse_file)

    store = _FakeStore()
    # When: index_repository runs without the resolve_types flag
    await indexer_mod.Indexer(store).index_repository(
        str(tmp_path), "myrepo", incremental=False,
    )

    # Then: parse_file was called with legacy kwargs (no resolver handoff)
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0].get("skip_calls", False) is False
    assert captured_kwargs[0].get("emit_handler_intents", False) is False


@pytest.mark.asyncio(loop_scope="function")
async def test_index_repository_resolve_types_passes_flags_to_parser(tmp_path, monkeypatch):
    # Given: a repo with one PHP file and resolve_types=True;
    # the downstream resolver is stubbed out — we only care about parse_file kwargs here.
    from code_graph import indexer as indexer_mod
    from code_graph.parser import FileParseResult

    (tmp_path / "app").mkdir()
    php_file = tmp_path / "app" / "Foo.php"
    php_file.write_text("<?php class Foo {}\n")

    captured_kwargs: list[dict] = []

    def fake_parse_file(file_path, repo, source=None, **kwargs):
        captured_kwargs.append(kwargs)
        return FileParseResult(file_path, "php", repo, "hash")

    monkeypatch.setattr(indexer_mod, "parse_file", fake_parse_file)

    class _NoopRunner:
        def __init__(self, *a, **kw): pass
        def run(self, *a, **kw): return iter([])

    class _NoopLoader:
        def __init__(self, *a, **kw): pass
        async def reset_repo(self, *a, **kw): pass
        async def load_calls(self, *a, **kw): pass
        async def load_handlers(self, *a, **kw): pass

    monkeypatch.setattr(indexer_mod, "PhpStanRunner", _NoopRunner)
    monkeypatch.setattr(indexer_mod, "ResolverLoader", _NoopLoader)

    store = _FakeStore()
    # When: index_repository runs with resolve_types=True
    await indexer_mod.Indexer(store).index_repository(
        str(tmp_path), "myrepo", incremental=False, resolve_types=True,
    )

    # Then: parse_file receives skip_calls=True and emit_handler_intents=True
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["skip_calls"] is True
    assert captured_kwargs[0]["emit_handler_intents"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_types_runs_resolver_pass(tmp_path, monkeypatch):
    # Given: a repo with one PHP file; parse_file emits one HandlerIntent,
    # and PhpStanRunner + ResolverLoader are stubbed to observe calls.
    from code_graph import indexer as indexer_mod
    from code_graph.parser import FileParseResult
    from code_graph.schema import HandlerIntent

    (tmp_path / "app").mkdir()
    php_file = tmp_path / "app" / "Foo.php"
    php_file.write_text("<?php class Foo {}\n")

    intent = HandlerIntent(
        endpoint_fqn="myrepo::app/routes.php::endpoint::GET::x",
        target_class_fqn="App\\Http\\Controllers\\X",
        target_method="index",
        file_path="app/routes.php",
        line=1,
    )

    def fake_parse_file(file_path, repo, source=None, **kwargs):
        result = FileParseResult(file_path, "php", repo, "hash")
        result.handler_intents = [intent]
        return result

    monkeypatch.setattr(indexer_mod, "parse_file", fake_parse_file)

    stream_records = [
        {"from": "myrepo::app/Foo.php::Foo::m", "to": "myrepo::app/Bar.php::Bar::n", "kind": "call", "line": 3},
    ]

    captured_run: list[tuple] = []

    class FakeRunner:
        def __init__(self, *a, **kw):
            pass

        def run(self, repo_path, repo):
            captured_run.append((str(repo_path), repo))
            return iter(stream_records)

    captured_loader: dict = {"reset": [], "load_calls": [], "load_handlers": []}

    class FakeLoader:
        def __init__(self, store):
            self.store = store

        async def reset_repo(self, repo):
            captured_loader["reset"].append(repo)

        async def load_calls(self, repo, records):
            captured_loader["load_calls"].append((repo, list(records)))

        async def load_handlers(self, repo, intents):
            captured_loader["load_handlers"].append((repo, list(intents)))

    monkeypatch.setattr(indexer_mod, "PhpStanRunner", FakeRunner)
    monkeypatch.setattr(indexer_mod, "ResolverLoader", FakeLoader)

    store = _FakeStore()
    # When: index_repository runs with resolve_types=True
    await indexer_mod.Indexer(store).index_repository(
        str(tmp_path), "myrepo", incremental=False, resolve_types=True,
    )

    # Then: reset_repo → load_calls (with streamed records) → load_handlers (with intent)
    assert captured_loader["reset"] == ["myrepo"]
    assert len(captured_run) == 1 and captured_run[0][1] == "myrepo"
    assert len(captured_loader["load_calls"]) == 1
    assert captured_loader["load_calls"][0][0] == "myrepo"
    assert captured_loader["load_calls"][0][1] == stream_records
    assert len(captured_loader["load_handlers"]) == 1
    assert captured_loader["load_handlers"][0] == ("myrepo", [intent])


@pytest.mark.asyncio(loop_scope="function")
async def test_default_mode_does_not_run_resolver_pass(tmp_path, monkeypatch):
    # Given: a repo + default indexer call (no resolve_types)
    from code_graph import indexer as indexer_mod
    from code_graph.parser import FileParseResult

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "Foo.php").write_text("<?php class Foo {}\n")

    monkeypatch.setattr(
        indexer_mod, "parse_file",
        lambda file_path, repo, source=None, **kw: FileParseResult(file_path, "php", repo, "hash"),
    )

    runner_hits: list = []
    loader_hits: list = []

    class ExplodingRunner:
        def __init__(self, *a, **kw):
            runner_hits.append(True)

        def run(self, *a, **kw):
            raise AssertionError("runner should not be invoked in default mode")

    class ExplodingLoader:
        def __init__(self, *a, **kw):
            loader_hits.append(True)

    monkeypatch.setattr(indexer_mod, "PhpStanRunner", ExplodingRunner)
    monkeypatch.setattr(indexer_mod, "ResolverLoader", ExplodingLoader)

    # When: index_repository runs with default flags
    await indexer_mod.Indexer(_FakeStore()).index_repository(
        str(tmp_path), "myrepo", incremental=False,
    )

    # Then: neither PhpStanRunner nor ResolverLoader are even constructed
    assert runner_hits == []
    assert loader_hits == []
