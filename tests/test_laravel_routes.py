"""Unit tests for ``code_graph.extractors.laravel_routes``.

These tests exercise the extractor in isolation — tree-sitter parsing + the
in-memory node/rel lists only. For the parse_file() integration path and the
golden-sample regression test, see tests/integration/test_laravel_routes_integration.py.

Follows Given-When-Then structure per project convention (see CLAUDE.md).
"""

from __future__ import annotations

import pytest
import tree_sitter_language_pack as tslp

from code_graph.extractors.laravel_routes import extract_laravel_routes
from code_graph.schema import CodeNode, CodeRelationship, HandlerIntent


# ── Constants ──────────────────────────────────────────────────────────────

DEFAULT_FILE = "routes/api.php"
DEFAULT_REPO = "test_repo"

PHP_PRELUDE = b"<?php\nuse Illuminate\\Support\\Facades\\Route;\n"


# ── Helpers ────────────────────────────────────────────────────────────────

def _run(
    source: bytes,
    file_path: str = DEFAULT_FILE,
    repo: str = DEFAULT_REPO,
) -> tuple[list[CodeNode], list[CodeRelationship]]:
    """Parse PHP source and run the extractor. Returns (nodes, relationships)."""
    tree = tslp.get_parser("php").parse(source)
    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []
    extract_laravel_routes(tree, source, file_path, repo, nodes, rels)
    return nodes, rels


def _endpoints(nodes: list[CodeNode]) -> list[CodeNode]:
    return [n for n in nodes if n.label == "Endpoint"]


def _handled_by(rels: list[CodeRelationship]) -> list[CodeRelationship]:
    return [r for r in rels if r.rel_type == "HANDLED_BY"]


# ── Happy path: single route ──────────────────────────────────────────────

def test_empty_source_emits_nothing():
    # Given: an empty PHP source
    source = b"<?php\n"

    # When: the extractor runs
    nodes, rels = _run(source)

    # Then: no nodes and no relationships are produced
    assert nodes == []
    assert rels == []


def test_simple_get_creates_endpoint():
    # Given: a single Route::get declaration with a class handler
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\UserController;

Route::get('/users', [UserController::class, 'index']);
"""
    # When: the extractor runs
    nodes, _ = _run(source)

    # Then: exactly one Endpoint node is emitted with the expected HTTP method + path
    endpoints = _endpoints(nodes)
    assert len(endpoints) == 1
    assert endpoints[0].properties["http_method"] == "GET"
    assert endpoints[0].properties["path"] == "/users"


def test_endpoint_carries_file_and_repo_metadata():
    # Given: a Route::get in a specific file / repo
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\UserController;

Route::get('/users', [UserController::class, 'index']);
"""
    # When: the extractor runs with custom file_path and repo
    nodes, _ = _run(source, file_path="routes/web.php", repo="myapp")

    # Then: the Endpoint reflects that metadata
    ep = _endpoints(nodes)[0]
    assert ep.repo == "myapp"
    assert ep.file_path == "routes/web.php"
    assert ep.language == "php"
    assert ep.properties["framework"] == "laravel"
    assert ep.properties["protocol"] == "REST"


def test_simple_get_creates_handled_by_edge():
    # Given: a Route::get with [UserController::class, 'index']
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\UserController;

Route::get('/users', [UserController::class, 'index']);
"""
    # When: the extractor runs
    nodes, rels = _run(source)

    # Then: exactly one HANDLED_BY edge points from the Endpoint to the handler placeholder
    handled = _handled_by(rels)
    assert len(handled) == 1
    ep = _endpoints(nodes)[0]
    assert handled[0].from_fqn == ep.fqn
    assert handled[0].to_fqn == "handler::App\\Http\\Controllers\\UserController::index"


# ── HTTP methods ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("verb,expected", [
    ("get",    "GET"),
    ("post",   "POST"),
    ("put",    "PUT"),
    ("delete", "DELETE"),
])
def test_all_http_methods_supported(verb, expected):
    # Given: a Route call with the given HTTP verb
    source = PHP_PRELUDE + f"""use App\\Http\\Controllers\\FooController;

Route::{verb}('/foo', [FooController::class, 'handle']);
""".encode()

    # When: the extractor runs
    nodes, _ = _run(source)

    # Then: the Endpoint carries the canonical (uppercase) HTTP method
    endpoints = _endpoints(nodes)
    assert len(endpoints) == 1
    assert endpoints[0].properties["http_method"] == expected


# ── Handler FQN resolution ─────────────────────────────────────────────────

def test_handler_fqn_resolves_via_use_statement():
    # Given: a controller imported via `use` with its full namespace
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\ApiGate\\CB\\CbController;

Route::get('/ban-status', [CbController::class, 'checkClientBanStatus']);
"""
    # When: the extractor runs
    _, rels = _run(source)

    # Then: the HANDLED_BY target uses the fully qualified namespace
    handled = _handled_by(rels)
    assert len(handled) == 1
    assert handled[0].to_fqn == (
        "handler::App\\Http\\Controllers\\ApiGate\\CB\\CbController::checkClientBanStatus"
    )


def test_handler_falls_back_to_short_name_when_not_imported():
    # Given: a Route::get referencing a controller that is NOT in a `use` statement
    source = PHP_PRELUDE + b"""
Route::get('/x', [UnknownController::class, 'method']);
"""
    # When: the extractor runs
    _, rels = _run(source)

    # Then: the HANDLED_BY target falls back to the short class name
    handled = _handled_by(rels)
    assert len(handled) == 1
    assert handled[0].to_fqn == "handler::UnknownController::method"


# ── Prefix group nesting ───────────────────────────────────────────────────

def test_prefix_group_propagates_into_nested_routes():
    # Given: Route::prefix('cb')->group(fn() => Route::get(...); Route::post(...))
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\CbController;

Route::prefix('cb')
    ->group(function () {
        Route::get('ban-status', [CbController::class, 'checkBan']);
        Route::post('cb_agreements', [CbController::class, 'store']);
    });
"""
    # When: the extractor runs
    nodes, _ = _run(source)

    # Then: nested routes carry the prefix joined with their own path
    paths = {n.properties["path"]: n.properties["http_method"] for n in _endpoints(nodes)}
    assert paths == {
        "cb/ban-status":   "GET",
        "cb/cb_agreements": "POST",
    }


def test_nested_prefix_groups_accumulate_path_segments():
    # Given: two levels of Route::prefix()->group() nesting
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\UserController;

Route::prefix('v1')
    ->group(function () {
        Route::prefix('users')
            ->group(function () {
                Route::get('/list', [UserController::class, 'index']);
            });
    });
"""
    # When: the extractor runs
    nodes, _ = _run(source)

    # Then: both prefixes are joined to form the final path
    endpoints = _endpoints(nodes)
    assert len(endpoints) == 1
    assert endpoints[0].properties["path"] == "/v1/users/list"


# ── Middleware tolerance ───────────────────────────────────────────────────

def test_chained_middleware_is_ignored_but_route_extracted():
    # Given: routes with various chained ->middleware(...) forms
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\FooController;
use App\\Http\\Middleware\\JwtClientAuthMiddleware;

Route::get('/client/limits', [FooController::class, 'limits'])
    ->middleware([JwtClientAuthMiddleware::class]);

Route::post('/client/notify', [FooController::class, 'notify'])
    ->middleware(JwtClientAuthMiddleware::class);
"""
    # When: the extractor runs
    nodes, rels = _run(source)

    # Then: both endpoints are still extracted, middleware is silently ignored
    endpoints = _endpoints(nodes)
    assert sorted(e.properties["path"] for e in endpoints) == ["/client/limits", "/client/notify"]
    assert len(_handled_by(rels)) == 2


# ── Edge cases / negative ──────────────────────────────────────────────────

def test_inline_closure_handler_emits_endpoint_without_handled_by():
    # Given: a Route::get with an inline closure instead of a controller method
    source = PHP_PRELUDE + b"""
Route::get('/', function () {
    return 'ok';
});
"""
    # When: the extractor runs
    nodes, rels = _run(source)

    # Then: the Endpoint is still emitted (for trace_endpoint lookups), but
    # no HANDLED_BY edge exists because there's no controller to link to
    assert len(_endpoints(nodes)) == 1
    assert _handled_by(rels) == []


def test_route_call_with_no_args_is_ignored():
    # Given: a malformed Route::get() with no arguments
    source = PHP_PRELUDE + b"Route::get();\n"

    # When: the extractor runs
    nodes, _ = _run(source)

    # Then: no endpoint is emitted (need both path + handler)
    assert _endpoints(nodes) == []


def test_route_call_with_only_path_is_ignored():
    # Given: a Route::get('/x') with no handler
    source = PHP_PRELUDE + b"Route::get('/users');\n"

    # When: the extractor runs
    nodes, _ = _run(source)

    # Then: no endpoint is emitted (handler arg is required)
    assert _endpoints(nodes) == []


def test_non_http_route_facade_call_is_ignored():
    # Given: a Route::middleware(...) call which is not an HTTP verb
    source = PHP_PRELUDE + b"Route::middleware('auth');\n"

    # When: the extractor runs
    nodes, _ = _run(source)

    # Then: nothing is emitted — only get/post/put/delete emit endpoints
    assert _endpoints(nodes) == []


def test_unrelated_scoped_call_is_ignored():
    # Given: a non-Route scoped call like User::find(1)
    source = b"""<?php
use App\\Models\\User;

User::find(1);
"""
    # When: the extractor runs
    nodes, _ = _run(source)

    # Then: nothing is emitted — scope must be the literal "Route"
    assert _endpoints(nodes) == []


def test_malformed_php_does_not_raise():
    # Given: a PHP source with a truncated Route::get (syntax error)
    source = PHP_PRELUDE + b"Route::get('/x', [BrokenClass::class,"

    # When: the extractor runs
    # Then: no exception is raised — tree-sitter produces a best-effort tree
    # with ERROR nodes, the extractor either emits nothing or partial data
    nodes, rels = _run(source)  # must not raise
    # We don't assert specific counts; the contract is "no crash".
    assert isinstance(nodes, list)
    assert isinstance(rels, list)


# ── Intents mode (resolver handoff) ────────────────────────────────────────

def _run_intents(
    source: bytes,
    file_path: str = DEFAULT_FILE,
    repo: str = DEFAULT_REPO,
) -> tuple[list[CodeNode], list[CodeRelationship], list[HandlerIntent]]:
    """Run extractor in intents mode — collect HandlerIntent records instead of HANDLED_BY."""
    tree = tslp.get_parser("php").parse(source)
    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []
    intents: list[HandlerIntent] = []
    extract_laravel_routes(
        tree, source, file_path, repo, nodes, rels,
        emit_handler_intents=True, intents=intents,
    )
    return nodes, rels, intents


def test_intents_mode_does_not_emit_handled_by_edges():
    # Given: a single Route::get with a resolved controller
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\UserController;

Route::get('/users', [UserController::class, 'index']);
"""
    # When: the extractor runs with emit_handler_intents=True
    _, rels, intents = _run_intents(source)

    # Then: no HANDLED_BY edges are produced; a HandlerIntent is collected instead
    assert _handled_by(rels) == []
    assert len(intents) == 1


def test_intents_mode_captures_target_class_and_method():
    # Given: a Route::post with a namespaced controller import
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\UserController;

Route::post('/users', [UserController::class, 'store']);
"""
    # When: the extractor runs in intents mode with a non-default file path
    nodes, _, intents = _run_intents(source, file_path="routes/api.php")

    # Then: the HandlerIntent carries the resolved class FQN, method, endpoint link, and file location
    assert len(intents) == 1
    intent = intents[0]
    endpoint = _endpoints(nodes)[0]
    assert intent.endpoint_fqn == endpoint.fqn
    assert intent.target_class_fqn == "App\\Http\\Controllers\\UserController"
    assert intent.target_method == "store"
    assert intent.file_path == "routes/api.php"
    assert intent.line > 0


def test_intents_mode_still_emits_endpoint_node():
    # Given: a route declaration
    source = PHP_PRELUDE + b"""use App\\Http\\Controllers\\UserController;

Route::get('/users', [UserController::class, 'index']);
"""
    # When: the extractor runs in intents mode
    nodes, _, _ = _run_intents(source)

    # Then: the Endpoint node is still produced — only the handler edge is deferred
    endpoints = _endpoints(nodes)
    assert len(endpoints) == 1
    assert endpoints[0].properties["http_method"] == "GET"
    assert endpoints[0].properties["path"] == "/users"
