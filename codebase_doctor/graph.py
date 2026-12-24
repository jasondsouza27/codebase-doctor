"""The dependency graph: symbols as nodes, relations between them as edges."""

import os
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import networkx as nx

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType
from codebase_doctor.python_linker import PythonLinker


# Which relation to keep when two symbols are connected in several ways, most informative first.
EDGE_RANK = {t: i for i, t in enumerate(
    ("CALLS", "INSTANTIATES", "INHERITS", "TESTS", "INCLUDES", "IMPORTS", "REFERENCES", "DEFINES")
)}


class CodeGraph:
    """Directed Knowledge Graph representing the codebase architecture."""

    def __init__(self):
        self.graph = nx.DiGraph()
        self.symbols_by_name: Dict[str, Symbol] = {}
        self.symbols_by_file: Dict[str, List[Symbol]] = defaultdict(list)
        self.file_level_graph = nx.DiGraph()
        self._pagerank_cache: Optional[Dict[str, float]] = None
        self.linker: Optional[PythonLinker] = None  # set by link(); resolves Python names
        # Lookup indexes so name resolution doesn't scan every symbol per edge.
        self._by_short_name: Dict[str, Set[str]] = defaultdict(set)  # "refund" -> {"pkg.mod.Svc.refund", ...}
        self._files_by_basename: Dict[str, Set[str]] = defaultdict(set)  # "util.py" -> {"a/util.py", ...}
        self._resolve_cache: Dict[Tuple[str, Optional[str], bool], str] = {}

    def add_symbol(self, symbol: Symbol):
        """Adds a symbol as a node in the graph."""
        self.symbols_by_name[symbol.qualified_name] = symbol
        self.symbols_by_file[symbol.file_path].append(symbol)
        self._by_short_name[symbol.qualified_name.rsplit(".", 1)[-1]].add(symbol.qualified_name)
        self._files_by_basename[Path(symbol.file_path).name].add(symbol.file_path)
        self._resolve_cache.clear()

        self.graph.add_node(
            symbol.qualified_name,
            name=symbol.name,
            type=symbol.symbol_type.value,
            file_path=symbol.file_path,
            line_start=symbol.line_start,
            line_end=symbol.line_end,
            complexity=symbol.complexity,
            docstring=symbol.docstring or "",
        )

        # Ensure file node exists in file-level graph
        if not self.file_level_graph.has_node(symbol.file_path):
            self.file_level_graph.add_node(symbol.file_path, type="file")

    def link(self, edges: List[DependencyEdge]):
        """Replaces all edges, resolving them against every registered symbol."""
        self.graph.clear_edges()
        linker = self.linker = PythonLinker(self.symbols_by_name, [e for e in edges if e.metadata.get("lang") == "python"])
        for edge in edges:
            if edge.metadata.get("lang") == "python":
                for target, edge_type in linker.targets(edge):
                    self._store_edge(edge, target, edge_type)
            else:
                self.add_edge(edge)
        self.rebuild_file_level_graph()
        self._pagerank_cache = None

    def _store_edge(self, edge: DependencyEdge, target: str, edge_type: EdgeType):
        # One edge per pair: keep the relation that says most about the dependency.
        existing = self.graph.get_edge_data(edge.source, target)
        if existing and EDGE_RANK.get(existing["edge_type"], 9) <= EDGE_RANK.get(edge_type.value, 9):
            return
        self.graph.add_edge(
            edge.source, target, edge_type=edge_type.value, line_number=edge.line_number, metadata=edge.metadata,
        )

    def add_edge(self, edge: DependencyEdge):
        """Adds one edge, resolving its target by name. link() does this for a whole repository."""
        resolved_target = self._resolve_target(edge.target, source=edge.source, edge_type=edge.edge_type)
        self._store_edge(edge, resolved_target, edge.edge_type)

        # Update file-level graph
        src_sym = self.symbols_by_name.get(edge.source)
        tgt_sym = self.symbols_by_name.get(resolved_target)
        src_file = src_sym.file_path if src_sym else (edge.source if self.file_level_graph.has_node(edge.source) else None)
        tgt_file = tgt_sym.file_path if tgt_sym else (resolved_target if self.file_level_graph.has_node(resolved_target) else None)

        if src_file and tgt_file and src_file != tgt_file:
            self.file_level_graph.add_edge(
                src_file,
                tgt_file,
                relation=edge.edge_type.value,
            )

    def remove_file(self, file_path: str):
        """
        Removes all symbols, symbol-level nodes/edges, and file-level nodes
        associated with the given file. Invalidates PageRank cache.
        """
        clean_path = file_path.replace("\\", "/")
        symbols_to_remove = list(self.symbols_by_file.get(clean_path, []))

        for sym in symbols_to_remove:
            if self.graph.has_node(sym.qualified_name):
                self.graph.remove_node(sym.qualified_name)
            self.symbols_by_name.pop(sym.qualified_name, None)
            self._by_short_name[sym.qualified_name.rsplit(".", 1)[-1]].discard(sym.qualified_name)

        self.symbols_by_file.pop(clean_path, None)
        self._files_by_basename[Path(clean_path).name].discard(clean_path)
        self._resolve_cache.clear()

        if self.file_level_graph.has_node(clean_path):
            self.file_level_graph.remove_node(clean_path)
        if self.graph.has_node(clean_path):
            self.graph.remove_node(clean_path)

        self._pagerank_cache = None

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

            src_file = src_sym.file_path if src_sym else (u if self.file_level_graph.has_node(u) else None)
            tgt_target = resolved or v
            tgt_file = tgt_sym.file_path if tgt_sym else (
                tgt_target if self.file_level_graph.has_node(tgt_target) else (
                    v if self.file_level_graph.has_node(v) else None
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
        if not target or target in self.symbols_by_name:
            return target

        src_sym = self.symbols_by_name.get(source) if source else None
        src_file = src_sym.file_path if src_sym else (source if source and self.file_level_graph.has_node(source) else None)
        is_import = edge_type in (EdgeType.IMPORTS, EdgeType.INCLUDES, EdgeType.REFERENCES) if edge_type else False

        key = (target, src_file, is_import)
        cached = self._resolve_cache.get(key)
        if cached is None:
            cached = self._resolve_uncached(target, src_file, is_import)
            self._resolve_cache[key] = cached
        return cached

    def _suffix_matches(self, dotted: str) -> List[str]:
        """Qualified names equal to `dotted` or ending in '.<dotted>', shortest first."""
        last = dotted.rsplit(".", 1)[-1]
        cands = [q for q in self._by_short_name.get(last, ()) if q == dotted or q.endswith("." + dotted)]
        return sorted(cands, key=lambda q: (len(q), q))

    def _file_entry(self, f: str) -> str:
        syms = self.symbols_by_file.get(f)
        return syms[0].qualified_name if syms else f

    def _resolve_uncached(self, target: str, src_file: Optional[str], is_import: bool) -> str:
        clean_tgt = target.replace("\\", "/")
        if clean_tgt.startswith("./"):
            clean_tgt = clean_tgt[2:]

        # 1. Exact match in file-level graph
        if self.file_level_graph.has_node(target):
            return target
        if self.file_level_graph.has_node(clean_tgt):
            return clean_tgt

        # 2. Imports, includes, and references
        if is_import:
            # 2a. Relative path resolution from source file's directory (normalizes .. and .)
            if src_file:
                base_cand = (Path(src_file).parent / clean_tgt).as_posix()
                normalized_base = os.path.normpath(base_cand).replace("\\", "/")
                extensions = [
                    "", ".ts", ".tsx", ".js", ".jsx", ".py", ".h", ".hpp", ".cpp", ".c", ".ino",
                    "/index.ts", "/index.tsx", "/index.js", "/index.jsx", "/index.py"
                ]
                for ext in extensions:
                    cand = f"{normalized_base}{ext}"
                    if self.file_level_graph.has_node(cand):
                        return self._file_entry(cand)

            # 2b. Path alias resolution (e.g. "@/components/ui/button" -> "frontend/src/components/ui/button.tsx")
            if target.startswith("@/"):
                alias_sub = target[2:]
                for f in self.file_level_graph.nodes:
                    if f.endswith(alias_sub) or any(f.endswith(f"{alias_sub}{ext}") for ext in [".ts", ".tsx", ".js", ".jsx"]):
                        return self._file_entry(f)

            # 2c. Header / file basename matching for C/C++/Arduino includes
            same_name = sorted(self._files_by_basename.get(Path(clean_tgt).name, ()), key=lambda f: (len(f), f))
            if same_name:
                exact = [f for f in same_name if f == clean_tgt or f.endswith("/" + clean_tgt)]
                return self._file_entry((exact or same_name)[0])

            # 2d. Dotted module name matching (Python: e.g. "payment_service" or "esp32.serial_bridge")
            dotted = target.replace("/", ".")
            if dotted in self.symbols_by_name:
                return dotted
            matches = self._suffix_matches(dotted)
            if matches:
                return matches[0]

        # 3. Call resolution (CALLS, DEFINES, INHERITS, INSTANTIATES)
        if src_file:
            # 3a. Prefer symbols defined in the caller's own file, outermost first: a bare `load()`
            # inside a method called `load` means the file's function.
            local = [
                s.qualified_name for s in self.symbols_by_file.get(src_file, ())
                if s.name == target or s.qualified_name.endswith(f".{target}")
            ]
            if local:
                return min(local, key=lambda q: q.count("."))

        # 3b. Dotted name (e.g. "PaymentService.process_payment" or "api.fetchData"): suffix match
        if "." in target:
            matches = self._suffix_matches(target)
            if matches:
                return matches[0]

            # 3b'. Re-exported names: "pkg.Graph" where Graph is defined in a submodule
            # (pkg/classes/graph.py) and re-exported by pkg/__init__.py.
            prefix, _, last = target.rpartition(".")
            index = f"{prefix}.index.{last}"  # `import { x } from './dir'` reads dir/index.js
            if index in self.symbols_by_name:
                return index
            if prefix in self.symbols_by_name and self.symbols_by_name[prefix].symbol_type == SymbolType.MODULE:
                inside = sorted(
                    (q for q in self._by_short_name.get(last, ()) if q.startswith(prefix + ".")),
                    key=lambda q: (q.count("."), len(q), q),
                )
                if inside:
                    return inside[0]

        # 3c. Capitalized class/type name (PascalCase): search classes/types across repo
        if target[0].isupper() and len(target) > 2:
            for q in sorted(self._by_short_name.get(target, ())):
                sym = self.symbols_by_name[q]
                if sym.symbol_type in (SymbolType.CLASS, SymbolType.STRUCT, SymbolType.INTERFACE, SymbolType.SCHEMA):
                    return q

        # Never match bare, lowercase common words globally across languages
        return target

    def get_symbol(self, qualified_or_short_name: str) -> Optional[Symbol]:
        """Finds a symbol by qualified name, or by a short/partially qualified name."""
        if qualified_or_short_name in self.symbols_by_name:
            return self.symbols_by_name[qualified_or_short_name]
        matches = self._suffix_matches(qualified_or_short_name)
        return self.symbols_by_name[matches[0]] if matches else None

    def get_symbols_for_file(self, file_path: str) -> List[Symbol]:
        """Symbols declared in a file. Falls back to basename matching for bare filenames."""
        norm_path = file_path.replace("\\", "/")
        if norm_path in self.symbols_by_file:
            return list(self.symbols_by_file[norm_path])
        matches: List[Symbol] = []
        for f in sorted(self._files_by_basename.get(Path(norm_path).name, ())):
            matches.extend(self.symbols_by_file.get(f, []))
        return matches

    def upstream(self, starts: Iterable[str], max_depth: int = 5) -> Dict[str, Tuple[int, List[str]]]:
        """
        Everything that depends on any of `starts`: {symbol: (distance, path from a start)}.

        Imports are followed one step only. A file that imports the start can break;
        a file that merely imports that file depends on it only if it uses something
        in it, and then has its own call or reference edge.
        """
        paths: Dict[str, List[str]] = {s: [s] for s in starts if s in self.graph}
        origins = set(paths)
        frontier = list(paths)
        for depth in range(1, max_depth + 1):
            following = []
            for node in frontier:
                for pred in self.graph.predecessors(node):
                    kind = self.graph.edges[pred, node]["edge_type"]
                    # A module or class containing a symbol doesn't depend on it.
                    if pred in paths or kind == "DEFINES" or (kind == "IMPORTS" and depth > 1):
                        continue
                    paths[pred] = [*paths[node], pred]
                    following.append(pred)
            frontier = following
        return {n: (len(p) - 1, p) for n, p in paths.items() if n not in origins}

    def get_upstream_dependents(self, node: str, max_depth: int = 5) -> List[Tuple[str, int, List[str]]]:
        """[(dependent, distance, path)] for a symbol, or for a whole file, nearest first."""
        resolved = self._resolve_target(node)
        starts = [resolved] if resolved in self.symbols_by_name else [
            s.qualified_name for s in self.get_symbols_for_file(node)
        ]
        found = self.upstream(starts, max_depth)
        return sorted(((n, d, p) for n, (d, p) in found.items()), key=lambda x: (x[1], x[0]))

    def get_downstream_dependencies(self, node: str, max_depth: int = 3) -> List[Tuple[str, int]]:
        """Finds what this node depends on (forward traversal)."""
        resolved = self._resolve_target(node)
        if resolved not in self.graph:
            return []

        visited: Dict[str, int] = {}
        queue: List[Tuple[str, int]] = [(resolved, 0)]

        while queue:
            curr, depth = queue.pop(0)
            if curr != resolved and curr not in visited:
                visited[curr] = depth

            if depth < max_depth:
                for succ in self.graph.neighbors(curr):
                    if succ not in visited:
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

    def detect_circular_dependencies(self) -> List[List[str]]:
        """
        Groups of files that depend on each other in a cycle (strongly connected
        components with more than one file). Enumerating every simple cycle is
        exponential on real codebases; the components are what you'd untangle.
        """
        groups = [sorted(c) for c in nx.strongly_connected_components(self.file_level_graph) if len(c) > 1]
        return sorted(groups, key=lambda g: (-len(g), g))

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

        return {
            "total_nodes": len(self.symbols_by_name),
            "total_edges": self.graph.number_of_edges(),
            "total_files": self.file_level_graph.number_of_nodes(),
            "total_file_dependencies": self.file_level_graph.number_of_edges(),
            "circular_dependencies_count": len(self.detect_circular_dependencies()),
            "languages": dict(languages),
        }
