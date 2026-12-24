"""Base classes shared by the non-Python source visitors."""

from typing import Dict, FrozenSet, List, Optional, Tuple

from tree_sitter import Language, Node, Parser

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType, is_test_path

ParseResult = Tuple[List[Symbol], List[DependencyEdge]]


class SourceVisitor:
    """Collects the symbols and edges of one file, starting with its module symbol."""

    language = "generic"
    test_prefix = "test"

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        self.mod_name = mod_name
        self.rel_path = rel_path
        self.source_code = source_code
        self.lines = source_code.splitlines()
        self.symbols: List[Symbol] = []
        self.edges: List[DependencyEdge] = []

    def parse(self) -> ParseResult:
        self.symbols.append(
            Symbol(
                name=self.mod_name.split(".")[-1],
                qualified_name=self.mod_name,
                symbol_type=SymbolType.MODULE,
                file_path=self.rel_path,
                line_start=1,
                line_end=max(len(self.lines), 1),
                source_code=self.source_code,
                language=self.language,
            )
        )
        self.extract()
        return self.symbols, self.edges

    def extract(self) -> None:
        """Adds everything below the module symbol. Plain text files have nothing to add."""

    def add_symbol(
        self,
        name: str,
        symbol_type: SymbolType,
        line_start: int,
        line_end: int,
        source_code: str,
        scope: Optional[str] = None,
        **details,
    ) -> str:
        """Adds a symbol under `scope` (default: the module) and returns its qualified name."""
        qualified_name = f"{scope or self.mod_name}.{name}"
        self.symbols.append(
            Symbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type=symbol_type,
                file_path=self.rel_path,
                line_start=line_start,
                line_end=line_end,
                source_code=source_code,
                language=self.language,
                **details,
            )
        )
        return qualified_name

    def define(self, name: str, symbol_type: SymbolType, line_start: int, *args, **kwargs) -> str:
        """`add_symbol`, plus the DEFINES edge from the enclosing scope."""
        qualified_name = self.add_symbol(name, symbol_type, line_start, *args, **kwargs)
        self.add_edge(qualified_name, EdgeType.DEFINES, line_start, source=qualified_name[: -len(name) - 1])
        return qualified_name

    def add_edge(
        self, target: str, edge_type: EdgeType, line: int, source: Optional[str] = None, **metadata
    ) -> None:
        self.edges.append(
            DependencyEdge(
                source=source or self.mod_name,
                target=target,
                edge_type=edge_type,
                line_number=line,
                metadata=metadata,
            )
        )

    def test_or(self, name: str, symbol_type: SymbolType) -> SymbolType:
        """TEST when the function name or file path says so, otherwise `symbol_type`."""
        is_test = name.startswith(self.test_prefix) or is_test_path(self.rel_path)
        return SymbolType.TEST if is_test else symbol_type


class TreeSitterVisitor(SourceVisitor):
    """
    Walks a Tree-sitter tree, calling `visit_<node type>(node, scope)` where a subclass defines it.

    A visit method that opens a scope (a class or function) returns its qualified name, which is
    then passed on to everything inside the node.
    """

    grammar: Language
    branch_nodes: FrozenSet[str] = frozenset()
    logical_operators: FrozenSet[str] = frozenset({"&&", "||"})
    # Node type -> (left field, right field, separator) for names such as `a.b` or `A::b`.
    dotted_nodes: Dict[str, Tuple[str, str, str]] = {}

    def extract(self) -> None:
        try:
            tree = Parser(self.grammar).parse(self.source_code.encode("utf-8"))
            self._walk(tree.root_node)
        except Exception as e:
            # One unparseable file must not abort a repository scan: keep just its module.
            del self.symbols[1:]
            self.edges.clear()
            self.symbols[0].docstring = f"Tree-sitter error during parse: {e}"

    def _walk(self, root: Node) -> None:
        # An explicit stack, because minified sources nest deeper than Python's recursion limit.
        stack = [(root, self.mod_name)]
        while stack:
            node, scope = stack.pop()
            visit = getattr(self, f"visit_{node.type}", None)
            if visit:
                scope = visit(node, scope) or scope
            stack.extend((child, scope) for child in reversed(node.children))

    def define_node(
        self, node: Node, name: str, symbol_type: SymbolType, scope: str, **details
    ) -> Optional[str]:
        """Defines the symbol `node` declares. Incomplete code can lack a name, which returns None."""
        if not name:
            return None
        first_line = self.text(node).splitlines()[0]
        return self.define(name, symbol_type, line_of(node), node.end_point[0] + 1, first_line, scope, **details)

    def text(self, node: Optional[Node]) -> str:
        return node.text.decode("utf-8", errors="replace") if node else ""

    def field_text(self, node: Node, field: str) -> str:
        return self.text(node.child_by_field_name(field))

    def field_children(self, node: Node, field: str) -> List[Node]:
        child = node.child_by_field_name(field)
        return child.children if child else []

    def call_name(self, node: Optional[Node]) -> str:
        """The called name as written, e.g. `axios.post`, without arguments."""
        if node and node.type in self.dotted_nodes:
            left, right, separator = self.dotted_nodes[node.type]
            parts = [self.call_name(node.child_by_field_name(field)) for field in (left, right)]
            return separator.join(part for part in parts if part)
        return self.text(node).split("(")[0].strip()

    def complexity(self, node: Node) -> int:
        """Cyclomatic complexity: one, plus one per branch or short-circuit operator below `node`."""
        total = 1
        stack = list(node.children)
        while stack:
            child = stack.pop()
            if child.type in self.branch_nodes:
                total += 1
            elif child.type == "binary_expression":
                total += self.field_text(child, "operator") in self.logical_operators
            stack.extend(child.children)
        return total


def line_of(node: Node) -> int:
    return node.start_point[0] + 1


def unquote(text: str) -> str:
    """Strips the delimiters of an import path: quotes, backticks or <>."""
    return text.strip().strip("<>\"'`")
