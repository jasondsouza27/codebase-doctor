"""
Follows functions, classes and objects through variables.

`HANDLERS[kind](event)`, `self.callback(x)` or `client.send()` on an untyped
parameter don't name what they call. FlowRecorder notes, per file, where values
are assigned, passed, returned and stored. ValueFlow combines those notes for
the whole repository and works out which values can reach each variable, so the
linker can say what such a call may run.

It ignores the order of statements and which call a value came through, and it
treats a container as one variable holding all its elements. That loses
precision, but never needs to run the code. A variable reached by more than
MAX_VALUES values says nothing, so it and what it flows into count as unknown.

Places that hold values are strings:
  pkg.mod.f:x      variable or parameter x of f (`f:return` is what f returns)
  pkg.mod.C:x      attribute x of class C, or of its instances
  @pkg.mod.x       a dotted name, resolved by the linker
  <place>>x        attribute x of whatever <place> holds
  pkg.mod%3        the value of an expression
"""

import ast
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

from codebase_doctor.models import SymbolType

MAX_VALUES = 60
READS = {"get", "pop", "values", "items", "copy", "setdefault", "popleft", "union", "popitem"}  # give back elements
WRITES = {"append", "add", "insert", "extend", "update", "setdefault", "appendleft"}  # put arguments in
PASS_THROUGH = {"list", "tuple", "set", "frozenset", "dict", "sorted", "reversed", "iter", "next", "enumerate", "zip"}
TRANSPARENT_DECORATORS = {"property", "staticmethod", "classmethod", "abstractmethod", "overload", "wraps"}

# (kind, name, class a bound method was reached through). Kinds: "function", "bound", "class",
# "instance" of exactly that class, "self" for an instance of that class or a subclass.
Value = Tuple[str, str, Optional[str]]


class FlowRecorder:
    """The part of PythonVisitor that records `self.flows`. Every entry is a list, so it can be saved as JSON."""

    def _init_flows(self) -> None:
        self.flows: List[list] = []
        self._places: Dict[int, Optional[str]] = {}
        self._n_places = 0

    def _new_place(self) -> str:
        self._n_places += 1
        return f"{self.mod_name}%{self._n_places}"

    def _copy(self, target: Optional[str], *sources: Optional[str]) -> None:
        self.flows.extend(["copy", target, s] for s in sources if s and target and s != target)

    def _union(self, exprs) -> Optional[str]:
        places = [p for p in map(self._place, exprs) if p]
        if len(places) <= 1:
            return places[0] if places else None
        result = self._new_place()
        self._copy(result, *places)
        return result

    def _place(self, expr: Optional[ast.AST]) -> Optional[str]:
        """Where the value of an expression is held. None if it can't hold anything callable."""
        if expr is None:
            return None
        if id(expr) not in self._places:
            self._places[id(expr)] = None
            self._places[id(expr)] = self._find_place(expr)
        return self._places[id(expr)]

    def _find_place(self, expr: ast.AST) -> Optional[str]:
        if isinstance(expr, ast.Name):
            return self._name_place(expr.id)
        if isinstance(expr, ast.Attribute):
            base = self._place(expr.value)
            if base is None:
                return None
            return f"{base}.{expr.attr}" if base.startswith("@") else self._attribute(base, expr.attr)
        if isinstance(expr, (ast.Subscript, ast.Await, ast.Starred)):
            return self._place(expr.value)
        if isinstance(expr, ast.Call):
            return self._call_place(expr)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return self._union(expr.elts)
        if isinstance(expr, ast.Dict):
            return self._union(expr.values)
        if isinstance(expr, ast.BoolOp):
            return self._union(expr.values)
        if isinstance(expr, ast.IfExp):
            return self._union([expr.body, expr.orelse])
        if isinstance(expr, ast.NamedExpr):
            self._bind(expr.target, self._place(expr.value))
            return self._place(expr.value)
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            self._bind_generators(expr)
            return self._place(expr.value if isinstance(expr, ast.DictComp) else expr.elt)
        return None

    def _name_place(self, name: str) -> Optional[str]:
        for i, scope in enumerate(reversed(self.scopes)):
            if scope.kind == "module" or (scope.kind == "class" and i > 0):
                continue
            if name in scope.defs:
                break
            if name in scope.variables:
                return f"{scope.name}:{name}"
        dotted = self._absolute(name)
        return f"@{dotted}" if dotted else None

    def _attribute(self, base: str, attr: str) -> str:
        self.flows.append(["load", base, attr])
        return f"{base}>{attr}"

    def _call_place(self, call: ast.Call) -> Optional[str]:
        func, result = call.func, self._new_place()
        if isinstance(func, ast.Name) and self._name_place(func.id) is None:
            if func.id in PASS_THROUGH:
                return self._union(call.args)
            if func.id in ("map", "filter") and len(call.args) > 1:
                items = [[i, p] for i, p in enumerate(map(self._place, call.args[1:])) if p]
                callee = self._place(call.args[0])
                if callee:
                    self.flows.append(["call", result, callee, items])
                return result if func.id == "map" and callee else self._place(call.args[1])
            if func.id == "getattr" and len(call.args) > 1 and isinstance(call.args[1], ast.Constant):
                base = self._place(call.args[0])
                return self._attribute(base, str(call.args[1].value)) if base and base[0] != "@" else None
            return None
        callee = self._place(func)
        if callee in ("@functools.partial", "@functools.reduce"):
            return self._place(call.args[0]) if call.args else None
        args = [[i, self._place(a)] for i, a in enumerate(call.args) if not isinstance(a, ast.Starred)]
        args += [[k.arg, self._place(k.value)] for k in call.keywords if k.arg]
        args = [a for a in args if a[1]]
        if isinstance(func, ast.Attribute):
            base = self._place(func.value)
            if func.attr in WRITES:
                self._copy(base, *(p for _, p in args))
            if func.attr in READS:
                self._copy(result, base)
        if callee:
            self.flows.append(["call", result, callee, args])
        return result if callee else None

    # ----------------------------------------------------------------- bindings

    def _bind(self, target: Optional[ast.AST], place: Optional[str], value: Optional[ast.AST] = None) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            same = isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts)
            for i, t in enumerate(target.elts):
                self._bind(t, self._place(value.elts[i]) if same else place, value.elts[i] if same else None)
        elif place is None or target is None:
            return
        elif isinstance(target, ast.Attribute):
            base = self._place(target.value)
            if base:
                self.flows.append(["store", base, target.attr, place])
        else:
            self._copy(self._place(target), place)  # a name, or an element of a container

    def _bind_generators(self, comp: ast.AST) -> None:
        for generator in comp.generators:
            if id(generator) not in self._places:
                self._places[id(generator)] = None
                for name in ast.walk(generator.target):
                    if isinstance(name, ast.Name) and self.scope.kind != "module":
                        self.scope.variables.add(name.id)
                self._bind(generator.target, self._place(generator.iter))

    def _record_function(self, node: ast.AST, name: str, cls: Optional[str], defaults: Dict[str, Optional[str]]) -> None:
        """Called with the function's own scope on top."""
        args, scope = node.args, self.scope
        if scope.self_arg and cls:
            self.flows.append(["self", f"{name}:{scope.self_arg}", cls, scope.self_is_class])
        for param, place in defaults.items():
            self._copy(f"{name}:{param}", place)
        for var, ref in scope.types.items():
            if not ref[1]:
                self.flows.append(["type", f"{name}:{var}", ref[0]])
        if args.vararg or args.kwarg:
            n_positional = len(args.posonlyargs) + len(args.args)
            self.flows.append(["varargs", name, n_positional, args.vararg and args.vararg.arg, args.kwarg and args.kwarg.arg])

    def _defaults(self, node: ast.AST) -> Dict[str, Optional[str]]:
        args = node.args
        positional = [*args.posonlyargs, *args.args]
        pairs = [*zip(positional[len(positional) - len(args.defaults):], args.defaults), *zip(args.kwonlyargs, args.kw_defaults)]
        return {param.arg: self._place(default) for param, default in pairs if default is not None}

    def _record_decorators(self, node: ast.AST, name: str) -> None:
        """`@register` passes the function to register."""
        for decorator in node.decorator_list:
            place = self._place(decorator)
            if place and place.rsplit(".", 1)[-1].lstrip("@") not in TRANSPARENT_DECORATORS:
                self.flows.append(["call", self._new_place(), place, [[0, f"@{name}"]]])

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._bind(target, self._place(node.value), node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._bind(node.target, self._place(node.value))
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._bind(node.target, self._place(node.value))
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._place(node)
        self.generic_visit(node)

    def _visit_loop(self, node: ast.AST) -> None:
        self._bind(node.target, self._place(node.iter))
        self.generic_visit(node)

    visit_For = visit_AsyncFor = _visit_loop

    def _visit_with(self, node: ast.AST) -> None:
        for item in node.items:
            self._bind(item.optional_vars, self._place(item.context_expr))
        self.generic_visit(node)

    visit_With = visit_AsyncWith = _visit_with

    def _visit_result(self, node: ast.AST) -> None:
        if self.scope.kind == "function":
            self._copy(f"{self.scope.name}:return", self._place(node.value))
        self.generic_visit(node)

    visit_Return = visit_Yield = visit_YieldFrom = _visit_result

    def _visit_comprehension(self, node: ast.AST) -> None:
        self._bind_generators(node)
        self.generic_visit(node)

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _visit_comprehension


class ValueFlow:
    """Solves the recorded flows of all files. `linker` resolves names and class hierarchies."""

    def __init__(self, linker, flows: Dict[str, List[list]]):
        self.linker = linker
        self.values: Dict[str, Set[Value]] = defaultdict(set)
        self.successors: Dict[str, Set[str]] = defaultdict(set)
        self.saturated: Set[str] = set()
        self.varargs: Dict[str, list] = {}
        self._uses: Dict[str, List[list]] = defaultdict(list)  # place -> flows to apply to each value reaching it
        self._names: Dict[str, str] = {}
        self._work: List[Tuple[str, Value]] = []
        self._used: Set[Tuple] = set()

        for entries in flows.values():
            for entry in entries:
                if entry[0] == "varargs":
                    self.varargs[entry[1]] = entry[2:]
        for entries in flows.values():
            for entry in entries:
                self._add_flow(entry)
        while self._work:
            self._apply(*self._work.pop())

    def reaching(self, place: str) -> Set[Value]:
        place = self._names.get(place, place)
        return set() if place in self.saturated else self.values.get(place, set())

    def callees(self, place: str) -> List[str]:
        """Functions and classes that calling the value in `place` can run."""
        found = set()
        for kind, name, _ in self.reaching(place):
            if kind in ("instance", "self"):
                name = self.linker.lookup(name, "__call__")
            if name:
                found.add(name)
        return sorted(found)

    # ------------------------------------------------------------------ solving

    def _add_flow(self, entry: list) -> None:
        kind = entry[0]
        if kind == "copy":
            self._connect(self._resolve(entry[2]), self._resolve(entry[1], for_writing=True))
        elif kind == "self":
            self._add(entry[1], ("class" if entry[3] else "self", entry[2], None))
        elif kind == "type":
            cls = self.linker.resolve(entry[2])
            if cls and self.linker.is_class(cls):
                self._add(entry[1], ("self", cls, None))
        elif kind == "load":
            self._use(self._resolve(entry[1]), ["load", f"{entry[1]}>{entry[2]}", entry[2]])
        elif kind == "store":
            self._use(self._resolve(entry[1]), ["store", entry[2], self._resolve(entry[3])])
        elif kind == "call":
            args = [[key, self._resolve(place)] for key, place in entry[3]]
            self._use(self._resolve(entry[2]), ["call", entry[1], args])

    def _use(self, place: str, use: list) -> None:
        self._uses[place].append(use)
        for value in list(self.values.get(place, ())):
            self._apply_use(use, value)

    def _add(self, place: str, value: Value) -> None:
        if place in self.saturated or value in self.values[place]:
            return
        self.values[place].add(value)
        if len(self.values[place]) > MAX_VALUES:
            self._saturate(place)
        else:
            self._work.append((place, value))

    def _saturate(self, place: str) -> None:
        """Gives up on a place and on everything it flows into, whose values would be an arbitrary part."""
        stack = [place]
        while stack:
            p = stack.pop()
            if p not in self.saturated:
                self.saturated.add(p)
                self.values[p] = set()
                stack.extend(self.successors.get(p, ()))

    def _connect(self, source: str, target: str) -> None:
        if source != target and target not in self.successors[source]:
            self.successors[source].add(target)
            if source in self.saturated:
                self._saturate(target)
            for value in list(self.values.get(source, ())):
                self._add(target, value)

    def _apply(self, place: str, value: Value) -> None:
        for target in list(self.successors.get(place, ())):
            self._add(target, value)
        for use in list(self._uses.get(place, ())):
            self._apply_use(use, value)

    def _apply_use(self, use: list, value: Value) -> None:
        key = (id(use), value)
        if key in self._used:
            return
        self._used.add(key)
        kind, name, receiver = value
        if use[0] == "load":
            self._load(value, use[2], use[1])
        elif use[0] == "store" and kind in ("instance", "self", "class"):
            self._connect(use[2], f"{name}:{use[1]}")
        elif use[0] == "call":
            _, result, args = use
            if kind == "class":
                self._add(result, ("instance", name, None))
                init = self.linker.lookup(name, "__init__")
                if init:
                    self._pass(init, args, None, 1)
            elif kind in ("instance", "self"):
                call = self.linker.lookup(name, "__call__")
                if call:
                    self._pass(call, args, result, 1)
            else:
                self._pass(name, args, result, 1 if kind == "bound" else 0, receiver)

    def _pass(self, function: str, args: List[list], result: Optional[str], skip: int, receiver: Optional[str] = None) -> None:
        """Arguments flow into parameters, and what the function returns flows into `result`."""
        parameters = self.linker.symbols[function].parameters
        n_positional, vararg, kwarg = self.varargs.get(function, (len(parameters), None, None))
        for key, place in args:
            if isinstance(key, int):
                index = key + skip
                name = parameters[index] if index < min(n_positional, len(parameters)) else vararg
            else:
                name = key if key in parameters else kwarg
            if name:
                self._connect(place, f"{function}:{name}")
        if receiver and parameters:
            self._add(f"{function}:{parameters[0]}", ("instance", receiver, None))
        if result:
            self._connect(f"{function}:return", result)

    def _load(self, value: Value, attr: str, target: str) -> None:
        kind, cls, _ = value
        if kind not in ("instance", "self", "class"):
            return
        found = [self.linker.lookup(cls, attr)]
        holders = list(self.linker.mro(cls))
        if kind == "self":
            found += self.linker.overrides(cls, attr)
            holders += self.linker.all_subclasses(cls)
        for name in filter(None, found):
            symbol = self.linker.symbols[name]
            decorators = {d.rsplit(".", 1)[-1] for d in symbol.decorators}
            if symbol.symbol_type == SymbolType.CLASS:
                self._add(target, ("class", name, None))
            elif decorators & {"property", "cached_property"} and kind != "class":
                self._connect(f"{name}:return", target)
            elif "staticmethod" in decorators or (kind == "class" and "classmethod" not in decorators):
                self._add(target, ("function", name, None))
            else:
                self._add(target, ("bound", name, cls if kind == "instance" else None))
        for holder in holders:
            self._connect(f"{holder}:{attr}", target)

    # -------------------------------------------------------------------- names

    def _resolve(self, place: str, for_writing: bool = False) -> str:
        """Turns `@dotted` into the variable it means, seeding it with the function or class of that name."""
        if not place.startswith("@"):
            return place
        if place in self._names:
            return self._names[place]
        dotted = place[1:]
        self._names[place] = place  # guards against cycles
        symbol = None if for_writing else self.linker.resolve(dotted)
        variable = self.linker.variable(dotted)
        if variable is None and not symbol and "." in dotted:
            # `module.instance.attribute`
            owner, _, attr = dotted.rpartition(".")
            base = self._resolve(f"@{owner}")
            variable = f"{base}>{attr}"
            self._names[place] = variable
            self._use(base, ["load", variable, attr])
        if symbol and self.linker.symbols[symbol].symbol_type != SymbolType.MODULE:
            kind = "class" if self.linker.is_class(symbol) else "function"
            self._add(place, (kind, symbol, None))
            if variable:
                self._connect(variable, place)
            return place
        if for_writing:
            del self._names[place]  # a later read must still find the symbol
            return variable or place
        self._names[place] = variable or place
        return self._names[place]
