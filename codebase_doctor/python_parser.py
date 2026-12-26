"""
Extracts symbols and references from a Python syntax tree.

Names are resolved as far as one file allows: through scopes, imports and the
types of local variables. What needs the rest of the repository (which class a
method is inherited from, what a package re-exports) is left to python_linker,
which reads the `kind` and `recv` metadata on each edge:

  dotted   target is an absolute dotted name, e.g. "pkg.mod.func"
  member   attribute `path[-1]` reached from a value of type `recv`
  super    attribute `path[-1]` looked up after class `recv` in its MRO
  unknown  method `path[-1]` on a value whose type isn't known
  value    a call to whatever the variable holds

A type reference is `[dotted name, exact]`. It may name a class, or a function
whose return annotation gives the type. `exact` is False when a subclass
instance is possible (annotations, self). `value` is where the called value is
held, see python_flow.
"""

import ast
import builtins
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType
from codebase_doctor.python_flow import FlowRecorder

TypeRef = List  # [dotted name, exact]

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
DECISION_NODES = (
    ast.If, ast.While, ast.For, ast.AsyncFor, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.Assert,
)
BUILTINS = set(dir(builtins))


@dataclass
class Scope:
    name: str
    kind: str  # "module", "class" or "function"
    defs: Set[str] = field(default_factory=set)  # functions and classes defined here
    variables: Set[str] = field(default_factory=set)
    types: Dict[str, TypeRef] = field(default_factory=dict)
    self_arg: Optional[str] = None  # name of the instance/class parameter of a method
    self_is_class: bool = False  # that parameter is the class itself (classmethod)


@dataclass
class Body:
    """What the statements of one module, class or function body bind, from a single walk."""

    defs: Set[str] = field(default_factory=set)
    variables: Set[str] = field(default_factory=set)
    bindings: List[ast.AST] = field(default_factory=list)  # Assign, AnnAssign and With statements, in order
    returned: List[ast.expr] = field(default_factory=list)


class PythonVisitor(FlowRecorder, ast.NodeVisitor):
    def __init__(self, mod_name: str, rel_path: str, source_code: str, tree: Optional[ast.Module] = None):
        self.mod_name = mod_name
        self.rel_path = rel_path
        self.lines = source_code.splitlines()
        self.symbols: List[Symbol] = []
        self.edges: List[DependencyEdge] = []
        self.imports: Dict[str, str] = {}
        self._emitted: Set[Tuple] = set()
        self._init_flows()

        tree = tree if tree is not None else ast.parse(source_code)
        self._decisions = _count_decisions(tree)
        self.has_star_import = False
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self._record_import(node)

        body = _read_body(tree)
        self.scopes = [Scope(mod_name, "module", defs=body.defs)]
        self.scopes[0].types = self._variable_types(body)
        self.symbols.append(
            Symbol(
                name=mod_name.split(".")[-1],
                qualified_name=mod_name,
                symbol_type=SymbolType.MODULE,
                file_path=rel_path,
                line_start=1,
                line_end=max(len(self.lines), 1),
                docstring=ast.get_docstring(tree),
                source_code=source_code,
                language="python",
            )
        )
        # For other files: module-level instances (`db = Database()`), what `import *` gives them,
        # and how values move through this one (filled in while visiting).
        self._edge(
            mod_name, EdgeType.DEFINES, 1,
            attr_types=self.scopes[0].types, exported=_dunder_all(tree), flows=self.flows,
        )

    # ------------------------------------------------------------------ helpers

    @property
    def scope(self) -> Scope:
        return self.scopes[-1]

    def _enclosing_class(self) -> Optional[Scope]:
        return next((s for s in reversed(self.scopes) if s.kind == "class"), None)

    def _edge(self, target: str, edge_type: EdgeType, line: int, **metadata) -> None:
        self.edges.append(DependencyEdge(self.scope.name, target, edge_type, line, {"lang": "python", **metadata}))

    def _absolute(self, dotted: str) -> Optional[str]:
        """Absolute form of a name used in the current scope, or None if it's a local value or builtin."""
        first, _, rest = dotted.partition(".")
        suffix = f".{rest}" if rest else ""
        for i, scope in enumerate(reversed(self.scopes)):
            if scope.kind == "class" and i > 0:
                continue  # class bodies aren't visible from the methods inside them
            if first in scope.defs:
                return f"{scope.name}.{first}{suffix}"
            if scope.kind != "module" and first in scope.variables:
                return None
        if first in self.imports:
            return self.imports[first] + suffix
        if first in BUILTINS and not self.has_star_import:
            return None
        return f"{self.mod_name}.{first}{suffix}"

    # ------------------------------------------------------------------ imports

    def _record_import(self, node: ast.AST) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    self.imports[alias.asname] = alias.name
                else:
                    top = alias.name.split(".")[0]
                    self.imports[top] = top
            return
        module = self._import_base(node)
        for alias in node.names:
            if alias.name == "*":
                self.has_star_import = True
            else:
                self.imports[alias.asname or alias.name] = f"{module}.{alias.name}" if module else alias.name

    def _import_base(self, node: ast.ImportFrom) -> str:
        if not node.level:
            return node.module or ""
        parts = self.mod_name.split(".")
        is_package = self.rel_path.rsplit("/", 1)[-1] == "__init__.py"
        drop = node.level - 1 if is_package else node.level
        base = parts[: len(parts) - drop] if drop else parts
        return ".".join([*base, *([node.module] if node.module else [])])

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._edge(alias.name, EdgeType.IMPORTS, node.lineno, kind="dotted", alias=alias.asname or alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = self._import_base(node)
        for alias in node.names:
            star = alias.name == "*"
            target = module if star or not module else f"{module}.{alias.name}"
            self._edge(
                target or alias.name, EdgeType.IMPORTS, node.lineno,
                kind="dotted", module=module, imported_name=alias.name, alias=alias.asname or alias.name,
            )

    # -------------------------------------------------------------------- types

    def _annotation_type(self, node: Optional[ast.AST]) -> Optional[TypeRef]:
        """X, "X", Optional[X] and X | None all give X. Containers and unions of classes give nothing."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(node, ast.Subscript):
            return self._annotation_type(node.slice) if _dotted(node.value).split(".")[-1] == "Optional" else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            sides = [s for s in (node.left, node.right) if not (isinstance(s, ast.Constant) and s.value is None)]
            return self._annotation_type(sides[0]) if len(sides) == 1 else None
        name = self._absolute(_dotted(node)) if _dotted(node) else None
        return [name, False] if name else None

    def _type_of(self, node: Optional[ast.AST]) -> Optional[TypeRef]:
        if isinstance(node, ast.Await):
            return self._type_of(node.value)
        if isinstance(node, ast.BoolOp):
            return next(filter(None, map(self._type_of, node.values)), None)
        if isinstance(node, ast.IfExp):
            return self._type_of(node.body) or self._type_of(node.orelse)
        if isinstance(node, ast.Name):
            return self._variable_type(node.id)
        if isinstance(node, ast.Call) and _dotted(node.func):
            root = _dotted(node.func).split(".")[0]
            if self._variable_type(root):
                return None
            name = self._absolute(_dotted(node.func))
            return [name, True] if name else None
        return None

    def _variable_type(self, name: str) -> Optional[TypeRef]:
        for i, scope in enumerate(reversed(self.scopes)):
            if scope.kind == "class" and i > 0:
                continue
            if name == scope.self_arg:
                cls = next(s for s in reversed(self.scopes) if s.kind == "class")
                return [cls.name, False]
            if name in scope.types:
                return scope.types[name]
            if name in scope.variables or name in scope.defs:
                return None
        return None

    def _variable_types(self, body: Body, attribute_of: Optional[str] = None) -> Dict[str, TypeRef]:
        """
        Types of variables assigned in `body` (or of `<attribute_of>.x` attributes).
        A name assigned values of different types is left out.
        """
        found: Dict[str, List[TypeRef]] = {}
        for node in body.bindings:
            pairs = []
            if isinstance(node, ast.Assign):
                pairs = [(t, self._type_of(node.value), node.value) for t in node.targets]
            elif isinstance(node, ast.AnnAssign):
                pairs = [(node.target, self._annotation_type(node.annotation) or self._type_of(node.value), node.value)]
            else:
                pairs = [(i.optional_vars, self._type_of(i.context_expr), None) for i in node.items if i.optional_vars]
            for target, type_ref, value in pairs:
                if isinstance(value, ast.Constant) and value.value is None:
                    continue  # `self.x = None` before the real assignment
                if attribute_of is None and isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(type_ref)
                elif (
                    attribute_of and isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name) and target.value.id == attribute_of
                ):
                    found.setdefault(target.attr, []).append(type_ref)
        return {
            name: refs[0] for name, refs in found.items()
            if refs[0] and all(r and r[0] == refs[0][0] for r in refs)
        }

    def _function_scope(self, node: ast.AST, name: str, body: Body, is_method: bool) -> Scope:
        args = node.args
        params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
        decorators = {_dotted(d) for d in node.decorator_list}
        scope = Scope(name, "function", defs=body.defs)
        scope.variables = body.variables | {p.arg for p in params} | {a.arg for a in (args.vararg, args.kwarg) if a}
        if is_method and params and "staticmethod" not in decorators:
            scope.self_arg = params[0].arg
            scope.self_is_class = "classmethod" in decorators or node.name in ("__new__", "__init_subclass__")
        scope.types = {p.arg: t for p in params if (t := self._annotation_type(p.annotation))}
        self.scopes.append(scope)
        for var, ref in self._variable_types(body).items():
            scope.types.setdefault(var, ref)
        self.scopes.pop()
        return scope

    def _inferred_return_type(self, body: Body, scope: Scope) -> Optional[TypeRef]:
        """For unannotated factories: the type returned, if every `return` agrees on it."""
        self.scopes.append(scope)
        refs = [self._type_of(v) for v in body.returned if not (isinstance(v, ast.Constant) and v.value is None)]
        self.scopes.pop()
        return refs[0] if refs and all(r and r[0] == refs[0][0] for r in refs) else None

    # -------------------------------------------------------------- definitions

    def _add_symbol(self, node: ast.AST, kind: SymbolType, name: str, **extra) -> None:
        end = node.end_lineno or node.lineno
        self.symbols.append(
            Symbol(
                name=node.name,
                qualified_name=name,
                symbol_type=kind,
                file_path=self.rel_path,
                line_start=node.lineno,
                line_end=end,
                docstring=ast.get_docstring(node),
                decorators=[d for d in map(_dotted, node.decorator_list) if d],
                complexity=1 + self._decisions.get(id(node), 0),
                source_code="\n".join(self.lines[node.lineno - 1 : end]),
                language="python",
                **extra,
            )
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        name = f"{self.scope.name}.{node.name}"
        self._add_symbol(node, SymbolType.CLASS, name)

        body = _read_body(node)
        scope = Scope(name, "class", defs=body.defs, variables=body.variables)
        self.scopes.append(scope)
        attr_types = self._variable_types(body)
        for child in node.body:
            if isinstance(child, FUNCTIONS):
                method_body = _read_body(child)
                method = self._function_scope(child, f"{name}.{child.name}", method_body, is_method=True)
                if method.self_arg:
                    self.scopes.append(method)
                    for attr, ref in self._variable_types(method_body, attribute_of=method.self_arg).items():
                        if attr_types.setdefault(attr, ref)[0] != ref[0]:
                            attr_types[attr] = ["", False]  # conflicting types: unknown
                    self.scopes.pop()
        self.scopes.pop()
        self._edge(name, EdgeType.DEFINES, node.lineno, attr_types={a: r for a, r in attr_types.items() if r[0]})

        for expr in [*node.decorator_list, *node.keywords]:
            self.visit(expr)
        for base in node.bases:
            dotted = _dotted(base.value if isinstance(base, ast.Subscript) else base)
            target = self._absolute(dotted) if dotted else None
            if target:
                self.edges.append(
                    DependencyEdge(name, target, EdgeType.INHERITS, node.lineno, {"lang": "python", "kind": "dotted"})
                )
        self.scopes.append(scope)
        for child in node.body:
            self.visit(child)
        self.scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: ast.AST) -> None:
        name = f"{self.scope.name}.{node.name}"
        is_method = self.scope.kind == "class"
        filename = self.rel_path.rsplit("/", 1)[-1]
        if node.name.startswith("test_") or filename.startswith("test_") or filename.endswith("_test.py"):
            kind = SymbolType.TEST
        else:
            kind = SymbolType.METHOD if is_method else SymbolType.FUNCTION
        args = node.args
        body = _read_body(node)
        scope = self._function_scope(node, name, body, is_method)
        returns = self._annotation_type(node.returns) or self._inferred_return_type(body, scope)
        self._add_symbol(
            node, kind, name,
            parameters=[a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]],
            return_type=returns[0] if returns else None,
        )
        self._edge(name, EdgeType.DEFINES, node.lineno)
        # Decorators, defaults and annotations are evaluated outside, but belong to this function.
        outer = [*node.decorator_list, *args.defaults, *filter(None, args.kw_defaults)]
        outer += [a.annotation for a in [*args.posonlyargs, *args.args, *args.kwonlyargs] if a.annotation]
        outer += [node.returns] if node.returns else []
        cls = self._enclosing_class() if is_method else None
        defaults = self._defaults(node)
        self._record_decorators(node, name)
        self.scopes.append(Scope(name, "function"))
        for expr in outer:
            self.visit(expr)
        self.scopes[-1] = scope
        self._record_function(node, name, cls and cls.name, defaults)
        for child in node.body:
            self.visit(child)
        self.scopes.pop()

    # --------------------------------------------------------------- references

    def visit_Call(self, node: ast.Call) -> None:
        self._place(node)
        self._reference(node.func, is_call=True)
        for child in [*node.args, *node.keywords]:
            self.visit(child)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._reference(node, is_call=False)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._reference(node, is_call=False)

    def _reference(self, expr: ast.AST, is_call: bool) -> None:
        """Emits an edge for a called or mentioned name such as `f`, `mod.f`, `self.x.m` or `Svc().m`."""
        path: List[str] = []
        base = expr
        while isinstance(base, ast.Attribute):
            path.insert(0, base.attr)
            base = base.value

        if isinstance(base, ast.Name):
            type_ref = self._variable_type(base.id)
            if type_ref and path:
                self._emit("member", expr, is_call, recv=type_ref, path=path)
            elif type_ref and is_call:
                if self.scope.self_is_class and base.id == self.scope.self_arg:
                    self._emit("dotted", expr, is_call, target=type_ref[0])  # cls(...)
                else:
                    self._emit("member", expr, is_call, recv=type_ref, path=["__call__"])
            elif not type_ref:
                target = self._absolute(".".join([base.id, *path]))
                if target:
                    self._emit("dotted", expr, is_call, target=target)
                elif path and is_call:
                    self._emit("unknown", expr, is_call, path=path)
                elif is_call and self._place(expr):
                    self._emit("value", expr, is_call, target=self._place(expr))
            return

        if path and isinstance(base, ast.Call) and _dotted(base.func) == "super":
            cls = self._enclosing_class()
            if cls:
                self._emit("super", expr, is_call, recv=[cls.name, False], path=path)
            return
        type_ref = self._type_of(base)
        if path and type_ref:
            self._emit("member", expr, is_call, recv=type_ref, path=path)
        elif path and is_call:
            self._emit("unknown", expr, is_call, path=path)
        elif is_call and self._place(expr):
            self._emit("value", expr, is_call, target=self._place(expr))  # TABLE[key](...)
        self.visit(base)

    def _emit(self, kind: str, expr: ast.AST, is_call: bool, target: str = "", **metadata) -> None:
        if not target:
            target = ".".join([*(metadata["recv"][:1] if "recv" in metadata else []), *metadata["path"]])
        last = target.rsplit(".", 1)[-1]
        edge_type = EdgeType.REFERENCES
        if is_call:
            edge_type = EdgeType.INSTANTIATES if last[:1].isupper() else EdgeType.CALLS
            place = self._place(expr)
            if place and place != f"@{target}":
                metadata["value"] = place
        key = (self.scope.name, kind, target, is_call, metadata.get("value"))
        if key not in self._emitted:
            self._emitted.add(key)
            self._edge(target, edge_type, expr.lineno, kind=kind, raw_call=_dotted(expr) or last, **metadata)


def _dotted(expr: Optional[ast.AST]) -> str:
    """'a.b.c' for a chain of names, else ''. Calls and subscripts in decorators give the callee."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        base = _dotted(expr.value)
        return f"{base}.{expr.attr}" if base else ""
    return ""


def _read_body(node: ast.AST) -> Body:
    """Walks the statements of a body once, without entering nested functions or classes."""
    out, not_local = Body(), set()

    def bind(target: Optional[ast.AST]) -> None:
        if isinstance(target, ast.Name):
            out.variables.add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for t in target.elts:
                bind(t)
        elif isinstance(target, ast.Starred):
            bind(target.value)

    stack = list(reversed(node.body))
    while stack:
        n = stack.pop()
        if isinstance(n, (*FUNCTIONS, ast.ClassDef)):
            out.defs.add(n.name)
            continue
        if isinstance(n, ast.Assign):
            out.bindings.append(n)
            for t in n.targets:
                bind(t)
        elif isinstance(n, ast.AnnAssign):
            out.bindings.append(n)
            bind(n.target)
        elif isinstance(n, (ast.With, ast.AsyncWith)):
            out.bindings.append(n)
            for item in n.items:
                bind(item.optional_vars)
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.AugAssign)):
            bind(n.target)
        elif isinstance(n, ast.Return) and n.value is not None:
            out.returned.append(n.value)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            not_local.update(n.names)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            out.variables.add(n.name)
        for block in ("finalbody", "orelse", "handlers", "cases", "body"):
            stack.extend(reversed(getattr(n, block, ())))
    out.variables -= not_local
    return out


def _dunder_all(tree: ast.Module) -> Optional[List[str]]:
    """Names listed in __all__, or None if it is absent or built at runtime."""
    names: Optional[List[str]] = None
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            try:
                values = [str(v) for v in ast.literal_eval(node.value)]
            except (ValueError, TypeError):
                return None
            names = [*(names or []), *values] if isinstance(node, ast.AugAssign) else values
    return names


def _count_decisions(tree: ast.AST) -> Dict[int, int]:
    """Decision points in each node's subtree, in one post-order pass."""
    counts: Dict[int, int] = {}
    stack = [(tree, False)]
    while stack:
        node, done = stack.pop()
        if not done:
            stack.append((node, True))
            stack.extend((child, False) for child in ast.iter_child_nodes(node))
            continue
        own = 0
        if isinstance(node, DECISION_NODES):
            own = 1
        elif isinstance(node, ast.BoolOp):
            own = len(node.values) - 1
        counts[id(node)] = own + sum(counts[id(c)] for c in ast.iter_child_nodes(node))
    return counts
