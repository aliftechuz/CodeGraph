"""Laravel routes extractor for PHP — closes Gap 1.

Walks tree-sitter-php AST looking for:

  Route::<verb>(path, [Controller::class, 'method'])->middleware([...])?
  Route::prefix(x)->[middleware([...])]?->group(closure)

Accumulates prefix and middleware down nested groups. Emits Endpoint nodes
with properties (http_method, path, controller_class, controller_method,
middleware). HANDLED_BY edges are NOT emitted in this PR — cross-file
class resolution needs a two-pass indexer (deferred to PR A.1). Claude
Desktop can join Endpoint → Class at query time via name/repo match.

Scope intentionally excluded in MVP (confirmed absent in 4 Nasiya repos,
2026-04-21 recon):
  - Route::resource / Route::apiResource (0 occurrences)
  - String-form controllers 'Ctrl@method' (0 occurrences)
  - Non-literal path arguments (0 observed)

Extensions documented in PR A.1 plan.
"""
from __future__ import annotations

import tree_sitter_language_pack as tslp

from .schema import CodeNode, CodeRelationship


ROUTE_VERBS = {"get", "post", "put", "patch", "delete", "options", "any", "match"}
# Maps Laravel verb → list of HTTP methods emitted. `match` is special (first arg = array of methods).
VERB_TO_METHODS: dict[str, list[str]] = {
    "get": ["GET"],
    "post": ["POST"],
    "put": ["PUT"],
    "patch": ["PATCH"],
    "delete": ["DELETE"],
    "options": ["OPTIONS"],
    "any": ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
}
GROUP_CONFIGURATORS = {"prefix", "middleware", "name", "domain", "as", "where", "namespace"}


def _text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _scoped_call_info(node, source: bytes) -> tuple[str, str, "object"] | None:
    """If node is `Scope::method(args)`, return (scope_name, method_name, arguments_node).

    Otherwise None.
    """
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


def _member_call_info(node, source: bytes) -> tuple["object", str, "object"] | None:
    """If node is `<object>-><method>(args)`, return (object_node, method_name, arguments_node)."""
    if node.type != "member_call_expression":
        return None
    method = None
    args = None
    obj = None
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


def _string_literal(arg_node, source: bytes) -> str | None:
    """If arg_node is `argument` wrapping a `string`, return the string_content. Else None."""
    # arg_node.type == "argument"; child[0] is the value.
    if arg_node.type != "argument":
        return None
    for child in arg_node.children:
        if child.type == "string":
            for inner in child.children:
                if inner.type == "string_content":
                    return _text(inner, source)
            # Fallback: strip quotes
            raw = _text(child, source)
            return raw.strip("'\"")
    return None


def _array_string_literals(arg_node, source: bytes) -> list[str]:
    """If arg_node is `argument` wrapping an `array_creation_expression`, return string literals."""
    results: list[str] = []
    if arg_node.type != "argument":
        return results
    for child in arg_node.children:
        if child.type == "array_creation_expression":
            for elem in child.children:
                if elem.type == "array_element_initializer":
                    for val in elem.children:
                        if val.type == "string":
                            for inner in val.children:
                                if inner.type == "string_content":
                                    results.append(_text(inner, source))
                                    break
                        elif val.type == "class_constant_access_expression":
                            # e.g. MerchantMiddleware::class — use class name
                            for c in val.children:
                                if c.type == "name" and _text(c, source) != "class":
                                    results.append(_text(c, source))
                                    break
    return results


def _controller_from_array(arg_node, source: bytes) -> tuple[str | None, str | None]:
    """Parse `[Controller::class, 'methodName']` → (Controller, methodName)."""
    if arg_node.type != "argument":
        return None, None
    for child in arg_node.children:
        if child.type == "array_creation_expression":
            class_name = None
            method_name = None
            for elem in child.children:
                if elem.type != "array_element_initializer":
                    continue
                for val in elem.children:
                    if val.type == "class_constant_access_expression":
                        # first `name` is class simple name
                        for c in val.children:
                            if c.type == "name" and _text(c, source) != "class":
                                class_name = _text(c, source)
                                break
                    elif val.type == "string":
                        for inner in val.children:
                            if inner.type == "string_content":
                                method_name = _text(inner, source)
                                break
            return class_name, method_name
    return None, None


def _arguments_list(args_node) -> list["object"]:
    """Return list of `argument` children of an `arguments` node."""
    return [c for c in args_node.children if c.type == "argument"]


def _join_path(prefix: str, path: str) -> str:
    """Concatenate Laravel route segments with exactly one '/' between them."""
    if not prefix:
        return path.lstrip("/")
    if not path:
        return prefix.rstrip("/")
    return f"{prefix.rstrip('/')}/{path.lstrip('/')}"


def _find_closure(args_node) -> "object" | None:
    """Return the anonymous_function child inside an arguments node, if any."""
    for arg in _arguments_list(args_node):
        for child in arg.children:
            if child.type in ("anonymous_function", "arrow_function", "anonymous_function_creation_expression"):
                return child
    return None


def _chain_base_and_calls(node, source: bytes) -> tuple["object" | None, list[tuple[str, "object"]]]:
    """Unwind a member_call_expression chain down to the scoped_call base.

    Returns (base_scoped_call_node, [(method_name, args_node), ...]).
    The list is in order from base outward (innermost to outermost).
    If not a Route chain, returns (None, []).
    """
    calls: list[tuple[str, "object"]] = []
    cur = node
    while cur is not None and cur.type == "member_call_expression":
        info = _member_call_info(cur, source)
        if info is None:
            return None, []
        obj, method, args = info
        calls.append((method, args))
        cur = obj
    calls.reverse()
    if cur is None or cur.type != "scoped_call_expression":
        return None, []
    scoped = _scoped_call_info(cur, source)
    if scoped is None:
        return None, []
    scope, method, args = scoped
    if scope != "Route":
        return None, []
    # Prepend base call so calls = [(base_method, base_args), ...chain...]
    return cur, [(method, args)] + calls


def extract_laravel_routes(
    source: bytes,
    file_path: str,
    repo: str,
) -> tuple[list[CodeNode], list[CodeRelationship]]:
    """Entry point. Return (nodes, relationships) for all Route declarations found."""
    parser = tslp.get_parser("php")
    tree = parser.parse(source)
    root = tree.root_node

    nodes: list[CodeNode] = []
    rels: list[CodeRelationship] = []

    def emit_endpoint(
        methods: list[str],
        path: str,
        controller_class: str | None,
        controller_method: str | None,
        middleware: list[str],
        line: int,
    ) -> None:
        for http_method in methods:
            fqn = f"endpoint::{repo}::{http_method}::{path}"
            nodes.append(CodeNode(
                fqn=fqn,
                name=f"{http_method} {path}",
                label="Endpoint",
                file_path=file_path,
                start_line=line,
                end_line=line,
                language="php",
                repo=repo,
                properties={
                    "http_method": http_method,
                    "path": path,
                    "protocol": "REST",
                    "framework": "laravel",
                    "controller_class": controller_class or "",
                    "controller_method": controller_method or "",
                    "middleware": middleware,
                },
            ))

    def handle_chain(scoped_or_member_node, prefix: str, middleware: list[str]) -> bool:
        """If node is a Route chain, process it. Return True if handled (skip default recurse)."""
        # Normalize: scoped_call alone, or member_call chain
        if scoped_or_member_node.type == "scoped_call_expression":
            info = _scoped_call_info(scoped_or_member_node, source)
            if info is None:
                return False
            scope, method, args = info
            if scope != "Route":
                return False
            # Leaf route: Route::verb('path', [...])
            return _emit_leaf(method, args, prefix, middleware,
                              scoped_or_member_node.start_point[0] + 1)
        if scoped_or_member_node.type == "member_call_expression":
            base, calls = _chain_base_and_calls(scoped_or_member_node, source)
            if base is None:
                return False
            # calls[0] = (base_method, base_args), calls[-1] = terminal
            terminal_method, terminal_args = calls[-1]
            if terminal_method == "group":
                # Group chain. Accumulate prefix + middleware from earlier calls.
                new_prefix = prefix
                new_middleware = list(middleware)
                for m, a in calls[:-1]:
                    if m == "prefix":
                        args_list = _arguments_list(a)
                        if args_list:
                            p = _string_literal(args_list[0], source) or ""
                            if p:
                                new_prefix = _join_path(new_prefix, p)
                    elif m == "middleware":
                        args_list = _arguments_list(a)
                        if args_list:
                            arg0 = args_list[0]
                            # Can be array or single string
                            lits = _array_string_literals(arg0, source)
                            if lits:
                                new_middleware.extend(lits)
                            else:
                                s = _string_literal(arg0, source)
                                if s:
                                    new_middleware.append(s)
                # Recurse into closure body
                closure = _find_closure(terminal_args)
                if closure is not None:
                    for child in closure.children:
                        if child.type == "compound_statement":
                            for stmt in child.children:
                                _walk(stmt, new_prefix, new_middleware)
                return True
            # Leaf route with ->middleware / ->name etc. chained after it.
            # calls[0] must be a route verb.
            base_method, base_args = calls[0]
            if base_method not in ROUTE_VERBS:
                return False
            # Collect trailing middleware from calls[1:]
            trailing_mw: list[str] = []
            for m, a in calls[1:]:
                if m == "middleware":
                    args_list = _arguments_list(a)
                    if args_list:
                        lits = _array_string_literals(args_list[0], source)
                        if lits:
                            trailing_mw.extend(lits)
                        else:
                            s = _string_literal(args_list[0], source)
                            if s:
                                trailing_mw.append(s)
            return _emit_leaf(base_method, base_args, prefix,
                              middleware + trailing_mw,
                              scoped_or_member_node.start_point[0] + 1)
        return False

    def _emit_leaf(verb: str, args_node, prefix: str, middleware: list[str], line: int) -> bool:
        if verb not in ROUTE_VERBS:
            return False
        args_list = _arguments_list(args_node)
        if verb == "match":
            # Route::match(['GET','POST'], 'path', [Ctrl::class, 'method'])
            if len(args_list) < 3:
                return True  # malformed — skip silently, handled
            methods_literals = _array_string_literals(args_list[0], source)
            http_methods = [m.upper() for m in methods_literals] or ["GET"]
            path = _string_literal(args_list[1], source) or ""
            ctrl_class, ctrl_method = _controller_from_array(args_list[2], source)
        else:
            http_methods = VERB_TO_METHODS.get(verb, [verb.upper()])
            if len(args_list) < 2:
                return True
            path = _string_literal(args_list[0], source) or ""
            ctrl_class, ctrl_method = _controller_from_array(args_list[1], source)
        full_path = _join_path(prefix, path)
        emit_endpoint(http_methods, full_path, ctrl_class, ctrl_method, middleware, line)
        return True

    def _walk(node, prefix: str, middleware: list[str]) -> None:
        # Dive into expression_statement wrappers
        if node.type == "expression_statement":
            for child in node.children:
                _walk(child, prefix, middleware)
            return
        handled = handle_chain(node, prefix, middleware)
        if handled:
            return
        # Descend
        for child in node.children:
            _walk(child, prefix, middleware)

    _walk(root, prefix="", middleware=[])
    return nodes, rels
