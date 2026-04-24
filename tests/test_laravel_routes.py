"""Unit tests for the Laravel Route extractor (pure parser, no DB)."""

from __future__ import annotations

import pytest
import tree_sitter_language_pack as tslp

from code_graph.extractors.laravel_routes import extract_laravel_routes
from code_graph.schema import CodeNode, CodeRelationship


def _parse_php(source: bytes):
    return tslp.get_parser("php").parse(source)


def test_simple_get_creates_endpoint_and_handled_by():
    source = b"""<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\UserController;

Route::get('/users', [UserController::class, 'index']);
"""
    tree = _parse_php(source)
    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []
    extract_laravel_routes(tree, source, "routes/api.php", "test_repo", nodes, rels)

    endpoints = [n for n in nodes if n.label == "Endpoint"]
    assert len(endpoints) == 1
    ep = endpoints[0]
    assert ep.properties["http_method"] == "GET"
    assert ep.properties["path"] == "/users"
    assert ep.repo == "test_repo"
    assert ep.file_path == "routes/api.php"

    handled = [r for r in rels if r.rel_type == "HANDLED_BY"]
    assert len(handled) == 1
    assert handled[0].from_fqn == ep.fqn
    assert handled[0].to_fqn.endswith("UserController::index")


@pytest.mark.parametrize("verb,expected", [
    ("get",    "GET"),
    ("post",   "POST"),
    ("put",    "PUT"),
    ("delete", "DELETE"),
])
def test_all_http_methods_supported(verb, expected):
    source = f"""<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\FooController;

Route::{verb}('/foo', [FooController::class, 'handle']);
""".encode()
    tree = _parse_php(source)
    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []
    extract_laravel_routes(tree, source, "routes/api.php", "test_repo", nodes, rels)

    endpoints = [n for n in nodes if n.label == "Endpoint"]
    assert len(endpoints) == 1
    assert endpoints[0].properties["http_method"] == expected


def test_handler_fqn_resolves_via_use_statement():
    source = b"""<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\ApiGate\\CB\\CbController;

Route::get('/ban-status', [CbController::class, 'checkClientBanStatus']);
"""
    tree = _parse_php(source)
    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []
    extract_laravel_routes(tree, source, "routes/api.php", "test_repo", nodes, rels)

    handled = [r for r in rels if r.rel_type == "HANDLED_BY"]
    assert len(handled) == 1
    assert handled[0].to_fqn == (
        "handler::App\\Http\\Controllers\\ApiGate\\CB\\CbController::checkClientBanStatus"
    )


def test_prefix_group_propagates_into_nested_routes():
    source = b"""<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\CbController;

Route::prefix('cb')
    ->group(function () {
        Route::get('ban-status', [CbController::class, 'checkBan']);
        Route::post('cb_agreements', [CbController::class, 'store']);
    });
"""
    tree = _parse_php(source)
    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []
    extract_laravel_routes(tree, source, "routes/api.php", "test_repo", nodes, rels)

    endpoints = {
        n.properties["path"]: n.properties["http_method"]
        for n in nodes if n.label == "Endpoint"
    }
    assert endpoints == {
        "cb/ban-status":   "GET",
        "cb/cb_agreements": "POST",
    }


def test_chained_middleware_is_ignored_but_route_extracted():
    source = b"""<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\FooController;
use App\\Http\\Middleware\\JwtClientAuthMiddleware;

Route::get('/client/limits', [FooController::class, 'limits'])
    ->middleware([JwtClientAuthMiddleware::class]);

Route::post('/client/notify', [FooController::class, 'notify'])
    ->middleware(JwtClientAuthMiddleware::class);
"""
    tree = _parse_php(source)
    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []
    extract_laravel_routes(tree, source, "routes/api.php", "test_repo", nodes, rels)

    endpoints = [n for n in nodes if n.label == "Endpoint"]
    assert len(endpoints) == 2
    paths = sorted(e.properties["path"] for e in endpoints)
    assert paths == ["/client/limits", "/client/notify"]

    handled = [r for r in rels if r.rel_type == "HANDLED_BY"]
    assert len(handled) == 2


# ── Integration via parser.parse_file ──────────────────────────────────────

from code_graph.parser import parse_file


def test_parse_file_emits_endpoints_for_php():
    source = b"""<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\UserController;

Route::get('/users', [UserController::class, 'index']);
"""
    result = parse_file("routes/api.php", "test_repo", source)
    assert result is not None
    endpoints = [n for n in result.nodes if n.label == "Endpoint"]
    assert len(endpoints) == 1
    assert endpoints[0].properties["path"] == "/users"


def test_parse_file_no_endpoints_for_non_php():
    source = b"def foo():\n    return 42\n"
    result = parse_file("app.py", "test_repo", source)
    assert result is not None
    assert [n for n in result.nodes if n.label == "Endpoint"] == []


def test_golden_sample_api_gate_php():
    """Regression test against the real scoringprocess api_gate.php routes file."""
    from pathlib import Path

    fixture = Path(__file__).parent / "fixtures" / "routes_api_gate.php"
    source = fixture.read_bytes()
    result = parse_file("routes/api_gate.php", "scoringprocess", source)
    assert result is not None

    endpoints = [n for n in result.nodes if n.label == "Endpoint"]
    assert len(endpoints) == 34, f"expected 34 endpoints, got {len(endpoints)}"

    handled = [r for r in result.relationships if r.rel_type == "HANDLED_BY"]
    assert len(handled) == 34, f"expected 34 HANDLED_BY, got {len(handled)}"

    # Spot check: prefix propagation + full-namespace handler fqn
    by_path = {e.properties["path"]: e for e in endpoints}
    assert "cb/ban-status/check" in by_path
    ep = by_path["cb/ban-status/check"]
    assert ep.properties["http_method"] == "GET"

    edge = next(r for r in handled if r.from_fqn == ep.fqn)
    assert edge.to_fqn == (
        "handler::App\\Http\\Controllers\\ApiGate\\CB\\CbController::checkClientBanStatus"
    )

    # Top-level route (no prefix group) still works
    assert "client/limits-and-status" in by_path
    assert by_path["client/limits-and-status"].properties["http_method"] == "GET"
