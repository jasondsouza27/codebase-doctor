"""Extracts symbols and dependency edges from C, C++ and Arduino sketches."""

from typing import List, Optional, Tuple

import tree_sitter_cpp
from tree_sitter import Language, Node

from codebase_doctor.models import EdgeType, SymbolType
from codebase_doctor.parser_base import TreeSitterVisitor, line_of, unquote

_NAME_NODES = ("identifier", "field_identifier", "type_identifier")

# Preprocessor macros can make Tree-sitter read a control statement as a function.
_KEYWORDS = frozenset({"if", "while", "for", "switch", "catch", "return", "sizeof"})


class CppVisitor(TreeSitterVisitor):
    grammar = Language(tree_sitter_cpp.language())
    branch_nodes = frozenset({
        "if_statement", "for_statement", "for_range_loop", "while_statement",
        "do_statement", "case_statement", "catch_clause", "conditional_expression",
    })
    dotted_nodes = {
        "field_expression": ("argument", "field", "."),
        "qualified_identifier": ("scope", "name", "::"),
    }

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(mod_name, rel_path, source_code)
        if rel_path.endswith(".ino"):
            self.language = "arduino"
        else:
            self.language = "c" if rel_path.endswith(".c") else "cpp"

    def visit_preproc_include(self, node: Node, scope: str) -> None:
        path = self.field_text(node, "path")
        if path:
            header = unquote(path)
            self.add_edge(header, EdgeType.INCLUDES, line_of(node), header=header, is_local='"' in path)

    def visit_class_specifier(self, node: Node, scope: str) -> Optional[str]:
        name = self.field_text(node, "name")
        if not name or not node.child_by_field_name("body"):
            return None  # A forward declaration, or a use such as `struct Foo x;`.
        kind = SymbolType.STRUCT if node.type == "struct_specifier" else SymbolType.CLASS
        qualified_name = self.define_node(node, name, kind, self.mod_name)
        for clause in node.children:
            if clause.type == "base_class_clause":
                for base in clause.children:
                    if base.type in _NAME_NODES:
                        self.add_edge(self.text(base), EdgeType.INHERITS, line_of(node), source=qualified_name)
        return qualified_name

    visit_struct_specifier = visit_class_specifier

    def visit_function_definition(self, node: Node, scope: str) -> Optional[str]:
        name, class_name, parameters = self._declaration(node.child_by_field_name("declarator"))
        if not name or name in _KEYWORDS:
            return None
        if class_name:
            scope = f"{self.mod_name}.{class_name}"
        kind = SymbolType.FUNCTION if scope == self.mod_name else SymbolType.METHOD
        return self.define_node(
            node,
            name,
            self.test_or(name, kind),
            scope,
            parameters=parameters,
            complexity=self.complexity(node),
        )

    def visit_call_expression(self, node: Node, scope: str) -> None:
        name = self.call_name(node.child_by_field_name("function"))
        if name and name not in _KEYWORDS:
            self.add_edge(name, EdgeType.CALLS, line_of(node), source=scope)

    def _declaration(self, declarator: Optional[Node]) -> Tuple[str, Optional[str], List[str]]:
        """Returns (function name, class it is defined on, parameter names)."""
        # `char* f()` and `T& f()` wrap the function declarator once per * or &.
        while declarator and declarator.type in ("pointer_declarator", "reference_declarator"):
            declarator = declarator.named_children[-1]
        parameters = []
        if declarator and declarator.type == "function_declarator":
            parameters = self._parameters(declarator)
            declarator = declarator.child_by_field_name("declarator")
        name, class_name = self._name(declarator)
        return name, class_name, parameters

    def _name(self, node: Optional[Node]) -> Tuple[str, Optional[str]]:
        """Returns (name, class qualifier or None) for a declarator."""
        if node and node.type == "qualified_identifier":
            return self.field_text(node, "name"), self.field_text(node, "scope") or None
        if node and node.type not in _NAME_NODES:
            for child in node.children:
                if child.type in _NAME_NODES or child.type == "qualified_identifier":
                    return self._name(child)
        return self.text(node).split("(")[0].strip(), None

    def _parameters(self, function: Node) -> List[str]:
        """Parameter names, or the type of a parameter that has no name."""
        names = []
        for child in self.field_children(function, "parameters"):
            if child.type == "parameter_declaration":
                name = self._name(child.child_by_field_name("declarator"))[0]
                names.append(name.strip("*& ") or self.field_text(child, "type"))
        return names
