"""
Unit tests for ImpactAnalyzer and ReportGenerator.
"""

from pathlib import Path

from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.graph import CodeGraph
from codebase_doctor.impact import ImpactAnalyzer
from codebase_doctor.models import (
    ChangesetImpactReport,
    DependencyEdge,
    EdgeType,
    ImpactNode,
    ImpactReport,
    Symbol,
    SymbolType,
    TestResult,
    TestSuiteExecution,
)
from codebase_doctor.reporter import ReportGenerator


def test_impact_analyzer_demo_repo():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()

    report = doctor.analyze_change("payment_service.py")

    assert report.target_symbols[0] == "PaymentService"
    assert report.blast_radius_score > 30.0

    # Ensure high-level dependents exist
    file_stems = [f for f in report.affected_files]
    assert any("order" in str(f).lower() for f in file_stems)
    assert any("invoice" in str(f).lower() for f in file_stems)

    # Real detected risks (refund check missing in payment_service, float math in invoice_service)
    assert any("refund" in r.lower() for r in report.risk_areas)
    assert any("currency" in r.lower() or "float" in r.lower() for r in report.risk_areas)

    # Real symbol/risk-derived suggested tests (no hardcoded demo_repo stubs)
    assert len(report.suggested_tests) >= 3
    assert "test_refund_after_partial_payment" not in report.suggested_tests
    assert any("payment_service" in t or "calculate_refund" in t for t in report.suggested_tests)


def test_impact_analyzer_no_hardcoded_fake_risks_on_clean_files(tmp_path):
    (tmp_path / "payment_helpers.py").write_text(
        "def format_label(code: str) -> str:\n    return code.strip().upper()\n",
        encoding="utf-8",
    )
    (tmp_path / "auth_helpers.py").write_text(
        "def normalize_username(name: str) -> str:\n    return name.strip().lower()\n",
        encoding="utf-8",
    )

    doctor = CodebaseDoctor(repo_path=str(tmp_path))
    doctor.scan()

    pay_report = doctor.analyze_change("payment_helpers.py")
    auth_report = doctor.analyze_change("auth_helpers.py")

    for rep in (pay_report, auth_report):
        assert "Currency conversion" not in rep.risk_areas
        assert "Refund calculation" not in rep.risk_areas
        assert "Insecure Cryptographic Randomness" not in rep.risk_areas
        assert "test_refund_after_partial_payment" not in rep.suggested_tests


def test_impact_analyzer_reads_files_from_repo_root(tmp_path):
    billing_file = tmp_path / "billing.py"
    billing_file.write_text(
        "def compute_fee(amount):\n    return amount * 1.5\n",
        encoding="utf-8",
    )
    app_file = tmp_path / "app.py"
    app_file.write_text(
        "from billing import compute_fee\n\ndef run():\n    return compute_fee(10)\n",
        encoding="utf-8",
    )

    graph = CodeGraph()
    # Populate graph symbols without inline source_code so analyzer must read via repo_root
    graph.add_symbol(
        Symbol(
            name="compute_fee",
            qualified_name="billing.compute_fee",
            symbol_type=SymbolType.FUNCTION,
            file_path="billing.py",
            line_start=1,
            line_end=2,
            source_code="",
        )
    )
    graph.add_symbol(
        Symbol(
            name="run",
            qualified_name="app.run",
            symbol_type=SymbolType.FUNCTION,
            file_path="app.py",
            line_start=3,
            line_end=4,
            source_code="",
        )
    )
    graph.add_edge(
        DependencyEdge(
            source="app.run",
            target="billing.compute_fee",
            edge_type=EdgeType.CALLS,
        )
    )
    graph.rebuild_file_level_graph()

    assert Path.cwd().resolve() != tmp_path.resolve()
    analyzer = ImpactAnalyzer(graph=graph, repo_root=tmp_path)
    report = analyzer.analyze_change("billing.py")

    assert any("float" in r.title.lower() or "currency" in r.title.lower() for r in report.detailed_risks)


def test_reporter_escapes_html_output(tmp_path):
    xss = "<script>alert(1)</script>"
    impact_report = ImpactReport(
        target_file=f"src/{xss}.py",
        target_symbols=[f"Sym{xss}"],
        affected_components=[
            ImpactNode(
                symbol_name=f"Comp{xss}",
                file_path=f"dep/{xss}.py",
                symbol_type=SymbolType.CLASS,
                depth=1,
            )
        ],
        affected_files=[f"dep/{xss}.py"],
        blast_radius_score=42.0,
        risk_areas=[f"Risk {xss}"],
        suggested_tests=[f"test_{xss}"],
    )
    execution = TestSuiteExecution(
        total=1,
        passed=0,
        failed=1,
        skipped=0,
        duration_sec=0.1,
        results=[
            TestResult(
                test_name=f"test_{xss}",
                passed=False,
                duration_sec=0.1,
                error_message=f"Assertion failed: {xss}",
            )
        ],
    )

    reporter = ReportGenerator()
    single_html_path = tmp_path / "single.html"
    reporter.export_html(impact_report, single_html_path, execution)
    single_html = single_html_path.read_text(encoding="utf-8")

    assert "<script>alert(1)</script>" not in single_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in single_html
    assert "github.com/codebase-doctor" not in single_html

    cs_report = ChangesetImpactReport(
        changed_files=[f"src/{xss}.py"],
        target_symbols=[f"Sym{xss}"],
        affected_components=impact_report.affected_components,
        affected_files=impact_report.affected_files,
        blast_radius_score=55.0,
        risk_areas=[f"Risk {xss}"],
        suggested_tests=[f"test_{xss}"],
        per_file_reports={f"src/{xss}.py": impact_report},
    )
    cs_html_path = tmp_path / "changeset.html"
    reporter.export_changeset_html(cs_report, cs_html_path, execution)
    cs_html = cs_html_path.read_text(encoding="utf-8")

    assert "<script>alert(1)</script>" not in cs_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in cs_html
    assert "github.com/codebase-doctor" not in cs_html

    pr_md = reporter.generate_pr_markdown(cs_report, execution)
    assert "github.com/codebase-doctor" not in pr_md
    assert "Automated Architectural Safeguard Report" not in pr_md


def test_formatting_helpers_normalize_dedup_and_tree():
    from codebase_doctor.formatting import (
        collect_prominent_components,
        format_dependency_tree,
        normalize_component_name,
    )

    assert normalize_component_name("order_service") == "OrderService"
    assert normalize_component_name("PaymentService") == "PaymentService"
    assert normalize_component_name("  ") == ""

    nodes = [
        ImpactNode("order_service", "order_service.py", SymbolType.MODULE, depth=2),
        ImpactNode("OrderService", "order_service.py", SymbolType.CLASS, depth=1),
        ImpactNode("__init__", "__init__.py", SymbolType.MODULE, depth=1),
        ImpactNode("test_orders", "tests/test_orders.py", SymbolType.TEST, depth=1),
        ImpactNode("PaymentService", "payment_service.py", SymbolType.CLASS, depth=1),
    ]
    prominent = collect_prominent_components(
        affected_components=nodes,
        affected_files=["order_service.py", "invoice_service.py"],
        excluded_names=["PaymentService"],
    )
    assert prominent == [("OrderService", 1)]

    fallback = collect_prominent_components(
        affected_components=[],
        affected_files=["invoice_service.py", "tests/test_invoice.py", "__init__.py"],
        excluded_names=["PaymentService"],
    )
    assert fallback == [("InvoiceService", 1)]

    tree_depth = format_dependency_tree(
        "Root",
        [("Alpha", 1), ("Beta", 2)],
        show_depth=True,
    )
    assert tree_depth == ["Root", " ├── Alpha", " └── Beta (depth 2)"]

    tree_empty = format_dependency_tree(
        "Root",
        [],
        show_depth=True,
        empty_label="(None)",
    )
    assert tree_empty == ["Root", " └── (None)"]


def test_impact_analyzer_structural_risk_signals():
    graph = CodeGraph()
    core_sym = Symbol(
        name="CoreEngine",
        qualified_name="core.CoreEngine",
        symbol_type=SymbolType.CLASS,
        file_path="core.py",
        line_start=1,
        line_end=50,
        complexity=12,
        source_code="",
    )
    svc_a = Symbol(
        name="ServiceA",
        qualified_name="svc_a.ServiceA",
        symbol_type=SymbolType.CLASS,
        file_path="svc_a.py",
        line_start=1,
        line_end=20,
        source_code="",
    )
    svc_b = Symbol(
        name="ServiceB",
        qualified_name="svc_b.ServiceB",
        symbol_type=SymbolType.CLASS,
        file_path="svc_b.py",
        line_start=1,
        line_end=20,
        source_code="",
    )
    for sym in (core_sym, svc_a, svc_b):
        graph.add_symbol(sym)

    # ServiceA and ServiceB depend on CoreEngine, plus a cycle between core.py and svc_a.py
    graph.add_edge(DependencyEdge("svc_a.ServiceA", "core.CoreEngine", EdgeType.CALLS))
    graph.add_edge(DependencyEdge("svc_b.ServiceB", "core.CoreEngine", EdgeType.CALLS))
    graph.add_edge(DependencyEdge("core.CoreEngine", "svc_a.ServiceA", EdgeType.CALLS))
    graph.rebuild_file_level_graph()

    analyzer = ImpactAnalyzer(graph=graph)
    report = analyzer.analyze_change("./core.py")

    assert report.target_file == "core.py"
    assert any("centrality" in r.lower() for r in report.risk_areas)
    assert any("circular dependency" in r.lower() for r in report.risk_areas)
    assert any("cyclomatic complexity" in r.lower() and "12" in r for r in report.risk_areas)


def test_impact_analyzer_repo_root_precedence_and_latin1_fallback(tmp_path):
    # Create app.py inside tmp_path (same relative name as CWD's app.py) encoded in latin-1
    repo_app = tmp_path / "app.py"
    latin1_source = "# caf\xe9 billing\ndef compute_fee(amount):\n    return amount * 1.5\n"
    repo_app.write_bytes(latin1_source.encode("latin-1"))

    assert (Path.cwd() / "app.py").exists()

    graph = CodeGraph()
    graph.add_symbol(
        Symbol(
            name="compute_fee",
            qualified_name="app.compute_fee",
            symbol_type=SymbolType.FUNCTION,
            file_path="app.py",
            line_start=2,
            line_end=3,
            source_code="",
        )
    )
    graph.rebuild_file_level_graph()

    analyzer = ImpactAnalyzer(graph=graph, repo_root=tmp_path)
    report = analyzer.analyze_change("./app.py")

    assert report.target_file == "app.py"
    assert any("float" in r.title.lower() or "currency" in r.title.lower() for r in report.detailed_risks)


def test_reporter_renders_skipped_tests_distinct_from_failures(tmp_path):
    from rich.console import Console

    skipped_res = TestResult(
        test_name="test_missing_dep",
        passed=False,
        duration_sec=0.01,
        error_message="Status: SKIPPED",
    )
    passed_res = TestResult(
        test_name="test_ok",
        passed=True,
        duration_sec=0.01,
        error_message=None,
    )
    failed_res = TestResult(
        test_name="test_broken",
        passed=False,
        duration_sec=0.01,
        error_message="Status: FAILED",
    )

    assert skipped_res.skipped is True
    assert skipped_res.status == "SKIP"
    assert passed_res.skipped is False
    assert passed_res.status == "PASS"
    assert failed_res.skipped is False
    assert failed_res.status == "FAIL"

    impact_report = ImpactReport(
        target_file="ext_consumer.py",
        target_symbols=["fetch_remote"],
        affected_components=[],
        affected_files=[],
        blast_radius_score=10.0,
        risk_areas=[],
        suggested_tests=["test_missing_dep"],
    )
    cs_report = ChangesetImpactReport(
        changed_files=["ext_consumer.py"],
        target_symbols=["fetch_remote"],
        affected_components=[],
        affected_files=[],
        blast_radius_score=10.0,
        risk_areas=[],
        suggested_tests=["test_missing_dep"],
        per_file_reports={"ext_consumer.py": impact_report},
    )

    # All-skipped execution must never show FAIL / FAILED
    skip_only_exec = TestSuiteExecution(
        total=1,
        passed=0,
        failed=0,
        skipped=1,
        duration_sec=0.05,
        results=[skipped_res],
    )

    rec_console = Console(record=True)
    reporter = ReportGenerator(console=rec_console)
    reporter.print_terminal_report(impact_report, skip_only_exec)
    term_out = rec_console.export_text()
    assert "SKIPPED" in term_out
    assert "FAILED" not in term_out

    md_out = reporter.generate_markdown(impact_report, skip_only_exec)
    assert "| `test_missing_dep` | SKIPPED |" in md_out
    assert "| FAIL |" not in md_out

    pr_out = reporter.generate_pr_markdown(cs_report, skip_only_exec)
    assert "| `test_missing_dep` | SKIPPED |" in pr_out
    assert "SKIPPED (1)" in pr_out
    assert "FAIL" not in pr_out

    single_html_path = tmp_path / "skip_single.html"
    reporter.export_html(impact_report, single_html_path, skip_only_exec)
    single_html = single_html_path.read_text(encoding="utf-8")
    assert "<td class='skip'>SKIPPED</td>" in single_html
    assert "<td class='fail'>FAIL</td>" not in single_html

    cs_html_path = tmp_path / "skip_cs.html"
    reporter.export_changeset_html(cs_report, cs_html_path, skip_only_exec)
    cs_html = cs_html_path.read_text(encoding="utf-8")
    assert "<td class='skip'>SKIPPED</td>" in cs_html
    assert "<td class='fail'>FAIL</td>" not in cs_html

    # Mixed execution distinguishes PASS, SKIPPED, and FAIL cleanly
    mixed_exec = TestSuiteExecution(
        total=3,
        passed=1,
        failed=1,
        skipped=1,
        duration_sec=0.1,
        results=[passed_res, skipped_res, failed_res],
    )
    mixed_md = reporter.generate_markdown(impact_report, mixed_exec)
    assert "| `test_ok` | PASS |" in mixed_md
    assert "| `test_missing_dep` | SKIPPED |" in mixed_md
    assert "| `test_broken` | FAIL |" in mixed_md
