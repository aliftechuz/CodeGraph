"""PHP cross-repo HTTP call extractor.

Detects Laravel HttpRepository-style classes that call other internal services
and emits CALLS_HTTP edges into those services' Endpoint nodes.

Shape (observed in all 4 Nasiya PHP repos):

    Http::baseUrl(config('local_services.service_core.domain'))   // target key
        ->acceptJson();
    $this->request()->get("clients/$id/is-suspicious")             // verb + path

Emits:

  * Endpoint node with FQN `endpoint::<target_repo>::<METHOD>::<path>` —
    identical shape to PR A's Laravel route Endpoint nodes, so Neo4j MERGE
    collapses them whenever both sides agree on the path.
  * CALLS_HTTP edge from the caller class FQN (falls back to file-level FQN
    for scripts without a class) to the Endpoint FQN.

Scope cuts for MVP (Nasiya recon 2026-04-21):
  - Dynamic config key (`config($var)`) → skip.
  - Unknown target key (Mobi, Paymo, MyID, external SaaS) → skip silently.
  - Path with ≥1 variable slot → each slot collapsed to `{}`; we lose the
    parameter name, but the shape is enough for MERGE and for humans.

Guard against false positives: a `->get/post/put/...` call counts as HTTP
only if its receiver chain traces back to `Http::baseUrl(...)` or to a
`$this->(base)?request()` method. Keeps Eloquent/Collection verbs out.
"""
from __future__ import annotations

import logging

import tree_sitter_language_pack as tslp

from .schema import CodeNode, CodeRelationship

log = logging.getLogger("code_graph.php_http")


# Byte-level pre-filter — 99%+ of PHP files never touch outbound HTTP.
HTTP_BASE_URL_MARKER = b"Http::baseUrl("
LOCAL_SERVICES_MARKER = b"local_services."

# Config key → repo name in the graph.
#
# As of S1.2, this is the FALLBACK. The preferred source is each caller
# repo's `config/local_services.php`, parsed once per index run by
# `php_laravel_config.resolve_config_map()` and passed in via the
# `config_map` argument of `extract_php_http`. This constant is used only
# when the config file is absent (non-Laravel repos) or missing a key.
FALLBACK_CONFIG_KEY_TO_REPO: dict[str, str] = {
    "service_client": "core",
    "service_core": "core",
    "service_limit": "core",
    "service_scoringprocess": "scoringprocess",
    "service_credit": "credit",
    "service_application": "application",
    "service_delivery": "delivery",
    "service_merchant": "merchant",
    "service_card": "card",
    "service_support": "support",
}

HTTP_VERBS: frozenset[str] = frozenset({"get", "post", "put", "patch", "delete"})

# Chain-root check accepts two entry points (see `_verb_receiver_is_http`):
#   1. the chain ends at `Http::baseUrl(...)` — direct facade call, or
#   2. the chain ends at `$this` AND at least one method on the way is a
#      known HTTP helper (request / baseRequest / req / http / httpClient).
# Whitelisting the helper name is what separates real outbound HTTP from
# Eloquent/Collection/cache chains that happen to share the `->get/post/...`
# suffix in the same file. Before this guard, any `$this->method()->get('x')`
# leaked into the graph as a CALLS_HTTP edge.
HTTP_HELPER_NAMES: frozenset[str] = frozenset({
    "request", "baseRequest", "req", "http", "httpClient",
})


def _text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _walk(node, visit):
    """Iterative pre-order walk calling visit(n) for every node."""
    stack = [node]
    while stack:
        n = stack.pop()
        visit(n)
        stack.extend(reversed(n.children))


def _extract_string_content(string_node, source: bytes) -> str | None:
    """Extract literal text from a tree-sitter-php `string` node."""
    for child in string_node.children:
        if child.type == "string_content":
            return _text(child, source)
    raw = _text(string_node, source)
    return raw.strip("'\"") or None


# ── Target service detection ────────────────────────────────────────────────

def _find_config_key_in_tree(node, source: bytes) -> str | None:
    """Find `config('local_services.X.Y')` anywhere under node, return `X` or None."""
    if node.type == "function_call_expression":
        name_node = next((c for c in node.children if c.type == "name"), None)
        if name_node is not None and _text(name_node, source) == "config":
            args_node = next((c for c in node.children if c.type == "arguments"), None)
            if args_node is not None:
                for arg in args_node.children:
                    if arg.type != "argument":
                        continue
                    for inner in arg.children:
                        if inner.type == "string":
                            content = _extract_string_content(inner, source)
                            if content and content.startswith("local_services."):
                                parts = content.split(".")
                                if len(parts) >= 2 and parts[1]:
                                    return parts[1]
    for child in node.children:
        found = _find_config_key_in_tree(child, source)
        if found is not None:
            return found
    return None


def _collect_target_repos(
    root,
    source: bytes,
    config_map: dict[str, str],
    file_path: str,
) -> set[str]:
    """Every `Http::baseUrl(config('local_services.X.*'))` call contributes one X."""
    targets: set[str] = set()

    def visit(n):
        if n.type != "scoped_call_expression":
            return
        names = [c for c in n.children if c.type == "name"]
        if len(names) < 2:
            return
        if _text(names[0], source) != "Http" or _text(names[1], source) != "baseUrl":
            return
        args_node = next((c for c in n.children if c.type == "arguments"), None)
        if args_node is None:
            return
        key = _find_config_key_in_tree(args_node, source)
        if key is None:
            return
        mapped = config_map.get(key)
        if mapped:
            targets.add(mapped)
            return
        # Unknown key — log once per file occurrence so the operator can
        # decide whether to add it to local_services.php / HISTORICAL_ALIASES
        # or ignore it (external SaaS like mobi, paymo, myid).
        log.info(
            "php_http: unknown local_services key '%s' in %s — "
            "add it to config/local_services.php or ignore if external",
            key, file_path,
        )

    _walk(root, visit)
    return targets


# ── Path extraction ─────────────────────────────────────────────────────────

def _encapsed_to_path(node, source: bytes) -> str:
    """`"clients/$id/foo"` → `clients/{}/foo` — collapse each variable slot to `{}`.

    PHP has two interpolation forms inside double-quoted strings:
      - Simple:  "clients/$id"         → tokens: string_content, variable_name
      - Braced:  "clients/{$id}/foo"   → tokens: string_content, `{`, variable_name, `}`, ...

    The `{` and `}` tokens carry no content and must be dropped; only the
    variable contributes a `{}` placeholder.
    """
    parts: list[str] = []
    for child in node.children:
        if child.type == "string_content":
            parts.append(_text(child, source))
        elif child.type in ('"', "'", "{", "}"):
            continue
        else:
            # variable_name or any nested expression
            parts.append("{}")
    return "".join(parts)


def _concat_to_path(node, source: bytes) -> str:
    """`'clients/' . $id . '/foo'` → `clients/{}/foo`. Node is a binary_expression."""
    parts: list[str] = []
    for child in node.children:
        if child.type == "string":
            parts.append(_extract_string_content(child, source) or "")
        elif child.type == "encapsed_string":
            parts.append(_encapsed_to_path(child, source))
        elif child.type == "binary_expression":
            parts.append(_concat_to_path(child, source))
        elif child.type == ".":
            continue
        else:
            # variable, method call, name — a dynamic slot
            parts.append("{}")
    return "".join(parts)


def _extract_path_arg(arg_node, source: bytes) -> str | None:
    """First positional argument to a verb call → normalized path or None."""
    if arg_node.type != "argument":
        return None
    for child in arg_node.children:
        if child.type == "string":
            return _extract_string_content(child, source)
        if child.type == "encapsed_string":
            return _encapsed_to_path(child, source)
        if child.type == "binary_expression":
            return _concat_to_path(child, source)
    return None


def _normalize_path(path: str) -> str:
    """Strip leading `/` so shape matches PR A's Laravel route paths."""
    return path.lstrip("/")


# ── Verb-call receiver guard ────────────────────────────────────────────────

def _member_call_method_name(node, source: bytes) -> str | None:
    """Return the method identifier of a `<obj>-><method>(args)` call."""
    if node.type != "member_call_expression":
        return None
    for child in node.children:
        if child.type == "name":
            return _text(child, source)
    return None


def _descend_receiver(node):
    """Return the receiver of a member_call / function_call node, or None."""
    return next(
        (c for c in node.children if c.type in (
            "scoped_call_expression", "member_call_expression",
            "function_call_expression", "variable_name",
        )),
        None,
    )


def _verb_receiver_is_http(node, source: bytes, file_path: str) -> bool:
    """True iff the verb-call's receiver chain is an outbound HTTP chain.

    Accepts two shapes:

      1. Chain root is `Http::baseUrl(...)` (direct facade).
      2. Chain root is `$this`, AND somewhere in the chain we saw a call to
         a whitelisted HTTP helper (`request`, `baseRequest`, `req`, `http`,
         `httpClient`). This is what separates `$this->request()->get('x')`
         (HTTP) from `$this->logger()->get('key')` (cache/logger with the
         same `->get` suffix).

    When the chain ends at `$this` but no whitelisted helper was seen, we
    log the last method name on INFO. This is the operator's signal that a
    helper alias exists which should be added to HTTP_HELPER_NAMES — better
    than losing the edge silently during rollout to new repos.

    Before P0-1 any `$this`-rooted chain matched. In real Nasiya repos that
    turned Eloquent scopes, cache calls, and collection verbs into false
    CALLS_HTTP edges once a file happened to contain `Http::baseUrl(`.
    """
    saw_http_helper = False
    last_method_name: str | None = None
    cur = _descend_receiver(node)
    while cur is not None:
        if cur.type == "scoped_call_expression":
            names = [c for c in cur.children if c.type == "name"]
            return (len(names) >= 2
                    and _text(names[0], source) == "Http"
                    and _text(names[1], source) == "baseUrl")
        if cur.type == "variable_name":
            names = [c for c in cur.children if c.type == "name"]
            if len(names) != 1 or _text(names[0], source) != "this":
                return False
            if not saw_http_helper and last_method_name is not None:
                log.info(
                    "php_http: unrecognized helper '$this->%s()' in %s — "
                    "add to HTTP_HELPER_NAMES if this is an outbound HTTP wrapper",
                    last_method_name, file_path,
                )
            return saw_http_helper
        if cur.type == "member_call_expression":
            method = _member_call_method_name(cur, source)
            if method:
                last_method_name = method
                if method in HTTP_HELPER_NAMES:
                    saw_http_helper = True
            cur = _descend_receiver(cur)
            continue
        return False
    return False


def _verb_from_call(node, source: bytes) -> tuple[str, "object"] | None:
    """If node is `<expr>-><verb>(...)` where verb ∈ HTTP_VERBS, return (VERB, args_node)."""
    if node.type != "member_call_expression":
        return None
    method = args = None
    for child in node.children:
        if child.type == "name":
            method = _text(child, source)
        elif child.type == "arguments":
            args = child
    if method is None or args is None:
        return None
    if method.lower() not in HTTP_VERBS:
        return None
    return method.lower(), args


# ── Public entry point ──────────────────────────────────────────────────────

def extract_php_http(
    source: bytes,
    file_path: str,
    repo: str,
    owner_fqn: str | None,
    config_map: dict[str, str] | None = None,
) -> tuple[list[CodeNode], list[CodeRelationship]]:
    """Return (nodes, rels) for cross-repo HTTP calls found in `source`.

    owner_fqn: stable FQN of the first top-level class (preferred source of
    CALLS_HTTP). If None, falls back to file-level FQN `<repo>::<file_path>`.

    config_map: caller repo's `local_services.<key>` → target-repo-name
    map, built by `php_laravel_config.resolve_config_map()`. If None, the
    hardcoded `FALLBACK_CONFIG_KEY_TO_REPO` is used (legacy callers,
    unit tests).
    """
    if HTTP_BASE_URL_MARKER not in source or LOCAL_SERVICES_MARKER not in source:
        return [], []

    parser = tslp.get_parser("php")
    tree = parser.parse(source)
    root = tree.root_node

    effective_map = config_map if config_map is not None else FALLBACK_CONFIG_KEY_TO_REPO
    targets = _collect_target_repos(root, source, effective_map, file_path)
    if not targets:
        return [], []

    if len(targets) > 1:
        log.warning(
            "php_http: multiple baseUrl targets in %s: %s — picking %s "
            "(first alphabetically). Split this file if both are real.",
            file_path, sorted(targets), sorted(targets)[0],
        )
    # MVP: pick one target per file deterministically. In practice each
    # HttpRepository file points at exactly one service (confirmed in recon).
    target_repo = sorted(targets)[0]
    src_fqn = owner_fqn or f"{repo}::{file_path}"

    seen_fqns: set[str] = set()
    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []

    def visit(n):
        v = _verb_from_call(n, source)
        if v is None:
            return
        if not _verb_receiver_is_http(n, source, file_path):
            return
        verb, args = v
        path = None
        for arg in args.children:
            if arg.type == "argument":
                path = _extract_path_arg(arg, source)
                break
        if not path:
            return
        normalized = _normalize_path(path)
        if not normalized:
            return
        method = verb.upper()
        fqn = f"endpoint::{target_repo}::{method}::{normalized}"
        if fqn in seen_fqns:
            return
        seen_fqns.add(fqn)
        nodes.append(CodeNode(
            fqn=fqn,
            name=normalized,
            label="Endpoint",
            file_path=file_path,
            start_line=0,
            end_line=0,
            language="php",
            repo=target_repo,
            properties={
                "method": method,
                "path": normalized,
                # Explicit marker consumed by `http_resolver.py`. Keeps the
                # resolver decoupled from the absence of `http_method` (which
                # used to double as a placeholder signal and is easy to break
                # accidentally when a future extractor forgets the field).
                "placeholder": True,
            },
        ))
        rels.append(CodeRelationship(
            from_fqn=src_fqn,
            to_fqn=fqn,
            rel_type="CALLS_HTTP",
            properties={
                "method": method,
                "path": normalized,
                "target_repo": target_repo,
            },
        ))

    _walk(root, visit)
    return nodes, rels
