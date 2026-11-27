"""
Tree-sitter AST Visitors
Extracts symbols, bounded implementation bodies, leading doc-comments,
parameters, imports/includes, inheritance, and call edges for JS/TS, C/C++/Arduino, and Go.
"""

from typing import FrozenSet, List, Tuple

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType
from codebase_doctor.parsers.base import BaseTreeSitterVisitor


class _TreeSitterJSVisitor(BaseTreeSitterVisitor):
    """Parses JavaScript and TypeScript source files using Tree-sitter AST."""

    _BRANCH_NODE_TYPES: FrozenSet[str] = frozenset(
        {
            "if_statement",
            "for_statement",
            "for_in_statement",
            "while_statement",
            "do_statement",
            "switch_case",
            "catch_clause",
            "ternary_expression",
        }
    )
    _LOGICAL_OPERATORS: FrozenSet[str] = frozenset({"&&", "||", "??"})
    _CALL_FILTER: FrozenSet[str] = frozenset(
        {
            "if",
            "for",
            "while",
            "catch",
            "switch",
            "function",
            "class",
            "return",
            "import",
            "require",
            "typeof",
            "delete",
            "new",
            "super",
            "console.log",
            "console.error",
            "console.warn",
            "console.info",
            "assert",
            "setstate",
            "usestate",
            "useeffect",
            "usecallback",
            "usememo",
            "useref",
            "map",
            "filter",
            "reduce",
            "foreach",
            "push",
            "slice",
            "splice",
            "join",
            "split",
            "replace",
            "indexof",
            "includes",
            "startswith",
            "endswith",
            "trim",
            "tolowercase",
            "touppercase",
            "then",
            "resolve",
            "reject",
        }
    )

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        is_ts = rel_path.endswith((".ts", ".tsx"))
        is_tsx = rel_path.endswith((".tsx", ".jsx"))
        lang = "typescript" if is_ts else "javascript"
        ts_lang_key = "tsx" if is_tsx else ("typescript" if is_ts else "javascript")
        super().__init__(
            mod_name=mod_name,
            rel_path=rel_path,
            source_code=source_code,
            lang=lang,
            ts_lang_key=ts_lang_key,
        )

    def _extract_params(self, param_node) -> List[str]:
        if not param_node:
            return []
        params: List[str] = []
        for child in param_node.children:
            if child.type in ("identifier", "required_parameter", "optional_parameter"):
                p_name = child.child_by_field_name("name")
                if p_name:
                    params.append(self._node_text(p_name))
                else:
                    text = self._node_text(child).split(":")[0].strip()
                    if text and text not in (",", "(", ")"):
                        params.append(text)
            elif child.type == "assignment_pattern":
                left = child.child_by_field_name("left")
                if left:
                    params.append(self._node_text(left))
            elif child.type == "rest_parameter":
                text = self._node_text(child).split(":")[0].strip()
                if text:
                    params.append(text)
        return params

    def _get_call_name(self, node) -> str:
        if not node:
            return ""
        if node.type == "identifier":
            return self._node_text(node)
        if node.type == "member_expression":
            obj = self._get_call_name(node.child_by_field_name("object"))
            prop = self._get_call_name(node.child_by_field_name("property"))
            return f"{obj}.{prop}" if obj and prop else (obj or prop)
        return self._node_text(node).split("(")[0].strip()

    def _emit_import_edge(self, target: str, line_number: int) -> None:
        if target:
            self.edges.append(
                DependencyEdge(
                    source=self.mod_name,
                    target=target,
                    edge_type=EdgeType.IMPORTS,
                    line_number=line_number,
                    metadata={"imported_path": target},
                )
            )

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self.source_bytes = self.source_code.encode("utf-8")
        tree = self.parser.parse(self.source_bytes)
        self._add_module_symbol()

        scope_stack = [self.mod_name]

        def walk(node):
            ntype = node.type

            if ntype in ("import_statement", "import_declaration", "export_statement"):
                src_node = node.child_by_field_name("source")
                if src_node:
                    target = self._clean_str(self._node_text(src_node))
                    self._emit_import_edge(target, node.start_point[0] + 1)

            elif ntype in ("class_declaration", "class"):
                name_node = node.child_by_field_name("name")
                if name_node:
                    cls_name = self._node_text(name_node)
                    qual_cls = f"{self.mod_name}.{cls_name}"
                    line_start = node.start_point[0] + 1
                    line_end = node.end_point[0] + 1
                    self._record_symbol(
                        Symbol(
                            name=cls_name,
                            qualified_name=qual_cls,
                            symbol_type=SymbolType.CLASS,
                            file_path=self.rel_path,
                            line_start=line_start,
                            line_end=line_end,
                            docstring=self._extract_leading_comment(node),
                            source_code=self._extract_body_snippet(node),
                            language=self.lang,
                        ),
                        parent_scope=self.mod_name,
                    )

                    for child in node.children:
                        if child.type in ("class_heritage", "extends_clause"):
                            for sub in child.children:
                                if sub.type in ("identifier", "member_expression"):
                                    base_name = self._node_text(sub)
                                    if base_name and base_name != "extends":
                                        self.edges.append(
                                            DependencyEdge(
                                                source=qual_cls,
                                                target=base_name,
                                                edge_type=EdgeType.INHERITS,
                                                line_number=line_start,
                                            )
                                        )

                    scope_stack.append(qual_cls)
                    body = node.child_by_field_name("body")
                    if body:
                        for b_child in body.children:
                            walk(b_child)
                    scope_stack.pop()
                    return

            elif ntype == "interface_declaration":
                name_node = node.child_by_field_name("name")
                if name_node:
                    intf_name = self._node_text(name_node)
                    qual_intf = f"{self.mod_name}.{intf_name}"
                    self._record_symbol(
                        Symbol(
                            name=intf_name,
                            qualified_name=qual_intf,
                            symbol_type=SymbolType.INTERFACE,
                            file_path=self.rel_path,
                            line_start=node.start_point[0] + 1,
                            line_end=node.end_point[0] + 1,
                            docstring=self._extract_leading_comment(node),
                            source_code=self._extract_body_snippet(node),
                            language=self.lang,
                        ),
                        parent_scope=self.mod_name,
                    )

            elif ntype == "method_definition":
                name_node = node.child_by_field_name("name")
                if name_node:
                    fn_name = self._node_text(name_node)
                    if fn_name != "constructor":
                        parent_scope = scope_stack[-1]
                        qual_fn = f"{parent_scope}.{fn_name}"
                        params = self._extract_params(node.child_by_field_name("parameters"))
                        is_test = fn_name.startswith("test") or "test" in self.rel_path.lower()
                        self._record_symbol(
                            Symbol(
                                name=fn_name,
                                qualified_name=qual_fn,
                                symbol_type=SymbolType.TEST if is_test else SymbolType.METHOD,
                                file_path=self.rel_path,
                                line_start=node.start_point[0] + 1,
                                line_end=node.end_point[0] + 1,
                                docstring=self._extract_leading_comment(node),
                                parameters=params,
                                complexity=self._calc_complexity(node),
                                source_code=self._extract_body_snippet(node),
                                language=self.lang,
                            ),
                            parent_scope=parent_scope,
                        )
                        scope_stack.append(qual_fn)
                        for child in node.children:
                            walk(child)
                        scope_stack.pop()
                        return

            elif ntype == "function_declaration":
                name_node = node.child_by_field_name("name")
                if name_node:
                    fn_name = self._node_text(name_node)
                    parent_scope = scope_stack[-1]
                    qual_fn = f"{parent_scope}.{fn_name}"
                    params = self._extract_params(node.child_by_field_name("parameters"))
                    is_test = fn_name.startswith("test") or "test" in self.rel_path.lower()
                    self._record_symbol(
                        Symbol(
                            name=fn_name,
                            qualified_name=qual_fn,
                            symbol_type=SymbolType.TEST if is_test else SymbolType.FUNCTION,
                            file_path=self.rel_path,
                            line_start=node.start_point[0] + 1,
                            line_end=node.end_point[0] + 1,
                            docstring=self._extract_leading_comment(node),
                            parameters=params,
                            complexity=self._calc_complexity(node),
                            source_code=self._extract_body_snippet(node),
                            language=self.lang,
                        ),
                        parent_scope=parent_scope,
                    )
                    scope_stack.append(qual_fn)
                    for child in node.children:
                        walk(child)
                    scope_stack.pop()
                    return

            elif ntype == "variable_declarator":
                name_node = node.child_by_field_name("name")
                val_node = node.child_by_field_name("value")
                if name_node and val_node:
                    vname = self._node_text(name_node)
                    if val_node.type in ("arrow_function", "function_expression"):
                        qual_fn = f"{self.mod_name}.{vname}"
                        params = self._extract_params(val_node.child_by_field_name("parameters"))
                        is_test = vname.startswith("test") or "test" in self.rel_path.lower()
                        self._record_symbol(
                            Symbol(
                                name=vname,
                                qualified_name=qual_fn,
                                symbol_type=SymbolType.TEST if is_test else SymbolType.FUNCTION,
                                file_path=self.rel_path,
                                line_start=node.start_point[0] + 1,
                                line_end=node.end_point[0] + 1,
                                docstring=self._extract_leading_comment(node),
                                parameters=params,
                                complexity=self._calc_complexity(val_node),
                                source_code=self._extract_body_snippet(node),
                                language=self.lang,
                            ),
                            parent_scope=self.mod_name,
                        )
                        scope_stack.append(qual_fn)
                        for child in val_node.children:
                            walk(child)
                        scope_stack.pop()
                        return
                    if val_node.type == "call_expression":
                        fn_call = self._get_call_name(val_node.child_by_field_name("function"))
                        if fn_call in ("require", "import"):
                            args = val_node.child_by_field_name("arguments")
                            if args and len(args.children) >= 2:
                                target = self._clean_str(self._node_text(args.children[1]))
                                self._emit_import_edge(target, val_node.start_point[0] + 1)
                        elif any(k in fn_call for k in ("forwardRef", "memo")):
                            qual_fn = f"{self.mod_name}.{vname}"
                            self._record_symbol(
                                Symbol(
                                    name=vname,
                                    qualified_name=qual_fn,
                                    symbol_type=SymbolType.FUNCTION,
                                    file_path=self.rel_path,
                                    line_start=node.start_point[0] + 1,
                                    line_end=node.end_point[0] + 1,
                                    docstring=self._extract_leading_comment(node),
                                    source_code=self._extract_body_snippet(node),
                                    language=self.lang,
                                ),
                                parent_scope=self.mod_name,
                            )
                            scope_stack.append(qual_fn)
                            for child in val_node.children:
                                walk(child)
                            scope_stack.pop()
                            return

            elif ntype == "call_expression":
                fn_node = node.child_by_field_name("function")
                call_name = self._get_call_name(fn_node)
                if call_name:
                    if call_name in ("require", "import"):
                        args = node.child_by_field_name("arguments")
                        if args and len(args.children) >= 2:
                            target = self._clean_str(self._node_text(args.children[1]))
                            self._emit_import_edge(target, node.start_point[0] + 1)
                    elif call_name.lower() not in self._CALL_FILTER and not call_name.startswith("this."):
                        last_seg = call_name.split(".")[-1]
                        edge_type = (
                            EdgeType.INSTANTIATES if last_seg and last_seg[0].isupper() else EdgeType.CALLS
                        )
                        self.edges.append(
                            DependencyEdge(
                                source=scope_stack[-1],
                                target=call_name,
                                edge_type=edge_type,
                                line_number=node.start_point[0] + 1,
                            )
                        )

            for child in node.children:
                walk(child)

        walk(tree.root_node)
        return self.symbols, self.edges


class _TreeSitterCppVisitor(BaseTreeSitterVisitor):
    """Parses C, C++, and Arduino source files using Tree-sitter AST."""

    _BRANCH_NODE_TYPES: FrozenSet[str] = frozenset(
        {
            "if_statement",
            "for_statement",
            "for_range_loop",
            "while_statement",
            "do_statement",
            "case_statement",
            "catch_clause",
            "conditional_expression",
        }
    )
    _KEYWORDS: FrozenSet[str] = frozenset({"if", "while", "for", "switch", "catch", "return", "sizeof"})

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        is_ino = rel_path.endswith(".ino")
        lang = "arduino" if is_ino else ("c" if rel_path.endswith(".c") else "cpp")
        super().__init__(
            mod_name=mod_name,
            rel_path=rel_path,
            source_code=source_code,
            lang=lang,
            ts_lang_key="cpp",
        )

    def _get_declarator_name(self, node) -> tuple:
        """Returns (name, class_scope, param_list)."""
        if not node:
            return "", None, []
        ntype = node.type
        if ntype == "function_declarator":
            d = node.child_by_field_name("declarator")
            params_node = node.child_by_field_name("parameters")
            params = self._extract_params(params_node)
            name, cls = self._unwrap_name(d)
            return name, cls, params
        if ntype == "pointer_declarator":
            d = node.child_by_field_name("declarator")
            return self._get_declarator_name(d)
        name, cls = self._unwrap_name(node)
        return name, cls, []

    def _unwrap_name(self, node) -> tuple:
        if not node:
            return "", None
        ntype = node.type
        if ntype in ("identifier", "field_identifier", "type_identifier"):
            return self._node_text(node), None
        if ntype == "qualified_identifier":
            scope_node = node.child_by_field_name("scope")
            name_node = node.child_by_field_name("name")
            cls = self._node_text(scope_node) if scope_node else None
            name = self._node_text(name_node) if name_node else ""
            return name, cls
        for child in node.children:
            if child.type in ("identifier", "field_identifier", "type_identifier", "qualified_identifier"):
                return self._unwrap_name(child)
        return self._node_text(node).split("(")[0].strip(), None

    def _extract_params(self, params_node) -> List[str]:
        if not params_node:
            return []
        params: List[str] = []
        for child in params_node.children:
            if child.type == "parameter_declaration":
                d = child.child_by_field_name("declarator")
                if d:
                    name, _ = self._unwrap_name(d)
                    if name:
                        params.append(name.replace("*", "").replace("&", ""))
                else:
                    t = child.child_by_field_name("type")
                    if t:
                        params.append(self._node_text(t))
        return params

    def _get_call_name(self, node) -> str:
        if not node:
            return ""
        if node.type in ("identifier", "field_identifier"):
            return self._node_text(node)
        if node.type == "field_expression":
            arg = self._get_call_name(node.child_by_field_name("argument"))
            field = self._get_call_name(node.child_by_field_name("field"))
            return f"{arg}.{field}" if arg and field else (arg or field)
        if node.type == "qualified_identifier":
            scope = self._get_call_name(node.child_by_field_name("scope"))
            name = self._get_call_name(node.child_by_field_name("name"))
            return f"{scope}::{name}" if scope and name else (scope or name)
        return self._node_text(node).split("(")[0].strip()

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self.source_bytes = self.source_code.encode("utf-8")
        tree = self.parser.parse(self.source_bytes)
        self._add_module_symbol()

        scope_stack = [self.mod_name]

        def walk(node):
            ntype = node.type

            if ntype == "preproc_include":
                path_node = node.child_by_field_name("path")
                if path_node:
                    header = self._clean_str(self._node_text(path_node), chars="<>\"'")
                    raw_text = self._node_text(node)
                    self.edges.append(
                        DependencyEdge(
                            source=self.mod_name,
                            target=header,
                            edge_type=EdgeType.INCLUDES,
                            line_number=node.start_point[0] + 1,
                            metadata={"header": header, "is_local": '"' in raw_text},
                        )
                    )

            elif ntype == "struct_specifier":
                name_node = node.child_by_field_name("name")
                body_node = node.child_by_field_name("body")
                if name_node and body_node:
                    name = self._node_text(name_node)
                    qual_name = f"{self.mod_name}.{name}"
                    self._record_symbol(
                        Symbol(
                            name=name,
                            qualified_name=qual_name,
                            symbol_type=SymbolType.STRUCT,
                            file_path=self.rel_path,
                            line_start=node.start_point[0] + 1,
                            line_end=node.end_point[0] + 1,
                            docstring=self._extract_leading_comment(node),
                            source_code=self._extract_body_snippet(node),
                            language=self.lang,
                        ),
                        parent_scope=self.mod_name,
                    )

            elif ntype == "class_specifier":
                name_node = node.child_by_field_name("name")
                body_node = node.child_by_field_name("body")
                if name_node and body_node:
                    cls_name = self._node_text(name_node)
                    qual_cls = f"{self.mod_name}.{cls_name}"
                    line_start = node.start_point[0] + 1
                    self._record_symbol(
                        Symbol(
                            name=cls_name,
                            qualified_name=qual_cls,
                            symbol_type=SymbolType.CLASS,
                            file_path=self.rel_path,
                            line_start=line_start,
                            line_end=node.end_point[0] + 1,
                            docstring=self._extract_leading_comment(node),
                            source_code=self._extract_body_snippet(node),
                            language=self.lang,
                        ),
                        parent_scope=self.mod_name,
                    )

                    for child in node.children:
                        if child.type == "base_class_clause":
                            for sub in child.children:
                                if sub.type in ("type_identifier", "identifier"):
                                    self.edges.append(
                                        DependencyEdge(
                                            source=qual_cls,
                                            target=self._node_text(sub),
                                            edge_type=EdgeType.INHERITS,
                                            line_number=line_start,
                                        )
                                    )

                    scope_stack.append(qual_cls)
                    for b_child in body_node.children:
                        walk(b_child)
                    scope_stack.pop()
                    return

            elif ntype == "function_definition":
                declarator = node.child_by_field_name("declarator")
                fn_name, cls_scope, params = self._get_declarator_name(declarator)
                if fn_name and fn_name not in self._KEYWORDS:
                    parent_scope = f"{self.mod_name}.{cls_scope}" if cls_scope else scope_stack[-1]
                    qual_fn = f"{parent_scope}.{fn_name}"
                    is_test = fn_name.startswith("test") or "test" in self.rel_path.lower()
                    is_method = cls_scope is not None or len(scope_stack) > 1
                    sym_type = SymbolType.TEST if is_test else (SymbolType.METHOD if is_method else SymbolType.FUNCTION)
                    self._record_symbol(
                        Symbol(
                            name=fn_name,
                            qualified_name=qual_fn,
                            symbol_type=sym_type,
                            file_path=self.rel_path,
                            line_start=node.start_point[0] + 1,
                            line_end=node.end_point[0] + 1,
                            docstring=self._extract_leading_comment(node),
                            parameters=params,
                            complexity=self._calc_complexity(node),
                            source_code=self._extract_body_snippet(node),
                            language=self.lang,
                        ),
                        parent_scope=parent_scope,
                    )

                    scope_stack.append(qual_fn)
                    body = node.child_by_field_name("body")
                    if body:
                        for b_child in body.children:
                            walk(b_child)
                    scope_stack.pop()
                    return

            elif ntype == "call_expression":
                fn_node = node.child_by_field_name("function")
                call_name = self._get_call_name(fn_node)
                if call_name and call_name not in self._KEYWORDS:
                    self.edges.append(
                        DependencyEdge(
                            source=scope_stack[-1] if len(scope_stack) > 1 else self.mod_name,
                            target=call_name,
                            edge_type=EdgeType.CALLS,
                            line_number=node.start_point[0] + 1,
                        )
                    )

            for child in node.children:
                walk(child)

        walk(tree.root_node)
        return self.symbols, self.edges


class _TreeSitterGoVisitor(BaseTreeSitterVisitor):
    """Parses Go source files using Tree-sitter AST."""

    _BRANCH_NODE_TYPES: FrozenSet[str] = frozenset(
        {
            "if_statement",
            "for_statement",
            "expression_case_clause",
            "type_case_clause",
            "communication_case",
        }
    )
    _KEYWORDS: FrozenSet[str] = frozenset(
        {"if", "for", "switch", "select", "return", "go", "defer", "panic", "recover", "make", "new", "len", "cap", "append"}
    )

    def __init__(self, mod_name: str, rel_path: str, source_code: str):
        super().__init__(
            mod_name=mod_name,
            rel_path=rel_path,
            source_code=source_code,
            lang="go",
            ts_lang_key="go",
        )

    def _extract_params(self, params_node) -> List[str]:
        if not params_node:
            return []
        params: List[str] = []
        for child in params_node.children:
            if child.type == "parameter_declaration":
                name = child.child_by_field_name("name")
                if name:
                    params.append(self._node_text(name))
                else:
                    t = child.child_by_field_name("type")
                    if t:
                        params.append(self._node_text(t))
        return params

    def _get_call_name(self, node) -> str:
        if not node:
            return ""
        if node.type == "identifier":
            return self._node_text(node)
        if node.type == "selector_expression":
            operand = self._get_call_name(node.child_by_field_name("operand"))
            field = self._get_call_name(node.child_by_field_name("field"))
            return f"{operand}.{field}" if operand and field else (operand or field)
        return self._node_text(node).split("(")[0].strip()

    def parse(self) -> Tuple[List[Symbol], List[DependencyEdge]]:
        self.source_bytes = self.source_code.encode("utf-8")
        tree = self.parser.parse(self.source_bytes)
        self._add_module_symbol()

        scope_stack = [self.mod_name]

        def walk(node):
            ntype = node.type

            if ntype == "import_declaration":
                for child in node.children:
                    specs = child.children if child.type == "import_spec_list" else [child]
                    for spec in specs:
                        if spec.type == "import_spec":
                            p = spec.child_by_field_name("path")
                            if p:
                                pkg = self._clean_str(self._node_text(p))
                                self.edges.append(
                                    DependencyEdge(
                                        source=self.mod_name,
                                        target=pkg,
                                        edge_type=EdgeType.IMPORTS,
                                        line_number=spec.start_point[0] + 1,
                                    )
                                )

            elif ntype == "type_declaration":
                for child in node.children:
                    if child.type == "type_spec":
                        name_node = child.child_by_field_name("name")
                        type_node = child.child_by_field_name("type")
                        if name_node and type_node:
                            name = self._node_text(name_node)
                            kind = type_node.type
                            qual_name = f"{self.mod_name}.{name}"
                            sym_type = (
                                SymbolType.INTERFACE
                                if kind == "interface_type"
                                else (SymbolType.STRUCT if kind == "struct_type" else SymbolType.CLASS)
                            )
                            self._record_symbol(
                                Symbol(
                                    name=name,
                                    qualified_name=qual_name,
                                    symbol_type=sym_type,
                                    file_path=self.rel_path,
                                    line_start=child.start_point[0] + 1,
                                    line_end=child.end_point[0] + 1,
                                    docstring=self._extract_leading_comment(child),
                                    source_code=self._extract_body_snippet(child),
                                    language="go",
                                ),
                                parent_scope=self.mod_name,
                            )

            elif ntype == "function_declaration":
                name_node = node.child_by_field_name("name")
                if name_node:
                    fn_name = self._node_text(name_node)
                    parent_scope = scope_stack[-1]
                    qual_fn = f"{parent_scope}.{fn_name}"
                    params = self._extract_params(node.child_by_field_name("parameters"))
                    is_test = fn_name.startswith("Test") or "test" in self.rel_path.lower()
                    self._record_symbol(
                        Symbol(
                            name=fn_name,
                            qualified_name=qual_fn,
                            symbol_type=SymbolType.TEST if is_test else SymbolType.FUNCTION,
                            file_path=self.rel_path,
                            line_start=node.start_point[0] + 1,
                            line_end=node.end_point[0] + 1,
                            docstring=self._extract_leading_comment(node),
                            parameters=params,
                            complexity=self._calc_complexity(node),
                            source_code=self._extract_body_snippet(node),
                            language="go",
                        ),
                        parent_scope=parent_scope,
                    )

                    scope_stack.append(qual_fn)
                    body = node.child_by_field_name("body")
                    if body:
                        for b_child in body.children:
                            walk(b_child)
                    scope_stack.pop()
                    return

            elif ntype == "method_declaration":
                name_node = node.child_by_field_name("name")
                recv_node = node.child_by_field_name("receiver")
                if name_node:
                    fn_name = self._node_text(name_node)
                    recv_text = self._node_text(recv_node) if recv_node else ""
                    recv_type = (
                        recv_text.replace("(", "").replace(")", "").replace("*", "").strip().split()[-1]
                        if recv_text
                        else ""
                    )
                    parent_scope = f"{self.mod_name}.{recv_type}" if recv_type else self.mod_name
                    qual_fn = f"{parent_scope}.{fn_name}"
                    params = self._extract_params(node.child_by_field_name("parameters"))
                    is_test = fn_name.startswith("Test") or "test" in self.rel_path.lower()
                    self._record_symbol(
                        Symbol(
                            name=fn_name,
                            qualified_name=qual_fn,
                            symbol_type=SymbolType.TEST if is_test else SymbolType.METHOD,
                            file_path=self.rel_path,
                            line_start=node.start_point[0] + 1,
                            line_end=node.end_point[0] + 1,
                            docstring=self._extract_leading_comment(node),
                            parameters=params,
                            complexity=self._calc_complexity(node),
                            source_code=self._extract_body_snippet(node),
                            language="go",
                        ),
                        parent_scope=parent_scope,
                    )

                    scope_stack.append(qual_fn)
                    body = node.child_by_field_name("body")
                    if body:
                        for b_child in body.children:
                            walk(b_child)
                    scope_stack.pop()
                    return

            elif ntype == "call_expression":
                fn_node = node.child_by_field_name("function")
                call_name = self._get_call_name(fn_node)
                if call_name and call_name not in self._KEYWORDS:
                    self.edges.append(
                        DependencyEdge(
                            source=scope_stack[-1] if len(scope_stack) > 1 else self.mod_name,
                            target=call_name,
                            edge_type=EdgeType.CALLS,
                            line_number=node.start_point[0] + 1,
                        )
                    )

            for child in node.children:
                walk(child)

        walk(tree.root_node)
        return self.symbols, self.edges
