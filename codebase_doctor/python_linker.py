"""
Resolves Python references to symbols once the whole repository is parsed.

Handles what a single file can't: names re-exported by packages, star imports,
methods inherited from base classes, `super()`, attributes holding instances of
other classes, and overrides (a call to `Base.run` may land in `Sub.run`).

Calls on values of unknown type are linked only if every method of that name in
the repository belongs to one class hierarchy, and the name isn't one that
builtin types have (`get`, `append`, ...). Otherwise they are left out rather
than guessed.
"""

import io
import re
import sys
import threading
from collections import defaultdict
from typing import Dict, Iterable, List, Optional, Set, Tuple

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType, is_test_path
from codebase_doctor.python_flow import ValueFlow

COMMON_METHODS = {
    name
    for t in (str, bytes, bytearray, int, float, list, tuple, dict, set, frozenset, io.TextIOWrapper, io.BytesIO,
              re.Pattern, re.Match, threading.Thread, type(threading.Lock()), type(iter([])), Exception)
    for name in dir(t)
} | {"send", "put", "wait", "commit", "execute", "run", "main", "setup"}
FUNCTION_TYPES = (SymbolType.FUNCTION, SymbolType.METHOD, SymbolType.TEST)
PROPERTY_DECORATORS = {"property", "cached_property", "setter", "getter", "abstractproperty"}
MAX_REEXPORT_HOPS = 8


class PythonLinker:
    def __init__(self, symbols: Dict[str, Symbol], edges: Iterable[DependencyEdge]):
        self.symbols = symbols
        self.exports: Dict[str, Dict[str, str]] = defaultdict(dict)  # module -> imported name -> target
        self.star_imports: Dict[str, List[str]] = defaultdict(list)
        self.exported: Dict[str, Optional[Set[str]]] = {}  # module -> __all__, if it can be read
        self.attr_types: Dict[str, Dict[str, list]] = {}  # class or module -> attribute -> type reference
        self.modules_by_suffix: Dict[str, List[str]] = defaultdict(list)
        self.methods_by_name: Dict[str, List[str]] = defaultdict(list)
        self._resolved: Dict[str, Optional[str]] = {}
        self._mro: Dict[str, List[str]] = {}
        self._below: Dict[str, List[str]] = {}

        for q, s in symbols.items():
            if s.language != "python":
                continue
            if s.symbol_type == SymbolType.MODULE:
                parts = q.split(".")
                for i in range(len(parts)):
                    self.modules_by_suffix[".".join(parts[i:])].append(q)
            elif s.symbol_type in FUNCTION_TYPES and self.is_class(q.rpartition(".")[0]):
                self.methods_by_name[s.name].append(q)

        inherits = []
        flows: Dict[str, List[list]] = {}
        for e in edges:
            if e.edge_type == EdgeType.IMPORTS:
                if e.metadata.get("imported_name") == "*":
                    self.star_imports[e.source].append(e.target)
                elif "imported_name" in e.metadata:
                    self.exports[e.source][e.metadata["alias"]] = e.target
            elif e.edge_type == EdgeType.DEFINES:
                if e.metadata.get("flows"):
                    flows[e.target] = e.metadata["flows"]
                if e.metadata.get("attr_types"):
                    self.attr_types[e.target] = e.metadata["attr_types"]
                if e.metadata.get("exported") is not None:
                    self.exported[e.target] = set(e.metadata["exported"])
            elif e.edge_type == EdgeType.INHERITS:
                inherits.append(e)

        self.bases: Dict[str, List[str]] = defaultdict(list)
        self.subclasses: Dict[str, Set[str]] = defaultdict(set)
        self.protocols = {e.source for e in inherits if e.target.rsplit(".", 1)[-1] == "Protocol"}
        for e in inherits:
            base = self.resolve(e.target)
            if base and self.is_class(base) and base != e.source:
                self.bases[e.source].append(base)
                self.subclasses[base].add(e.source)
        self.flow = ValueFlow(self, flows)

    def targets(self, edge: DependencyEdge) -> List[Tuple[str, EdgeType]]:
        """Symbols an edge points at. Empty if it leaves the repository or can't be resolved."""
        if edge.edge_type == EdgeType.DEFINES:
            return [(edge.target, edge.edge_type)] if edge.target != edge.source else []
        found = self.certain_targets(edge) or self._possible_targets(edge)
        if not self._is_test(edge.source):
            found = [q for q in found if not self._is_test(q)]
        return [(q, self._edge_type(edge.edge_type, q)) for q in found if q != edge.source]

    def certain_targets(self, edge: DependencyEdge) -> List[str]:
        """What the names and types in the code say. For a method, first the one found and then its overrides."""
        meta, kind = edge.metadata, edge.metadata.get("kind")
        if kind == "dotted":
            return self._dotted(edge)
        if kind == "super" and len(meta["path"]) == 1:
            method = self.lookup(meta["recv"][0], meta["path"][0], skip_own=True)
            return [method] if method else []
        if kind == "member":
            return self._member(meta["recv"], meta["path"]) or []
        return []

    def _possible_targets(self, edge: DependencyEdge) -> List[str]:
        """What a call through a variable, or on a value of unknown type, can reach."""
        meta = edge.metadata
        if edge.edge_type in (EdgeType.REFERENCES, EdgeType.IMPORTS, EdgeType.INHERITS):
            return []
        found = self.flow.callees(meta.get("value") or f"@{edge.target}")
        if not found and meta.get("kind") in ("unknown", "member"):
            found = self._by_unique_name(meta["path"][-1], edge.source)
        return found

    def _is_test(self, q: str) -> bool:
        s = self.symbols.get(q)
        return s is not None and (s.symbol_type == SymbolType.TEST or is_test_path(s.file_path))

    def _edge_type(self, declared: EdgeType, target: str) -> EdgeType:
        if declared in (EdgeType.IMPORTS, EdgeType.INHERITS):
            return declared
        if declared == EdgeType.REFERENCES:
            decorators = {d.rsplit(".", 1)[-1] for d in self.symbols[target].decorators}
            return EdgeType.CALLS if decorators & PROPERTY_DECORATORS else EdgeType.REFERENCES
        return EdgeType.INSTANTIATES if self.is_class(target) else EdgeType.CALLS

    # -------------------------------------------------------------------- names

    def is_class(self, q: str) -> bool:
        s = self.symbols.get(q)
        return s is not None and s.symbol_type == SymbolType.CLASS

    def _dotted(self, edge: DependencyEdge) -> List[str]:
        q = self.resolve(edge.target)
        if q and edge.edge_type != EdgeType.IMPORTS and self.symbols[q].symbol_type == SymbolType.MODULE:
            # `pkg.flow` can be both a submodule and a function re-exported by pkg: the function wins.
            package, _, name = q.rpartition(".")
            q = (self._reexported(package, name) if package else None) or q
        if q:
            return [q]
        if edge.edge_type == EdgeType.IMPORTS:
            # A constant or variable: depend on the module that holds it.
            module = self.resolve(edge.metadata.get("module") or edge.target)
            return [module] if module else []
        # `module.instance.method`
        owner, _, attr = edge.target.rpartition(".")
        holder, _, name = owner.rpartition(".")
        module = self.resolve(holder) if holder else None
        if module and name:
            source = self.exports.get(module, {}).get(name, f"{module}.{name}").rpartition(".")
            origin = self.resolve(source[0]) or module
            type_ref = self.attr_types.get(origin, {}).get(source[2])
            if type_ref:
                return self._member(type_ref, [attr]) or []
        return []

    def resolve(self, dotted: str, _hops: int = 0) -> Optional[str]:
        """Symbol for an absolute dotted name, following re-exports and star imports."""
        if dotted in self.symbols:
            return dotted
        if dotted in self._resolved:
            return self._resolved[dotted]
        if _hops > MAX_REEXPORT_HOPS:
            return None
        self._resolved[dotted] = None  # guards against import cycles
        result = self._resolve_uncached(dotted, _hops)
        self._resolved[dotted] = result
        return result

    def _resolve_uncached(self, dotted: str, hops: int) -> Optional[str]:
        parts = dotted.split(".")
        for i in range(len(parts), 0, -1):
            module = self._module(".".join(parts[:i]))
            if module is None:
                continue
            rest = parts[i:]
            if not rest:
                return module
            head, tail = rest[0], rest[1:]
            base = f"{module}.{head}" if f"{module}.{head}" in self.symbols else None
            if base is None:
                base = self._reexported(module, head, hops)
            if base is None:
                return None
            for attr in tail:  # Class.method, module.sub
                base = self.lookup(base, attr) if self.is_class(base) else self.resolve(f"{base}.{attr}", hops + 1)
                if base is None:
                    return None
            return base
        return None

    def variable(self, dotted: str, _hops: int = 0) -> Optional[str]:
        """The place (see python_flow) of the module-level variable a dotted name means, if its module is known."""
        owner, _, name = dotted.rpartition(".")
        module = self._module(owner) if owner else None
        if module is None or _hops > MAX_REEXPORT_HOPS:
            return None
        target = self.exports.get(module, {}).get(name)
        if target and target != dotted:
            return self.variable(target, _hops + 1)
        return f"{module}:{name}"

    def _reexported(self, module: str, name: str, hops: int = 0) -> Optional[str]:
        """What `name` means in `module` if the module imported it from elsewhere."""
        target = self.exports.get(module, {}).get(name)
        if target:
            return self.resolve(target, hops + 1) if target != f"{module}.{name}" else None
        for star in reversed(self.star_imports.get(module, ())):  # a later import wins
            names = self.exported.get(self.resolve(star, hops + 1))
            if name in names if names is not None else not name.startswith("_"):
                found = self.resolve(f"{star}.{name}", hops + 1)
                if found:
                    return found
        return None

    def _module(self, dotted: str) -> Optional[str]:
        """Exact module, or the only one with this suffix (`pkg.mod` in a `src/` layout)."""
        s = self.symbols.get(dotted)
        if s is not None and s.symbol_type == SymbolType.MODULE:
            return dotted
        if dotted.split(".")[0] in sys.stdlib_module_names:
            return None  # `import random` means Python's, not some pkg/core/random.py
        matches = self.modules_by_suffix.get(dotted, [])
        return matches[0] if len(matches) == 1 else None

    # ------------------------------------------------------------------ classes

    def mro(self, cls: str) -> List[str]:
        """The class and its known bases, nearest first."""
        if cls not in self._mro:
            order, queue = [], [cls]
            while queue:
                c = queue.pop(0)
                if c not in order:
                    order.append(c)
                    queue.extend(self.bases.get(c, ()))
            self._mro[cls] = order
        return self._mro[cls]

    def lookup(self, cls: str, attr: str, skip_own: bool = False) -> Optional[str]:
        order = self.mro(cls)[1 if skip_own else 0:]
        return next((f"{c}.{attr}" for c in order if f"{c}.{attr}" in self.symbols), None)

    def all_subclasses(self, cls: str) -> List[str]:
        if cls not in self._below:
            seen, queue = {cls}, list(self.subclasses.get(cls, ()))
            while queue:
                c = queue.pop()
                if c not in seen:
                    seen.add(c)
                    queue.extend(self.subclasses.get(c, ()))
            self._below[cls] = sorted(seen - {cls})
        return self._below[cls]

    def overrides(self, cls: str, attr: str) -> List[str]:
        return [f"{c}.{attr}" for c in self.all_subclasses(cls) if f"{c}.{attr}" in self.symbols]

    def _class_of(self, type_ref: list) -> Optional[Tuple[str, bool]]:
        """(class, exact) for a type reference, following a function's return annotation."""
        q, exact = self.resolve(type_ref[0]), type_ref[1]
        if q and self.symbols[q].symbol_type in FUNCTION_TYPES:
            returns = self.symbols[q].return_type
            q, exact = (self.resolve(returns) if returns else None), False
        return (q, exact) if q and self.is_class(q) else None

    def _member(self, type_ref: list, path: List[str]) -> Optional[List[str]]:
        """Methods that `value.a.b.method` can reach, where value has type `type_ref`. None if a type is unknown."""
        for i, attr in enumerate(path):
            owner = self._class_of(type_ref)
            if owner is None:
                return None
            cls, exact = owner
            if i == len(path) - 1:
                method = self.lookup(cls, attr)
                return ([method] if method else []) + ([] if exact else self.overrides(cls, attr))
            type_ref = next((t[attr] for c in self.mro(cls) if attr in (t := self.attr_types.get(c, {}))), None)
            if type_ref is None:
                return None
        return []

    def _by_unique_name(self, method: str, source: str) -> List[str]:
        if method in COMMON_METHODS:
            return []
        from_test = self._is_test(source)
        candidates = [q for q in self.methods_by_name.get(method, ()) if from_test or not self._is_test(q)]
        concrete = [q for q in candidates if q.rpartition(".")[0] not in self.protocols]
        candidates = concrete or candidates
        roots = {self.mro(q.rpartition(".")[0])[-1] for q in candidates}
        return candidates if len(roots) == 1 else []
