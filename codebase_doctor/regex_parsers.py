"""
Line-oriented regex visitors for languages without a Tree-sitter grammar in this project.

They find declarations and imports, not calls, and estimate where a symbol ends.
"""

import re
from typing import Iterable, Iterator, Tuple

from codebase_doctor.models import EdgeType, SymbolType
from codebase_doctor.parser_base import SourceVisitor

_COMMENTS = {
    "c": r"//[^\n]*|/\*.*?(?:\*/|\Z)",
    "sql": r"--[^\n]*|/\*.*?(?:\*/|\Z)",
    "hash": r"#[^\n]*",
}


def mask_comments(source: str, style: str) -> str:
    """Blanks out comments, keeping every line and column where it was."""
    quotes = "\"'`" if style == "c" else "\"'"
    # Strings are matched too, so that a comment marker inside one is left alone.
    strings = "|".join(rf"{q}(?:\\.|[^{q}])*(?:{q}|\Z)" for q in quotes)
    pattern = re.compile(rf"{strings}|(?P<comment>{_COMMENTS[style]})", re.DOTALL)
    return pattern.sub(
        lambda m: re.sub(r"[^\n]", " ", m.group()) if m.group("comment") else m.group(), source
    )


def _search_lines(pattern: "re.Pattern[str]", lines: Iterable[str]) -> Iterator[Tuple[int, str, "re.Match[str]"]]:
    """Yields (line number, line, first match) for each matching line."""
    for line_num, line in enumerate(lines, start=1):
        match = pattern.search(line)
        if match:
            yield line_num, line, match


class RegexVisitor(SourceVisitor):
    def define_at(self, name: str, symbol_type: SymbolType, line: int, max_length: int, source: str, **details) -> str:
        """Defines a symbol assumed to span `max_length` lines, cut off at the end of the file."""
        line_end = min(line + max_length, max(len(self.lines), line))
        return self.define(name, symbol_type, line, line_end, source.strip(), **details)


class JavaVisitor(RegexVisitor):
    """Java, Kotlin and Scala."""

    _IMPORT = re.compile(r"import\s+(?:static\s+)?([A-Za-z0-9_.*]+);")
    _TYPE = re.compile(
        r"(?:public|protected|private)?\s*(?:abstract|final|static)?\s*"
        r"(class|interface|enum)\s+([A-Za-z0-9_]+)(?:\s+extends\s+([A-Za-z0-9_.]+))?"
    )
    _METHOD = re.compile(
        r"(?:public|protected|private)?\s*(?:static\s+)?(?:final\s+)?(?:synchronized\s+)?"
        r"(?:[A-Za-z0-9_<>[\]]+)\s+([A-Za-z0-9_]+)\s*\(([^)]*)\)\s*(?:throws\s+[A-Za-z0-9_,\s]+)?\s*\{"
    )
    _KINDS = {"class": SymbolType.CLASS, "interface": SymbolType.INTERFACE, "enum": SymbolType.ENUM}
    _KEYWORDS = frozenset({"if", "while", "for", "switch", "catch", "return"})

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(mod_name, rel_path, source_code)
        self.language = "kotlin" if rel_path.endswith(".kt") else "java"

    def extract(self) -> None:
        for line_num, _, m in _search_lines(self._IMPORT, self.lines):
            self.add_edge(m.group(1).rstrip(".*"), EdgeType.IMPORTS, line_num)

        code = mask_comments(self.source_code, "c")
        for line_num, line, m in _search_lines(self._TYPE, code.splitlines()):
            kind, name, base = m.groups()
            qualified_name = self.define_at(name, self._KINDS[kind], line_num, 30, line)
            if base:
                self.add_edge(base, EdgeType.INHERITS, line_num, source=qualified_name)

        # Signatures may span lines, so methods are matched against the whole file.
        for m in self._METHOD.finditer(code):
            name, params = m.groups()
            line_num = code[: m.start()].count("\n") + 1
            if name in self._KEYWORDS or any(s.name == name and s.line_start == line_num for s in self.symbols):
                continue
            self.define_at(
                name,
                self.test_or(name, SymbolType.METHOD),
                line_num,
                20,
                self.lines[line_num - 1],
                parameters=[p.split()[-1] for p in params.split(",") if p.strip()],
            )


class RustVisitor(RegexVisitor):
    language = "rust"

    _USE = re.compile(r"use\s+([A-Za-z0-9_:]+);")
    _TYPE = re.compile(r"(struct|enum|trait)\s+([A-Za-z0-9_]+)")
    _FUNCTION = re.compile(r"fn\s+([A-Za-z0-9_]+)\s*\((.*?)\)")

    def extract(self) -> None:
        for line_num, _, m in _search_lines(self._USE, self.lines):
            self.add_edge(m.group(1), EdgeType.IMPORTS, line_num)
        for line_num, line, m in _search_lines(self._TYPE, self.lines):
            kind = SymbolType.INTERFACE if m.group(1) == "trait" else SymbolType.STRUCT
            self.define_at(m.group(2), kind, line_num, 20, line)
        for line_num, line, m in _search_lines(self._FUNCTION, self.lines):
            name, params = m.groups()
            self.define_at(
                name,
                self.test_or(name, SymbolType.FUNCTION),
                line_num,
                20,
                line,
                parameters=[p.split(":")[0].strip() for p in params.split(",") if p.strip()],
            )


class SqlVisitor(RegexVisitor):
    language = "sql"

    # (pattern, symbol type, assumed maximum length in lines)
    _DEFINITIONS = (
        (
            re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\[]?([A-Za-z0-9_]+)", re.IGNORECASE),
            SymbolType.SCHEMA,
            30,
        ),
        (
            re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+[`\"\[]?([A-Za-z0-9_]+)", re.IGNORECASE),
            SymbolType.SCHEMA,
            20,
        ),
        (
            re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:PROCEDURE|FUNCTION)\s+([A-Za-z0-9_]+)", re.IGNORECASE),
            SymbolType.FUNCTION,
            20,
        ),
    )
    _REFERENCE = re.compile(r"REFERENCES\s+[`\"\[]?([A-Za-z0-9_]+)", re.IGNORECASE)

    def extract(self) -> None:
        for line_num, line in enumerate(mask_comments(self.source_code, "sql").splitlines(), start=1):
            for pattern, symbol_type, max_length in self._DEFINITIONS:
                m = pattern.search(line)
                if m:
                    self.define_at(m.group(1), symbol_type, line_num, max_length, line)
            for table in self._REFERENCE.findall(line):
                self.add_edge(table, EdgeType.REFERENCES, line_num)


class ShellVisitor(RegexVisitor):
    language = "shell"

    _SOURCE = re.compile(r"(?:source|\.)\s+([^\s;]+)")
    _FUNCTION = re.compile(r"function\s+([A-Za-z0-9_]+)|([A-Za-z0-9_]+)\s*\(\)\s*\{")

    def extract(self) -> None:
        lines = mask_comments(self.source_code, "hash").splitlines()
        for line_num, _, m in _search_lines(self._SOURCE, lines):
            self.add_edge(m.group(1), EdgeType.IMPORTS, line_num)
        for line_num, line, m in _search_lines(self._FUNCTION, lines):
            self.define_at(m.group(1) or m.group(2), SymbolType.FUNCTION, line_num, 20, line)


class ConfigVisitor(SourceVisitor):
    """Dockerfile base images, and Compose services (keys indented by two spaces)."""

    language = "config"

    _SERVICE = re.compile(r"^\s{2}([A-Za-z0-9_-]+):")

    def extract(self) -> None:
        if "dockerfile" in self.rel_path.lower():
            for line_num, line in enumerate(self.lines, start=1):
                words = line.split()
                if len(words) > 1 and words[0].upper() == "FROM":
                    self.add_edge(words[1], EdgeType.IMPORTS, line_num)
        for line_num, line, m in _search_lines(self._SERVICE, self.lines):
            self.add_symbol(m.group(1), SymbolType.ENDPOINT, line_num, line_num, line.strip())
