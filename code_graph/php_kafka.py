"""PHP Laravel Kafka pub/sub extractor (mateusjunges/laravel-kafka).

Walks tree-sitter-php AST looking for:

  Producer:  Kafka::publishOn('topic')->...->send();
  Consumer:  Kafka::createConsumer()->subscribe('topic')->...->build();

Emits Event nodes keyed by `event::<topic>` — a repo-agnostic FQN that lets
Neo4j MERGE collapse PUBLISHES from one repo and SUBSCRIBES_TO from another
onto the same node. That is the "free cross-repo merge" for Kafka flows.

Guard: `->subscribe()` is matched ONLY in files that import Junges\\Kafka,
to avoid false positives from Centrifugo/Redis/etc. Producer matching does
not need a guard — `Kafka::publishOn` is uniquely the Junges facade shape.

Scope intentionally excluded in MVP (Nasiya recon 2026-04-21: 0 occurrences):
  - Non-literal topic args (variables, concatenation)
  - Alternative consumer entry points outside Kafka::createConsumer

PR B limitation: consumer ->subscribe on member-chain detection is done via
a byte-scan for `Kafka::createConsumer` in the file. If both consumer and a
non-Kafka ->subscribe exist in the same file, both topics are captured —
acceptable given recon shows no such mixed files.

Scale note: this module runs on every PHP file. Keep AST walk O(n) and avoid
per-node string reconstruction.
"""
from __future__ import annotations

import tree_sitter_language_pack as tslp

from .schema import CodeNode, CodeRelationship


# Byte-substring markers. Cheap pre-filter; if absent, skip AST walk entirely.
KAFKA_FACADE_MARKER = b"Kafka::"
# `use Junges\Kafka` appears as literal bytes in source (strings-only, no AST pain).
JUNGES_IMPORT_MARKERS = (b"Junges\\Kafka", b"Junges\\\\Kafka")


def _text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _string_literal_arg(arg_node, source: bytes) -> str | None:
    """If arg_node is `argument` wrapping a `string`, return its string_content."""
    if arg_node.type != "argument":
        return None
    for child in arg_node.children:
        if child.type == "string":
            for inner in child.children:
                if inner.type == "string_content":
                    return _text(inner, source)
            raw = _text(child, source)
            return raw.strip("'\"")
    return None


def _first_string_arg(args_node, source: bytes) -> str | None:
    """First positional `argument` child of an `arguments` node, as a literal str."""
    for child in args_node.children:
        if child.type == "argument":
            return _string_literal_arg(child, source)
    return None


def _scoped_call_parts(node, source: bytes) -> tuple[str, str, "object"] | None:
    """If node is `Scope::method(args)`, return (scope, method, args_node)."""
    if node.type != "scoped_call_expression":
        return None
    scope = method = None
    args = None
    for child in node.children:
        if child.type == "name" and scope is None:
            scope = _text(child, source)
        elif child.type == "name":
            method = _text(child, source)
        elif child.type == "arguments":
            args = child
    if scope is None or method is None or args is None:
        return None
    return scope, method, args


def _member_call_parts(node, source: bytes) -> tuple["object", str, "object"] | None:
    """If node is `<obj>-><method>(args)`, return (obj_node, method, args_node)."""
    if node.type != "member_call_expression":
        return None
    obj = method = args = None
    for child in node.children:
        if obj is None and child.type in (
            "scoped_call_expression", "member_call_expression",
            "variable_name", "name", "function_call_expression",
        ):
            obj = child
        elif child.type == "name":
            method = _text(child, source)
        elif child.type == "arguments":
            args = child
    if obj is None or method is None or args is None:
        return None
    return obj, method, args


def _chain_root(node, source: bytes) -> "object" | None:
    """Walk `member_call_expression` chain to its base node. Returns the base."""
    cur = node
    while cur is not None and cur.type == "member_call_expression":
        parts = _member_call_parts(cur, source)
        if parts is None:
            return None
        cur, _, _ = parts
    return cur


def _walk(node, visit):
    """Iterative pre-order walk, calling visit(n) for every node."""
    stack = [node]
    while stack:
        n = stack.pop()
        visit(n)
        # Reverse for pre-order traversal when popping from stack.
        stack.extend(reversed(n.children))


def extract_php_kafka(
    source: bytes,
    file_path: str,
    repo: str,
    owner_fqn: str | None,
) -> tuple[list[CodeNode], list[CodeRelationship]]:
    """Return (nodes, rels) for Kafka pub/sub found in `source`.

    owner_fqn: stable FQN of the top-level class in the file (preferred source
    of PUBLISHES / SUBSCRIBES_TO). If None (non-class file), falls back to a
    file-level FQN: ``<repo>::<file_path>``.
    """
    # Cheap pre-filter — 99% of PHP files have no Kafka reference.
    if KAFKA_FACADE_MARKER not in source:
        return [], []

    parser = tslp.get_parser("php")
    tree = parser.parse(source)
    root = tree.root_node

    src_fqn = owner_fqn or f"{repo}::{file_path}"
    has_junges_import = any(m in source for m in JUNGES_IMPORT_MARKERS)

    # Collect topics — dedup via sets, Neo4j MERGE also dedups but we keep
    # output minimal for log hygiene and cheap rel construction.
    published: set[str] = set()
    subscribed: set[str] = set()

    def visit(n):
        # Producer: Kafka::publishOn('topic') — scoped_call_expression
        parts = _scoped_call_parts(n, source)
        if parts is not None:
            scope, method, args = parts
            if scope == "Kafka" and method == "publishOn":
                topic = _first_string_arg(args, source)
                if topic:
                    published.add(topic)

        # Consumer: <chain>->subscribe('topic') — member_call_expression
        mparts = _member_call_parts(n, source)
        if mparts is not None and has_junges_import:
            obj, method, args = mparts
            if method == "subscribe":
                # Confirm chain originates from a Kafka:: scoped call.
                root_node = _chain_root(n, source)
                if root_node is not None and root_node.type == "scoped_call_expression":
                    sparts = _scoped_call_parts(root_node, source)
                    if sparts is not None and sparts[0] == "Kafka":
                        topic = _first_string_arg(args, source)
                        if topic:
                            subscribed.add(topic)

    _walk(root, visit)

    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []

    def emit_event(topic: str) -> str:
        # Event is a *shared* node across repos — every publisher and subscriber
        # MERGE's the same `event::<topic>` FQN. file_path / repo MUST stay
        # empty, otherwise `clear_file(path, repo)` on any one publisher's file
        # will DETACH DELETE the Event node AND wipe PUBLISHES / SUBSCRIBES
        # edges from all other repos pointing at it. Discovered 2026-04-23:
        # force-reindex of `application` was deleting Kafka edges from
        # scoringprocess / core as a side effect.
        fqn = f"event::{topic}"
        nodes.append(CodeNode(
            fqn=fqn,
            name=topic,
            label="Event",
            file_path="",
            start_line=0,
            end_line=0,
            language="",
            repo="",
            properties={
                "topic": topic,
                "transport": "kafka",
            },
        ))
        return fqn

    for topic in sorted(published):
        fqn = emit_event(topic)
        rels.append(CodeRelationship(
            from_fqn=src_fqn,
            to_fqn=fqn,
            rel_type="PUBLISHES",
            properties={"topic": topic, "transport": "kafka"},
        ))

    for topic in sorted(subscribed):
        fqn = emit_event(topic)
        rels.append(CodeRelationship(
            from_fqn=src_fqn,
            to_fqn=fqn,
            rel_type="SUBSCRIBES_TO",
            properties={"topic": topic, "transport": "kafka"},
        ))

    return nodes, rels
