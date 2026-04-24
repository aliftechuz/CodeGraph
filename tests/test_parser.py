"""Unit tests for ``parse_file`` — the parser entry point.

Exercises parser-level behaviour unrelated to the Laravel route extractor.
Follows Given-When-Then per project convention (see CLAUDE.md).
"""

from __future__ import annotations

from code_graph.parser import parse_file
from code_graph.schema import CodeRelationship, HandlerIntent


# ── Helpers ────────────────────────────────────────────────────────────────

def _calls(rels: list[CodeRelationship]) -> list[CodeRelationship]:
    return [r for r in rels if r.rel_type == "CALLS"]


PHP_WITH_CALLS = b"""<?php
class Foo {
    public function bar() {
        $this->baz();
    }
    public function baz() {}
}
"""


# ── skip_calls flag ────────────────────────────────────────────────────────

def test_parse_file_default_emits_calls():
    # Given: a PHP file with a method calling another
    # When: parse_file runs with default kwargs
    result = parse_file("app/Foo.php", "test_repo", PHP_WITH_CALLS)

    # Then: CALLS edges are emitted (placeholder form, legacy behaviour)
    assert result is not None
    assert len(_calls(result.relationships)) >= 1


def test_parse_file_skip_calls_emits_no_call_edges():
    # Given: a PHP file with a method calling another
    # When: parse_file runs with skip_calls=True
    result = parse_file("app/Foo.php", "test_repo", PHP_WITH_CALLS, skip_calls=True)

    # Then: no CALLS edges appear in the result
    assert result is not None
    assert _calls(result.relationships) == []


# ── emit_handler_intents flag (resolver handoff) ───────────────────────────

PHP_ROUTE_FILE = b"""<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\UserController;

Route::post('/users', [UserController::class, 'store']);
"""


def _handled_by(rels):
    return [r for r in rels if r.rel_type == "HANDLED_BY"]


def test_parse_file_resolve_mode_exposes_handler_intents():
    # Given: a Laravel route file with a single POST route
    # When: parse_file runs in resolve mode (skip_calls + emit_handler_intents)
    result = parse_file(
        "routes/api.php", "test_repo", PHP_ROUTE_FILE,
        skip_calls=True, emit_handler_intents=True,
    )

    # Then: a HandlerIntent record is exposed via FileParseResult.handler_intents
    assert result is not None
    assert hasattr(result, "handler_intents")
    assert len(result.handler_intents) == 1
    intent = result.handler_intents[0]
    assert isinstance(intent, HandlerIntent)
    assert intent.target_class_fqn == "App\\Http\\Controllers\\UserController"
    assert intent.target_method == "store"


def test_parse_file_resolve_mode_emits_no_handled_by_edges():
    # Given / When: parse_file runs in resolve mode
    result = parse_file(
        "routes/api.php", "test_repo", PHP_ROUTE_FILE,
        skip_calls=True, emit_handler_intents=True,
    )

    # Then: the placeholder HANDLED_BY edges are suppressed — resolver emits them
    assert result is not None
    assert _handled_by(result.relationships) == []


def test_parse_file_default_mode_leaves_handler_intents_empty():
    # Given / When: parse_file runs without emit_handler_intents
    result = parse_file("routes/api.php", "test_repo", PHP_ROUTE_FILE)

    # Then: handler_intents exists but is empty (legacy path still emits HANDLED_BY)
    assert result is not None
    assert getattr(result, "handler_intents", []) == []
    assert len(_handled_by(result.relationships)) == 1
