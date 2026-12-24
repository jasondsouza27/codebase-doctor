"""
Runs pytest in a subprocess and reads the outcome of each test from its JUnit XML report.
"""

import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List, Optional, Sequence, Union

from codebase_doctor.models import TestResult, TestSuiteExecution

NO_TESTS_COLLECTED = 5  # pytest exit code


class TestRunner:
    """Executes pytest suites and captures structured test outcomes."""
    __test__ = False

    def __init__(self, repo_root: Optional[Path] = None):
        self.repo_root = repo_root or Path.cwd()

    def run_tests(
        self, target_path: Union[Path, Sequence[Path]], timeout_seconds: int = 120
    ) -> TestSuiteExecution:
        """
        Runs pytest on one or more files/directories.

        Setup, teardown and collection errors count as failures. If pytest times out or
        stops before writing a report, the result is a single failed entry that says why.
        """
        paths = [target_path] if isinstance(target_path, (str, Path)) else list(target_path)
        label = ", ".join(map(str, paths))

        env = os.environ.copy()
        repo_str = str(self.repo_root.resolve())
        env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{env.get('PYTHONPATH', '')}"
        env.setdefault("PYTHONIOENCODING", "utf-8")
        # A stale .pyc would hide an edit made within the same second that keeps the file size,
        # and __pycache__ folders don't belong in the analysed repository.
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        start = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="codebase_doctor_", ignore_cleanup_errors=True) as tmp:
            report = Path(tmp) / "report.xml"
            cmd = [
                sys.executable, "-m", "pytest", "-v", "--tb=short", "-p", "no:cacheprovider",
                f"--junitxml={report}", *map(str, paths),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(self.repo_root),
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_seconds,
                    env=env,
                    check=False,
                )
            except subprocess.TimeoutExpired as e:
                output = e.stdout or ""
                if isinstance(output, bytes):
                    output = output.decode("utf-8", errors="replace")
                message = f"Test execution timed out after {timeout_seconds}s"
                return _failed_run(label, message, time.perf_counter() - start, f"{message}\n{output}")
            except OSError as e:
                return _failed_run(label, str(e), time.perf_counter() - start, str(e))

            duration = time.perf_counter() - start
            raw_output = proc.stdout + "\n" + proc.stderr
            try:
                cases = list(ET.parse(report).iter("testcase"))
            except (OSError, ET.ParseError):
                cases = []

        if not cases and proc.returncode not in (0, NO_TESTS_COLLECTED):
            reason = _first_line(proc.stderr) or f"pytest exited with code {proc.returncode}"
            return _failed_run(label, reason, duration, raw_output)

        results = [_result_from(case) for case in cases]
        skipped = sum(case.find("skipped") is not None for case in cases)
        passed = sum(r.passed for r in results)
        return TestSuiteExecution(
            total=len(results),
            passed=passed,
            failed=len(results) - passed - skipped,
            skipped=skipped,
            duration_sec=round(duration, 3),
            results=results,
            raw_output=raw_output,
        )


def _result_from(case: ET.Element) -> TestResult:
    problem = None
    for tag in ("failure", "error", "skipped"):
        node = case.find(tag)
        if node is not None:
            problem = _problem_message(tag, node)
            break
    return TestResult(
        test_name=case.get("name", ""),
        passed=problem is None,
        duration_sec=float(case.get("time") or 0.0),
        error_message=problem,
    )


def _problem_message(tag: str, node: ET.Element) -> str:
    """One-line reason; the full traceback stays in raw_output."""
    message = _first_line(node.get("message", ""))
    if tag == "skipped":
        return f"Skipped: {message}" if message else "Skipped"
    if message == "collection failure":
        # The attribute says nothing useful; the exception is on the last "E" line of the body.
        errors: List[str] = [line[1:].strip() for line in (node.text or "").splitlines() if line.startswith("E ")]
        return f"Collection error: {errors[-1]}" if errors else "Collection error"
    return message or f"Test {tag}"


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _failed_run(label: str, message: str, duration: float, raw_output: str) -> TestSuiteExecution:
    duration = round(duration, 3)
    return TestSuiteExecution(
        total=1,
        passed=0,
        failed=1,
        skipped=0,
        duration_sec=duration,
        results=[TestResult(test_name=label, passed=False, duration_sec=duration, error_message=message)],
        raw_output=raw_output,
    )
