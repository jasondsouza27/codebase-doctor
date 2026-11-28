"""
Automated Test Runner
Executes Pytest in a subprocess, parses stdout/stderr, and returns structured execution metrics.
"""

import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

from codebase_doctor.models import TestResult, TestSuiteExecution


class TestRunner:
    """Executes pytest suites and captures structured test outcomes."""
    __test__ = False

    def __init__(
        self,
        repo_root: Optional[Path] = None,
        scan_root: Optional[Path] = None,
        extra_python_paths: Optional[List[Path]] = None,
    ):
        self.repo_root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
        self.scan_root = Path(scan_root).resolve() if scan_root else self.repo_root
        self.extra_python_paths = [Path(p).resolve() for p in (extra_python_paths or [])]

    def _candidate_venv_dirs(self) -> List[Path]:
        dirs: List[Path] = [self.repo_root / ".venv", self.repo_root / "venv"]
        if self.scan_root != self.repo_root:
            dirs.extend([self.scan_root / ".venv", self.scan_root / "venv"])
        return dirs

    @staticmethod
    def _python_in_venv(venv_dir: Path) -> List[Path]:
        if sys.platform == "win32":
            return [
                venv_dir / "Scripts" / "python.exe",
                venv_dir / "bin" / "python",
            ]
        return [
            venv_dir / "bin" / "python",
            venv_dir / "bin" / "python3",
            venv_dir / "Scripts" / "python.exe",
        ]

    def resolve_python_executable(self) -> str:
        """
        Resolves the Python interpreter for pytest execution.
        Checks repo_root/.venv and repo_root/venv (with pytest available) before sys.executable.
        """
        for venv_dir in self._candidate_venv_dirs():
            if not venv_dir.is_dir():
                continue
            for candidate in self._python_in_venv(venv_dir):
                if not (candidate.exists() and candidate.is_file()):
                    continue
                try:
                    probe = subprocess.run(
                        [str(candidate), "-m", "pytest", "--version"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=5,
                        check=False,
                    )
                    if probe.returncode == 0:
                        return str(candidate)
                except Exception:
                    continue
        return sys.executable

    def _build_pythonpath(self, existing: str) -> str:
        """Builds PYTHONPATH including scan_root, repo_root, and any existing entries."""
        entries: List[str] = []
        for path_obj in [self.scan_root, self.repo_root, *self.extra_python_paths]:
            path_str = str(path_obj)
            if path_str and path_str not in entries:
                entries.append(path_str)
        if existing:
            for item in existing.split(os.pathsep):
                if item and item not in entries:
                    entries.append(item)
        return os.pathsep.join(entries)

    def run_tests(self, target_path: Path, timeout_seconds: int = 60) -> TestSuiteExecution:
        """
        Runs pytest on the specified file or directory and parses the results.
        """
        start_time = time.time()
        python_exe = self.resolve_python_executable()
        cmd = [python_exe, "-m", "pytest", "-v", "--tb=short", str(target_path)]

        env = os.environ.copy()
        env["PYTHONPATH"] = self._build_pythonpath(env.get("PYTHONPATH", ""))

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                env=env,
                check=False,
            )
            raw_output = proc.stdout + "\n" + proc.stderr
            duration = time.time() - start_time
            return self._parse_pytest_output(raw_output, duration)
        except subprocess.TimeoutExpired:
            duration = time.time() - start_time
            return TestSuiteExecution(
                total=1,
                passed=0,
                failed=1,
                skipped=0,
                duration_sec=duration,
                results=[
                    TestResult(
                        test_name=str(target_path),
                        passed=False,
                        duration_sec=duration,
                        error_message=f"Test execution timed out after {timeout_seconds}s",
                    )
                ],
                raw_output=f"Timeout after {timeout_seconds} seconds.",
            )
        except Exception as e:
            duration = time.time() - start_time
            return TestSuiteExecution(
                total=1,
                passed=0,
                failed=1,
                skipped=0,
                duration_sec=duration,
                results=[
                    TestResult(
                        test_name=str(target_path),
                        passed=False,
                        duration_sec=duration,
                        error_message=str(e),
                    )
                ],
                raw_output=str(e),
            )

    def _parse_pytest_output(self, output: str, duration: float) -> TestSuiteExecution:
        """Parses Pytest verbose output to extract individual test statuses."""
        results: List[TestResult] = []
        passed = 0
        failed = 0
        skipped = 0

        # Pattern: test_file.py::test_name PASSED / FAILED / SKIPPED / ERROR
        line_pattern = re.compile(r"^(.*?)::(.*?)\s+(PASSED|FAILED|SKIPPED|ERROR)(.*)$")

        for line in output.splitlines():
            line_clean = line.strip()
            match = line_pattern.match(line_clean)
            if match:
                _, test_fn, status, _ = match.groups()
                is_pass = status == "PASSED"
                if is_pass:
                    passed += 1
                elif status in ("FAILED", "ERROR"):
                    failed += 1
                else:
                    skipped += 1

                results.append(
                    TestResult(
                        test_name=test_fn,
                        passed=is_pass,
                        duration_sec=0.01,
                        error_message=None if is_pass else f"Status: {status}",
                    )
                )

        total = passed + failed + skipped

        # Summary line fallback if verbose item lines weren't caught (e.g. collection errors)
        if total == 0:
            lower_out = output.lower()
            pass_match = re.search(r"(\d+)\s+passed", lower_out)
            if pass_match:
                passed = int(pass_match.group(1))
            fail_match = re.search(r"(\d+)\s+failed", lower_out)
            if fail_match:
                failed += int(fail_match.group(1))
            err_match = re.search(r"(\d+)\s+errors?", lower_out)
            if err_match:
                failed += int(err_match.group(1))
            skip_match = re.search(r"(\d+)\s+skipped", lower_out)
            if skip_match:
                skipped += int(skip_match.group(1))
            total = passed + failed + skipped

            if failed > 0 and not results:
                results.append(
                    TestResult(
                        test_name="pytest_collection",
                        passed=False,
                        duration_sec=round(duration, 3),
                        error_message="Status: ERROR",
                    )
                )

        return TestSuiteExecution(
            total=total,
            passed=passed,
            failed=failed,
            skipped=skipped,
            duration_sec=round(duration, 3),
            results=results,
            raw_output=output,
        )
