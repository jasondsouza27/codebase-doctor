"""
Call-site contracts for Python code.

Finds the places where other files call into a target module and records how
each call is made (how many positional arguments, which keywords). Generated
tests replay those calls against the target's current signatures, so a renamed
function, a removed parameter, or a new required argument fails a test instead
of failing in production.

What a call refers to is decided by PythonLinker, the same resolver that builds
the dependency graph, so re-exports, inherited methods, `super()` and typed
attributes are followed here too. This module adds the shape of each call.

When the resolver is only guessing (a method on a value of unknown type, or an
override that the value may or may not have), a call that doesn't fit the
callee's present signature is taken as a wrong guess and dropped. Those calls
can only reveal a change made after the contracts were recorded.
"""

import ast
import inspect
import re
from dataclasses import dataclass, replace
from pathlib import Path
from textwrap import dedent
from typing import Dict, Iterable, Iterator, List, Optional, Set, Tuple

from codebase_doctor.models import DependencyEdge, Symbol, SymbolType
from codebase_doctor.python_linker import PROPERTY_DECORATORS, PythonLinker
from codebase_doctor.python_parser import PythonVisitor

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True)
class CallSite:
    """One call from a dependent file into the target module."""

    caller_file: str
    line: int
    owner: Optional[str]  # class name for methods/constructors, None for module functions
    name: str  # function or method name; "__init__" for constructor calls
    n_positional: int
    keywords: Tuple[str, ...]
    parameters: Tuple[str, ...] = ()  # the callee's positional parameters when the call was recorded
    named_keywords: Tuple[str, ...] = ()  # the keywords that were real parameters, not caught by **kwargs
    check_arguments: bool = True  # False if a decorator supplies some of the arguments
    also_at: Tuple[int, ...] = ()  # other lines of the file with an identical call

    @property
    def callee(self) -> str:
        if self.owner is None:
            return self.name
        if self.name == "__init__":
            return self.owner
        return f"{self.owner}.{self.name}"

    @property
    def test_name(self) -> str:
        stem = Path(self.caller_file).stem
        raw = f"test_{stem}_l{self.line}_calls_{self.callee.replace('.', '_')}"
        return re.sub(r"[^a-zA-Z0-9_]", "_", raw).lower()

    def describe(self) -> str:
        args = [f"<arg{i + 1}>" for i in range(self.n_positional)]
        args += [f"{k}=..." for k in self.keywords]
        also = f" (also line {', '.join(map(str, self.also_at))})" if self.also_at else ""
        return f"{self.caller_file}:{self.line} calls {self.callee}({', '.join(args)}){also}"


def module_name_for(rel_path: str) -> str:
    """'pkg/sub/mod.py' -> 'pkg.sub.mod'; 'pkg/__init__.py' -> 'pkg'; '__init__.py' -> ''."""
    parts = list(Path(rel_path.replace("\\", "/")).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


class _CallReader(PythonVisitor):
    """Reads a file for the linker, keeping the syntax node behind every call edge."""

    def __init__(self, rel_path: str, source: str):
        self._edge_of: Dict[int, DependencyEdge] = {}
        self.calls: List[Tuple[ast.Call, DependencyEdge]] = []
        tree = ast.parse(source)
        super().__init__(module_name_for(rel_path) or "__init__", rel_path, source, tree)
        self.visit(tree)

    def _emit(self, kind: str, expr: ast.AST, is_call: bool, target: str = "", **metadata) -> None:
        self._emitted.clear()  # the graph needs one edge per name; here every call counts
        super()._emit(kind, expr, is_call, target, **metadata)
        if is_call:
            self._edge_of[id(expr)] = self.edges[-1]

    def visit_Call(self, node: ast.Call) -> None:
        super().visit_Call(node)
        edge = self._edge_of.get(id(node.func))
        if edge:
            self.calls.append((node, edge))


@dataclass
class TargetAPI:
    """A Python file whose callers are checked: definitions by local name ('fn', 'Class', 'Class.method')."""

    module: str
    source: str
    definitions: Dict[str, ast.AST]


def read_target_api(source: str, module: str) -> Optional[TargetAPI]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    found: Dict[str, ast.AST] = {}
    for node in _definitions(tree):
        found[node.name] = node
        if isinstance(node, ast.ClassDef):
            found.update((f"{node.name}.{m.name}", m) for m in _definitions(node) if isinstance(m, FUNCTIONS))
    return TargetAPI(module, source, found)


def _definitions(body: ast.AST) -> Iterator[ast.AST]:
    """Functions and classes defined directly in a module or class, including under `if` and `try`."""
    stack = list(reversed(list(ast.iter_child_nodes(body))))
    while stack:
        node = stack.pop()
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            yield node
        elif isinstance(node, (ast.If, ast.Try, ast.With, ast.ExceptHandler)):
            stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _signature(node: ast.AST) -> inspect.Signature:
    a, P = node.args, inspect.Parameter
    n_required = len(a.posonlyargs) + len(a.args) - len(a.defaults)
    params = [P(p.arg, P.POSITIONAL_ONLY if i < len(a.posonlyargs) else P.POSITIONAL_OR_KEYWORD,
                default=P.empty if i < n_required else None) for i, p in enumerate([*a.posonlyargs, *a.args])]
    params += [P(a.vararg.arg, P.VAR_POSITIONAL)] if a.vararg else []
    params += [P(p.arg, P.KEYWORD_ONLY, default=P.empty if d is None else None)
               for p, d in zip(a.kwonlyargs, a.kw_defaults)]
    params += [P(a.kwarg.arg, P.VAR_KEYWORD)] if a.kwarg else []
    return inspect.Signature(params)


def _supplies_arguments(decorator_source: str) -> bool:
    """
    True if a decorator passes its function arguments that the caller didn't
    write, e.g. `return fn(session, *args, **kwargs)`. The visible signature
    then doesn't describe what callers must pass.
    """
    try:
        root = ast.parse(dedent(decorator_source)).body[0]
    except (SyntaxError, IndexError):
        return False
    functions = [n for n in ast.walk(root) if isinstance(n, FUNCTIONS)] if isinstance(root, FUNCTIONS) else []
    wrapped = {a.arg for f in functions for a in f.args.args}
    for wrapper in functions[1:]:
        own = {a.arg for a in [*wrapper.args.posonlyargs, *wrapper.args.args]}
        for call in ast.walk(wrapper):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in wrapped - own):
                continue
            extra = [a for a in call.args if not isinstance(a, ast.Starred)
                     and not (isinstance(a, ast.Name) and a.id in own)]
            if extra and any(isinstance(a, ast.Starred) for a in call.args):
                return True
    return False


class _ContractFinder:
    """Finds the calls that land in one target module."""

    def __init__(self, api: TargetAPI, linker: PythonLinker):
        self.api = api
        self.linker = linker

    def sites_in(self, caller_file: str, source: str) -> List[CallSite]:
        """Every statically checkable call from one file, identical calls merged."""
        try:
            reader = _CallReader(caller_file, source)
        except (SyntaxError, ValueError):
            return []
        merged: Dict[Tuple, CallSite] = {}
        for call, edge in sorted(reader.calls, key=lambda c: (c[0].lineno, c[0].col_offset)):
            # *args / **kwargs can't be checked statically.
            if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
                continue
            keywords = tuple(sorted(k.arg for k in call.keywords if k.arg))
            for local, unbound, certain in self._callees(edge):
                site = self._site(caller_file, call, keywords, local, unbound, certain)
                if site is None:
                    continue
                first = merged.setdefault((site.owner, site.name, site.n_positional, keywords), site)
                if site.line != first.line and site.line not in first.also_at:
                    merged[(site.owner, site.name, site.n_positional, keywords)] = replace(
                        first, also_at=(*first.also_at, site.line))
        return sorted(merged.values(), key=lambda s: s.line)

    def _callees(self, edge: DependencyEdge) -> Iterator[Tuple[str, bool, bool]]:
        """(name inside the target, whether `self` is passed explicitly, certain) for each function a call can reach."""
        symbols, prefix = self.linker.symbols, self.api.module + "."
        targets = [q for q, _ in self.linker.targets(edge)]
        dotted = edge.metadata.get("kind") == "dotted"
        if not targets and dotted:
            # `module.name(...)` without such a definition: a variable, or the name is gone.
            module, _, name = edge.target.rpartition(".")
            if module and self.linker.resolve(module) == self.api.module:
                yield name, False, True
        certain = set(targets)
        if edge.metadata.get("kind") == "member":
            certain = set((self.linker._member(edge.metadata["recv"], edge.metadata["path"]) or [])[:1])
        elif edge.metadata.get("kind") == "unknown":
            certain = set()
        for q in targets:
            unbound, known = False, q in certain
            if symbols[q].symbol_type != SymbolType.CLASS:
                # `Base.method(self, x)` passes self itself; `obj.method(x)` doesn't.
                unbound = dotted and self.linker.resolve(edge.target) == q
            elif not q.startswith(prefix):
                # A class elsewhere may inherit its constructor from the target.
                q = next((i for c in self.linker.mro(q) if (i := f"{c}.__init__") in symbols), q)
            if q.startswith(prefix) and q[len(prefix):] in self.api.definitions:
                yield q[len(prefix):], unbound, known

    def _site(self, caller_file: str, call: ast.Call, keywords: Tuple[str, ...],
              local: str, unbound: bool, certain: bool) -> Optional[CallSite]:
        n = len(call.args)
        node = self.api.definitions.get(local)
        if isinstance(node, ast.ClassDef):
            owner, name, node = local, "__init__", self.api.definitions.get(f"{local}.__init__")
        else:
            owner, _, name = local.rpartition(".")
        if name.startswith("__") and name not in ("__init__", "__call__"):
            return None
        if node is None:
            return CallSite(caller_file, call.lineno, owner or None, name, n, keywords)

        decorators = {ast.unparse(d.func if isinstance(d, ast.Call) else d) for d in node.decorator_list}
        if {d.rsplit(".", 1)[-1] for d in decorators} & PROPERTY_DECORATORS:
            return None
        signature = _signature(node)
        if owner and "staticmethod" not in decorators:
            signature = signature.replace(parameters=list(signature.parameters.values())[1:])
            if unbound and "classmethod" not in decorators:
                if n == 0:
                    return None
                n -= 1
        if not certain:
            try:
                signature.bind(*[None] * n, **dict.fromkeys(keywords))
            except TypeError:
                return None
        params = signature.parameters.values()
        return CallSite(
            caller_file, call.lineno, owner or None, name, n, keywords,
            parameters=tuple(p.name for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)),
            named_keywords=tuple(p.name for p in params if p.name in keywords and p.kind != p.VAR_KEYWORD),
            check_arguments=not any(map(self._decorator_supplies_arguments, decorators)),
        )

    def _decorator_supplies_arguments(self, dotted: str) -> bool:
        q = self.linker.resolve(f"{self.api.module}.{dotted}") or self.linker.resolve(dotted)
        return q is not None and _supplies_arguments(self.linker.symbols[q].source_code or "")


def _link_sources(sources: Dict[str, str]) -> PythonLinker:
    """A linker that knows only the given {path: source} files."""
    symbols: Dict[str, Symbol] = {}
    edges: List[DependencyEdge] = []
    for path, source in sources.items():
        try:
            reader = _CallReader(path, source)
        except (SyntaxError, ValueError):
            continue
        symbols.update((s.qualified_name, s) for s in reader.symbols)
        edges.extend(reader.edges)
    return PythonLinker(symbols, edges)


def find_call_sites(
    caller_file: str, caller_source: str, api: TargetAPI, linker: Optional[PythonLinker] = None
) -> List[CallSite]:
    """
    Returns every statically checkable call from caller_source into api.
    Without a linker for the repository, only these two files are considered.
    """
    linker = linker or _link_sources({api.module.replace(".", "/") + ".py": api.source, caller_file: caller_source})
    return _ContractFinder(api, linker).sites_in(caller_file, caller_source)


def collect_call_sites(
    repo_root: Path,
    target_file: str,
    caller_files: Iterable[str],
    linker: Optional[PythonLinker] = None,
) -> Tuple[Optional[TargetAPI], List[CallSite]]:
    """Reads the target and each caller from disk and returns all call sites."""
    sources = {
        f: (repo_root / f).read_text(encoding="utf-8", errors="replace")
        for f in [target_file, *caller_files]
        if Path(f).suffix in {".py", ".pyw"} and (repo_root / f).is_file()
    }
    api = read_target_api(sources.pop(target_file), module_name_for(target_file)) if target_file in sources else None
    if api is None or not api.module:
        return api, []
    linker = linker or _link_sources({target_file: api.source, **sources})
    return api, [site for f, source in sources.items() for site in find_call_sites(f, source, api, linker)]


def direct_dependents(graph, target_file: str) -> Set[str]:
    """Files in a CodeGraph that use anything in the target, directly or through a class that inherits from it."""
    names: Set[str] = set()
    stack = [s.qualified_name for s in graph.symbols_by_file.get(target_file, ())]
    while stack:
        q = stack.pop()
        if q not in names:
            names.add(q)
            stack.extend(graph.linker.subclasses.get(q, ()))
    users = {u for q in names if q in graph.graph for u in graph.graph.predecessors(q)}
    return {graph.symbols_by_name[u].file_path for u in users if u in graph.symbols_by_name} - {target_file}
