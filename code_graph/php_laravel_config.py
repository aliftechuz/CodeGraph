"""Parse `config/local_services.php` → local-service-key → target-repo map.

Replaces the hardcoded `CONFIG_KEY_TO_REPO` table in `php_http.py`. Called
once per repo during indexing; the resulting map is attached to the
Repository node and passed to the HTTP extractor for every file in that
repo.

Convention: `service_<name>` → `<name>` (matches Nasiya repo naming).
Non-service keys (`mobi`, `elasticsearch`, `cb_service`, ...) are dropped
— they are external SaaS and not part of the cross-repo graph.

Historical aliases (where convention does not hold) are centralized in
`HISTORICAL_ALIASES`. When a new legacy alias surfaces during 12-repo
rollout, add it here — no extractor edit required.
"""
from __future__ import annotations

import logging
from pathlib import Path

import tree_sitter_language_pack as tslp

log = logging.getLogger("code_graph.php_laravel_config")


HISTORICAL_ALIASES: dict[str, str] = {
    # Legacy Client domain, now in service-core.
    "service_client": "core",
    "service_core": "core",
    # Limit subdomain of service-core — no separate repo.
    "service_limit": "core",
    # Prefix-only alias for service-scoringprocess (routes start with
    # /service-scoring/ even though the repo is service-scoringprocess).
    "service_scoring": "scoringprocess",
}


def read_local_services_keys(repo_root: Path) -> list[str] | None:
    """Return top-level array keys from `config/local_services.php`.

    Returns None if the file is absent (non-Laravel repo, or missing
    config). Returns [] if the file exists but has no parseable keys —
    that means convention fallback should be used.
    """
    cfg = repo_root / "config" / "local_services.php"
    if not cfg.is_file():
        return None
    try:
        source = cfg.read_bytes()
    except OSError as exc:
        log.warning("cannot read %s: %s", cfg, exc)
        return None

    parser = tslp.get_parser("php")
    tree = parser.parse(source)
    root = tree.root_node

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    keys: list[str] = []

    def _array_keys(array_node) -> None:
        for elem in array_node.children:
            if elem.type != "array_element_initializer":
                continue
            # Shape: `'key' => <value>`. First string child is the key.
            for val in elem.children:
                if val.type == "string":
                    for inner in val.children:
                        if inner.type == "string_content":
                            keys.append(_text(inner))
                            break
                    break

    def _walk(node) -> None:
        if node.type == "return_statement":
            for child in node.children:
                if child.type == "array_creation_expression":
                    _array_keys(child)
            return
        for c in node.children:
            _walk(c)

    _walk(root)
    return keys


def build_config_key_to_repo(
    keys: list[str] | None,
    fallback: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build the `local_services.X` → target-repo-name map.

    If `keys` is None (no config file), return `fallback` unchanged. This
    preserves behavior for non-Laravel repos (Go, Vue) which the indexer
    still passes through the HTTP extractor.
    """
    if keys is None:
        return dict(fallback or {})

    out: dict[str, str] = dict(fallback or {})
    for key in keys:
        if key in HISTORICAL_ALIASES:
            out[key] = HISTORICAL_ALIASES[key]
        elif key.startswith("service_"):
            # `service_X` → `X`. Matches alifnasiya.backend.service-<X> repo
            # naming used everywhere in the Nasiya monorepo.
            out[key] = key.removeprefix("service_")
    return out


def resolve_config_map(repo_root: Path, fallback: dict[str, str]) -> dict[str, str]:
    """Convenience: read + build in one call. Used by the indexer."""
    keys = read_local_services_keys(repo_root)
    result = build_config_key_to_repo(keys, fallback=fallback)
    if keys is None:
        log.debug("no config/local_services.php in %s — using fallback", repo_root)
    else:
        new_keys = set(result.keys()) - set(fallback.keys())
        if new_keys:
            log.info(
                "local_services.php in %s contributed %d new keys: %s",
                repo_root.name, len(new_keys), sorted(new_keys),
            )
    return result
