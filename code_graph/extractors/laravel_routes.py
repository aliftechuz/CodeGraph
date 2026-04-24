"""Laravel Route::get/post/put/delete extractor.

Emits Endpoint nodes and HANDLED_BY relationships by walking the tree-sitter
PHP AST. Call from parser.parse_file() after the main walk, for PHP files only.
"""

from __future__ import annotations

from code_graph.schema import CodeNode, CodeRelationship, HandlerIntent

_HTTP_METHODS = {"get", "post", "put", "delete"}


def _node_text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _strip_quotes(s: str) -> str:
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return s[1:-1]
    return s


def _arguments_of(call_node):
    return call_node.child_by_field_name("arguments")


def _argument_children(args_node):
    """Yield real argument AST nodes, skipping punctuation."""
    if args_node is None:
        return
    for child in args_node.children:
        if child.type in (",", "(", ")", "comment"):
            continue
        # tree-sitter-php wraps each argument in an `argument` node
        if child.type == "argument":
            # unwrap to the actual expression
            for sub in child.children:
                if sub.type not in (",", "(", ")"):
                    yield sub
                    break
            continue
        yield child


def _is_route_scoped_call(node) -> tuple[str, object] | None:
    """If node is ``Route::METHOD(...)``, return (method_name, arguments_node)."""
    if node.type != "scoped_call_expression":
        return None
    scope = node.child_by_field_name("scope")
    name = node.child_by_field_name("name")
    if scope is None or name is None:
        return None
    if scope.text != b"Route":
        return None
    return name.text.decode(), _arguments_of(node)


def _collect_use_map(root_node, source: bytes) -> dict[str, str]:
    """Map short class name → full namespace from ``use`` statements.

    Handles the forms we actually see in Laravel route files:
        use Foo\\Bar\\Baz;                     -> {'Baz': 'Foo\\Bar\\Baz'}
        use Foo\\Bar\\Baz as Qux;              -> {'Qux': 'Foo\\Bar\\Baz'}
    """
    use_map: dict[str, str] = {}

    def visit(node):
        if node.type == "namespace_use_declaration":
            for clause in node.children:
                if clause.type != "namespace_use_clause":
                    continue
                name_node = clause.child_by_field_name("name")
                alias_node = clause.child_by_field_name("alias")
                if name_node is None:
                    for sub in clause.children:
                        if sub.type in ("qualified_name", "name"):
                            name_node = sub
                            break
                if name_node is None:
                    continue
                full = _node_text(name_node, source).lstrip("\\")
                short = full.rsplit("\\", 1)[-1]
                key = _node_text(alias_node, source) if alias_node is not None else short
                use_map[key] = full
        for child in node.children:
            visit(child)

    visit(root_node)
    return use_map


def _extract_handler_from_array(array_node, source: bytes, use_map: dict[str, str]) -> str | None:
    """Parse ``[Controller::class, 'method']`` → 'FullNs\\Controller::method'."""
    if array_node is None or array_node.type != "array_creation_expression":
        return None
    elements = [c for c in array_node.children if c.type == "array_element_initializer"]
    if len(elements) < 2:
        return None

    first = elements[0]
    cls_ref = first.children[0] if first.children else None
    if cls_ref is None or cls_ref.type != "class_constant_access_expression":
        return None
    cls_name_node = cls_ref.child_by_field_name("class") or cls_ref.children[0]
    cls_name = _node_text(cls_name_node, source)
    resolved_cls = use_map.get(cls_name, cls_name)

    second = elements[1]
    method_node = second.children[0] if second.children else None
    if method_node is None:
        return None
    method_text = _strip_quotes(_node_text(method_node, source))
    if not method_text:
        return None

    return f"{resolved_cls}::{method_text}"


def _is_prefix_group(node, source: bytes) -> tuple[str, object] | None:
    """If node is ``Route::prefix('X')->group(fn)`` (possibly with a longer
    member-call chain rooted at ``Route::prefix``), return ``(prefix, closure_node)``.
    Otherwise None.
    """
    if node.type != "member_call_expression":
        return None
    name_node = node.child_by_field_name("name")
    if name_node is None or name_node.text != b"group":
        return None

    args = _arguments_of(node)
    closure = None
    for a in _argument_children(args):
        if a.type in (
            "anonymous_function",
            "anonymous_function_creation_expression",
            "arrow_function",
        ):
            closure = a
            break
    if closure is None:
        return None

    # Walk down object chain looking for Route::prefix(...)
    obj = node.child_by_field_name("object")
    prefix_value: str | None = None
    while obj is not None:
        if obj.type == "scoped_call_expression":
            scope = obj.child_by_field_name("scope")
            nm = obj.child_by_field_name("name")
            if (scope is not None and scope.text == b"Route"
                    and nm is not None and nm.text == b"prefix"):
                prefix_args = list(_argument_children(_arguments_of(obj)))
                if prefix_args:
                    prefix_value = _strip_quotes(_node_text(prefix_args[0], source))
            break
        if obj.type == "member_call_expression":
            obj = obj.child_by_field_name("object")
            continue
        break

    if prefix_value is None:
        return None
    return prefix_value, closure


def _join_prefix(stack: list[str], path: str) -> str:
    parts = [p.strip("/") for p in stack if p is not None]
    parts = [p for p in parts if p]
    rest = path.lstrip("/")
    joined = "/".join(parts + ([rest] if rest else []))
    if path.startswith("/"):
        return "/" + joined if not joined.startswith("/") else joined
    return joined


def _emit_endpoint(
    method: str,
    path: str,
    handler: str | None,
    route_node,
    prefix_stack: list[str],
    file_path: str,
    repo: str,
    nodes: list[CodeNode],
    relationships: list[CodeRelationship],
    *,
    emit_handler_intents: bool = False,
    intents: list[HandlerIntent] | None = None,
) -> None:
    http_method = method.upper()
    full_path = _join_prefix(prefix_stack, path)
    fqn = f"{repo}::{file_path}::endpoint::{http_method}::{full_path}"
    endpoint = CodeNode(
        fqn=fqn,
        name=f"{http_method} {full_path}",
        label="Endpoint",
        file_path=file_path,
        start_line=route_node.start_point[0] + 1,
        end_line=route_node.end_point[0] + 1,
        language="php",
        repo=repo,
        properties={
            "http_method": http_method,
            "path": full_path,
            "protocol": "REST",
            "framework": "laravel",
        },
    )
    nodes.append(endpoint)

    if not handler:
        return

    if emit_handler_intents and intents is not None:
        target_class, sep, target_method = handler.rpartition("::")
        if sep and target_class and target_method:
            intents.append(
                HandlerIntent(
                    endpoint_fqn=fqn,
                    target_class_fqn=target_class,
                    target_method=target_method,
                    file_path=file_path,
                    line=route_node.start_point[0] + 1,
                )
            )
        return

    relationships.append(
        CodeRelationship(
            from_fqn=fqn,
            to_fqn=f"handler::{handler}",
            rel_type="HANDLED_BY",
        )
    )


def _walk(
    node, source, file_path, repo, use_map, prefix_stack, nodes, relationships,
    *,
    emit_handler_intents: bool = False,
    intents: list[HandlerIntent] | None = None,
):
    # 1. Route::prefix('x')->group(fn) — recurse into closure body with extra prefix
    pg = _is_prefix_group(node, source)
    if pg is not None:
        prefix_value, closure = pg
        # anonymous_function has body as ``compound_statement`` child
        body = closure.child_by_field_name("body")
        if body is None:
            for c in closure.children:
                if c.type == "compound_statement":
                    body = c
                    break
        targets = [body] if body is not None else list(closure.children)
        for child in targets:
            _walk(child, source, file_path, repo, use_map,
                  prefix_stack + [prefix_value], nodes, relationships,
                  emit_handler_intents=emit_handler_intents, intents=intents)
        return

    # 2. Route::METHOD(...)
    match = _is_route_scoped_call(node)
    if match is not None:
        method, args = match
        if method.lower() in _HTTP_METHODS:
            arg_list = list(_argument_children(args))
            if len(arg_list) >= 2:
                path = _strip_quotes(_node_text(arg_list[0], source))
                handler = _extract_handler_from_array(arg_list[1], source, use_map)
                _emit_endpoint(
                    method, path, handler, node, prefix_stack,
                    file_path, repo, nodes, relationships,
                    emit_handler_intents=emit_handler_intents, intents=intents,
                )
            return

    for child in node.children:
        _walk(child, source, file_path, repo, use_map, prefix_stack, nodes, relationships,
              emit_handler_intents=emit_handler_intents, intents=intents)


def extract_laravel_routes(
    tree,
    source: bytes,
    file_path: str,
    repo: str,
    nodes: list[CodeNode],
    relationships: list[CodeRelationship],
    *,
    emit_handler_intents: bool = False,
    intents: list[HandlerIntent] | None = None,
) -> None:
    """Append Endpoint nodes and HANDLED_BY edges found in the PHP AST.

    When ``emit_handler_intents=True`` and an ``intents`` list is supplied, the
    extractor appends a :class:`HandlerIntent` record for each route→controller
    binding instead of an ``HANDLED_BY`` placeholder edge. The resolver
    (``ResolverLoader.load_handlers``) later verifies that the target Function
    node exists in the graph and emits the real ``HANDLED_BY`` edge.
    """
    root = tree.root_node
    use_map = _collect_use_map(root, source)
    _walk(
        root, source, file_path, repo, use_map, [], nodes, relationships,
        emit_handler_intents=emit_handler_intents, intents=intents,
    )
