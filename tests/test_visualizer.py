"""
Unit and integration tests for GraphVisualizer (Interactive Force-Directed Graph).
"""

from pathlib import Path
from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.models import ChangesetImpactReport, ImpactNode, ImpactReport, Symbol, SymbolType
from codebase_doctor.visualizer import GraphVisualizer


def test_visualizer_single_file_impact():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()

    report = doctor.analyze_change("payment_service.py")
    html_out = GraphVisualizer.generate_impact_graph_html(doctor.graph, report, height=500)

    # 1. HTML structure and vis-network presence
    assert "<!DOCTYPE html>" in html_out
    assert "vis-network" in html_out
    assert 'id="network-canvas"' in html_out
    assert 'id="custom-tooltip"' in html_out

    # 2. Node styling: Ground Zero (Red), Depth 1 (Orange), clean dark obsidian canvas (no neon glow)
    assert "#dc2626" in html_out  # Red Ground Zero
    assert "#ea580c" in html_out  # Orange Depth 1
    assert "#0e1117" in html_out  # Seamless dark slate canvas
    assert "#161b22" in html_out  # Dark chrome toolbar/legend surface
    assert "#0b1120" not in html_out
    assert "radial-gradient" not in html_out

    # 3. Tooltips include required metadata
    assert "Cyclomatic Complexity" in html_out
    assert "Language:" in html_out
    assert "Risk Flags:" in html_out
    assert "Lines:" in html_out

    # 4. Interactive controls present (including Tree View & Edge Labels toggles)
    assert "btn-physics" in html_out
    assert "btn-layout" in html_out
    assert "btn-labels" in html_out
    assert "btn-zoom-in" in html_out
    assert "btn-fit" in html_out
    assert "node-search" in html_out
    assert "Impact Tiers:" in html_out


def test_visualizer_changeset_impact():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()

    cs_report = doctor.impact_analyzer.analyze_changeset(
        changed_files=["payment_service.py", "order_service.py"]
    )

    html_out = GraphVisualizer.generate_impact_graph_html(doctor.graph, cs_report, height=520)

    assert "<!DOCTYPE html>" in html_out
    assert "payment_service.py" in html_out or "PaymentService" in html_out
    assert "order_service.py" in html_out or "OrderService" in html_out

    # Both changed files should be Ground Zero (Red)
    assert "#dc2626" in html_out

    # Downstream dependents should be in Orange or Yellow
    assert "#ea580c" in html_out or "#ca8a04" in html_out


def test_visualizer_architecture_graph():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()

    arch_html = GraphVisualizer.generate_architecture_graph_html(doctor.graph, height=600)

    assert "<!DOCTYPE html>" in arch_html
    assert "vis-network" in arch_html
    assert "network-canvas" in arch_html
    assert "PageRank" in arch_html
    assert "btn-modules" in arch_html
    assert "Architecture:" in arch_html
    assert "Box = Module" in arch_html
    assert arch_html.count("</span>Python</span>") == 1
    assert arch_html.lower().count("python</span>") == 1

    import json
    import re
    m_edges = re.search(r"var rawEdges = (\[.*?\]);", arch_html)
    assert m_edges is not None
    edges = json.loads(m_edges.group(1))
    assert edges
    # Edge labels hidden by default to avoid canvas overlap, with rawLabel preserved for hover/focus/toggle
    assert all(e["label"] == "" and e.get("rawLabel") for e in edges)


def test_visualizer_filters_external_stdlib_and_separates_tiers():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()

    report = doctor.analyze_change("payment_service.py")
    html_out = GraphVisualizer.generate_impact_graph_html(doctor.graph, report, height=500)

    import json
    import re
    m = re.search(r"var rawNodes = (\[.*?\]);", html_out)
    assert m is not None
    nodes = json.loads(m.group(1))

    node_ids = [n["id"] for n in nodes]
    # No standard library types in graph nodes
    assert "typing.Any" not in node_ids
    assert "typing.Dict" not in node_ids
    assert "typing.Optional" not in node_ids
    assert "__init__" not in node_ids

    # Direct dependents must have group 'depth_1' and NOT 'surrounding'
    groups_by_id = {n["id"]: n["group"] for n in nodes}
    assert groups_by_id.get("InvoiceService") == "depth_1"
    assert groups_by_id.get("OrderService") == "depth_1"
    assert groups_by_id.get("NotificationService") == "depth_1"
    assert groups_by_id.get("RefundService") == "depth_1"


def test_visualizer_empty_report():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()

    empty_report = doctor.impact_analyzer.analyze_changeset(changed_files=[])
    html_out = GraphVisualizer.generate_impact_graph_html(doctor.graph, empty_report, height=500)
    assert "<!DOCTYPE html>" in html_out
    assert "No Components in Graph" in html_out or "No modified or impacted" in html_out


def test_visualizer_escapes_script_breakout_in_json():
    import json
    import re
    from codebase_doctor.graph import CodeGraph

    payload = "</script><script>alert(1)</script>"
    graph = CodeGraph()
    sym = Symbol(
        name=f"fn_{payload}",
        qualified_name=f"mod.fn_{payload}",
        symbol_type=SymbolType.FUNCTION,
        file_path=f"src/{payload}.py",
        line_start=1,
        line_end=5,
        source_code="",
    )
    graph.add_symbol(sym)
    graph.rebuild_file_level_graph()

    report = ImpactReport(
        target_file=sym.file_path,
        target_symbols=[sym.qualified_name],
        affected_components=[
            ImpactNode(
                symbol_name=f"Comp_{payload}",
                file_path=f"dep/{payload}.py",
                symbol_type=SymbolType.FUNCTION,
                depth=1,
            )
        ],
        affected_files=[f"dep/{payload}.py"],
        blast_radius_score=25.0,
        risk_areas=[f"Risk {payload}"],
        suggested_tests=["test_safe"],
    )

    impact_html = GraphVisualizer.generate_impact_graph_html(graph, report, height=500)
    arch_html = GraphVisualizer.generate_architecture_graph_html(graph, height=500)

    for html_out in (impact_html, arch_html):
        assert "</script><script>alert(1)</script>" not in html_out
        assert "<script>alert(1)</script>" not in html_out

        # Extract the inline data script block and ensure no </script> breaks it prematurely
        script_blocks = re.findall(r"<script[^>]*>(.*?)</script>", html_out, flags=re.DOTALL | re.IGNORECASE)
        data_block = next((blk for blk in script_blocks if "var rawNodes =" in blk), None)
        assert data_block is not None
        assert "</script" not in data_block.lower()

        m_nodes = re.search(r"var rawNodes = (\[.*?\]);", data_block)
        m_edges = re.search(r"var rawEdges = (\[.*?\]);", data_block)
        assert m_nodes is not None and m_edges is not None
        parsed_nodes = json.loads(m_nodes.group(1))
        json.loads(m_edges.group(1))
        assert any(payload in n["id"] for n in parsed_nodes)
