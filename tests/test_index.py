"""Persistent index, name resolution through package re-exports, and cycle grouping."""

from codebase_doctor import index_store
from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.graph import CodeGraph
from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType


def _repo(tmp_path):
    (tmp_path / "util.py").write_text("def compute():\n    return 42\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("import util\n\ndef run():\n    return util.compute()\n", encoding="utf-8")
    return tmp_path


def test_index_survives_new_process(tmp_path):
    repo = _repo(tmp_path)
    first = CodebaseDoctor(repo_path=str(repo))
    first.scan()
    assert index_store.index_path(repo).exists()

    second = CodebaseDoctor(repo_path=str(repo))  # fresh instance, as in a new CLI run
    stats = second.scan(incremental=True)
    assert stats["from_cache"] is True and stats["changed"] is False and stats["unchanged"] == 2
    assert "util.compute" in second.graph.symbols_by_name
    deps = [d for d, _, _ in second.graph.get_upstream_dependents("util.compute")]
    assert "main.run" in deps  # edges were restored, not just symbols

    (repo / "util.py").write_text("def compute(x):\n    return x\n", encoding="utf-8")
    third = CodebaseDoctor(repo_path=str(repo))
    stats = third.scan(incremental=True)
    assert stats["modified"] == 1 and stats["unchanged"] == 1
    assert third.graph.get_symbol("util.compute").parameters == ["x"]


def test_corrupt_or_foreign_index_is_ignored(tmp_path):
    repo = _repo(tmp_path)
    CodebaseDoctor(repo_path=str(repo)).scan()
    index_store.index_path(repo).write_text("{not json", encoding="utf-8")
    stats = CodebaseDoctor(repo_path=str(repo)).scan(incremental=True)
    assert stats["incremental"] is False and stats["total_files"] == 2


def test_index_is_not_written_inside_repo(tmp_path):
    (tmp_path / "repo").mkdir()
    repo = _repo(tmp_path / "repo")
    CodebaseDoctor(repo_path=str(repo)).scan()
    assert not (repo / ".codebase_doctor").exists()


def _sym(q, kind, path):
    return Symbol(name=q.rsplit(".", 1)[-1], qualified_name=q, symbol_type=kind, file_path=path, line_start=1, line_end=5)


def test_reexported_name_resolves_and_package_init_is_not_a_hub():
    g = CodeGraph()
    for s in [
        _sym("pkg", SymbolType.MODULE, "pkg/__init__.py"),
        _sym("pkg.core.graph", SymbolType.MODULE, "pkg/core/graph.py"),
        _sym("pkg.core.graph.Graph", SymbolType.CLASS, "pkg/core/graph.py"),
        _sym("pkg.algo.walk", SymbolType.FUNCTION, "pkg/algo.py"),
        _sym("pkg.other.unrelated", SymbolType.FUNCTION, "pkg/other.py"),
    ]:
        g.add_symbol(s)
    # pkg/__init__.py re-exports Graph; algo calls nx-style pkg.Graph(); other only imports pkg.
    g.add_edge(DependencyEdge("pkg", "pkg.core.graph.Graph", EdgeType.IMPORTS))
    g.add_edge(DependencyEdge("pkg.algo.walk", "pkg.Graph", EdgeType.INSTANTIATES))
    g.add_edge(DependencyEdge("pkg.other.unrelated", "pkg", EdgeType.IMPORTS))
    g.rebuild_file_level_graph()

    deps = {d for d, _, _ in g.get_upstream_dependents("pkg.core.graph.Graph")}
    assert "pkg.algo.walk" in deps
    assert "pkg.other.unrelated" not in deps


def test_cycles_are_reported_as_groups():
    g = CodeGraph()
    for name in "abcd":
        g.add_symbol(_sym(f"{name}.X", SymbolType.CLASS, f"{name}.py"))
    for src, dst in [("a", "b"), ("b", "a"), ("b", "c"), ("c", "b"), ("c", "d")]:
        g.add_edge(DependencyEdge(f"{src}.X", f"{dst}.X", EdgeType.CALLS))
    g.rebuild_file_level_graph()
    assert g.detect_circular_dependencies() == [["a.py", "b.py", "c.py"]]
