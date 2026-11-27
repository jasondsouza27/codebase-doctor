"""
Base Parser Abstractions and Router
Provides shared Tree-sitter utilities, comment/string masking, and the CodeParser router.
"""

import posixpath
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType

try:
    import tree_sitter
    import tree_sitter_cpp as _ts_cpp
    import tree_sitter_go as _ts_go
    import tree_sitter_javascript as _ts_js
    import tree_sitter_typescript as _ts_ts

    _HAS_TREE_SITTER = True
except ImportError:
    tree_sitter = None  # type: ignore[assignment]
    _ts_cpp = None  # type: ignore[assignment]
    _ts_go = None  # type: ignore[assignment]
    _ts_js = None  # type: ignore[assignment]
    _ts_ts = None  # type: ignore[assignment]
    _HAS_TREE_SITTER = False

_TS_LANG_CACHE: Dict[str, Any] = {}


def _get_ts_language(lang_key: str):
    """Retrieves or instantiates a cached Tree-sitter Language object."""
    if not _HAS_TREE_SITTER:
        return None
    if lang_key in _TS_LANG_CACHE:
        return _TS_LANG_CACHE[lang_key]
    try:
        if lang_key == "javascript":
            lang = tree_sitter.Language(_ts_js.language())
        elif lang_key == "typescript":
            lang = tree_sitter.Language(_ts_ts.language_typescript())
        elif lang_key == "tsx":
            lang = tree_sitter.Language(_ts_ts.language_tsx())
        elif lang_key == "cpp":
            lang = tree_sitter.Language(_ts_cpp.language())
        elif lang_key == "go":
            lang = tree_sitter.Language(_ts_go.language())
        else:
            lang = None
        _TS_LANG_CACHE[lang_key] = lang
        return lang
    except Exception:
        return None


def _is_tree_sitter_enabled() -> bool:
    """Checks runtime Tree-sitter availability, respecting test monkeypatches on parser shims."""
    if not _HAS_TREE_SITTER:
        return False
    for mod_name in ("codebase_doctor.parser", "codebase_doctor.parsers"):
        mod = sys.modules.get(mod_name)
        if mod is not None and not getattr(mod, "_HAS_TREE_SITTER", True):
            return False
    return True


def _mask_text(source: str, mask_comments: bool = True, mask_strings: bool = False, style: str = "c") -> str:
    """
    Masks comments and/or string literals with spaces to avoid false-positive regex matches,
    while preserving newlines and exact line counts.
    style: 'c' (// and /* */), 'sql' (-- and /* */), 'hash' (#)
    """
    if not source:
        return ""

    chars = list(source)
    n = len(chars)
    i = 0

    while i < n:
        is_quote = chars[i] in ('"', "'") or (style == "c" and chars[i] == "`")
        if is_quote:
            quote = chars[i]
            if mask_strings:
                chars[i] = " "
            i += 1
            while i < n and chars[i] != quote:
                if chars[i] == "\\" and i + 1 < n:
                    if mask_strings:
                        chars[i] = " "
                        chars[i + 1] = " "
                    i += 2
                    continue
                if mask_strings and chars[i] != "\n":
                    chars[i] = " "
                i += 1
            if i < n and chars[i] == quote:
                if mask_strings:
                    chars[i] = " "
                i += 1
            continue

        if mask_comments:
            if style in ("c", "sql") and chars[i] == "/" and i + 1 < n and chars[i + 1] == "*":
                chars[i] = " "
                chars[i + 1] = " "
                i += 2
                while i < n:
                    if chars[i] == "*" and i + 1 < n and chars[i + 1] == "/":
                        chars[i] = " "
                        chars[i + 1] = " "
                        i += 2
                        break
                    if chars[i] != "\n":
                        chars[i] = " "
                    i += 1
                continue

            line_comment = (
                (style == "c" and chars[i] == "/" and i + 1 < n and chars[i + 1] == "/")
                or (style == "sql" and chars[i] == "-" and i + 1 < n and chars[i + 1] == "-")
                or (style == "hash" and chars[i] == "#")
            )
            if line_comment:
                prefix_len = 1 if style == "hash" else 2
                for offset in range(prefix_len):
                    chars[i + offset] = " "
                i += prefix_len
                while i < n and chars[i] != "\n":
                    chars[i] = " "
                    i += 1
                continue

        i += 1

    return "".join(chars)


class BaseTreeSitterVisitor:
    """Shared base class for Tree-sitter AST visitors across JS/TS, C/C++, and Go."""

    _BRANCH_NODE_TYPES: FrozenSet[str] = frozenset()
    _LOGICAL_OPERATORS: FrozenSet[str] = frozenset({"&&", "||"})
    _COMMENT_WRAPPER_TYPES: FrozenSet[str] = frozenset(
        {
            "export_statement",
            "lexical_declaration",
            "variable_declaration",
            "type_declaration",
            "template_declaration",
            "ambient_declaration",
        }
    )

    def __init__(self, mod_name: str, rel_path: str, source_code: str, lang: str, ts_lang_key: str):
        self.mod_name = mod_name
        self.rel_path = rel_path
        self.source_code = source_code
        self.lines = source_code.splitlines()
        self.symbols: List[Symbol] = []
        self.edges: List[DependencyEdge] = []
        self.lang = lang
        self.source_bytes: bytes = b""

        self.ts_lang = _get_ts_language(ts_lang_key)
        if not self.ts_lang:
            raise RuntimeError(f"Tree-sitter grammar unavailable for {ts_lang_key}")
        self.parser = tree_sitter.Parser(self.ts_lang)

    def _node_text(self, node) -> str:
        if not node:
            return ""
        return self.source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

    def _clean_str(self, text: str, chars: str = "'\"`") -> str:
        return text.strip().strip(chars)

    def _extract_body_snippet(self, node, max_chars: int = 2500) -> str:
        """Extracts a bounded source implementation snippet for the given AST node."""
        text = self._node_text(node).rstrip()
        if len(text) <= max_chars:
            return text
        suffix = "\n... [truncated]"
        if max_chars <= len(suffix):
            return text[:max_chars]
        return text[: max_chars - len(suffix)].rstrip() + suffix

    def _clean_comment_text(self, raw_comments: List[str], max_chars: int = 2500) -> Optional[str]:
        """Normalizes line and block doc-comments into clean docstring text."""
        cleaned_lines: List[str] = []
        for raw in raw_comments:
            stripped = raw.strip()
            if stripped.startswith("/*"):
                inner = stripped[2:]
                if inner.endswith("*/"):
                    inner = inner[:-2]
                for line in inner.splitlines():
                    line_clean = line.strip().lstrip("*").strip()
                    if line_clean:
                        cleaned_lines.append(line_clean)
            else:
                for line in stripped.splitlines():
                    line_clean = line.strip().lstrip("/")
                    if line_clean.startswith("!"):
                        line_clean = line_clean[1:]
                    line_clean = line_clean.strip()
                    if line_clean:
                        cleaned_lines.append(line_clean)

        result = "\n".join(cleaned_lines).strip()
        if not result:
            return None
        if len(result) <= max_chars:
            return result
        suffix = "\n... [truncated]"
        return result[: max_chars - len(suffix)].rstrip() + suffix

    def _extract_leading_comment(self, node) -> Optional[str]:
        """Extracts immediately preceding doc-comment(s) attached to a declaration node."""
        curr = node
        while curr is not None:
            comments: List[str] = []
            sib = curr.prev_sibling
            expected_next_row = curr.start_point[0]
            while sib is not None:
                if sib.type == "decorator":
                    expected_next_row = sib.start_point[0]
                    sib = sib.prev_sibling
                    continue
                if sib.type != "comment":
                    break
                # Skip trailing inline comments sitting on the same line as an earlier sibling node.
                prev_of_sib = sib.prev_sibling
                if prev_of_sib is not None and sib.start_point[0] == prev_of_sib.end_point[0]:
                    break
                if expected_next_row - sib.end_point[0] > 1:
                    break
                comments.append(self._node_text(sib))
                expected_next_row = sib.start_point[0]
                sib = sib.prev_sibling

            if comments:
                comments.reverse()
                return self._clean_comment_text(comments)

            parent = curr.parent
            if parent is not None and parent.type in self._COMMENT_WRAPPER_TYPES:
                if parent.type in ("lexical_declaration", "variable_declaration"):
                    first_decl = next((c for c in parent.children if c.type == "variable_declarator"), None)
                    if first_decl != curr:
                        break
                curr = parent
                continue
            break
        return None

    def _calc_complexity(self, node) -> int:
        """Calculates cyclomatic complexity using an iterative AST walk."""
        comp = 1
        stack = list(node.children)
        while stack:
            curr = stack.pop()
            if curr.type in self._BRANCH_NODE_TYPES:
                comp += 1
            elif curr.type == "binary_expression":
                op = curr.child_by_field_name("operator")
                if op and self._node_text(op) in self._LOGICAL_OPERATORS:
                    comp += 1
            if curr.children:
                stack.extend(curr.children)
        return comp

    def _add_module_symbol(self) -> None:
        self.symbols.append(
            Symbol(
                name=self.mod_name.split(".")[-1],
                qualified_name=self.mod_name,
                symbol_type=SymbolType.MODULE,
                file_path=self.rel_path,
                line_start=1,
                line_end=max(len(self.lines), 1),
                source_code=self.source_code,
                language=self.lang,
            )
        )

    def _record_symbol(self, sym: Symbol, parent_scope: str) -> None:
        self.symbols.append(sym)
        self.edges.append(
            DependencyEdge(
                source=parent_scope,
                target=sym.qualified_name,
                edge_type=EdgeType.DEFINES,
                line_number=sym.line_start,
            )
        )


class CodeParser:
    """Parses polyglot source code files into Symbols and DependencyEdges."""

    def __init__(self, repo_root: Path):
        self.repo_root = repo_root

    def parse_file(
        self, file_path: Path, source_code: Optional[str] = None
    ) -> Tuple[List[Symbol], List[DependencyEdge]]:
        """Parses a source file into symbols and local dependency edges."""
        if source_code is None:
            try:
                source_code = file_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                source_code = file_path.read_text(encoding="latin-1")

        rel_path = self._get_rel_path(file_path)
        mod_name = self._path_to_module_name(rel_path)
        ext = file_path.suffix.lower()
        file_name = file_path.name.lower()

        from codebase_doctor.parsers.python_parser import parse_python_source
        from codebase_doctor.parsers.regex_parsers import (
            _ConfigVisitor,
            _CppArduinoVisitor,
            _GenericVisitor,
            _GoVisitor,
            _JavaVisitor,
            _JSVisitor,
            _RustVisitor,
            _ShellVisitor,
            _SqlVisitor,
        )
        from codebase_doctor.parsers.treesitter_parsers import (
            _TreeSitterCppVisitor,
            _TreeSitterGoVisitor,
            _TreeSitterJSVisitor,
        )

        use_ts = _is_tree_sitter_enabled()

        if ext in {".py", ".pyw"}:
            return parse_python_source(file_path, rel_path, mod_name, source_code)
        if ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}:
            if use_ts:
                try:
                    return _TreeSitterJSVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
                except Exception:
                    pass
            return _JSVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
        if ext in {".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hxx", ".ino"}:
            if use_ts:
                try:
                    return _TreeSitterCppVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
                except Exception:
                    pass
            return _CppArduinoVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
        if ext in {".java", ".kt", ".scala"}:
            return _JavaVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
        if ext == ".go":
            if use_ts:
                try:
                    return _TreeSitterGoVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
                except Exception:
                    pass
            return _GoVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
        if ext == ".rs":
            return _RustVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
        if ext == ".sql":
            return _SqlVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
        if ext in {".sh", ".bash", ".zsh", ".ps1"}:
            return _ShellVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
        if ext in {".json", ".yaml", ".yml", ".toml", ".xml", ".env", ".ini", ".cfg"} or file_name in {
            "dockerfile",
            "makefile",
        }:
            return _ConfigVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()
        return _GenericVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code).parse()

    def _get_rel_path(self, path: Path) -> str:
        try:
            rel = path.resolve().relative_to(self.repo_root.resolve()).as_posix()
        except ValueError:
            rel = str(path).replace("\\", "/")
        return posixpath.normpath(rel)

    def _path_to_module_name(self, rel_path: str) -> str:
        """Converts relative path to dotted module name, stripping suffix."""
        path_obj = PurePosixPath(posixpath.normpath(rel_path))
        parts = list(path_obj.parts)
        if parts:
            stem = path_obj.stem
            if stem == "__init__":
                parts = parts[:-1]
            else:
                parts[-1] = stem
        return ".".join(parts) if parts else path_obj.stem
