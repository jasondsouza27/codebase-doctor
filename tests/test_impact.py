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
