"""Tests for the interactive graph pages."""

import json
import re
from html.parser import HTMLParser

import pytest

from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.graph import CodeGraph
from codebase_doctor.models import (
    DependencyEdge, EdgeType, ImpactNode, ImpactReport, RiskCategory, RiskItem, RiskSeverity, Symbol, SymbolType,
)
from codebase_doctor.visualizer import BOX_H, BOX_W, MAX_NODES, GraphVisualizer

RED, ORANGE, YELLOW = "#ef4444", "#f97316", "#eab308"


def page_data(page):
    return json.loads(re.search(r'<script type="application/json" id="graph-data">(.*?)</script>', page, re.S)[1])


def nodes_by_id(page):
    return {n["id"]: n for n in page_data(page)["nodes"]}


@pytest.fixture(scope="module")
def doctor(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CODEBASE_DOCTOR_CACHE_DIR", str(tmp_path_factory.mktemp("cache")))
        doctor = CodebaseDoctor(repo_path="demo_repo")
        doctor.scan()
    return doctor


def make_graph(files, edges):
    """A graph with one function per file and a call for each (caller, callee) pair of files."""
    graph = CodeGraph()
    for f in files:
        graph.add_symbol(Symbol(f"fn_{f}", f"{f}::fn", SymbolType.FUNCTION, f, 1, 5))
    for a, b in edges:
        graph.add_edge(DependencyEdge(f"{a}::fn", f"{b}::fn", EdgeType.CALLS))
    return graph


def make_report(target, affected, depth=1, **extra):
    return ImpactReport(
        target_file=target, target_symbols=[target], affected_files=affected, blast_radius_score=50.0,
        affected_components=[ImpactNode(f"fn_{f}", f, SymbolType.FUNCTION, depth) for f in affected],
        risk_areas=[], suggested_tests=[], **extra,
    )


def test_impact_graph_groups_files_by_distance(doctor):
    page = GraphVisualizer.generate_impact_graph_html(doctor.graph, doctor.analyze_change("payment_service.py"))
    nodes = nodes_by_id(page)

    assert (nodes["payment_service.py"]["group"], nodes["payment_service.py"]["color"]) == ("changed", RED)
    for f in ("invoice_service.py", "order_service.py", "notification_service.py", "refund_service.py"):
        assert (nodes[f]["group"], nodes[f]["color"]) == ("depth_1", ORANGE)
        # Dependents sit to the right of what they depend on.
        assert nodes[f]["x"] > nodes["payment_service.py"]["x"]
    assert ["order_service.py", "payment_service.py"] in page_data(page)["edges"]
    # Only files of the repository: no typing.Any, builtins, tests or package __init__ files.
    assert set(nodes) <= set(doctor.graph.symbols_by_file)
    assert not any("test" in f or "__init__" in f for f in nodes)


def test_tooltip_details_describe_the_file(doctor):
    page = GraphVisualizer.generate_impact_graph_html(doctor.graph, doctor.analyze_change("payment_service.py"))
    order = dict(nodes_by_id(page)["order_service.py"]["details"])
    assert order["File"] == "order_service.py"
    assert order["Language"] == "Python"
    assert order["Affected"] == "OrderService"
    assert int(order["Lines"]) > 0 and int(order["Highest cyclomatic complexity"]) > 0
    assert any("Refund" in r for r in nodes_by_id(page)["payment_service.py"]["risks"])


def test_changeset_marks_every_changed_file(doctor):
    report = doctor.impact_analyzer.analyze_changeset(changed_files=["payment_service.py", "order_service.py"])
    nodes = nodes_by_id(GraphVisualizer.generate_impact_graph_html(doctor.graph, report))
    assert {f for f, n in nodes.items() if n["group"] == "changed"} == {"payment_service.py", "order_service.py"}
    assert nodes["invoice_service.py"]["group"] == "depth_1"


def test_legend_lists_only_what_is_shown():
    graph = make_graph(["a.py", "b.py"], [("b.py", "a.py")])
    direct = GraphVisualizer.generate_impact_graph_html(graph, make_report("a.py", ["b.py"]))
    assert "Changed file" in direct and "Depends on it directly" in direct
    assert "Depends on it indirectly" not in direct and "not affected" not in direct

    indirect = GraphVisualizer.generate_impact_graph_html(graph, make_report("a.py", ["b.py"], depth=2))
    assert "Depends on it indirectly" in indirect and YELLOW in indirect
    assert "Depends on it directly" not in indirect


def test_architecture_graph_orders_files_by_dependency(doctor):
    page = GraphVisualizer.generate_architecture_graph_html(doctor.graph, height=600)
    nodes = nodes_by_id(page)
    assert nodes["notification_service.py"]["x"] > nodes["order_service.py"]["x"] > nodes["payment_service.py"]["x"]
    assert "PageRank" in dict(nodes["payment_service.py"]["details"])
    assert "Arduino/C++" in page and "JavaScript" in page  # language legend
    assert "height: 600px" in page


def test_import_cycles_do_not_break_the_layout():
    graph = make_graph(["a.py", "b.py", "c.py"], [("a.py", "b.py"), ("b.py", "a.py"), ("c.py", "a.py")])
    nodes = nodes_by_id(GraphVisualizer.generate_architecture_graph_html(graph))
    assert nodes["a.py"]["level"] == nodes["b.py"]["level"] < nodes["c.py"]["level"]


def test_large_graphs_are_capped_with_a_visible_note():
    files = [f"mod_{i:03}.py" for i in range(250)]
    graph = make_graph(["core.py", *files], [(f, "core.py") for f in files])
    impact = GraphVisualizer.generate_impact_graph_html(graph, make_report("core.py", files))
    architecture = GraphVisualizer.generate_architecture_graph_html(graph)
    for page in (impact, architecture):
        nodes = nodes_by_id(page)
        assert len(nodes) == MAX_NODES and "core.py" in nodes
        assert f"{251 - MAX_NODES} of 251 are hidden" in re.search(r'<span id="note">(.*?)</span>', page)[1]
        assert all(a in nodes and b in nodes for a, b in page_data(page)["edges"])
        boxes = [(n["x"], n["y"]) for n in nodes.values()]
        assert not any(
            abs(x1 - x2) < BOX_W and abs(y1 - y2) < BOX_H
            for i, (x1, y1) in enumerate(boxes) for x2, y2 in boxes[:i]
        )


def test_small_graphs_have_no_hidden_note(doctor):
    assert '<span id="note"></span>' in GraphVisualizer.generate_architecture_graph_html(doctor.graph)


def test_files_with_the_same_name_get_distinct_labels():
    graph = make_graph(["a/util.py", "b/util.py"], [("a/util.py", "b/util.py")])
    labels = {n["label"] for n in nodes_by_id(GraphVisualizer.generate_architecture_graph_html(graph)).values()}
    assert labels == {"a/util.py", "b/util.py"}


def test_empty_report(doctor):
    empty = doctor.impact_analyzer.analyze_changeset(changed_files=[])
    data = page_data(GraphVisualizer.generate_impact_graph_html(doctor.graph, empty))
    assert data["nodes"] == [] and data["empty"].startswith("Nothing to show")


def test_page_works_offline(doctor):
    page = GraphVisualizer.generate_architecture_graph_html(doctor.graph)
    assert not re.search(r"""(src|href)\s*=|url\(["']?http|@import|\bfetch\(""", page)
    assert set(re.findall(r"https?://[^\s\"']+", page)) == {"http://www.w3.org/2000/svg"}  # XML namespace only
    assert "default-src 'none'" in page


class _Tags(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.tags = []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)


def test_repository_names_cannot_inject_markup():
    evil = "</script><script>alert(1)</script><img src=x onerror=alert(1)>&\u2028.py"
    graph = make_graph([evil, "ok.py"], [("ok.py", evil)])
    risk = RiskItem(RiskCategory.SECURITY, RiskSeverity.HIGH, "<b>title</b>", "", evil, 3)
    report = make_report(evil, ["ok.py"], detailed_risks=[risk])
    report.whole_file, report.target_symbols = False, ["<svg onload=alert(1)>"]
    clean = GraphVisualizer.generate_impact_graph_html(
        make_graph(["a.py", "ok.py"], [("ok.py", "a.py")]), make_report("a.py", ["ok.py"])
    )
    for page in (
        GraphVisualizer.generate_impact_graph_html(graph, report),
        GraphVisualizer.generate_architecture_graph_html(graph),
    ):
        assert not {"img", "b"} & set(_Tags(page).tags)
        assert _Tags(page).tags.count("script") == _Tags(clean).tags.count("script") == 2
        payload = re.search(r'id="graph-data">(.*?)</script>', page, re.S)[1]
        assert not set("<>&\u2028\u2029") & set(payload)
        assert evil in nodes_by_id(page)  # still intact once parsed
        assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", page)
