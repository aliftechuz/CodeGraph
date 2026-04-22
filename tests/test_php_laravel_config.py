"""Tests for config/local_services.php parser.

Covers:
  - Happy path: extract top-level array keys from a realistic file.
  - Absent file → None (caller should use fallback map).
  - Convention: `service_X` → `X`.
  - Historical aliases win over convention.
  - Non-service keys (mobi, elasticsearch) are dropped.
  - Fallback is respected when keys is None.
"""
from __future__ import annotations

from pathlib import Path

from code_graph.php_laravel_config import (
    HISTORICAL_ALIASES,
    build_config_key_to_repo,
    read_local_services_keys,
    resolve_config_map,
)


def _write_cfg(tmp_path: Path, body: str) -> Path:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "local_services.php").write_text(body)
    return tmp_path


# ── read_local_services_keys ────────────────────────────────────────────────

def test_read_keys_returns_none_when_file_absent(tmp_path: Path):
    assert read_local_services_keys(tmp_path) is None


def test_read_keys_extracts_top_level_keys(tmp_path: Path):
    body = """<?php
declare(strict_types=1);

return [
    'service_core' => [
        'domain' => env('SERVICE_CORE_DOMAIN'),
    ],
    'service_application' => [
        'domain' => env('SERVICE_APPLICATION_DOMAIN'),
    ],
    'mobi' => [
        'access_token' => env('MOBI_ACCESS_TOKEN'),
    ],
];
"""
    root = _write_cfg(tmp_path, body)
    keys = read_local_services_keys(root)
    assert keys == ["service_core", "service_application", "mobi"]


def test_read_keys_ignores_nested_arrays(tmp_path: Path):
    """Nested array keys (like domain, access_token) must not be surfaced."""
    body = """<?php
return [
    'service_x' => [
        'domain' => env('X'),
        'nested' => ['key' => 'value'],
    ],
];
"""
    root = _write_cfg(tmp_path, body)
    assert read_local_services_keys(root) == ["service_x"]


# ── build_config_key_to_repo ────────────────────────────────────────────────

def test_build_convention_service_prefix():
    assert build_config_key_to_repo(["service_card", "service_merchant"]) == {
        "service_card": "card",
        "service_merchant": "merchant",
    }


def test_build_historical_aliases_override_convention():
    # `service_scoring` by convention would map to `scoring`, but historically
    # it points at the scoringprocess repo (routes start with /service-scoring/).
    result = build_config_key_to_repo(["service_scoring", "service_client"])
    assert result["service_scoring"] == "scoringprocess"
    assert result["service_client"] == "core"


def test_build_drops_non_service_keys():
    # External SaaS keys (mobi, elasticsearch, cb_service) are not in the
    # cross-repo graph — drop them.
    result = build_config_key_to_repo([
        "service_core", "mobi", "elasticsearch", "cb_service",
    ])
    assert result == {"service_core": "core"}


def test_build_none_returns_fallback_unchanged():
    fallback = {"service_core": "core", "service_merchant": "merchant"}
    assert build_config_key_to_repo(None, fallback=fallback) == fallback


def test_build_merges_with_fallback():
    # Fallback provides baseline; config file contributes more.
    fallback = {"service_core": "core"}
    result = build_config_key_to_repo(["service_card"], fallback=fallback)
    assert result == {"service_core": "core", "service_card": "card"}


# ── resolve_config_map ──────────────────────────────────────────────────────

def test_resolve_absent_file_returns_fallback(tmp_path: Path):
    fallback = {"service_core": "core"}
    assert resolve_config_map(tmp_path, fallback) == fallback


def test_resolve_present_file_extends_fallback(tmp_path: Path):
    body = """<?php
return [
    'service_delivery' => ['domain' => env('X')],
];
"""
    root = _write_cfg(tmp_path, body)
    result = resolve_config_map(root, {"service_core": "core"})
    assert result == {"service_core": "core", "service_delivery": "delivery"}


def test_historical_aliases_well_formed():
    # Guard against typos when someone appends an alias.
    for key, repo in HISTORICAL_ALIASES.items():
        assert key.startswith("service_") or key == "service_client"
        assert repo and " " not in repo
