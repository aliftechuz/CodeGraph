"""Unit tests for schema dataclasses."""

from __future__ import annotations

import pytest

from code_graph.schema import HandlerIntent


# ── HandlerIntent ──────────────────────────────────────────────────────────

def test_handler_intent_holds_all_required_fields():
    # Given / When: a HandlerIntent is constructed with all fields
    intent = HandlerIntent(
        endpoint_fqn="service-app::routes/api.php::endpoint::POST::/x",
        target_class_fqn="App\\Http\\Controllers\\FooController",
        target_method="store",
        file_path="routes/api.php",
        line=42,
    )

    # Then: every field is exposed unchanged
    assert intent.endpoint_fqn == "service-app::routes/api.php::endpoint::POST::/x"
    assert intent.target_class_fqn == "App\\Http\\Controllers\\FooController"
    assert intent.target_method == "store"
    assert intent.file_path == "routes/api.php"
    assert intent.line == 42


def test_handler_intent_is_frozen():
    # Given: an existing HandlerIntent
    intent = HandlerIntent(
        endpoint_fqn="e", target_class_fqn="C", target_method="m",
        file_path="f.php", line=1,
    )

    # When / Then: attribute assignment raises — the dataclass is immutable
    with pytest.raises(Exception):
        intent.line = 2  # type: ignore[misc]


def test_handler_intent_is_hashable_for_dedup():
    # Given: two HandlerIntents with identical contents
    a = HandlerIntent(endpoint_fqn="e", target_class_fqn="C", target_method="m",
                      file_path="f.php", line=1)
    b = HandlerIntent(endpoint_fqn="e", target_class_fqn="C", target_method="m",
                      file_path="f.php", line=1)

    # When: placed in a set
    unique = {a, b}

    # Then: they collapse to one — hashable and equal by value
    assert len(unique) == 1
