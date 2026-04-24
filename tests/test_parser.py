"""Unit tests for ``parse_file`` — the parser entry point.

Exercises parser-level behaviour unrelated to the Laravel route extractor.
Follows Given-When-Then per project convention (see CLAUDE.md).
"""

from __future__ import annotations

from code_graph.parser import parse_file
from code_graph.schema import CodeRelationship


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
