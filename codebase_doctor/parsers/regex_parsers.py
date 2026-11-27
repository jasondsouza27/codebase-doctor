"""
Regex Fallback & Non-Tree-sitter Language Visitors
Provides symbol and edge extraction for JavaScript/TypeScript, C/C++/Arduino, Go
(when Tree-sitter is disabled), Java/Kotlin, Rust, SQL, Shell, Config, and Generic files.
"""

import re
from typing import List, Tuple

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType
from codebase_doctor.parsers.base import _mask_text


class _BaseRegexVisitor:
    """Shared helper methods for regex-based language visitors."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str, lang: str):
        self.mod_name = mod_name
        self.rel_path = rel_path
        self.source_code = source_code
        self.lines = source_code.splitlines()
        self.symbols: List[Symbol] = []
        self.edges: List[DependencyEdge] = []
        self.lang = lang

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

    def _extract_line_slice(self, line_num: int, line_end: int, max_chars: int = 2500) -> str:
        """Returns bounded multi-line source snippet starting at line_num."""
        start_idx = max(line_num - 1, 0)
        end_idx = min(line_end, line_num + 25, len(self.lines))
        snippet = "\n".join(self.lines[start_idx:end_idx]).rstrip()
        if not snippet and start_idx < len(self.lines):
            snippet = self.lines[start_idx].strip()
        if len(snippet) <= max_chars:
            return snippet
        suffix = "\n... [truncated]"
        return snippet[: max_chars - len(suffix)].rstrip() + suffix


class _JSVisitor(_BaseRegexVisitor):
    """Regex fallback parser for JavaScript and TypeScript source files."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        lang = "typescript" if rel_path.endswith((".ts", ".tsx")) else "javascript"
        super().__init__(mod_name=mod_name, rel_path=rel_path, source_code=source_code, lang=lang)

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self._add_module_symbol()

        import_pat = re.compile(
            r"""import\s+(?:type\s+)?(?:(?:\*|\{[^}]*\}|[A-Za-z0-9_$,\s]+)\s+from\s+)?['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)|import\(\s*['"]([^'"]+)['"]\s*\)"""
        )
        for m in import_pat.finditer(self.source_code):
            target_pkg = m.group(1) or m.group(2) or m.group(3)
            if target_pkg:
                line_num = self.source_code[: m.start()].count("\n") + 1
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=target_pkg.strip(),
                        edge_type=EdgeType.IMPORTS,
                        line_number=line_num,
                        metadata={"imported_path": target_pkg.strip()},
                    )
                )

        masked_code = _mask_text(self.source_code, mask_comments=True, mask_strings=False, style="c")
        masked_lines = masked_code.splitlines()

        class_pat = re.compile(
            r"""(?:export\s+)?(?:default\s+)?(class|interface)\s+([A-Za-z0-9_]+)(?:\s+extends\s+([A-Za-z0-9_.]+))?"""
        )
        for line_num, line in enumerate(masked_lines, start=1):
            m = class_pat.search(line)
            if m:
                kind, cls_name, base_cls = m.group(1), m.group(2), m.group(3)
                qual_cls = f"{self.mod_name}.{cls_name}"
                sym_type = SymbolType.INTERFACE if kind == "interface" else SymbolType.CLASS
                line_end = min(line_num + 30, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=cls_name,
                        qualified_name=qual_cls,
                        symbol_type=sym_type,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language=self.lang,
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual_cls,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )
                if base_cls:
                    self.edges.append(
                        DependencyEdge(
                            source=qual_cls,
                            target=base_cls,
                            edge_type=EdgeType.INHERITS,
                            line_number=line_num,
                        )
                    )

        fn_pats = [
            (re.compile(r"""(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*(?:\*\s*)?([A-Za-z0-9_]+)\s*\(([^)]*)\)""", re.MULTILINE), False),
            (re.compile(r"""(?:export\s+)?(?:const|let|var)\s+([A-Za-z0-9_]+)\s*=\s*(?:async\s*)?(?:\(([^)]*)\)|([A-Za-z0-9_]+))\s*(?::\s*[^=>{\n]+)?\s*=>""", re.MULTILINE), False),
            (re.compile(r"""(?:export\s+)?(?:const|let|var)\s+([A-Za-z0-9_]+)\s*=\s*(?:React\.)?(?:forwardRef|memo)(?:<[^>]+>)?\s*\(""", re.MULTILINE), False),
            (re.compile(r"""^\s*(?:async\s+)?(?:static\s+)?([A-Za-z0-9_]+)\s*\(([^)]*)\)\s*(?::\s*[^=>{\n]+)?\s*\{""", re.MULTILINE), True),
        ]
        keywords = {"if", "for", "while", "catch", "switch", "function", "class", "return", "import", "constructor", "export", "default", "type"}

        for pat, is_method in fn_pats:
            for m in pat.finditer(masked_code):
                fn_name = m.group(1)
                if not fn_name or fn_name in keywords:
                    continue
                line_num = masked_code[: m.start()].count("\n") + 1
                if any(s.name == fn_name and s.line_start == line_num for s in self.symbols):
                    continue

                params_raw = (m.group(2) if len(m.groups()) >= 2 and m.group(2) else (m.group(3) if len(m.groups()) >= 3 and m.group(3) else "")) or ""
                params = [p.strip().split(":")[0].strip() for p in params_raw.split(",") if p.strip()]
                qual_fn = f"{self.mod_name}.{fn_name}"
                is_test = fn_name.startswith("test") or "test" in self.rel_path.lower()
                line_end = min(line_num + 20, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=fn_name,
                        qualified_name=qual_fn,
                        symbol_type=SymbolType.TEST if is_test else (SymbolType.METHOD if is_method else SymbolType.FUNCTION),
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        parameters=params,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language=self.lang,
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual_fn,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )

        code_no_strings = _mask_text(self.source_code, mask_comments=True, mask_strings=True, style="c")
        call_pat = re.compile(r"""\b([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)\s*\(""")
        call_filter = {
            "if", "for", "while", "catch", "switch", "function", "class", "return",
            "import", "require", "typeof", "delete", "new", "super", "console.log",
            "console.error", "console.warn", "console.info", "assert", "fetch",
            "setstate", "usestate", "useeffect", "usecallback", "usememo", "useref",
            "map", "filter", "reduce", "foreach", "push", "slice", "splice", "join",
            "split", "replace", "indexof", "includes", "startswith", "endswith",
            "trim", "tolowercase", "touppercase", "then", "catch", "resolve", "reject",
        }
        for line_num, line in enumerate(code_no_strings.splitlines(), start=1):
            for m in call_pat.finditer(line):
                call_name = m.group(1)
                if call_name.lower() in call_filter or call_name in keywords:
                    continue
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=call_name,
                        edge_type=EdgeType.CALLS,
                        line_number=line_num,
                    )
                )

        return self.symbols, self.edges


class _CppArduinoVisitor(_BaseRegexVisitor):
    """Regex fallback parser for C, C++, and Arduino (.ino, .cpp, .h) source files."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        is_ino = rel_path.endswith(".ino")
        lang = "arduino" if is_ino else ("c" if rel_path.endswith(".c") else "cpp")
        super().__init__(mod_name=mod_name, rel_path=rel_path, source_code=source_code, lang=lang)

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self._add_module_symbol()

        inc_pat = re.compile(r"""#include\s*["<](.*?)[">]""")
        for line_num, line in enumerate(self.lines, start=1):
            m = inc_pat.search(line)
            if m:
                target_header = m.group(1)
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=target_header,
                        edge_type=EdgeType.INCLUDES,
                        line_number=line_num,
                        metadata={"header": target_header, "is_local": '"' in line},
                    )
                )

        masked_code = _mask_text(self.source_code, mask_comments=True, mask_strings=True, style="c")
        masked_lines = masked_code.splitlines()

        cls_pat = re.compile(
            r"""\b(class|struct)\s+([A-Za-z0-9_]+)(?:\s*:\s*(?:public|protected|private)?\s*([A-Za-z0-9_]+))?\s*\{""",
            re.MULTILINE,
        )
        for m in cls_pat.finditer(masked_code):
            kind, name, base = m.group(1), m.group(2), m.group(3)
            line_num = masked_code[: m.start()].count("\n") + 1
            qual_name = f"{self.mod_name}.{name}"
            sym_type = SymbolType.STRUCT if kind == "struct" else SymbolType.CLASS
            line_end = min(line_num + 30, max(len(self.lines), line_num))
            self.symbols.append(
                Symbol(
                    name=name,
                    qualified_name=qual_name,
                    symbol_type=sym_type,
                    file_path=self.rel_path,
                    line_start=line_num,
                    line_end=line_end,
                    source_code=self._extract_line_slice(line_num, line_end),
                    language=self.lang,
                )
            )
            self.edges.append(
                DependencyEdge(
                    source=self.mod_name,
                    target=qual_name,
                    edge_type=EdgeType.DEFINES,
                    line_number=line_num,
                )
            )
            if base:
                self.edges.append(
                    DependencyEdge(
                        source=qual_name,
                        target=base,
                        edge_type=EdgeType.INHERITS,
                        line_number=line_num,
                    )
                )

        fn_pat = re.compile(
            r"""\b(?:void|int|float|double|bool|char|long|unsigned|auto|uint8_t|uint16_t|uint32_t|int8_t|int16_t|int32_t|size_t|String|[A-Za-z0-9_]+[\*&]?)\s+(?:([A-Za-z0-9_]+)::)?([A-Za-z0-9_]+)\s*\(([^)]*)\)\s*(?:const)?\s*\{""",
            re.MULTILINE,
        )
        keywords = {"if", "while", "for", "switch", "catch", "return", "sizeof"}
        for m in fn_pat.finditer(masked_code):
            cls_scope, fn_name, params_raw = m.group(1), m.group(2), m.group(3)
            if not fn_name or fn_name in keywords:
                continue
            line_num = masked_code[: m.start()].count("\n") + 1
            if any(s.name == fn_name and s.line_start == line_num for s in self.symbols):
                continue

            parent = f"{self.mod_name}.{cls_scope}" if cls_scope else self.mod_name
            qual_fn = f"{parent}.{fn_name}"
            params = [p.strip().split()[-1].replace("*", "").replace("&", "") for p in params_raw.split(",") if p.strip()]
            is_test = fn_name.startswith("test") or "test" in self.rel_path.lower()
            sym_type = SymbolType.TEST if is_test else (SymbolType.METHOD if cls_scope else SymbolType.FUNCTION)
            line_end = min(line_num + 25, max(len(self.lines), line_num))
            self.symbols.append(
                Symbol(
                    name=fn_name,
                    qualified_name=qual_fn,
                    symbol_type=sym_type,
                    file_path=self.rel_path,
                    line_start=line_num,
                    line_end=line_end,
                    parameters=params,
                    source_code=self._extract_line_slice(line_num, line_end),
                    language=self.lang,
                )
            )
            self.edges.append(
                DependencyEdge(
                    source=parent,
                    target=qual_fn,
                    edge_type=EdgeType.DEFINES,
                    line_number=line_num,
                )
            )

        call_pat = re.compile(r"""\b([A-Za-z0-9_]+(?:\.|->|::)[A-Za-z0-9_]+|[A-Za-z0-9_]+)\s*\(""")
        for line_num, line in enumerate(masked_lines, start=1):
            for m in call_pat.finditer(line):
                call_name = m.group(1)
                if call_name.lower() in keywords or call_name in keywords:
                    continue
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=call_name,
                        edge_type=EdgeType.CALLS,
                        line_number=line_num,
                    )
                )

        return self.symbols, self.edges


class _JavaVisitor(_BaseRegexVisitor):
    """Parses Java and Kotlin source files."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        lang = "kotlin" if rel_path.endswith(".kt") else "java"
        super().__init__(mod_name=mod_name, rel_path=rel_path, source_code=source_code, lang=lang)

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self._add_module_symbol()

        imp_pat = re.compile(r"""import\s+(?:static\s+)?([A-Za-z0-9_.*]+);""")
        for line_num, line in enumerate(self.lines, start=1):
            m = imp_pat.search(line)
            if m:
                target_pkg = m.group(1).rstrip(".*")
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=target_pkg,
                        edge_type=EdgeType.IMPORTS,
                        line_number=line_num,
                    )
                )

        masked_code = _mask_text(self.source_code, mask_comments=True, mask_strings=False, style="c")
        masked_lines = masked_code.splitlines()

        cls_pat = re.compile(
            r"""(?:public|protected|private)?\s*(?:abstract|final|static)?\s*(class|interface|enum)\s+([A-Za-z0-9_]+)(?:\s+extends\s+([A-Za-z0-9_.]+))?"""
        )
        for line_num, line in enumerate(masked_lines, start=1):
            m = cls_pat.search(line)
            if m:
                kind, name, base = m.group(1), m.group(2), m.group(3)
                qual_name = f"{self.mod_name}.{name}"
                sym_type = SymbolType.INTERFACE if kind == "interface" else (SymbolType.ENUM if kind == "enum" else SymbolType.CLASS)
                line_end = min(line_num + 30, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=name,
                        qualified_name=qual_name,
                        symbol_type=sym_type,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language=self.lang,
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual_name,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )
                if base:
                    self.edges.append(
                        DependencyEdge(
                            source=qual_name,
                            target=base,
                            edge_type=EdgeType.INHERITS,
                            line_number=line_num,
                        )
                    )

        method_pat = re.compile(
            r"""(?:public|protected|private)?\s*(?:static\s+)?(?:final\s+)?(?:synchronized\s+)?(?:[A-Za-z0-9_<>[\]]+)\s+([A-Za-z0-9_]+)\s*\(([^)]*)\)\s*(?:throws\s+[A-Za-z0-9_,\s]+)?\s*\{""",
            re.MULTILINE,
        )
        keywords = {"if", "while", "for", "switch", "catch", "return"}
        for m in method_pat.finditer(masked_code):
            name, params_raw = m.group(1), m.group(2)
            if not name or name in keywords:
                continue
            line_num = masked_code[: m.start()].count("\n") + 1
            if any(s.name == name and s.line_start == line_num for s in self.symbols):
                continue
            qual_name = f"{self.mod_name}.{name}"
            params = [p.strip().split()[-1] for p in params_raw.split(",") if p.strip()]
            is_test = name.startswith("test") or "test" in self.rel_path.lower()
            line_end = min(line_num + 20, max(len(self.lines), line_num))
            self.symbols.append(
                Symbol(
                    name=name,
                    qualified_name=qual_name,
                    symbol_type=SymbolType.TEST if is_test else SymbolType.METHOD,
                    file_path=self.rel_path,
                    line_start=line_num,
                    line_end=line_end,
                    parameters=params,
                    source_code=self._extract_line_slice(line_num, line_end),
                    language=self.lang,
                )
            )
            self.edges.append(
                DependencyEdge(
                    source=self.mod_name,
                    target=qual_name,
                    edge_type=EdgeType.DEFINES,
                    line_number=line_num,
                )
            )

        return self.symbols, self.edges


class _GoVisitor(_BaseRegexVisitor):
    """Regex fallback parser for Go source files."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(mod_name=mod_name, rel_path=rel_path, source_code=source_code, lang="go")

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self._add_module_symbol()

        imp_pat = re.compile(r"""(?:import\s+"(.*?)"|import\s*\((.*?)\))""", re.DOTALL)
        for m in imp_pat.finditer(self.source_code):
            raw = m.group(1) or m.group(2) or ""
            for line in raw.splitlines():
                clean_pkg = line.strip().strip('"')
                if clean_pkg:
                    self.edges.append(
                        DependencyEdge(
                            source=self.mod_name,
                            target=clean_pkg,
                            edge_type=EdgeType.IMPORTS,
                        )
                    )

        type_pat = re.compile(r"""type\s+([A-Za-z0-9_]+)\s+(struct|interface)""")
        for line_num, line in enumerate(self.lines, start=1):
            m = type_pat.search(line)
            if m:
                name, kind = m.group(1), m.group(2)
                qual_name = f"{self.mod_name}.{name}"
                sym_type = SymbolType.INTERFACE if kind == "interface" else SymbolType.STRUCT
                line_end = min(line_num + 20, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=name,
                        qualified_name=qual_name,
                        symbol_type=sym_type,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language="go",
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual_name,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )

        fn_pat = re.compile(
            r"""func\s+(?:\((?:[A-Za-z0-9_]+\s+\*?([A-Za-z0-9_]+))\)\s*)?([A-Za-z0-9_]+)\s*\((.*?)\)"""
        )
        for line_num, line in enumerate(self.lines, start=1):
            m = fn_pat.search(line)
            if m:
                receiver, fn_name, params_raw = m.group(1), m.group(2), m.group(3)
                qual_name = f"{self.mod_name}.{receiver}.{fn_name}" if receiver else f"{self.mod_name}.{fn_name}"
                params = [p.strip().split()[0] for p in params_raw.split(",") if p.strip()]
                is_test = fn_name.startswith("Test") or "test" in self.rel_path.lower()
                line_end = min(line_num + 20, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=fn_name,
                        qualified_name=qual_name,
                        symbol_type=SymbolType.TEST if is_test else (SymbolType.METHOD if receiver else SymbolType.FUNCTION),
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        parameters=params,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language="go",
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual_name,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )

        return self.symbols, self.edges


class _RustVisitor(_BaseRegexVisitor):
    """Parses Rust source files."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(mod_name=mod_name, rel_path=rel_path, source_code=source_code, lang="rust")

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self._add_module_symbol()

        use_pat = re.compile(r"""use\s+([A-Za-z0-9_:]+);""")
        for line_num, line in enumerate(self.lines, start=1):
            m = use_pat.search(line)
            if m:
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=m.group(1),
                        edge_type=EdgeType.IMPORTS,
                        line_number=line_num,
                    )
                )

        struct_pat = re.compile(r"""(?:pub\s+)?(struct|enum|trait)\s+([A-Za-z0-9_]+)""")
        for line_num, line in enumerate(self.lines, start=1):
            m = struct_pat.search(line)
            if m:
                kind, name = m.group(1), m.group(2)
                qual = f"{self.mod_name}.{name}"
                sym_type = SymbolType.INTERFACE if kind == "trait" else SymbolType.STRUCT
                line_end = min(line_num + 20, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=name,
                        qualified_name=qual,
                        symbol_type=sym_type,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language="rust",
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )

        fn_pat = re.compile(r"""(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z0-9_]+)\s*\((.*?)\)""")
        for line_num, line in enumerate(self.lines, start=1):
            m = fn_pat.search(line)
            if m:
                name, params_raw = m.group(1), m.group(2)
                qual = f"{self.mod_name}.{name}"
                is_test = name.startswith("test") or "test" in self.rel_path.lower()
                line_end = min(line_num + 20, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=name,
                        qualified_name=qual,
                        symbol_type=SymbolType.TEST if is_test else SymbolType.FUNCTION,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        parameters=[p.strip().split(":")[0].strip() for p in params_raw.split(",") if p.strip()],
                        source_code=self._extract_line_slice(line_num, line_end),
                        language="rust",
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )

        return self.symbols, self.edges


class _SqlVisitor(_BaseRegexVisitor):
    """Parses SQL DDL & DML schema and procedure files."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(mod_name=mod_name, rel_path=rel_path, source_code=source_code, lang="sql")

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self._add_module_symbol()

        table_pat = re.compile(
            r"""CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[`"\[]?([A-Za-z0-9_]+)[`"\]]?)""",
            re.IGNORECASE,
        )
        view_pat = re.compile(
            r"""CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+(?:[`"\[]?([A-Za-z0-9_]+)[`"\]]?)""",
            re.IGNORECASE,
        )
        proc_pat = re.compile(
            r"""CREATE\s+(?:OR\s+REPLACE\s+)?(?:PROCEDURE|FUNCTION)\s+([A-Za-z0-9_]+)""",
            re.IGNORECASE,
        )
        ref_pat = re.compile(r"""REFERENCES\s+(?:[`"\[]?([A-Za-z0-9_]+)[`"\]]?)""", re.IGNORECASE)

        masked_code = _mask_text(self.source_code, mask_comments=True, mask_strings=False, style="sql")
        masked_lines = masked_code.splitlines()

        for line_num, line in enumerate(masked_lines, start=1):
            m = table_pat.search(line)
            if m:
                tbl_name = m.group(1)
                qual = f"{self.mod_name}.{tbl_name}"
                line_end = min(line_num + 30, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=tbl_name,
                        qualified_name=qual,
                        symbol_type=SymbolType.SCHEMA,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language="sql",
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )

            m_v = view_pat.search(line)
            if m_v:
                view_name = m_v.group(1)
                qual = f"{self.mod_name}.{view_name}"
                line_end = min(line_num + 20, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=view_name,
                        qualified_name=qual,
                        symbol_type=SymbolType.SCHEMA,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language="sql",
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )

            m_p = proc_pat.search(line)
            if m_p:
                proc_name = m_p.group(1)
                qual = f"{self.mod_name}.{proc_name}"
                line_end = min(line_num + 20, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=proc_name,
                        qualified_name=qual,
                        symbol_type=SymbolType.FUNCTION,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language="sql",
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )

            for m_r in ref_pat.finditer(line):
                target_tbl = m_r.group(1)
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=target_tbl,
                        edge_type=EdgeType.REFERENCES,
                        line_number=line_num,
                    )
                )

        return self.symbols, self.edges


class _ShellVisitor(_BaseRegexVisitor):
    """Parses Shell and Bash script files."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(mod_name=mod_name, rel_path=rel_path, source_code=source_code, lang="shell")

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self._add_module_symbol()

        source_pat = re.compile(r"""(?:source|\.)\s+([^\s;]+)""")
        fn_pat = re.compile(r"""(?:function\s+([A-Za-z0-9_]+)|([A-Za-z0-9_]+)\s*\(\)\s*\{)""")

        masked_code = _mask_text(self.source_code, mask_comments=True, mask_strings=False, style="hash")
        masked_lines = masked_code.splitlines()

        for line_num, line in enumerate(masked_lines, start=1):
            m_s = source_pat.search(line)
            if m_s:
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=m_s.group(1),
                        edge_type=EdgeType.IMPORTS,
                        line_number=line_num,
                    )
                )

            m_f = fn_pat.search(line)
            if m_f:
                name = m_f.group(1) or m_f.group(2)
                qual = f"{self.mod_name}.{name}"
                line_end = min(line_num + 20, max(len(self.lines), line_num))
                self.symbols.append(
                    Symbol(
                        name=name,
                        qualified_name=qual,
                        symbol_type=SymbolType.FUNCTION,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_end,
                        source_code=self._extract_line_slice(line_num, line_end),
                        language="shell",
                    )
                )
                self.edges.append(
                    DependencyEdge(
                        source=self.mod_name,
                        target=qual,
                        edge_type=EdgeType.DEFINES,
                        line_number=line_num,
                    )
                )

        return self.symbols, self.edges


class _ConfigVisitor(_BaseRegexVisitor):
    """Parses JSON, YAML, Dockerfile, and configuration files."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(mod_name=mod_name, rel_path=rel_path, source_code=source_code, lang="config")

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self._add_module_symbol()

        if "dockerfile" in self.rel_path.lower():
            for line_num, line in enumerate(self.lines, start=1):
                if line.strip().upper().startswith("FROM "):
                    parts = line.strip().split()
                    if len(parts) >= 2:
                        self.edges.append(
                            DependencyEdge(
                                source=self.mod_name,
                                target=parts[1],
                                edge_type=EdgeType.IMPORTS,
                                line_number=line_num,
                            )
                        )

        service_pat = re.compile(r"""^\s{2}([A-Za-z0-9_-]+):""")
        for line_num, line in enumerate(self.lines, start=1):
            m_s = service_pat.search(line)
            if m_s and not line.strip().startswith("#"):
                svc = m_s.group(1)
                qual = f"{self.mod_name}.{svc}"
                self.symbols.append(
                    Symbol(
                        name=svc,
                        qualified_name=qual,
                        symbol_type=SymbolType.ENDPOINT,
                        file_path=self.rel_path,
                        line_start=line_num,
                        line_end=line_num,
                        source_code=self._extract_line_slice(line_num, line_num),
                        language="config",
                    )
                )

        return self.symbols, self.edges


class _GenericVisitor(_BaseRegexVisitor):
    """Fallback visitor for unclassified text/code assets."""

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(mod_name=mod_name, rel_path=rel_path, source_code=source_code, lang="generic")

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self._add_module_symbol()
        return self.symbols, self.edges
