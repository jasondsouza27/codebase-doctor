"""
Python AST Parser
Extracts symbols, all Python parameter kinds, imports, inheritance, class/local
instantiation resolutions, and non-trivial calls from Python source files.
"""

import ast
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType

_PYTHON_BUILTINS: FrozenSet[str] = frozenset(
    {
        "abs",
        "all",
        "any",
        "ascii",
        "bin",
        "bool",
        "breakpoint",
        "bytearray",
        "bytes",
        "callable",
        "chr",
        "classmethod",
        "compile",
        "complex",
        "delattr",
        "dict",
        "dir",
        "divmod",
        "enumerate",
        "eval",
        "exec",
        "filter",
        "float",
        "format",
        "frozenset",
        "getattr",
        "globals",
        "hasattr",
        "hash",
        "help",
        "hex",
        "id",
        "input",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "list",
        "locals",
        "map",
        "max",
        "memoryview",
        "min",
        "next",
        "object",
        "oct",
        "open",
        "ord",
        "pow",
        "print",
        "property",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "setattr",
        "slice",
        "sorted",
        "staticmethod",
        "str",
        "sum",
        "super",
        "tuple",
        "type",
        "vars",
        "zip",
        "BaseException",
        "Exception",
        "ArithmeticError",
        "AssertionError",
        "AttributeError",
        "EOFError",
        "FileExistsError",
        "FileNotFoundError",
        "FloatingPointError",
        "GeneratorExit",
        "ImportError",
        "IndexError",
        "KeyError",
        "KeyboardInterrupt",
        "LookupError",
        "MemoryError",
        "ModuleNotFoundError",
        "NameError",
        "NotImplementedError",
        "OSError",
        "OverflowError",
        "PermissionError",
        "RecursionError",
        "ReferenceError",
        "RuntimeError",
        "StopAsyncIteration",
        "StopIteration",
        "SyntaxError",
        "SystemError",
        "SystemExit",
        "TimeoutError",
        "TypeError",
        "UnboundLocalError",
        "UnicodeDecodeError",
        "UnicodeEncodeError",
        "UnicodeError",
        "ValueError",
        "ZeroDivisionError",
    }
)

_TYPING_CONSTRUCTS: FrozenSet[str] = frozenset(
    {
        "Any",
        "Callable",
        "ClassVar",
        "Dict",
        "Final",
        "FrozenSet",
        "Generator",
        "Generic",
        "Iterable",
        "Iterator",
        "List",
        "Literal",
        "Mapping",
        "Optional",
        "Sequence",
        "Set",
        "Tuple",
        "Type",
        "Union",
    }
)


def parse_python_source(
    file_path: Path, rel_path: str, mod_name: str, source_code: str
) -> Tuple[List[Symbol], List[DependencyEdge]]:
    """Parses a Python source file in a single AST pass."""
    try:
        tree = ast.parse(source_code, filename=str(file_path))
    except SyntaxError as exc:
        mod_symbol = Symbol(
            name=mod_name.split(".")[-1],
            qualified_name=mod_name,
            symbol_type=SymbolType.MODULE,
            file_path=rel_path,
            line_start=1,
            line_end=max(len(source_code.splitlines()), 1),
            docstring=f"SyntaxError during parse: {exc}",
            source_code=source_code,
            language="python",
        )
        return [mod_symbol], []

    mod_doc = ast.get_docstring(tree) if source_code.strip() else None
    visitor = _ASTVisitor(
        mod_name=mod_name,
        rel_path=rel_path,
        source_code=source_code,
        tree=tree,
        mod_doc=mod_doc,
    )
    visitor.visit(tree)
    return visitor.symbols, visitor.edges


class _ASTVisitor(ast.NodeVisitor):
    """Internal AST visitor that walks a Python file AST to extract symbols and edges."""

    def __init__(
        self,
        mod_name: str,
        rel_path: str,
        source_code: str,
        tree: Optional[ast.AST] = None,
        mod_doc: Optional[str] = None,
    ):
        self.mod_name = mod_name
        self.rel_path = rel_path
        self.source_code = source_code
        self.lines = source_code.splitlines()

        self.symbols: List[Symbol] = []
        self.edges: List[DependencyEdge] = []

        self.scope_stack: List[str] = [mod_name]
        self.current_class: Optional[str] = None
        self.imports: Dict[str, str] = {}
        self._var_types_stack: List[Dict[str, str]] = [{}]
        self._class_attr_types: Dict[str, Dict[str, str]] = {}

        if mod_doc is None and tree is None and source_code.strip():
            mod_doc = ast.get_docstring(ast.parse(source_code))
        elif mod_doc is None and tree is not None and source_code.strip():
            mod_doc = ast.get_docstring(tree)

        self.symbols.append(
            Symbol(
                name=mod_name.split(".")[-1],
                qualified_name=mod_name,
                symbol_type=SymbolType.MODULE,
                file_path=rel_path,
                line_start=1,
                line_end=max(len(self.lines), 1),
                docstring=mod_doc,
                source_code=source_code,
                language="python",
            )
        )

    def _resolve_with_imports(self, name: str) -> str:
        if not name:
            return ""
        root_id = name.split(".")[0]
        if root_id in self.imports:
            return self.imports[root_id] + name[len(root_id) :]
        return name

    def _infer_type_from_expr(
        self, value: Optional[ast.AST], annotation: Optional[ast.AST] = None
    ) -> Optional[str]:
        if isinstance(value, ast.Call):
            call_name = self._resolve_expr_name(value.func)
            if call_name and call_name not in _PYTHON_BUILTINS:
                last_part = call_name.split(".")[-1]
                if last_part and last_part[0].isupper():
                    return self._resolve_with_imports(call_name)

        if annotation is not None:
            ann_name = self._resolve_expr_name(annotation)
            if ann_name and "[" not in ann_name:
                last_part = ann_name.split(".")[-1]
                if (
                    last_part
                    and last_part[0].isupper()
                    and last_part not in _TYPING_CONSTRUCTS
                    and ann_name not in _PYTHON_BUILTINS
                ):
                    return self._resolve_with_imports(ann_name)
        return None

    def _record_target_type(
        self, target: ast.AST, inferred_type: str, class_qual: Optional[str] = None
    ) -> None:
        if isinstance(target, ast.Name):
            self._var_types_stack[-1][target.id] = inferred_type
        elif (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
        ):
            owner_cls = class_qual or self.current_class
            if owner_cls:
                self._class_attr_types.setdefault(owner_cls, {})[target.attr] = inferred_type

    def _precollect_class_attrs(self, class_node: ast.ClassDef, qualified_name: str) -> None:
        """Collects self.<attr> and annotated class attributes before visiting methods."""
        for stmt in class_node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                inferred = self._infer_type_from_expr(stmt.value, stmt.annotation)
                if inferred:
                    self._class_attr_types.setdefault(qualified_name, {})[stmt.target.id] = inferred
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                stack: List[ast.AST] = list(stmt.body)
                while stack:
                    node = stack.pop()
                    if isinstance(node, ast.ClassDef):
                        continue
                    if isinstance(node, ast.Assign):
                        inferred = self._infer_type_from_expr(node.value)
                        if inferred:
                            for tgt in node.targets:
                                if (
                                    isinstance(tgt, ast.Attribute)
                                    and isinstance(tgt.value, ast.Name)
                                    and tgt.value.id == "self"
                                ):
                                    self._class_attr_types.setdefault(qualified_name, {})[tgt.attr] = inferred
                    elif isinstance(node, ast.AnnAssign):
                        inferred = self._infer_type_from_expr(node.value, node.annotation)
                        if (
                            inferred
                            and isinstance(node.target, ast.Attribute)
                            and isinstance(node.target.value, ast.Name)
                            and node.target.value.id == "self"
                        ):
                            self._class_attr_types.setdefault(qualified_name, {})[node.target.attr] = inferred
                    stack.extend(ast.iter_child_nodes(node))

    def _extract_parameters(self, args: ast.arguments) -> List[str]:
        params: List[str] = []
        for arg in getattr(args, "posonlyargs", []):
            params.append(arg.arg)
        for arg in args.args:
            params.append(arg.arg)
        if args.vararg:
            params.append(f"*{args.vararg.arg}")
        for arg in getattr(args, "kwonlyargs", []):
            params.append(arg.arg)
        if args.kwarg:
            params.append(f"**{args.kwarg.arg}")
        return params

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            alias_name = alias.asname or alias.name
            self.imports[alias_name] = alias.name
            self.edges.append(
                DependencyEdge(
                    source=self.scope_stack[-1],
                    target=alias.name,
                    edge_type=EdgeType.IMPORTS,
                    line_number=node.lineno,
                    metadata={"alias": alias_name},
                )
            )
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        module = node.module or ""
        if node.level and node.level > 0:
            mod_parts = self.mod_name.split(".")
            base_parts = mod_parts[: -node.level] if len(mod_parts) >= node.level else []
            if module:
                module = ".".join(base_parts + [module]) if base_parts else module
            else:
                module = ".".join(base_parts)

        for alias in node.names:
            alias_name = alias.asname or alias.name
            full_target = f"{module}.{alias.name}" if module else alias.name
            self.imports[alias_name] = full_target
            self.edges.append(
                DependencyEdge(
                    source=self.scope_stack[-1],
                    target=full_target,
                    edge_type=EdgeType.IMPORTS,
                    line_number=node.lineno,
                    metadata={"imported_name": alias.name, "alias": alias_name, "module": module},
                )
            )
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef):
        class_name = node.name
        qualified_name = f"{self.scope_stack[-1]}.{class_name}"

        for base in node.bases:
            base_name = self._resolve_expr_name(base)
            if base_name:
                resolved_base = self.imports.get(base_name, base_name)
                self.edges.append(
                    DependencyEdge(
                        source=qualified_name,
                        target=resolved_base,
                        edge_type=EdgeType.INHERITS,
                        line_number=node.lineno,
                    )
                )

        decorators = [self._resolve_expr_name(d) for d in node.decorator_list if self._resolve_expr_name(d)]
        end_lineno = getattr(node, "end_lineno", node.lineno)
        src_snippet = "\n".join(self.lines[node.lineno - 1 : end_lineno])

        cls_symbol = Symbol(
            name=class_name,
            qualified_name=qualified_name,
            symbol_type=SymbolType.CLASS,
            file_path=self.rel_path,
            line_start=node.lineno,
            line_end=end_lineno,
            docstring=ast.get_docstring(node),
            decorators=decorators,
            complexity=self._calc_complexity(node),
            source_code=src_snippet,
            language="python",
        )
        self.symbols.append(cls_symbol)

        self.edges.append(
            DependencyEdge(
                source=self.scope_stack[-1],
                target=qualified_name,
                edge_type=EdgeType.DEFINES,
                line_number=node.lineno,
            )
        )

        prev_class = self.current_class
        self.current_class = qualified_name
        self.scope_stack.append(qualified_name)
        self._var_types_stack.append({})
        self._precollect_class_attrs(node, qualified_name)

        self.generic_visit(node)

        self._var_types_stack.pop()
        self.scope_stack.pop()
        self.current_class = prev_class

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._handle_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._handle_function(node)

    def _handle_function(self, node: ast.AST):
        fn_name = node.name
        is_method = self.current_class is not None
        parent_scope = self.scope_stack[-1]
        qualified_name = f"{parent_scope}.{fn_name}"
        is_test = fn_name.startswith("test_") or "test" in self.rel_path.lower()

        params = self._extract_parameters(node.args)
        ret_type = None
        if getattr(node, "returns", None):
            ret_type = self._resolve_expr_name(node.returns)

        decorators = [self._resolve_expr_name(d) for d in node.decorator_list if self._resolve_expr_name(d)]
        end_lineno = getattr(node, "end_lineno", node.lineno)
        src_snippet = "\n".join(self.lines[node.lineno - 1 : end_lineno])

        fn_type = SymbolType.TEST if is_test else (SymbolType.METHOD if is_method else SymbolType.FUNCTION)

        fn_symbol = Symbol(
            name=fn_name,
            qualified_name=qualified_name,
            symbol_type=fn_type,
            file_path=self.rel_path,
            line_start=node.lineno,
            line_end=end_lineno,
            docstring=ast.get_docstring(node),
            parameters=params,
            return_type=ret_type,
            decorators=decorators,
            complexity=self._calc_complexity(node),
            source_code=src_snippet,
            language="python",
        )
        self.symbols.append(fn_symbol)

        self.edges.append(
            DependencyEdge(
                source=parent_scope,
                target=qualified_name,
                edge_type=EdgeType.DEFINES,
                line_number=node.lineno,
            )
        )

        self.scope_stack.append(qualified_name)
        scope_vars: Dict[str, str] = {}
        all_args = (
            list(getattr(node.args, "posonlyargs", []))
            + list(node.args.args)
            + list(getattr(node.args, "kwonlyargs", []))
        )
        for arg in all_args:
            if getattr(arg, "annotation", None):
                inferred = self._infer_type_from_expr(None, arg.annotation)
                if inferred:
                    scope_vars[arg.arg] = inferred
        self._var_types_stack.append(scope_vars)

        self.generic_visit(node)

        self._var_types_stack.pop()
        self.scope_stack.pop()

    def visit_Assign(self, node: ast.Assign):
        inferred = self._infer_type_from_expr(node.value)
        if inferred:
            for tgt in node.targets:
                self._record_target_type(tgt, inferred)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign):
        inferred = self._infer_type_from_expr(node.value, node.annotation)
        if inferred:
            self._record_target_type(node.target, inferred)
        self.generic_visit(node)

    def _resolve_call_target(self, call_name: str) -> str:
        """Resolves self.<attr>.method(), var.method(), or imported calls."""
        if call_name.startswith("self.") and self.current_class:
            rest = call_name[5:]
            attr_name = rest.split(".")[0]
            cls_type = self._class_attr_types.get(self.current_class, {}).get(attr_name)
            if cls_type:
                return cls_type + rest[len(attr_name) :]

        root_id = call_name.split(".")[0]
        for scope_vars in reversed(self._var_types_stack):
            if root_id in scope_vars:
                return scope_vars[root_id] + call_name[len(root_id) :]

        return self._resolve_with_imports(call_name)

    def visit_Call(self, node: ast.Call):
        call_name = self._resolve_expr_name(node.func)
        if call_name and (call_name[0].isalpha() or call_name[0] == "_"):
            if call_name in _PYTHON_BUILTINS:
                self.generic_visit(node)
                return

            resolved_call = self._resolve_call_target(call_name)
            if resolved_call in _PYTHON_BUILTINS:
                self.generic_visit(node)
                return

            last_segment = resolved_call.split(".")[-1]
            edge_type = (
                EdgeType.INSTANTIATES
                if last_segment and last_segment[0].isupper()
                else EdgeType.CALLS
            )

            self.edges.append(
                DependencyEdge(
                    source=self.scope_stack[-1],
                    target=resolved_call,
                    edge_type=edge_type,
                    line_number=node.lineno,
                    metadata={"raw_call": call_name},
                )
            )

        self.generic_visit(node)

    def _resolve_expr_name(self, expr: ast.AST) -> str:
        if expr is None:
            return ""
        if isinstance(expr, ast.Name):
            return expr.id
        if isinstance(expr, ast.Attribute):
            val = self._resolve_expr_name(expr.value)
            return f"{val}.{expr.attr}" if val else expr.attr
        if isinstance(expr, ast.Constant):
            return str(expr.value)
        if isinstance(expr, ast.Call):
            return self._resolve_expr_name(expr.func)
        if isinstance(expr, ast.Subscript):
            val = self._resolve_expr_name(expr.value)
            slice_name = self._resolve_expr_name(expr.slice)
            return f"{val}[{slice_name}]" if slice_name else val
        return ""

    def _calc_complexity(self, node: ast.AST) -> int:
        complexity = 1
        for child in ast.walk(node):
            if isinstance(
                child,
                (
                    ast.If,
                    ast.While,
                    ast.For,
                    ast.AsyncFor,
                    ast.ExceptHandler,
                    ast.With,
                    ast.AsyncWith,
                    ast.Assert,
                ),
            ):
                complexity += 1
            elif isinstance(child, ast.BoolOp):
                complexity += len(child.values) - 1
        return complexity
