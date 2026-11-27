"""
Code Knowledge Graph Builder
Builds a directed multi-edge knowledge graph using NetworkX.
Provides reverse dependency traversal, PageRank centrality, and cycle detection.
"""

import posixpath
from collections import defaultdict, deque
from typing import Any, Dict, List, Optional, Set, Tuple

import networkx as nx

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType


class CodeGraph:
    """Directed Knowledge Graph representing the codebase architecture."""

    _CLASS_SYMBOL_TYPES = (
        SymbolType.CLASS,
        SymbolType.STRUCT,
        SymbolType.INTERFACE,
        SymbolType.SCHEMA,
    )

    def __init__(self):
        self.graph = nx.DiGraph()
        self.symbols_by_name: Dict[str, Symbol] = {}
        self.symbols_by_file: Dict[str, List[Symbol]] = defaultdict(list)
        self.file_level_graph = nx.DiGraph()
        self._pagerank_cache: Optional[Dict[str, float]] = None

        # O(1) lookup indices
        self._file_by_basename: Dict[str, List[str]] = defaultdict(list)
        self._symbols_by_short_name: Dict[str, List[Symbol]] = defaultdict(list)
        self._class_symbols_by_name: Dict[str, List[Symbol]] = defaultdict(list)
        self._suffix_index: Dict[str, List[str]] = defaultdict(list)

    @staticmethod
    def _normalize_path(file_path: str) -> str:
        """Normalizes a file path to forward-slash POSIX form."""
        if not file_path:
            return file_path
        cleaned = file_path.replace("\\", "/")
        norm = posixpath.normpath(cleaned)
        return "" if norm == "." else norm

    def _index_symbol(self, symbol: Symbol, norm_file: str) -> None:
        """Registers a symbol in the O(1) lookup indices."""
        basename = posixpath.basename(norm_file)
        if norm_file not in self._file_by_basename[basename]:
            self._file_by_basename[basename].append(norm_file)

        self._symbols_by_short_name[symbol.name].append(symbol)
        if symbol.symbol_type in self._CLASS_SYMBOL_TYPES:
            self._class_symbols_by_name[symbol.name].append(symbol)

        parts = symbol.qualified_name.split(".")
        for i in range(len(parts)):
            suffix = ".".join(parts[i:])
            self._suffix_index[suffix].append(symbol.qualified_name)

    def _unindex_symbol(self, symbol: Symbol) -> None:
        """Removes a symbol from the O(1) lookup indices."""
        short_list = self._symbols_by_short_name.get(symbol.name)
        if short_list:
            remaining = [s for s in short_list if s.qualified_name != symbol.qualified_name]
            if remaining:
                self._symbols_by_short_name[symbol.name] = remaining
            else:
                del self._symbols_by_short_name[symbol.name]

        if symbol.symbol_type in self._CLASS_SYMBOL_TYPES:
            cls_list = self._class_symbols_by_name.get(symbol.name)
            if cls_list:
                remaining = [s for s in cls_list if s.qualified_name != symbol.qualified_name]
                if remaining:
                    self._class_symbols_by_name[symbol.name] = remaining
                else:
                    del self._class_symbols_by_name[symbol.name]

        parts = symbol.qualified_name.split(".")
        for i in range(len(parts)):
            suffix = ".".join(parts[i:])
            suffix_list = self._suffix_index.get(suffix)
            if suffix_list:
                remaining = [q for q in suffix_list if q != symbol.qualified_name]
                if remaining:
                    self._suffix_index[suffix] = remaining
                else:
                    del self._suffix_index[suffix]

    def _first_symbol_or_file(self, file_path: str) -> str:
        """Returns the first defined symbol's qualified name for a file, or the file path."""
        syms = self.symbols_by_file.get(file_path)
        if syms:
            return syms[0].qualified_name
        return file_path

    def add_symbol(self, symbol: Symbol):
        """Adds a symbol as a node in the graph."""
        norm_file = self._normalize_path(symbol.file_path)
        existing = self.symbols_by_name.get(symbol.qualified_name)
        if existing is not None:
            self._unindex_symbol(existing)
            old_file = self._normalize_path(existing.file_path)
            if old_file in self.symbols_by_file:
                self.symbols_by_file[old_file] = [
                    s for s in self.symbols_by_file[old_file] if s.qualified_name != symbol.qualified_name
                ]

        self.symbols_by_name[symbol.qualified_name] = symbol
        self.symbols_by_file[norm_file].append(symbol)
        self._index_symbol(symbol, norm_file)

        self.graph.add_node(
            symbol.qualified_name,
            name=symbol.name,
            type=symbol.symbol_type.value,
            file_path=norm_file,
            line_start=symbol.line_start,
            line_end=symbol.line_end,
            complexity=symbol.complexity,
            docstring=symbol.docstring or "",
        )

        # Ensure file node exists in file-level graph
        if not self.file_level_graph.has_node(norm_file):
            self.file_level_graph.add_node(norm_file, type="file")

        self._pagerank_cache = None

    def add_edge(self, edge: DependencyEdge):
        """Adds a directed dependency edge (source -> target)."""
        resolved_target = self._resolve_target(edge.target, source=edge.source, edge_type=edge.edge_type)

        self.graph.add_edge(
            edge.source,
            resolved_target,
            edge_type=edge.edge_type.value,
            line_number=edge.line_number,
            metadata=edge.metadata,
        )

        # Update file-level graph
        src_sym = self.symbols_by_name.get(edge.source)
        tgt_sym = self.symbols_by_name.get(resolved_target)
        src_file = (
            self._normalize_path(src_sym.file_path)
            if src_sym
            else (edge.source if self.file_level_graph.has_node(edge.source) else None)
        )
        tgt_file = (
            self._normalize_path(tgt_sym.file_path)
            if tgt_sym
            else (resolved_target if self.file_level_graph.has_node(resolved_target) else None)
        )

        if src_file and tgt_file and src_file != tgt_file:
            self.file_level_graph.add_edge(
                src_file,
                tgt_file,
                relation=edge.edge_type.value,
            )

        self._pagerank_cache = None

    def remove_file(self, file_path: str):
        """
        Removes all symbols, symbol-level nodes/edges, and file-level nodes
        associated with the given file. Invalidates PageRank cache.
        """
        clean_path = self._normalize_path(file_path)
        symbols_to_remove = list(self.symbols_by_file.get(clean_path, []))

        for sym in symbols_to_remove:
            if self.graph.has_node(sym.qualified_name):
                self.graph.remove_node(sym.qualified_name)
            self.symbols_by_name.pop(sym.qualified_name, None)
            self._unindex_symbol(sym)

        self.symbols_by_file.pop(clean_path, None)

        basename = posixpath.basename(clean_path)
        if basename in self._file_by_basename:
            remaining = [f for f in self._file_by_basename[basename] if f != clean_path]
            if remaining:
                self._file_by_basename[basename] = remaining
            else:
                del self._file_by_basename[basename]

        if self.file_level_graph.has_node(clean_path):
            self.file_level_graph.remove_node(clean_path)
        if self.graph.has_node(clean_path):
            self.graph.remove_node(clean_path)

        self._pagerank_cache = None

    def prune_orphan_nodes(self) -> int:
        """Removes degree-0 non-symbol nodes left behind after file deletion or edge re-linking."""
        orphans = [
            node
            for node in list(self.graph.nodes)
            if node not in self.symbols_by_name and self.graph.degree(node) == 0
        ]
        for node in orphans:
            self.graph.remove_node(node)
        if orphans:
            self._pagerank_cache = None
        return len(orphans)

    def rebuild_file_level_graph(self):
        """Reconstructs the file-level dependency graph after all symbols and edges are loaded."""
        self.file_level_graph.clear()
        for f in self.symbols_by_file:
            self.file_level_graph.add_node(f, type="file")

        for u, v, data in self.graph.edges(data=True):
            edge_type_val = data.get("edge_type")
            e_type = EdgeType(edge_type_val) if edge_type_val in EdgeType._value2member_map_ else None
            src_sym = self.symbols_by_name.get(u)
            tgt_sym = self.symbols_by_name.get(v)
            resolved = None
            if not tgt_sym:
                resolved = self._resolve_target(v, source=u, edge_type=e_type)
                tgt_sym = self.symbols_by_name.get(resolved)

            src_file = (
                self._normalize_path(src_sym.file_path)
                if src_sym
                else (u if self.file_level_graph.has_node(u) else None)
            )
            tgt_target = resolved or v
            tgt_file = (
                self._normalize_path(tgt_sym.file_path)
                if tgt_sym
                else (
                    tgt_target
                    if self.file_level_graph.has_node(tgt_target)
                    else (v if self.file_level_graph.has_node(v) else None)
                )
            )

            if src_file and tgt_file and src_file != tgt_file:
                self.file_level_graph.add_edge(
                    src_file,
                    tgt_file,
                    relation=data.get("edge_type", "CALLS"),
                )

    def _resolve_target(
        self,
        target: str,
        source: Optional[str] = None,
        edge_type: Optional[EdgeType] = None,
    ) -> str:
        """
        Resolves partial symbol names, header names, or relative paths to names in the graph.
        Context-aware: uses source and edge_type to avoid spurious cross-file / cross-language edges.
        """
        if not target:
            return target

        if target in self.symbols_by_name:
            return target

        clean_tgt = target.replace("\\", "/")
        if clean_tgt.startswith("./"):
            clean_tgt = clean_tgt[2:]

        # 1. Exact match in file-level graph
        if self.file_level_graph.has_node(target):
            return target
        if self.file_level_graph.has_node(clean_tgt):
            return clean_tgt

        # Find calling source file
        src_sym = self.symbols_by_name.get(source) if source else None
        src_file = (
            self._normalize_path(src_sym.file_path)
            if src_sym
            else (source if source and self.file_level_graph.has_node(source) else None)
        )

        # 2. Imports, includes, and references
        is_import = edge_type in (EdgeType.IMPORTS, EdgeType.INCLUDES, EdgeType.REFERENCES) if edge_type else False

        if is_import:
            # 2a. Relative path resolution from source file's directory (normalizes .. and .)
            if src_file:
                src_dir = posixpath.dirname(src_file)
                base_cand = posixpath.join(src_dir, clean_tgt) if src_dir else clean_tgt
                normalized_base = posixpath.normpath(base_cand)
                extensions = (
                    "", ".ts", ".tsx", ".js", ".jsx", ".py", ".h", ".hpp", ".cpp", ".c", ".ino",
                    "/index.ts", "/index.tsx", "/index.js", "/index.jsx", "/index.py",
                )
                for ext in extensions:
                    cand = f"{normalized_base}{ext}"
                    if self.file_level_graph.has_node(cand):
                        return self._first_symbol_or_file(cand)

            # 2b. Path alias resolution (e.g. "@/components/ui/button" -> "frontend/src/components/ui/button.tsx")
            if target.startswith("@/"):
                alias_sub = target[2:].replace("\\", "/")
                for ext in ("", ".ts", ".tsx", ".js", ".jsx"):
                    cand_suffix = f"{alias_sub}{ext}"
                    cand_base = posixpath.basename(cand_suffix)
                    for f in self._file_by_basename.get(cand_base, ()):
                        if f == cand_suffix or f.endswith(f"/{cand_suffix}") or f.endswith(cand_suffix):
                            return self._first_symbol_or_file(f)

            # 2c. Header / file basename matching for C/C++/Arduino includes
            tgt_base = posixpath.basename(clean_tgt)
            basename_matches = self._file_by_basename.get(tgt_base)
            if basename_matches:
                for f in basename_matches:
                    if f == clean_tgt or f.endswith(f"/{clean_tgt}"):
                        return self._first_symbol_or_file(f)
                return self._first_symbol_or_file(basename_matches[0])

            # 2d. Dotted module name matching (Python: e.g. "payment_service" or "esp32.serial_bridge")
            dotted = target.replace("/", ".")
            if dotted in self.symbols_by_name:
                return dotted
            suffix_matches = self._suffix_index.get(dotted)
            if suffix_matches:
                return suffix_matches[0]

        # 3. Call resolution (EdgeType.CALLS, DEFINES, INHERITS, INSTANTIATES)
        if src_file:
            # 3a. Prefer local symbols defined in the caller's own file/module
            for s in self.symbols_by_file.get(src_file, ()):
                if s.name == target or s.qualified_name == target or s.qualified_name.endswith(f".{target}"):
                    return s.qualified_name

        # 3b. If qualified name with dots (e.g. "PaymentService.process_payment" or "api.fetchData"), suffix match
        if "." in target:
            candidates = self._suffix_index.get(target)
            if candidates:
                if len(candidates) == 1:
                    return candidates[0]
                return min(candidates, key=len)

        # 3c. If target is a capitalized class/type name (PascalCase), search classes/types across repo
        if target and target[0].isupper() and len(target) > 2:
            class_matches = self._class_symbols_by_name.get(target)
            if class_matches:
                return class_matches[0].qualified_name

        # Never match bare, lowercase common words globally across languages
        return target

    def get_symbol(self, qualified_or_short_name: str) -> Optional[Symbol]:
        """Finds a symbol by qualified name or short name in O(1)."""
        if qualified_or_short_name in self.symbols_by_name:
            return self.symbols_by_name[qualified_or_short_name]

        short_matches = self._symbols_by_short_name.get(qualified_or_short_name)
        if short_matches:
            return short_matches[0]

        suffix_matches = self._suffix_index.get(qualified_or_short_name)
        if suffix_matches:
            return self.symbols_by_name.get(suffix_matches[0])

        return None

    def get_symbols_for_file(self, file_path: str) -> List[Symbol]:
        """Returns all symbols declared in a file (exact path first, basename fallback)."""
        norm_path = self._normalize_path(file_path)
        if norm_path in self.symbols_by_file:
            return list(self.symbols_by_file[norm_path])

        target_name = posixpath.basename(norm_path)
        matches: List[Symbol] = []
        for f_path in self._file_by_basename.get(target_name, ()):
            matches.extend(self.symbols_by_file.get(f_path, ()))
        return matches

    def get_upstream_dependents(
        self,
        node: str,
        max_depth: int = 5,
        exclude_edge_types: Optional[Set[EdgeType]] = None,
    ) -> List[Tuple[str, int, List[str]]]:
        """
        Traverses REVERSE edges to find who depends on `node`.
        If A calls B, edge is A -> B.
        Reverse edge is B -> A.
        By default excludes EdgeType.DEFINES so container modules are not treated as callers.
        Returns: List of (dependent_node, depth, path)
        """
        resolved = self._resolve_target(node)
        if resolved not in self.graph:
            # Check if it matches a file path
            return self._get_upstream_file_dependents(node, max_depth)

        if exclude_edge_types is None:
            excluded_values = {EdgeType.DEFINES.value}
        else:
            excluded_values = {
                et.value if isinstance(et, EdgeType) else str(et)
                for et in exclude_edge_types
            }

        visited: Dict[str, Tuple[int, List[str]]] = {}
        queue = deque([(resolved, 0, [resolved])])

        while queue:
            curr, depth, path = queue.popleft()
            if curr != resolved and curr not in visited:
                visited[curr] = (depth, path)

            if depth < max_depth:
                for pred, _, edge_data in self.graph.in_edges(curr, data=True):
                    if excluded_values and edge_data.get("edge_type") in excluded_values:
                        continue
                    if pred not in visited and pred != resolved and pred not in path:
                        new_path = path + [pred]
                        visited[pred] = (depth + 1, new_path)
                        queue.append((pred, depth + 1, new_path))

        results = [(k, v[0], v[1]) for k, v in visited.items()]
        results.sort(key=lambda x: (x[1], x[0]))
        return results

    def _get_upstream_file_dependents(self, file_path: str, max_depth: int = 5) -> List[Tuple[str, int, List[str]]]:
        """Finds dependent files using the file-level reverse graph."""
        norm_path = self._normalize_path(file_path)
        matched_node = None
        if self.file_level_graph.has_node(norm_path):
            matched_node = norm_path
        else:
            target_name = posixpath.basename(norm_path)
            for cand in self._file_by_basename.get(target_name, ()):
                if self.file_level_graph.has_node(cand):
                    matched_node = cand
                    break

        if not matched_node:
            # Check if any symbol in that file is known
            syms = self.get_symbols_for_file(file_path)
            if syms:
                all_deps = []
                for s in syms:
                    all_deps.extend(self.get_upstream_dependents(s.qualified_name, max_depth))
                return all_deps
            return []

        visited: Dict[str, Tuple[int, List[str]]] = {}
        queue = deque([(matched_node, 0, [matched_node])])

        while queue:
            curr, depth, path = queue.popleft()
            if curr != matched_node and curr not in visited:
                visited[curr] = (depth, path)

            if depth < max_depth:
                for pred in self.file_level_graph.predecessors(curr):
                    if pred not in visited and pred != matched_node and pred not in path:
                        new_path = path + [pred]
                        visited[pred] = (depth + 1, new_path)
                        queue.append((pred, depth + 1, new_path))

        results = [(k, v[0], v[1]) for k, v in visited.items()]
        results.sort(key=lambda x: (x[1], x[0]))
        return results

    def get_downstream_dependencies(self, node: str, max_depth: int = 3) -> List[Tuple[str, int]]:
        """Finds what this node depends on (forward traversal)."""
        resolved = self._resolve_target(node)
        if resolved not in self.graph:
            return []

        visited: Dict[str, int] = {}
        queue = deque([(resolved, 0)])

        while queue:
            curr, depth = queue.popleft()
            if curr != resolved and curr not in visited:
                visited[curr] = depth

            if depth < max_depth:
                for succ in self.graph.neighbors(curr):
                    if succ not in visited and succ != resolved:
                        visited[succ] = depth + 1
                        queue.append((succ, depth + 1))

        return sorted(visited.items(), key=lambda x: x[1])

    def compute_pagerank(self) -> Dict[str, float]:
        """Calculates PageRank centrality to identify architectural core nodes."""
        if self._pagerank_cache is not None:
            return self._pagerank_cache

        if len(self.graph) == 0:
            return {}

        try:
            self._pagerank_cache = nx.pagerank(self.graph, alpha=0.85)
        except Exception:
            # Fallback if power iteration fails
            self._pagerank_cache = {n: 1.0 / len(self.graph) for n in self.graph.nodes}

        return self._pagerank_cache

    def get_top_symbols(self, limit: int = 10, exclude_tests: bool = True) -> List[Tuple[Symbol, float]]:
        """Returns top PageRank-ranked internal symbols, filtering out unresolved external references."""
        pagerank = self.compute_pagerank()
        ranked: List[Tuple[Symbol, float]] = []
        for node_name, score in pagerank.items():
            sym = self.symbols_by_name.get(node_name)
            if sym is None:
                continue
            if exclude_tests:
                norm_file = self._normalize_path(sym.file_path).lower()
                is_test_path = (
                    posixpath.basename(norm_file).startswith("test_")
                    or "/tests/" in f"/{norm_file}/"
                    or "/test/" in f"/{norm_file}/"
                )
                if sym.symbol_type == SymbolType.TEST or is_test_path or sym.name.lower().startswith("test_"):
                    continue
            ranked.append((sym, score))

        ranked.sort(key=lambda item: item[1], reverse=True)
        return ranked[:limit]

    def detect_circular_dependencies(self) -> List[List[str]]:
        """Detects circular import/call cycles in the codebase."""
        try:
            cycles = list(nx.simple_cycles(self.file_level_graph))
            return cycles
        except Exception:
            return []

    def get_stats(self) -> Dict[str, Any]:
        """Returns structural statistics about the graph including language distribution."""
        languages: Dict[str, int] = defaultdict(int)
        name_map = {
            "python": "Python",
            "arduino": "Arduino/C++",
            "c": "C",
            "cpp": "C++",
            "c_cpp": "C/C++",
            "javascript": "JavaScript",
            "typescript": "TypeScript",
            "java": "Java",
            "kotlin": "Kotlin",
            "go": "Go",
            "rust": "Rust",
            "sql": "SQL",
            "shell": "Shell",
            "config": "Config",
        }
        for sym in self.symbols_by_name.values():
            if sym.symbol_type == SymbolType.MODULE:
                lang = sym.language or "Unknown"
                clean_lang = name_map.get(lang.lower(), lang.title())
                languages[clean_lang] += 1

        total_defined = len(self.symbols_by_name)
        total_external_refs = sum(1 for n in self.graph.nodes if n not in self.symbols_by_name)

        return {
            "total_nodes": total_defined,
            "total_external_refs": total_external_refs,
            "total_edges": self.graph.number_of_edges(),
            "total_files": self.file_level_graph.number_of_nodes(),
            "total_file_dependencies": self.file_level_graph.number_of_edges(),
            "circular_dependencies_count": len(self.detect_circular_dependencies()),
            "languages": dict(languages),
        }

    def to_cytoscape_elements(self) -> List[Dict[str, Any]]:
        """Exports the graph to Cytoscape.js compatible JSON format."""
        elements = []
        # Add nodes
        for node, data in self.graph.nodes(data=True):
            elements.append({
                "data": {
                    "id": node,
                    "label": data.get("name", node.split(".")[-1]),
                    "type": data.get("type", "unknown"),
                    "file": data.get("file_path", ""),
                    "complexity": data.get("complexity", 1),
                }
            })

        # Add edges
        edge_id = 0
        for u, v, data in self.graph.edges(data=True):
            edge_id += 1
            elements.append({
                "data": {
                    "id": f"e{edge_id}",
                    "source": u,
                    "target": v,
                    "label": data.get("edge_type", "CALLS"),
                }
            })

        return elements
