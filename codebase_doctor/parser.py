"""Turns a source file into symbols and dependency edges, choosing a visitor by file type."""

import ast
import sys
from pathlib import Path
from typing import Dict, Optional, Type

from codebase_doctor.cpp_parser import CppVisitor
from codebase_doctor.go_parser import GoVisitor
from codebase_doctor.js_parser import JSVisitor
from codebase_doctor.parser_base import ParseResult, SourceVisitor
from codebase_doctor.python_parser import PythonVisitor
from codebase_doctor.regex_parsers import ConfigVisitor, JavaVisitor, RustVisitor, ShellVisitor, SqlVisitor

_EXTENSIONS = {
    JSVisitor: (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"),
    CppVisitor: (".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hxx", ".ino"),
    GoVisitor: (".go",),
    JavaVisitor: (".java", ".kt", ".scala"),
    RustVisitor: (".rs",),
    SqlVisitor: (".sql",),
    ShellVisitor: (".sh", ".bash", ".zsh", ".ps1"),
    ConfigVisitor: (".json", ".yaml", ".yml", ".toml", ".xml", ".env", ".ini", ".cfg"),
}
_VISITORS: Dict[str, Type[SourceVisitor]] = {
    ext: visitor for visitor, extensions in _EXTENSIONS.items() for ext in extensions
}
_CONFIG_FILE_NAMES = {"dockerfile", "makefile"}


class CodeParser:
    """Parses source files of any supported language, relative to a repository root."""

    def __init__(self, repo_root: Path):
        self.repo_root = repo_root

    def parse_file(self, file_path: Path, source_code: Optional[str] = None) -> ParseResult:
        """Files of an unknown type yield just a module symbol."""
        if source_code is None:
            try:
                source_code = file_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                source_code = file_path.read_text(encoding="latin-1")

        rel_path = self._get_rel_path(file_path)
        mod_name = self._path_to_module_name(rel_path)
        ext = file_path.suffix.lower()

        if ext in (".py", ".pyw"):
            return self._parse_python(file_path, rel_path, mod_name, source_code)
        if file_path.name.lower() in _CONFIG_FILE_NAMES:
            visitor = ConfigVisitor
        else:
            visitor = _VISITORS.get(ext, SourceVisitor)
        return visitor(mod_name, rel_path, source_code).parse()

    def _get_rel_path(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.repo_root.resolve()).as_posix()
        except ValueError:
            return str(path).replace("\\", "/")

    def _path_to_module_name(self, rel_path: str) -> str:
        """`pkg/mod.py` -> `pkg.mod`, `pkg/__init__.py` -> `pkg`."""
        path = Path(rel_path)
        parts = path.parts[:-1] if path.stem == "__init__" else (*path.parts[:-1], path.stem)
        return ".".join(parts) if parts else path.stem

    def _parse_python(self, file_path: Path, rel_path: str, mod_name: str, source_code: str) -> ParseResult:
        limit = sys.getrecursionlimit()
        try:
            sys.setrecursionlimit(max(limit, 5000))  # generated code nests expressions very deeply
            tree = ast.parse(source_code, filename=str(file_path))
            visitor = PythonVisitor(mod_name=mod_name, rel_path=rel_path, source_code=source_code, tree=tree)
            visitor.visit(tree)
            return visitor.symbols, visitor.edges
        except (SyntaxError, ValueError, RecursionError) as e:
            module = SourceVisitor(mod_name, rel_path, source_code)
            module.language = "python"
            symbols, edges = module.parse()
            symbols[0].docstring = f"Could not be parsed: {type(e).__name__}: {e}"
            return symbols, edges
        finally:
            sys.setrecursionlimit(limit)
