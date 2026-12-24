"""
End-to-end integration tests for CodebaseDoctor.
"""

from codebase_doctor.doctor import CodebaseDoctor


def test_doctor_full_workflow():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    stats = doctor.scan()

    assert stats["total_files"] >= 6
    assert stats["total_nodes"] > 20

    # 1. Ask question via Graph-RAG
    qa = doctor.ask("If I modify this authentication function, what else could break?")
    assert qa["used_llm"] is False
    assert len(qa["retrieved_nodes"]) > 0
    assert any("auth" in n.lower() for n in qa["retrieved_nodes"])
    assert "called directly by" in qa["answer"].lower() or "no callers" in qa["answer"].lower()

    # 2. Run Impact Analysis
    report = doctor.analyze_change("payment_service.py")
    assert report.blast_radius_score > 0
    assert len(report.suggested_tests) >= 3

    # 3. Generate & Run tests
    execution, test_path = doctor.generate_and_run_tests(report)
    assert execution.total == len(report.suggested_tests)
    assert execution.failed == 0

    # 4. Verify 2-pass indexing captured all inter-file dependencies
    assert stats["total_file_dependencies"] >= 6
    assert ("order_service.py", "payment_service.py") in doctor.graph.file_level_graph.edges
    assert ("invoice_service.py", "payment_service.py") in doctor.graph.file_level_graph.edges


def test_repo_manager_github_url_detection(monkeypatch):
    """Verify RepoManager automatically detects remote Git URLs and clones them."""
    from unittest.mock import MagicMock
    from codebase_doctor.repo_manager import RepoManager

    mock_run = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr("subprocess.run", mock_run)

    # Test with URL
    mgr = RepoManager("https://github.com/octocat/Hello-World.git")
    assert mgr.is_cloned is True
    assert mgr.remote_url == "https://github.com/octocat/Hello-World.git"
    assert mock_run.called


def test_generator_writes_one_test_per_planned_check(tmp_path):
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()
    report = doctor.analyze_change("payment_service.py")

    code, path = doctor.test_generator.generate_tests_for_impact(report, output_dir=tmp_path)

    assert path.parent == tmp_path
    for name in report.suggested_tests:
        assert f"def {name}():" in code
    assert "assert True" not in code
    compile(code, str(path), "exec")
