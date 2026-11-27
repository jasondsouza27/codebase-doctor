"""
Polyglot Parser Package
Exports CodeParser, AST/Tree-sitter/Regex visitors, and text masking utilities.
"""

from codebase_doctor.parsers.base import (
    _HAS_TREE_SITTER,
    BaseTreeSitterVisitor,
    CodeParser,
    _get_ts_language,
    _mask_text,
)
from codebase_doctor.parsers.python_parser import _ASTVisitor, parse_python_source
from codebase_doctor.parsers.regex_parsers import (
    _ConfigVisitor,
    _CppArduinoVisitor,
    _GenericVisitor,
    _GoVisitor,
    _JavaVisitor,
    _JSVisitor,
    _RustVisitor,
    _ShellVisitor,
    _SqlVisitor,
)
from codebase_doctor.parsers.treesitter_parsers import (
    _TreeSitterCppVisitor,
    _TreeSitterGoVisitor,
    _TreeSitterJSVisitor,
)

__all__ = [
    "CodeParser",
    "BaseTreeSitterVisitor",
    "parse_python_source",
    "_HAS_TREE_SITTER",
    "_get_ts_language",
    "_mask_text",
    "_ASTVisitor",
    "_TreeSitterJSVisitor",
    "_TreeSitterCppVisitor",
    "_TreeSitterGoVisitor",
    "_JSVisitor",
    "_CppArduinoVisitor",
    "_JavaVisitor",
    "_GoVisitor",
    "_RustVisitor",
    "_SqlVisitor",
    "_ShellVisitor",
    "_ConfigVisitor",
    "_GenericVisitor",
]
