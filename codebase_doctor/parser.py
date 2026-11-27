"""
Compatibility Re-Export Shim for Polyglot Parser
Preserves `codebase_doctor.parser` imports while delegating to `codebase_doctor.parsers`.
"""

from codebase_doctor.parsers import (
    _HAS_TREE_SITTER,
    BaseTreeSitterVisitor,
    CodeParser,
    _ASTVisitor,
    _ConfigVisitor,
    _CppArduinoVisitor,
    _GenericVisitor,
    _get_ts_language,
    _GoVisitor,
    _JavaVisitor,
    _JSVisitor,
    _mask_text,
    _RustVisitor,
    _ShellVisitor,
    _SqlVisitor,
    _TreeSitterCppVisitor,
    _TreeSitterGoVisitor,
    _TreeSitterJSVisitor,
    parse_python_source,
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
