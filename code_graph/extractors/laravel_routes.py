"""Laravel Route::get/post/put/delete extractor.

Emits Endpoint nodes and HANDLED_BY relationships by walking the tree-sitter
PHP AST. Call from parser.parse_file() after the main walk, for PHP files only.
"""

from __future__ import annotations

from code_graph.schema import CodeNode, CodeRelationship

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


def _extract_handler_from_array(array_node, source: bytes) -> str | None:
    """Parse ``[Controller::class, 'method']`` → 'Controller::method'."""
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

    second = elements[1]
    method_node = second.children[0] if second.children else None
    if method_node is None:
        return None
    method_text = _strip_quotes(_node_text(method_node, source))
    if not method_text:
        return None

    return f"{cls_name}::{method_text}"


def _emit_endpoint(
    method: str,
    path: str,
    handler: str | None,
    route_node,
    file_path: str,
    repo: str,
    nodes: list[CodeNode],
    relationships: list[CodeRelationship],
) -> None:
    http_method = method.upper()
    fqn = f"{repo}::{file_path}::endpoint::{http_method}::{path}"
    endpoint = CodeNode(
        fqn=fqn,
        name=f"{http_method} {path}",
        label="Endpoint",
        file_path=file_path,
        start_line=route_node.start_point[0] + 1,
        end_line=route_node.end_point[0] + 1,
        language="php",
        repo=repo,
        properties={
            "http_method": http_method,
            "path": path,
            "protocol": "REST",
            "framework": "laravel",
        },
    )
    nodes.append(endpoint)

    if handler:
        relationships.append(
            CodeRelationship(
                from_fqn=fqn,
                to_fqn=f"handler::{handler}",
                rel_type="HANDLED_BY",
            )
        )


def _walk(node, source, file_path, repo, nodes, relationships):
    match = _is_route_scoped_call(node)
    if match is not None:
        method, args = match
        if method.lower() in _HTTP_METHODS:
            arg_list = list(_argument_children(args))
            if len(arg_list) >= 2:
                path = _strip_quotes(_node_text(arg_list[0], source))
                handler = _extract_handler_from_array(arg_list[1], source)
                _emit_endpoint(method, path, handler, node, file_path, repo, nodes, relationships)
            return

    for child in node.children:
        _walk(child, source, file_path, repo, nodes, relationships)


def extract_laravel_routes(
    tree,
    source: bytes,
    file_path: str,
    repo: str,
    nodes: list[CodeNode],
    relationships: list[CodeRelationship],
) -> None:
    """Append Endpoint nodes and HANDLED_BY edges found in the PHP AST."""
    _walk(tree.root_node, source, file_path, repo, nodes, relationships)
