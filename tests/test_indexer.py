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
    # Given: a repo with one PHP file and resolve_types=True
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
    # When: index_repository runs with resolve_types=True
    await indexer_mod.Indexer(store).index_repository(
        str(tmp_path), "myrepo", incremental=False, resolve_types=True,
    )

    # Then: parse_file receives skip_calls=True and emit_handler_intents=True
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["skip_calls"] is True
    assert captured_kwargs[0]["emit_handler_intents"] is True
