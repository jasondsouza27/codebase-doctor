"""Extracts symbols and dependency edges from Go."""

from typing import List, Optional

import tree_sitter_go
from tree_sitter import Language, Node

from codebase_doctor.models import EdgeType, SymbolType
from codebase_doctor.parser_base import TreeSitterVisitor, line_of, unquote

_BUILTIN_CALLS = frozenset({"panic", "recover", "make", "new", "len", "cap", "append"})
_TYPE_KINDS = {"interface_type": SymbolType.INTERFACE, "struct_type": SymbolType.STRUCT}


class GoVisitor(TreeSitterVisitor):
    language = "go"
    test_prefix = "Test"
    grammar = Language(tree_sitter_go.language())
    branch_nodes = frozenset({
        "if_statement", "for_statement", "expression_case", "type_case", "communication_case",
    })
    dotted_nodes = {"selector_expression": ("operand", "field", ".")}

    def visit_import_spec(self, node: Node, scope: str) -> None:
        self.add_edge(unquote(self.field_text(node, "path")), EdgeType.IMPORTS, line_of(node))

    def visit_type_spec(self, node: Node, scope: str) -> None:
        definition = node.child_by_field_name("type")
        kind = _TYPE_KINDS.get(definition.type if definition else "", SymbolType.CLASS)
        self.define_node(node, self.field_text(node, "name"), kind, self.mod_name)

    def visit_function_declaration(self, node: Node, scope: str) -> Optional[str]:
        return self._define_function(node, SymbolType.FUNCTION, scope)

    def visit_method_declaration(self, node: Node, scope: str) -> Optional[str]:
        # "(c *Config)" -> "Config", "(m *Map[K, V])" -> "Map"
        receiver = self.field_text(node, "receiver").strip("()").split("[")[0]
        words = receiver.replace("*", " ").split()
        return self._define_function(node, SymbolType.METHOD, ".".join([self.mod_name, *words[-1:]]))

    def visit_call_expression(self, node: Node, scope: str) -> None:
        name = self.call_name(node.child_by_field_name("function"))
        if name and name not in _BUILTIN_CALLS:
            self.add_edge(name, EdgeType.CALLS, line_of(node), source=scope)

    def _define_function(self, node: Node, kind: SymbolType, scope: str) -> Optional[str]:
        name = self.field_text(node, "name")
        return self.define_node(
            node,
            name,
            self.test_or(name, kind),
            scope,
            parameters=self._parameters(node),
            complexity=self.complexity(node),
        )

    def _parameters(self, function: Node) -> List[str]:
        """Parameter names, or the types of parameters that have no name."""
        names = []
        for child in self.field_children(function, "parameters"):
            if child.type in ("parameter_declaration", "variadic_parameter_declaration"):
                declared = [self.text(c) for c in child.children if c.type == "identifier"]  # a, b int
                names.extend(declared or [self.field_text(child, "type")])
        return names
