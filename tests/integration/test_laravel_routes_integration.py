"""Integration tests for the Laravel Route extractor.

Exercises the extractor via the public parse_file() entry point — the same
path the indexer uses in production (indexer → parse_file → extractor).

Follows Given-When-Then per project convention (see CLAUDE.md).
"""

from __future__ import annotations

from pathlib import Path

from code_graph.parser import parse_file
from code_graph.schema import CodeNode, CodeRelationship

FIXTURES_DIR = Path(__file__).parent.parent / "fixtures"


# ── Helpers ────────────────────────────────────────────────────────────────

def _endpoints(nodes: list[CodeNode]) -> list[CodeNode]:
    return [n for n in nodes if n.label == "Endpoint"]


def _handled_by(rels: list[CodeRelationship]) -> list[CodeRelationship]:
    return [r for r in rels if r.rel_type == "HANDLED_BY"]


# ── parse_file integration ─────────────────────────────────────────────────

def test_parse_file_emits_endpoints_for_php():
    # Given: a PHP route file source
    source = b"""<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\UserController;

Route::get('/users', [UserController::class, 'index']);
"""
    # When: parse_file runs (the production code path)
    result = parse_file("routes/api.php", "test_repo", source)

    # Then: the Endpoint is present in the FileParseResult
    assert result is not None
    endpoints = _endpoints(result.nodes)
    assert len(endpoints) == 1
    assert endpoints[0].properties["path"] == "/users"


def test_parse_file_does_not_emit_endpoints_for_non_php():
    # Given: a non-PHP (Python) source file
    source = b"def foo():\n    return 42\n"

    # When: parse_file runs
    result = parse_file("app.py", "test_repo", source)

    # Then: no Endpoint nodes (the extractor isn't wired for Python)
    assert result is not None
    assert _endpoints(result.nodes) == []


# ── Golden sample regression test ─────────────────────────────────────────

def test_golden_sample_api_gate_php_produces_expected_endpoints():
    """Regression test against the real scoringprocess api_gate.php.

    The fixture has 34 ``Route::get/post/put/delete`` declarations, every
    one using the ``[Controller::class, 'method']`` callable form. They are
    grouped under 8 ``Route::prefix`` blocks plus 1 top-level route. Verified
    by ``grep -c 'Route::\\(get\\|post\\|put\\|delete\\)(' `` on the source.
    """
    # Given: the real-world route file frozen as a test fixture
    fixture = FIXTURES_DIR / "routes_api_gate.php"
    source = fixture.read_bytes()

    # When: parse_file runs against the fixture
    result = parse_file("routes/api_gate.php", "scoringprocess", source)

    # Then: all 34 endpoints are extracted, each with a HANDLED_BY edge
    assert result is not None
    endpoints = _endpoints(result.nodes)
    assert len(endpoints) == 34

    handled = _handled_by(result.relationships)
    assert len(handled) == 34


def test_golden_sample_propagates_prefix_and_resolves_handler_fqn():
    # Given: the same api_gate.php fixture (covers prefix + use-statement paths)
    fixture = FIXTURES_DIR / "routes_api_gate.php"
    source = fixture.read_bytes()

    # When: parse_file runs
    result = parse_file("routes/api_gate.php", "scoringprocess", source)
    endpoints = _endpoints(result.nodes)
    handled = _handled_by(result.relationships)
    by_path = {e.properties["path"]: e for e in endpoints}

    # Then: a nested route under Route::prefix('cb') has the joined path...
    assert "cb/ban-status/check" in by_path
    ep = by_path["cb/ban-status/check"]
    assert ep.properties["http_method"] == "GET"

    # ...and its HANDLED_BY target resolves to the fully-qualified controller.
    edge = next(r for r in handled if r.from_fqn == ep.fqn)
    assert edge.to_fqn == (
        "handler::App\\Http\\Controllers\\ApiGate\\CB\\CbController::checkClientBanStatus"
    )


def test_golden_sample_top_level_route_without_prefix():
    # Given: the fixture containing a top-level Route::get (no prefix group)
    fixture = FIXTURES_DIR / "routes_api_gate.php"
    source = fixture.read_bytes()

    # When: parse_file runs
    result = parse_file("routes/api_gate.php", "scoringprocess", source)
    by_path = {e.properties["path"]: e for e in _endpoints(result.nodes)}

    # Then: the top-level route is present with its literal path (no prefix prepended)
    assert "client/limits-and-status" in by_path
    assert by_path["client/limits-and-status"].properties["http_method"] == "GET"
