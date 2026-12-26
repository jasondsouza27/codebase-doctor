"""
Generates tests for every file of a library and runs them on the unmodified source.

Nothing changed, so every failing test is a false alarm. Tests skipped because
this machine lacks a dependency or platform feature are counted separately.

    python benchmarks/unchanged.py [--only networkx] [--files 40]
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from callgraph import PROJECTS, WORKERS, prepare  # noqa: E402

from codebase_doctor.doctor import CodebaseDoctor  # noqa: E402
from codebase_doctor.llm_provider import OfflineProvider  # noqa: E402
from codebase_doctor.models import is_test_path  # noqa: E402


def generate(repo: Path, out: Path, limit: int) -> list:
    """(file, generated test file) for files used by others, the most used first."""
    doctor = CodebaseDoctor(str(repo), llm=OfflineProvider())
    doctor.scan()
    uses: dict = {}
    for user, used in doctor.graph.graph.edges:
        a, b = (doctor.graph.symbols_by_name[q].file_path for q in (user, used))
        if a != b and not is_test_path(a) and not is_test_path(b):
            uses[b] = uses.get(b, 0) + 1
    tests = []
    for file in sorted(uses, key=uses.get, reverse=True)[: limit or None]:
        report = doctor.analyze_change(file)
        _, path = doctor.test_generator.generate_tests_for_impact(report, output_dir=out / re.sub(r"\W", "_", file))
        if path:
            tests.append((file, path))
    return tests


def run(repo: Path, file: str, test: Path) -> tuple:
    """(checks, skipped, [failure descriptions])"""
    report = test.with_suffix(".xml")
    env = {**os.environ, "PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--tb=line", "-p", "no:cacheprovider", "--import-mode=importlib",
         f"--junitxml={report}", str(test)],
        cwd=repo, env=env, capture_output=True, timeout=600,
    )
    cases = list(ET.parse(report).iter("testcase"))
    failures = [(c, problem) for c in cases for problem in [*c.findall("failure"), *c.findall("error")]]
    return (
        len(cases),
        sum(c.find("skipped") is not None for c in cases),
        [f"{file}: {c.get('name')}: {(problem.get('message') or '')[:200]}" for c, problem in failures],
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", choices=list(PROJECTS), default=[n for n in PROJECTS if n != "sympy"])
    ap.add_argument("--files", type=int, default=0, help="only the most used files of each library")
    args = ap.parse_args()
    print("| Library | Files | Checks | Skipped | False alarms |\n| --- | ---: | ---: | ---: | ---: |")
    problems = []
    with tempfile.TemporaryDirectory(prefix="cd_unchanged_", ignore_cleanup_errors=True) as tmp:
        os.environ["CODEBASE_DOCTOR_CACHE_DIR"] = str(Path(tmp) / "cache")
        for name in args.only:
            repo = prepare(name, Path(tmp))
            tests = generate(repo, Path(tmp) / "tests" / name, args.files)
            with ThreadPoolExecutor(WORKERS) as pool:
                results = list(pool.map(lambda t: run(repo, *t), tests))
            failed = [f for r in results for f in r[2]]
            print(f"| {name} | {len(tests)} | {sum(r[0] for r in results)} | {sum(r[1] for r in results)} | {len(failed)} |", flush=True)
            problems += [f"{name}: {f}" for f in failed]
    print(*problems, sep="\n")
    raise SystemExit(bool(problems))


if __name__ == "__main__":
    main()
