"""
End-to-end integration tests for CodebaseDoctor.
"""

import ast
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import MagicMock

from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.llm_provider import BaseLLMProvider
from codebase_doctor.test_runner import TestRunner


def test_doctor_init_and_scan_are_fast_without_eager_llm_probe(monkeypatch):
    """CodebaseDoctor.__init__ and scan() must not probe Ollama eagerly and must finish fast."""
    for env_var in ("GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    def fail_if_probed(*args, **kwargs):
        raise AssertionError("CodebaseDoctor.__init__/scan() must not eagerly probe Ollama")

    monkeypatch.setattr("httpx.get", fail_if_probed)

    start = time.perf_counter()
    doctor = CodebaseDoctor(repo_path="demo_repo")
    assert doctor._llm is None
    stats = doctor.scan()
    elapsed = time.perf_counter() - start

    assert doctor._llm is None
    assert elapsed < 2.0
    assert stats["total_files"] >= 6
    assert stats["total_nodes"] > 20
    assert len(doctor.get_all_risks()) > 0


def test_generate_and_run_tests_uses_ephemeral_dir_by_default(tmp_path):
    """generate_and_run_tests must write to an ephemeral dir by default and only mutate repo when save_to_repo=True."""
    repo_dir = tmp_path / "clean_repo"
    repo_dir.mkdir()
    (repo_dir / "calculator.py").write_text(
        "class Calculator:\n"
        "    def add(self, a: int, b: int) -> int:\n"
        "        return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "consumer.py").write_text(
        "from calculator import Calculator\n\n"
        "def sum_pair(x: int, y: int) -> int:\n"
        "    return Calculator().add(x, y)\n",
        encoding="utf-8",
    )

    doctor = CodebaseDoctor(repo_path=str(repo_dir))
    doctor.scan()
    report = doctor.analyze_change("calculator.py")

    execution, test_path = doctor.generate_and_run_tests(report)
    assert not test_path.resolve().is_relative_to(repo_dir.resolve())
    assert not test_path.resolve().is_relative_to(tmp_path.resolve())
    assert not (repo_dir / "tests").exists()
    assert test_path.exists()
    assert execution.total > 0
    assert execution.passed >= 1
    assert execution.failed == 0

    saved_exec, saved_path = doctor.generate_and_run_tests(report, save_to_repo=True)
    assert saved_path.resolve().is_relative_to((repo_dir / "tests").resolve())
    assert saved_path.exists()
    assert saved_exec.total > 0
    assert saved_exec.passed >= 1
    assert saved_exec.failed == 0


def test_generated_tests_handle_nested_modules_and_constructor_args(tmp_path):
    """Nested modules (src/worker.py) and required constructor args must import and pass cleanly."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "worker.py").write_text(
        "class Worker:\n"
        "    def __init__(self, cfg: dict):\n"
        "        self.endpoint = cfg['endpoint']\n\n"
        "    def run(self, payload: str) -> str:\n"
        "        return f\"{self.endpoint}:{payload}\"\n\n"
        "def build_tag(prefix: str, count: int) -> str:\n"
        "    return f\"{prefix}-{count}\"\n",
        encoding="utf-8",
    )

    doctor = CodebaseDoctor(repo_path=str(tmp_path))
    doctor.scan()
    report = doctor.analyze_change("src/worker.py")

    execution, test_path = doctor.generate_and_run_tests(report)
    assert test_path.exists()
    assert "ModuleNotFoundError" not in execution.raw_output
    assert "No module named 'worker'" not in execution.raw_output
    assert "TypeError" not in execution.raw_output
    assert "KeyError" not in execution.raw_output
    assert execution.total > 0
    assert execution.passed >= 1
    assert execution.failed == 0
    assert execution.pass_rate == 100.0


def test_generated_tests_skip_missing_third_party_but_fail_on_internal_errors(tmp_path):
    """Missing third-party packages must SKIP without false passes; broken internal imports must FAIL."""
    (tmp_path / "ext_consumer.py").write_text(
        "import nonexistent_third_party_pkg_xyz\n\n"
        "def fetch_remote():\n"
        "    return nonexistent_third_party_pkg_xyz.get()\n",
        encoding="utf-8",
    )
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "broken_internal.py").write_text(
        "from .local_missing import Foo\n\n"
        "def run_local():\n"
        "    return Foo()\n",
        encoding="utf-8",
    )

    doctor = CodebaseDoctor(repo_path=str(tmp_path))
    doctor.scan()

    ext_report = doctor.analyze_change("ext_consumer.py")
    ext_exec, _ = doctor.generate_and_run_tests(ext_report)
    assert ext_exec.total > 0
    assert ext_exec.skipped > 0
    assert ext_exec.failed == 0
    assert ext_exec.passed == 0

    internal_report = doctor.analyze_change("pkg/broken_internal.py")
    internal_exec, _ = doctor.generate_and_run_tests(internal_report)
    assert internal_exec.total > 0
    assert internal_exec.failed > 0
    assert internal_exec.passed == 0


def test_test_runner_resolves_local_venv_and_scoped_pythonpath(monkeypatch, tmp_path):
    """TestRunner detects repo_root/.venv (falling back to sys.executable) and includes scan_root + repo_root."""
    runner_plain = TestRunner(tmp_path)
    assert runner_plain.resolve_python_executable() == sys.executable

    venv_dir = tmp_path / ".venv"
    py_exe = venv_dir / ("Scripts" if sys.platform == "win32" else "bin") / (
        "python.exe" if sys.platform == "win32" else "python"
    )
    py_exe.parent.mkdir(parents=True)
    py_exe.write_text("", encoding="utf-8")

    captured_cmds = []
    captured_envs = []

    def fake_run(cmd, **kwargs):
        captured_cmds.append(cmd)
        captured_envs.append(kwargs.get("env", {}))
        if cmd[1:] == ["-m", "pytest", "--version"]:
            return MagicMock(returncode=0, stdout="pytest 8.0", stderr="")
        return MagicMock(returncode=0, stdout="test_a.py::test_x PASSED\n1 passed in 0.01s\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    scan_sub = tmp_path / "packages" / "subpkg"
    scan_sub.mkdir(parents=True)
    scoped_runner = TestRunner(tmp_path, scan_root=scan_sub)

    assert scoped_runner.resolve_python_executable() == str(py_exe)
    execution = scoped_runner.run_tests(tmp_path / "dummy_test.py")
    assert execution.passed == 1
    pp_entries = captured_envs[-1]["PYTHONPATH"].split(os.pathsep)
    assert str(scan_sub.resolve()) in pp_entries
    assert str(tmp_path.resolve()) in pp_entries


def test_doctor_full_workflow():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    stats = doctor.scan()

    assert stats["total_files"] >= 6
    assert stats["total_nodes"] > 20

    # 1. Ask question via Graph-RAG (including multi-turn history forwarding)
    import re
    qa = doctor.ask("If I modify this authentication function, what else could break?")
    ans_clean = re.sub(r"\s+", " ", qa["answer"]).lower().replace("-", " ")
    assert "architectural" in ans_clean or "blast radius" in ans_clean or "break" in ans_clean or "impact" in ans_clean
    assert len(qa["retrieved_nodes"]) > 0
    assert "used_fallback" in qa
    assert "provider_error" in qa

    # 2. Run Impact Analysis
    report = doctor.analyze_change("payment_service.py")
    assert report.blast_radius_score > 0
    assert len(report.suggested_tests) >= 3

    # 3. Generate & Run tests in ephemeral dir without touching demo_repo/tests/
    execution, test_path = doctor.generate_and_run_tests(report)
    assert not test_path.resolve().is_relative_to(Path("demo_repo").resolve())
    assert not list((Path("demo_repo") / "tests").glob("test_generated_*.py"))
    assert execution.total > 0
    assert execution.passed >= 1
    assert execution.pass_rate >= 80.0

    # 4. Verify 2-pass indexing captured all inter-file dependencies
    assert stats["total_file_dependencies"] >= 6
    assert ("order_service.py", "payment_service.py") in doctor.graph.file_level_graph.edges
    assert ("invoice_service.py", "payment_service.py") in doctor.graph.file_level_graph.edges


def test_repo_manager_github_url_detection(monkeypatch, tmp_path):
    """Verify RepoManager automatically detects remote Git URLs and clones them."""
    from codebase_doctor.repo_manager import RepoManager

    monkeypatch.setenv("CODEBASE_DOCTOR_CACHE_DIR", str(tmp_path))
    mock_run = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr("subprocess.run", mock_run)

    # Test with URL
    mgr = RepoManager("https://github.com/octocat/Hello-World.git")
    assert mgr.is_cloned is True
    assert mgr.remote_url == "https://github.com/octocat/Hello-World.git"
    assert mock_run.called


def test_test_generator_produces_real_assertions(tmp_path):
    """Verify generated test suite contains real symbol-derived contracts without demo stubs or assert True."""
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()
    report = doctor.analyze_change("payment_service.py")

    code, path = doctor.test_generator.generate_tests_for_impact(
        report,
        output_dir=tmp_path,
        graph=doctor.graph,
        repo_root=doctor.repo_root,
    )

    assert path.parent == tmp_path
    assert path.exists()
    ast.parse(code)

    # Real symbol-derived contracts from graph symbols
    assert "PaymentService" in code
    assert "inspect.signature" in code
    assert "LOCAL_TOP_MODULES" in code

    # Must NOT have hollow assert True stubs or hardcoded demo_repo magic strings
    assert "assert True" not in code
    assert "in sys.modules or True" not in code
    assert "92.0" not in code
    assert "tx_123" not in code
    assert "tx_int_rf" not in code

    execution = doctor.test_runner.run_tests(path)
    assert execution.total > 0
    assert execution.passed >= 1
    assert execution.failed == 0


def test_test_generator_optional_llm_with_syntax_fallback(tmp_path):
    """use_llm=True validates LLM code via ast.parse and falls back to deterministic suite on syntax errors."""
    (tmp_path / "greeter.py").write_text(
        "def greet(name: str) -> str:\n    return f'Hello, {name}'\n",
        encoding="utf-8",
    )

    class GoodSpyLLM(BaseLLMProvider):
        def generate_chat(self, messages, system_prompt=None):
            return (
                "```python\n"
                "from pathlib import Path\n"
                "import sys\n"
                f"sys.path.insert(0, {repr(str(tmp_path.resolve()))})\n"
                "from greeter import greet\n\n"
                "def test_greet_llm():\n"
                "    assert greet('world') == 'Hello, world'\n"
                "```\n"
            )

    class BadSyntaxLLM(BaseLLMProvider):
        def generate_chat(self, messages, system_prompt=None):
            return "def test_broken(:\n    pass\n"

    doctor = CodebaseDoctor(repo_path=str(tmp_path), llm=GoodSpyLLM())
    doctor.scan()
    report = doctor.analyze_change("greeter.py")

    good_out = tmp_path / "out_good"
    good_code, good_path = doctor.test_generator.generate_tests_for_impact(
        report, output_dir=good_out, graph=doctor.graph, repo_root=doctor.repo_root, use_llm=True
    )
    assert "test_greet_llm" in good_code
    good_exec = doctor.test_runner.run_tests(good_path)
    assert good_exec.passed == 1 and good_exec.failed == 0

    doctor.llm = BadSyntaxLLM()
    bad_out = tmp_path / "out_bad"
    fallback_code, fallback_path = doctor.test_generator.generate_tests_for_impact(
        report, output_dir=bad_out, graph=doctor.graph, repo_root=doctor.repo_root, use_llm=True
    )
    ast.parse(fallback_code)
    assert "inspect.signature" in fallback_code
    bad_exec = doctor.test_runner.run_tests(fallback_path)
    assert bad_exec.passed >= 1 and bad_exec.failed == 0


def test_doctor_ask_forwards_history_and_uses_cached_risks(tmp_path):
    """CodebaseDoctor.ask forwards history to GraphRAG and uses scan-cached risks_by_file."""
    (tmp_path / "billing.py").write_text(
        "def calculate_fee(amount: float) -> float:\n"
        "    return amount * 0.15\n",
        encoding="utf-8",
    )

    recorded_histories = []

    class HistorySpyLLM(BaseLLMProvider):
        def generate_chat(self, messages, system_prompt=None):
            recorded_histories.append(list(messages))
            return "Grounded reply"

    doctor = CodebaseDoctor(repo_path=str(tmp_path), llm=HistorySpyLLM())
    doctor.scan()

    assert "billing.py" in doctor.risks_by_file
    assert doctor.rag.risks_by_file == doctor.risks_by_file

    res = doctor.ask(
        "What about edge cases?",
        history=[
            {"role": "user", "content": "How does calculate_fee work?"},
            {"role": "assistant", "content": "It multiplies amount by 0.15."},
        ],
    )
    assert res["answer"] == "Grounded reply"
    assert len(recorded_histories) == 1
    assert recorded_histories[0][0]["content"] == "How does calculate_fee work?"
    assert recorded_histories[0][1]["content"] == "It multiplies amount by 0.15."
    assert "What about edge cases?" in recorded_histories[0][2]["content"]


def test_generated_tests_handle_abc_and_typeddict_without_instantiation_crash(tmp_path):
    """Generated class tests must guard abc.ABC and TypedDict classes rather than calling cls() / isinstance()."""
    (tmp_path / "contracts.py").write_text(
        "from abc import ABC, abstractmethod\n"
        "from typing import TypedDict\n\n"
        "class AbstractStore(ABC):\n"
        "    @abstractmethod\n"
        "    def save(self, record: dict) -> bool:\n"
        "        ...\n\n"
        "class RecordPayload(TypedDict):\n"
        "    record_id: str\n"
        "    amount: int\n",
        encoding="utf-8",
    )

    doctor = CodebaseDoctor(repo_path=str(tmp_path))
    doctor.scan()
    report = doctor.analyze_change("contracts.py")

    execution, test_path = doctor.generate_and_run_tests(report)
    generated_code = test_path.read_text(encoding="utf-8")
    assert "inspect.isabstract" in generated_code
    assert "is_typeddict" in generated_code
    assert execution.total >= 2
    assert execution.passed >= 2
    assert execution.failed == 0
    assert execution.pass_rate == 100.0


def test_generated_integration_tests_import_downstream_from_hyphenated_dir(tmp_path):
    """Impacted downstream modules in non-identifier directories (e.g. my-service/consumer.py) must import cleanly."""
    (tmp_path / "core.py").write_text(
        "def ping(name: str) -> str:\n"
        "    return f'pong:{name}'\n",
        encoding="utf-8",
    )
    svc_dir = tmp_path / "my-service"
    svc_dir.mkdir()
    (svc_dir / "consumer.py").write_text(
        "from core import ping\n\n"
        "class ServiceConsumer:\n"
        "    def run(self) -> str:\n"
        "        return ping('ok')\n",
        encoding="utf-8",
    )

    doctor = CodebaseDoctor(repo_path=str(tmp_path))
    doctor.scan()
    report = doctor.analyze_change("core.py")

    assert any("consumer" in t for t in report.suggested_tests)
    execution, test_path = doctor.generate_and_run_tests(report)
    generated_code = test_path.read_text(encoding="utf-8")
    assert repr(str(svc_dir.resolve())) in generated_code
    assert "ModuleNotFoundError" not in execution.raw_output
    assert execution.total >= 2
    assert execution.passed >= 2
    assert execution.failed == 0
    assert execution.pass_rate == 100.0



