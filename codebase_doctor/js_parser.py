"""
Extracts symbols and dependency edges from JavaScript and TypeScript.

Names imported by relative path are written out as the symbol they stand for:
after `import { load as l } from './db'` in src/api.js, `l()` is a call to
`src.db.load`. That matches how modules are named, so the graph can link it.
"""

import posixpath
from typing import Dict, List, Optional, Tuple

import tree_sitter_javascript
import tree_sitter_typescript
from tree_sitter import Language, Node

from codebase_doctor.models import EdgeType, SymbolType
from codebase_doctor.parser_base import TreeSitterVisitor, line_of, unquote

_JAVASCRIPT = Language(tree_sitter_javascript.language())
_TYPESCRIPT = Language(tree_sitter_typescript.language_typescript())
_TSX = Language(tree_sitter_typescript.language_tsx())

_FUNCTIONS = ("arrow_function", "function_expression", "generator_function")
_SOURCE_SUFFIXES = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte")

# Lower-case names of calls and constructors that say nothing about dependencies between files.
# "function" is what an immediately invoked function expression looks like.
_IGNORED_CALLS = frozenset({
    "function", "super", "assert", "console.log", "console.error", "console.warn", "console.info",
    "setstate", "usestate", "useeffect", "usecallback", "usememo", "useref",
    "map", "filter", "reduce", "foreach", "push", "slice", "splice", "join",
    "split", "replace", "indexof", "includes", "startswith", "endswith",
    "trim", "tolowercase", "touppercase", "then", "catch", "resolve", "reject",
    "array", "date", "error", "object", "promise", "rangeerror", "regexp", "set", "typeerror",
    "url", "weakmap", "weakset",
})


class JSVisitor(TreeSitterVisitor):
    branch_nodes = frozenset({
        "if_statement", "for_statement", "for_in_statement", "while_statement",
        "do_statement", "switch_case", "catch_clause", "ternary_expression",
    })
    logical_operators = frozenset({"&&", "||", "??"})
    dotted_nodes = {"member_expression": ("object", "property", ".")}

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(mod_name, rel_path, source_code)
        is_typescript = rel_path.endswith((".ts", ".tsx"))
        self.language = "typescript" if is_typescript else "javascript"
        if rel_path.endswith((".tsx", ".jsx")):
            self.grammar = _TSX
        else:
            self.grammar = _TYPESCRIPT if is_typescript else _JAVASCRIPT
        # Local name -> (module, name exported there). The exported name is "" for the
        # module itself (`import * as x`) and None for its default export.
        self._imports: Dict[str, Tuple[str, Optional[str]]] = {}
        # Class -> its methods by name, inherited ones included -> qualified name.
        self._methods: Dict[str, Dict[str, str]] = {}
        # Class -> the nearest base class that is defined in another file.
        self._foreign_base: Dict[str, Optional[str]] = {}
        # Class or method scope -> the class that `this` is an instance of.
        self._this: Dict[str, Optional[str]] = {}

    def visit_import_statement(self, node: Node, scope: str) -> None:
        path = node.child_by_field_name("source")
        self._add_import(node, path)
        for clause in node.children:
            for child in clause.children if clause.type == "import_clause" else []:
                if child.type == "identifier":
                    self._bind(self.text(child), path, None)
                elif child.type == "namespace_import":
                    self._bind(self.text(child.named_children[-1]), path, "")
                elif child.type == "named_imports":
                    for item in child.named_children:
                        name = self.field_text(item, "name")
                        self._bind(self.field_text(item, "alias") or name, path, None if name == "default" else name)

    def visit_export_statement(self, node: Node, scope: str) -> None:
        """`export { foo } from 'bar'` is an import too."""
        self._add_import(node, node.child_by_field_name("source"))

    def visit_class_declaration(self, node: Node, scope: str) -> Optional[str]:
        qualified_name = self.define_node(node, self.field_text(node, "name"), SymbolType.CLASS, self.mod_name)
        if qualified_name:
            methods, foreign_base = {}, None
            for name in self._base_classes(node):
                base = self._qualify(name)
                self.add_edge(base or name, EdgeType.INHERITS, line_of(node), source=qualified_name)
                methods.update(self._methods.get(base, {}))
                foreign_base = self._foreign_base.get(base, base)
            for member in self.field_children(node, "body"):
                name = self._member_name(member)
                methods[name] = f"{qualified_name}.{name}"
            self._methods[qualified_name] = methods
            self._foreign_base[qualified_name] = foreign_base
            self._this[qualified_name] = qualified_name
        return qualified_name

    visit_class = visit_class_declaration
    visit_abstract_class_declaration = visit_class_declaration

    def visit_interface_declaration(self, node: Node, scope: str) -> None:
        self.define_node(node, self.field_text(node, "name"), SymbolType.INTERFACE, self.mod_name)

    def visit_method_definition(self, node: Node, scope: str) -> Optional[str]:
        name = self._member_name(node)
        if name == "constructor":
            return None  # Constructing the class runs it, so its calls are the class's own.
        return self._define_function(node, name, SymbolType.METHOD, scope, node)

    def visit_field_definition(self, node: Node, scope: str) -> Optional[str]:
        """`handle = () => ...` in a class body is a method in all but syntax."""
        value = node.child_by_field_name("value")
        if value and value.type in _FUNCTIONS:
            return self._define_function(node, self._member_name(node), SymbolType.METHOD, scope, value)
        return None

    visit_public_field_definition = visit_field_definition

    def visit_function_declaration(self, node: Node, scope: str) -> Optional[str]:
        return self._define_function(node, self.field_text(node, "name"), SymbolType.FUNCTION, scope, node)

    visit_generator_function_declaration = visit_function_declaration

    def visit_variable_declarator(self, node: Node, scope: str) -> Optional[str]:
        """`const f = () => ...` and `const Button = forwardRef(...)` define functions."""
        name = self.field_text(node, "name")
        value = node.child_by_field_name("value")
        if value and value.type in _FUNCTIONS:
            return self._define_function(node, name, SymbolType.FUNCTION, scope, value)
        if value and value.type == "call_expression":
            wrapper = self.call_name(value.child_by_field_name("function"))
            if wrapper == "require":
                self._bind_require(node.child_by_field_name("name"), self._first_argument(value))
            elif "forwardRef" in wrapper or "memo" in wrapper:
                return self.define_node(node, name, SymbolType.FUNCTION, scope)
        return None

    def visit_call_expression(self, node: Node, scope: str) -> None:
        name = self.call_name(node.child_by_field_name("function"))
        if name in ("require", "import"):
            self._add_import(node, self._first_argument(node))
        else:
            self._add_call(node, name, EdgeType.CALLS, scope)

    def visit_new_expression(self, node: Node, scope: str) -> None:
        self._add_call(node, self.call_name(node.child_by_field_name("constructor")), EdgeType.INSTANTIATES, scope)

    def _add_call(self, node: Node, name: str, edge_type: EdgeType, scope: str) -> None:
        if name.startswith("this."):
            target = self._own_method(scope, name[len("this."):])
        else:
            target = self._qualify(name) or (name if name.lower() not in _IGNORED_CALLS else None)
        if target:
            self.add_edge(target, edge_type, line_of(node), source=scope)

    def _own_method(self, scope: str, name: str) -> Optional[str]:
        """The method `this.<name>` refers to, or None if it may be any other kind of property."""
        cls = self._this.get(scope)
        if not cls or "." in name:
            return None
        foreign_base = self._foreign_base[cls]
        return self._methods[cls].get(name) or (f"{foreign_base}.{name}" if foreign_base else None)

    def _qualify(self, name: str) -> Optional[str]:
        """Qualified name of something imported by path, or of a class in this file; else None."""
        local, _, member = name.partition(".")
        if local not in self._imports:
            return f"{self.mod_name}.{name}" if f"{self.mod_name}.{local}" in self._methods else None
        module, exported = self._imports[local]
        if exported is None:
            # Default exports are assumed to be imported under their own name. The members of a
            # lower-case one (`utils.load()`) are taken to be functions of the module.
            exported = "" if member and not local[0].isupper() else local
        return ".".join(part for part in (module, exported, member) if part)

    def _bind(self, local: str, path: Optional[Node], exported: Optional[str]) -> None:
        module = self._module_name(unquote(self.text(path)))
        if module and local:
            self._imports[local] = (module, exported)

    def _bind_require(self, target: Optional[Node], path: Optional[Node]) -> None:
        """`const db = require('./db')` or `const { load, save: s } = require('./db')`."""
        if target and target.type == "object_pattern":
            for item in target.named_children:
                key = item.child_by_field_name("key") or item.child_by_field_name("left") or item
                self._bind(self.text(item.child_by_field_name("value") or key), path, self.text(key))
        else:
            self._bind(self.text(target), path, None)

    def _module_name(self, path: str) -> Optional[str]:
        """The module an import path refers to; None for packages and paths outside the repository."""
        if path.startswith("@/"):
            path = path[2:]  # Alias of some source root: the graph matches the rest as a suffix.
        elif path.startswith("."):
            path = posixpath.normpath(posixpath.join(posixpath.dirname(self.rel_path), path))
        else:
            return None
        stem, suffix = posixpath.splitext(path)
        module = (stem if suffix in _SOURCE_SUFFIXES else path).replace("/", ".")
        return None if module.startswith(".") else module

    def _define_function(
        self, node: Node, name: str, kind: SymbolType, scope: str, function: Node
    ) -> Optional[str]:
        qualified_name = self.define_node(
            node,
            name,
            self.test_or(name, kind),
            scope,
            parameters=self._parameters(function),
            complexity=self.complexity(function),
        )
        if qualified_name and (function.type == "arrow_function" or scope in self._methods):
            self._this[qualified_name] = self._this.get(scope)
        return qualified_name

    def _add_import(self, node: Node, path: Optional[Node]) -> None:
        target = unquote(self.text(path))
        if target:
            self.add_edge(target, EdgeType.IMPORTS, line_of(node), imported_path=target)

    def _first_argument(self, call: Node) -> Optional[Node]:
        arguments = call.child_by_field_name("arguments")
        return arguments.named_children[0] if arguments and arguments.named_children else None

    def _member_name(self, node: Node) -> str:
        return self.field_text(node, "name") or self.field_text(node, "property")

    def _base_classes(self, node: Node) -> List[str]:
        # JavaScript puts the base class directly in class_heritage, TypeScript in an extends_clause.
        heritage = [child for child in node.children if child.type == "class_heritage"]
        clauses = heritage + [c for h in heritage for c in h.children if c.type == "extends_clause"]
        return [
            self.text(child)
            for clause in clauses
            for child in clause.children
            if child.type in ("identifier", "member_expression")
        ]

    def _parameters(self, function: Node) -> List[str]:
        names = []
        for child in self.field_children(function, "parameters"):
            if child.type in ("identifier", "required_parameter", "optional_parameter"):
                names.append(self.text(child).split(":")[0].strip())
            elif child.type == "assignment_pattern":
                names.append(self.field_text(child, "left"))
        return names
