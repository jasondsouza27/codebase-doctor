"""
Unit tests for CodeParser AST extraction.
"""

from pathlib import Path
from codebase_doctor.parser import CodeParser
from codebase_doctor.models import SymbolType, EdgeType


def test_parser_extracts_classes_and_functions():
    code = '''
import os
from math import sqrt

class Calculator:
    """A math helper."""
    def add(self, a: int, b: int) -> int:
        return a + b

def standalone_func(x):
    calc = Calculator()
    return calc.add(x, 2)
'''
    parser = CodeParser(repo_root=Path("."))
    symbols, edges = parser.parse_file(Path("dummy.py"), source_code=code)

    sym_names = {s.name: s for s in symbols}
    assert "Calculator" in sym_names
    assert sym_names["Calculator"].symbol_type == SymbolType.CLASS
    assert sym_names["Calculator"].docstring == "A math helper."

    assert "add" in sym_names
    assert sym_names["add"].symbol_type == SymbolType.METHOD
    assert sym_names["add"].parameters == ["self", "a", "b"]

    assert "standalone_func" in sym_names
    assert sym_names["standalone_func"].symbol_type == SymbolType.FUNCTION

    # Check edges
    edge_types = {e.edge_type for e in edges}
    assert EdgeType.IMPORTS in edge_types
    assert EdgeType.DEFINES in edge_types
    assert EdgeType.CALLS in edge_types or EdgeType.INSTANTIATES in edge_types


def test_parser_handles_syntax_errors_gracefully():
    code = "def broken(;: unclosed"
    parser = CodeParser(repo_root=Path("."))
    symbols, edges = parser.parse_file(Path("broken.py"), source_code=code)
    assert len(symbols) == 1
    assert "SyntaxError" in symbols[0].docstring


def test_python_parser_extracts_all_param_kinds_and_tracks_instantiations(monkeypatch):
    import ast as _ast

    code = '''
from services import ExternalService

def escape(s: str, /, *, quote: bool = True):
    return len(s)

def variadic(a, /, b, *args, kw=1, **kwargs):
    print(a, b)
    return dict(kw=kw)

class Order:
    def __init__(self):
        self.pay = PaymentService()
        self.ext = ExternalService()

    def run(self):
        local_helper = LocalHelper()
        local_helper.process()
        self.pay.charge()
        self.ext.dispatch()
'''
    parse_calls = 0
    real_parse = _ast.parse

    def counting_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(_ast, "parse", counting_parse)

    parser = CodeParser(repo_root=Path("."))
    symbols, edges = parser.parse_file(Path("order_flow.py"), source_code=code)

    assert parse_calls == 1

    by_name = {s.name: s for s in symbols}
    assert by_name["escape"].parameters == ["s", "quote"]
    assert by_name["variadic"].parameters == ["a", "b", "*args", "kw", "**kwargs"]

    # Trivial builtins must not pollute CALLS/INSTANTIATES edges
    edge_targets = {e.target for e in edges}
    assert "len" not in edge_targets
    assert "print" not in edge_targets
    assert "dict" not in edge_targets

    run_qual = by_name["run"].qualified_name
    run_calls = [e.target for e in edges if e.source == run_qual and e.edge_type == EdgeType.CALLS]
    assert "PaymentService.charge" in run_calls
    assert "services.ExternalService.dispatch" in run_calls
    assert "LocalHelper.process" in run_calls

