"""Read-only Tree-sitter structural extraction for cross-file review context.

Parses Python, TypeScript/TSX, JavaScript, Go, Rust, Java, C and C++ locally using
the MIT-licensed ``tree-sitter`` grammars to extract:

- symbol definitions (functions, methods, classes, interfaces, structs, types);
- enclosing symbols modified by a diff hunk;
- AST-verified call expressions and referenced types on changed lines;
- AST-verified caller sites across candidate files (ignoring comments and strings).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Literal

import tree_sitter

__all__ = [
    "CallSite",
    "SymbolDef",
    "SymbolKind",
    "extract_calls_and_types",
    "extract_symbols",
    "find_call_sites",
    "language_for_path",
    "modified_symbols",
    "parse_source",
]

SymbolKind = Literal["function", "method", "class", "type"]

MAX_PARSE_BYTES = 1024 * 1024

_EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
}


@dataclass(frozen=True, slots=True)
class SymbolDef:
    name: str
    kind: SymbolKind
    start_line: int
    end_line: int
    enclosing: str | None = None


@dataclass(frozen=True, slots=True)
class CallSite:
    name: str
    line: int
    enclosing: str | None = None


def language_for_path(path: str) -> str | None:
    """Tree-sitter language key for ``path``, or ``None`` if unsupported."""
    return _EXT_TO_LANG.get(PurePosixPath(path).suffix.lower())


@lru_cache(maxsize=16)
def _load_language(lang: str) -> tree_sitter.Language | None:
    try:
        if lang == "python":
            import tree_sitter_python

            return tree_sitter.Language(tree_sitter_python.language())
        if lang == "javascript":
            import tree_sitter_javascript

            return tree_sitter.Language(tree_sitter_javascript.language())
        if lang == "typescript":
            import tree_sitter_typescript

            return tree_sitter.Language(tree_sitter_typescript.language_typescript())
        if lang == "tsx":
            import tree_sitter_typescript

            return tree_sitter.Language(tree_sitter_typescript.language_tsx())
        if lang == "go":
            import tree_sitter_go

            return tree_sitter.Language(tree_sitter_go.language())
        if lang == "rust":
            import tree_sitter_rust

            return tree_sitter.Language(tree_sitter_rust.language())
        if lang == "java":
            import tree_sitter_java

            return tree_sitter.Language(tree_sitter_java.language())
        if lang == "c":
            import tree_sitter_c

            return tree_sitter.Language(tree_sitter_c.language())
        if lang == "cpp":
            import tree_sitter_cpp

            return tree_sitter.Language(tree_sitter_cpp.language())
    except Exception:
        return None
    return None


def parse_source(path: str, source: bytes) -> tuple[str, tree_sitter.Tree] | None:
    """Parse ``source`` according to ``path``'s extension, or return ``None``."""
    if len(source) > MAX_PARSE_BYTES:
        return None
    lang = language_for_path(path)
    if lang is None:
        return None
    ts_lang = _load_language(lang)
    if ts_lang is None:
        return None
    parser = tree_sitter.Parser(ts_lang)
    return lang, parser.parse(source)


def _node_text(node: tree_sitter.Node | None, source: bytes) -> str:
    if node is None:
        return ""
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _extract_declarator_name(node: tree_sitter.Node | None, source: bytes) -> str:
    """Walk nested C/C++ declarators to find the declared identifier."""
    cur = node
    for _ in range(16):
        if cur is None:
            return ""
        if cur.type in (
            "identifier",
            "field_identifier",
            "type_identifier",
            "destructor_name",
        ):
            return _node_text(cur, source)
        if cur.type == "qualified_identifier":
            name_node = cur.child_by_field_name("name")
            if name_node is not None:
                cur = name_node
                continue
        next_decl = cur.child_by_field_name("declarator")
        if next_decl is not None:
            cur = next_decl
            continue
        break
    return ""


def _symbol_from_node(
    lang: str,
    node: tree_sitter.Node,
    source: bytes,
    enclosing: str | None,
) -> SymbolDef | None:
    ntype = node.type
    start_line = node.start_point.row + 1
    end_line = node.end_point.row + 1

    if lang == "python":
        if ntype == "function_definition":
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                kind: SymbolKind = "method" if enclosing is not None else "function"
                return SymbolDef(name, kind, start_line, end_line, enclosing)
        elif ntype == "class_definition":
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                return SymbolDef(name, "class", start_line, end_line, enclosing)
        return None

    if lang in ("javascript", "typescript", "tsx"):
        if ntype in ("function_declaration", "generator_function_declaration"):
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                return SymbolDef(name, "function", start_line, end_line, enclosing)
        elif ntype == "method_definition":
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                return SymbolDef(name, "method", start_line, end_line, enclosing)
        elif ntype in ("class_declaration", "abstract_class_declaration"):
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                return SymbolDef(name, "class", start_line, end_line, enclosing)
        elif ntype in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                return SymbolDef(name, "type", start_line, end_line, enclosing)
        elif ntype == "variable_declarator":
            name_node = node.child_by_field_name("name")
            value_node = node.child_by_field_name("value")
            if (
                name_node is not None
                and name_node.type == "identifier"
                and value_node is not None
                and value_node.type
                in ("arrow_function", "function_expression", "function", "generator_function")
            ):
                name = _node_text(name_node, source)
                if name:
                    return SymbolDef(name, "function", start_line, end_line, enclosing)
        return None

    if lang == "go":
        if ntype == "function_declaration":
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                return SymbolDef(name, "function", start_line, end_line, enclosing)
        elif ntype == "method_declaration":
            name = _node_text(node.child_by_field_name("name"), source)
            recv = _node_text(node.child_by_field_name("receiver"), source).strip()
            if name:
                return SymbolDef(name, "method", start_line, end_line, recv or enclosing)
        elif ntype == "type_spec":
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                return SymbolDef(name, "type", start_line, end_line, enclosing)
        return None

    if lang == "rust":
        if ntype == "function_item":
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                kind = "method" if enclosing is not None else "function"
                return SymbolDef(name, kind, start_line, end_line, enclosing)
        elif ntype in ("struct_item", "enum_item", "trait_item", "type_item"):
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                return SymbolDef(name, "type", start_line, end_line, enclosing)
        return None

    if lang == "java":
        if ntype in ("method_declaration", "constructor_declaration"):
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                return SymbolDef(name, "method", start_line, end_line, enclosing)
        elif ntype in (
            "class_declaration",
            "interface_declaration",
            "enum_declaration",
            "record_declaration",
        ):
            name = _node_text(node.child_by_field_name("name"), source)
            if name:
                kind = "class" if ntype == "class_declaration" else "type"
                return SymbolDef(name, kind, start_line, end_line, enclosing)
        return None

    if lang in ("c", "cpp"):
        if ntype == "function_definition":
            name = _extract_declarator_name(node.child_by_field_name("declarator"), source)
            if name:
                kind = "method" if enclosing is not None else "function"
                return SymbolDef(name, kind, start_line, end_line, enclosing)
        elif ntype in ("struct_specifier", "class_specifier", "enum_specifier"):
            name = _node_text(node.child_by_field_name("name"), source)
            body = node.child_by_field_name("body")
            if name and body is not None:
                kind = "class" if ntype == "class_specifier" else "type"
                return SymbolDef(name, kind, start_line, end_line, enclosing)
        elif ntype == "type_definition":
            name = _extract_declarator_name(node.child_by_field_name("declarator"), source)
            if name:
                return SymbolDef(name, "type", start_line, end_line, enclosing)
    return None


def _rust_impl_target(node: tree_sitter.Node, source: bytes) -> str | None:
    if node.type == "impl_item":
        t = _node_text(node.child_by_field_name("type"), source).strip()
        return t or None
    return None


def extract_symbols(path: str, source: bytes) -> list[SymbolDef]:
    """All AST-defined functions, methods, classes and types in ``source``."""
    parsed = parse_source(path, source)
    if parsed is None:
        return []
    lang, tree = parsed
    out: list[SymbolDef] = []

    def walk(node: tree_sitter.Node, enclosing: str | None) -> None:
        next_enclosing = enclosing
        if lang == "rust" and node.type == "impl_item":
            impl_type = _rust_impl_target(node, source)
            if impl_type:
                next_enclosing = impl_type
        else:
            sym = _symbol_from_node(lang, node, source, enclosing)
            if sym is not None:
                out.append(sym)
                if sym.kind in ("class", "type"):
                    next_enclosing = sym.name
                elif sym.kind in ("function", "method"):
                    next_enclosing = f"{enclosing}.{sym.name}" if enclosing else sym.name
        for child in node.children:
            walk(child, next_enclosing)

    walk(tree.root_node, None)
    return out


def modified_symbols(path: str, source: bytes, changed_lines: Iterable[int]) -> list[SymbolDef]:
    """Symbols in ``source`` whose line span overlaps any line in ``changed_lines``."""
    lines = set(changed_lines)
    if not lines:
        return []
    syms = extract_symbols(path, source)
    return [s for s in syms if any(s.start_line <= ln <= s.end_line for ln in lines)]


def _callee_name(lang: str, node: tree_sitter.Node, source: bytes) -> str:
    fn: tree_sitter.Node | None = None
    if lang == "python" and node.type == "call":
        fn = node.child_by_field_name("function")
    elif lang in ("javascript", "typescript", "tsx") and node.type in (
        "call_expression",
        "new_expression",
    ):
        fn = node.child_by_field_name("function") or node.child_by_field_name("constructor")
    elif lang in ("go", "rust", "c", "cpp") and node.type == "call_expression":
        fn = node.child_by_field_name("function")
    elif lang == "java" and node.type == "method_invocation":
        return _node_text(node.child_by_field_name("name"), source)
    elif lang == "java" and node.type == "object_creation_expression":
        return _node_text(node.child_by_field_name("type"), source).split("<", 1)[0].strip()
    if fn is None:
        return ""
    if fn.type in ("identifier", "type_identifier"):
        return _node_text(fn, source)
    if fn.type in (
        "attribute",
        "member_expression",
        "field_expression",
        "selector_expression",
    ):
        for field_name in ("attribute", "property", "field"):
            child = fn.child_by_field_name(field_name)
            if child is not None:
                return _node_text(child, source)
    if fn.type in ("scoped_identifier", "qualified_identifier"):
        child = fn.child_by_field_name("name")
        if child is not None:
            return _node_text(child, source)
    return ""


def _is_type_ref_node(lang: str, node: tree_sitter.Node) -> bool:
    if lang in ("typescript", "tsx", "go", "rust", "java", "c", "cpp"):
        return node.type == "type_identifier"
    if lang == "python":
        parent = node.parent
        return (
            node.type == "identifier"
            and parent is not None
            and parent.type == "type"
            and node.start_byte == parent.start_byte
        )
    return False


def extract_calls_and_types(
    path: str,
    source: bytes,
    target_lines: Iterable[int],
) -> tuple[list[str], list[str]]:
    """AST-extracted ``(called_names, referenced_types)`` on ``target_lines``."""
    lines = set(target_lines)
    if not lines:
        return [], []
    parsed = parse_source(path, source)
    if parsed is None:
        return [], []
    lang, tree = parsed
    calls: dict[str, None] = {}
    types: dict[str, None] = {}

    def walk(node: tree_sitter.Node) -> None:
        start_ln = node.start_point.row + 1
        end_ln = node.end_point.row + 1
        if not any(start_ln <= ln <= end_ln for ln in lines):
            return
        if start_ln in lines:
            callee = _callee_name(lang, node, source)
            if callee:
                calls.setdefault(callee, None)
            if _is_type_ref_node(lang, node):
                tname = _node_text(node, source)
                if tname and len(tname) >= 3 and tname[0].isupper():
                    types.setdefault(tname, None)
        for child in node.children:
            walk(child)

    walk(tree.root_node)
    return list(calls), list(types)


def find_call_sites(
    path: str,
    source: bytes,
    symbol_names: Iterable[str],
) -> list[CallSite]:
    """AST-verified call sites in ``source`` invoking any symbol in ``symbol_names``."""
    wanted = set(symbol_names)
    if not wanted:
        return []
    parsed = parse_source(path, source)
    if parsed is None:
        return []
    lang, tree = parsed
    out: list[CallSite] = []

    def walk(node: tree_sitter.Node, enclosing: str | None) -> None:
        next_enclosing = enclosing
        if lang == "rust" and node.type == "impl_item":
            impl_type = _rust_impl_target(node, source)
            if impl_type:
                next_enclosing = impl_type
        else:
            sym = _symbol_from_node(lang, node, source, enclosing)
            if sym is not None:
                if sym.kind in ("class", "type"):
                    next_enclosing = sym.name
                else:
                    next_enclosing = f"{enclosing}.{sym.name}" if enclosing else sym.name
        callee = _callee_name(lang, node, source)
        if callee and callee in wanted:
            out.append(
                CallSite(
                    name=callee,
                    line=node.start_point.row + 1,
                    enclosing=next_enclosing,
                )
            )
        for child in node.children:
            walk(child, next_enclosing)

    walk(tree.root_node, None)
    return out
