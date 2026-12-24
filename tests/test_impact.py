"""
Unit tests for ImpactAnalyzer.
"""

from codebase_doctor.doctor import CodebaseDoctor


def test_impact_analyzer_demo_repo():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()

    report = doctor.analyze_change("payment_service.py")

    assert report.target_symbols[0] == "PaymentService"
    # 4 of the other production files depend on payment_service.py
    assert report.blast_radius_score > 30.0

    # Ensure high-level dependents exist
    file_stems = [f for f in report.affected_files]

    assert any("order" in str(f).lower() for f in file_stems)
    assert any("invoice" in str(f).lower() for f in file_stems)

    # Risk areas come from findings the scanner actually made
    titles = {r.title for r in report.detailed_risks}
    assert set(report.risk_areas) == titles
    assert "Currency Conversion Float Precision Risk" in report.risk_areas
    assert "Refund Calculation Boundary Check Missing" in report.risk_areas

    # Suggested tests are the ones the generator will write, derived from real call sites
    assert "test_import_payment_service" in report.suggested_tests
    assert "test_refund_service_l26_calls_paymentservice_refund" in report.suggested_tests
    assert "test_order_service_l46_calls_paymentservice_process_payment" in report.suggested_tests


def test_impact_risk_areas_empty_when_nothing_found(tmp_path):
    (tmp_path / "util.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("from util import add\n\nprint(add(1, 2))\n", encoding="utf-8")
    doctor = CodebaseDoctor(repo_path=str(tmp_path))
    doctor.scan()
    report = doctor.analyze_change("util.py")
    assert report.risk_areas == []
    assert "test_app_l3_calls_add" in report.suggested_tests
