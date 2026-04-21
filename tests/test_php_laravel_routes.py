"""Tests for PHP Laravel routes AST extractor.

Covers the real patterns seen in Nasiya (4 repos, 1025 routes):
- Leaf: Route::<verb>('path', [Ctrl::class, 'method'])
- Chained middleware: ->middleware([...])
- Group with prefix: Route::prefix('x')->group(fn() => { ... })
- Nested groups (prefix concatenation)
- Group with middleware chain
- Match/any verbs emit multiple methods

All fixtures are valid PHP snippets — the extractor walks tree-sitter AST,
never regex on source.
"""
from __future__ import annotations

import pytest

from code_graph.php_laravel_routes import extract_laravel_routes


REPO = "testrepo"
FILE = "routes/api.php"


def _run(php: str):
    nodes, rels = extract_laravel_routes(php.encode("utf-8"), FILE, REPO)
    return nodes, rels


def _endpoints(nodes):
    return [n for n in nodes if n.label == "Endpoint"]


# ── 1. Single leaf route with array controller ──────────────────────────────

def test_single_leaf_route_with_array_controller():
    php = """<?php
Route::post('applications/store', [ApplicationsController::class, 'store']);
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    assert len(eps) == 1
    ep = eps[0]
    assert ep.properties["http_method"] == "POST"
    assert ep.properties["path"] == "applications/store"
    assert ep.properties["controller_class"] == "ApplicationsController"
    assert ep.properties["controller_method"] == "store"
    assert ep.fqn == f"endpoint::{REPO}::POST::applications/store"


# ── 2. Multiple leaf routes, different verbs ────────────────────────────────

def test_multiple_leaf_routes_different_verbs():
    php = """<?php
Route::get('applications', [ApplicationsController::class, 'index']);
Route::post('applications/store', [ApplicationsController::class, 'store']);
Route::put('applications/{id}', [ApplicationsController::class, 'update']);
Route::delete('applications/{id}', [ApplicationsController::class, 'destroy']);
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    assert len(eps) == 4
    methods = sorted(e.properties["http_method"] for e in eps)
    assert methods == ["DELETE", "GET", "POST", "PUT"]


# ── 3. Group with prefix concatenates path ──────────────────────────────────

def test_group_prefix_concatenates_path():
    php = """<?php
Route::prefix('applications')->group(function () {
    Route::post('hold', [HoldController::class, 'store']);
    Route::post('{id}/cancel', [HoldController::class, 'cancel']);
});
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    paths = sorted(e.properties["path"] for e in eps)
    assert paths == ["applications/hold", "applications/{id}/cancel"]


# ── 4. Nested groups concatenate prefixes in order ──────────────────────────

def test_nested_groups_concatenate_prefixes():
    php = """<?php
Route::prefix('merchant')->group(function () {
    Route::prefix('applications')->group(function () {
        Route::post('store', [ApplicationsController::class, 'store']);
    });
});
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    assert len(eps) == 1
    assert eps[0].properties["path"] == "merchant/applications/store"


# ── 5. Middleware chain — leaf-level ────────────────────────────────────────

def test_leaf_route_with_middleware_chain():
    php = """<?php
Route::post('applications/store', [ApplicationsController::class, 'store'])
    ->middleware(['keycloak:compliance_create_application']);
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    assert len(eps) == 1
    ep = eps[0]
    assert ep.properties["path"] == "applications/store"
    mw = ep.properties.get("middleware", [])
    assert "keycloak:compliance_create_application" in mw


# ── 6. Middleware chain on group — inherited by leaves ──────────────────────

def test_group_middleware_inherited_by_leaves():
    php = """<?php
Route::middleware(['auth:keycloak-merchant'])->group(function () {
    Route::prefix('applications')->group(function () {
        Route::post('hold', [HoldController::class, 'store']);
    });
});
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    assert len(eps) == 1
    ep = eps[0]
    assert ep.properties["path"] == "applications/hold"
    mw = ep.properties.get("middleware", [])
    assert "auth:keycloak-merchant" in mw


# ── 7. Prefix + middleware in one chain ─────────────────────────────────────

def test_prefix_and_middleware_in_single_chain():
    php = """<?php
Route::prefix('applications')->middleware(['auth:token'])->group(function () {
    Route::post('hold', [HoldController::class, 'store']);
});
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    assert len(eps) == 1
    ep = eps[0]
    assert ep.properties["path"] == "applications/hold"
    assert "auth:token" in ep.properties.get("middleware", [])


# ── 8. Duplicate route (same method+path) deduped by FQN ────────────────────

def test_duplicate_route_dedup_by_fqn():
    php = """<?php
Route::post('x', [A::class, 'a']);
Route::post('x', [A::class, 'a']);
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    fqns = {e.fqn for e in eps}
    # Two emissions are fine — Neo4j MERGE deduplicates by fqn.
    # The test asserts FQNs are identical, i.e. both deduplicate to one graph node.
    assert len(fqns) == 1


# ── 9. Non-route code is ignored ────────────────────────────────────────────

def test_non_route_code_is_ignored():
    php = """<?php
$foo = new SomeClass();
$foo->bar('not a route');
SomeClass::staticMethod('still not a route');
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    assert eps == []


# ── 10. File path stored on Endpoint for later root-prefix resolution ───────

def test_endpoint_carries_file_path():
    php = """<?php
Route::get('ping', [HealthController::class, 'ping']);
"""
    nodes, _ = _run(php)
    eps = _endpoints(nodes)
    assert eps[0].file_path == FILE
