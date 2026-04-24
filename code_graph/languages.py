"""PHP tree-sitter node type mappings and file extension resolver."""

from __future__ import annotations

# ── File extension → language ────────────────────────────────────────────────
EXTENSION_TO_LANGUAGE: dict[str, str] = {
    ".php": "php",
}

# ── Tree-sitter node type mappings per language ──────────────────────────────
LANGUAGE_MAPPINGS: dict[str, dict[str, list[str]]] = {
    "php": {
        "class": ["class_declaration", "interface_declaration", "trait_declaration", "enum_declaration"],
        "function": ["function_definition", "method_declaration"],
        "import": ["namespace_use_declaration"],
        "call": ["function_call_expression", "member_call_expression"],
        "decorator": ["attribute_list"],
        "variable": ["property_declaration", "const_declaration"],
        "string": ["string", "encapsed_string"],
    },
}

# ── Endpoint detection patterns ──────────────────────────────────────────────
# Decorator/annotation patterns that indicate HTTP endpoints.
# Laravel routes are handled by the dedicated extractor in extractors/laravel_routes.py;
# these patterns cover PHP-attribute routing (Symfony-style #[Route], Laravel #[Route]).
ENDPOINT_PATTERNS: dict[str, list[str]] = {
    "php": [
        "#[Route", "@Route",
    ],
}

# ── DB model detection patterns ──────────────────────────────────────────────
DB_MODEL_PATTERNS: dict[str, list[str]] = {
    "php": ["Model", "Entity", "HasFactory"],
}

# ── Directories to skip during indexing ──────────────────────────────────────
SKIP_DIRS: set[str] = {
    ".git", "node_modules", "vendor", "build", "dist", "target",
    ".build", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache",
    "Pods", ".gradle", "DerivedData", "bin", "obj", ".dart_tool",
    ".pub-cache", "packages", ".next", ".nuxt", "out", "coverage",
    ".venv", "venv", "env", ".env",
}
