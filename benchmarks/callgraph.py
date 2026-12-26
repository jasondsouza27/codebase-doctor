"""
Scores the static call graph against calls observed at runtime.

For each package the script copies the installed source to a scratch directory,
runs part of its own test suite under a profiler (see trace_plugin.py), and
compares the caller -> callee pairs that really happened with the edges the
tool predicts. Only pairs between non-test code of the package are counted.

  recall     share of observed pairs that the graph contains
             ("named calls" leaves out operators, len(), iteration and other
             methods the interpreter calls without naming them)
  precision  where a function was seen calling something named `f`, share of
             the graph's edges to an `f` that point at a function really called
  confirmed  share of all the graph's links from functions that ran that really
             happened. Low by nature (tests don't take every branch), but it
             drops if the graph starts guessing
  impact     for each file, the files on a call chain that reached it at runtime:
             share that `impact` lists, and how much of the package it lists

The baseline links a call to every function in the package with the same name,
which is what searching for the name gives you.

    python benchmarks/callgraph.py [--only networkx] [--misses 20] [--json out.json]
"""

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from codebase_doctor.doctor import CodebaseDoctor  # noqa: E402
from codebase_doctor.llm_provider import OfflineProvider  # noqa: E402
from codebase_doctor.models import SymbolType, is_test_path  # noqa: E402

PROJECTS = {
    "networkx": {
        "tests": ["classes/tests/test_graph.py", "classes/tests/test_digraph.py", "classes/tests/test_function.py",
                  "classes/tests/test_multigraph.py", "algorithms/shortest_paths", "algorithms/tree",
                  "algorithms/bipartite", "algorithms/flow/tests/test_mincost.py", "algorithms/centrality",
                  "algorithms/connectivity/tests/test_cuts.py", "algorithms/community"],
        "generated": "argmap_",  # decorators.argmap compiles a wrapper per decorated function
        "transparent": ["_dispatchable.__call__", "_dispatchable._call_if_no_backends_installed",
                        "argmap.__call__.<locals>.func"],
    },
    "joblib": {"tests": ["test/test_memory.py", "test/test_hashing.py", "test/test_func_inspect.py",
                         "test/test_numpy_pickle.py", "test/test_logger.py", "test/test_disk.py"]},
    "jsonschema": {"tests": [f"tests/test_{t}.py" for t in ("validators", "format", "types", "utils", "cli")]},
    "mpmath": {"tests": [f"tests/test_{t}.py" for t in (
        "basic_ops", "convert", "diff", "eigen", "identify", "interval", "linalg", "matrices",
        "ode", "power", "rootfinding", "special", "str", "summation", "trig")]},
    "pyflakes": {"tests": ["test"]},
    # Held out: the resolver was written while looking at misses in the packages above,
    # never at these two.
    "sympy": {"tests": ["geometry/tests/test_line.py", "sets/tests/test_sets.py", "logic/tests/test_boolalg.py",
                        "matrices/tests/test_domains.py", "stats/tests/test_finite_rv.py",
                        "combinatorics/tests/test_permutations.py", "parsing/tests/test_sympy_parser.py"],
              "args": ["--noconftest"]},  # its conftest needs hypothesis, these tests don't
    "referencing": {"tests": ["tests/test_core.py", "tests/test_jsonschema.py", "tests/test_retrieval.py"]},
}
HELD_OUT = ("sympy", "referencing")
WORKERS = max((os.cpu_count() or 4) - 4, 2)
TARGET_TIMEOUT = 240  # seconds per test target


def prepare(name: str, work: Path) -> Path:
    src = Path(importlib.util.find_spec(name).origin).parent
    repo = work / name
    shutil.copytree(src, repo / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return repo


def trace(name: str, repo: Path, pool: ThreadPoolExecutor) -> tuple:
    """Runs each test target in its own process and merges what they observed."""
    cfg = PROJECTS[name]

    def run(i: int, target: str) -> tuple:
        out = repo.parent / f"{name}.{i}.json"
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(repo), str(HERE)]),
            "TRACE_ROOT": str(repo),
            "TRACE_OUT": str(out),
            "TRACE_TRANSPARENT": ",".join(cfg.get("transparent", [])),
            "TRACE_GENERATED": cfg.get("generated", ""),
        }
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "trace_plugin", "-p", "no:cacheprovider",
             "--import-mode=importlib", *cfg.get("args", []), str(repo / name / target)],
            cwd=repo, env=env, capture_output=True, text=True, timeout=TARGET_TIMEOUT,
        )
        passed = re.search(r"(\d+) passed", proc.stdout)
        if not out.exists() or not passed:
            raise RuntimeError(f"{name} {target}: tests did not run\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")
        print(f"  traced {name}/{target}: {passed.group(1)} tests, {time.perf_counter() - t0:.0f}s", file=sys.stderr)
        return json.loads(out.read_text(encoding="utf-8")), int(passed.group(1))

    jobs = [pool.submit(run, i, t) for i, t in enumerate(cfg["tests"])]
    done = [j.result() for j in jobs]
    return sorted({tuple(e) for edges, _ in done for e in edges}, key=str), sum(n for _, n in done)


def _module(path: str) -> str:
    mod = path[:-3].replace("/", ".")
    return mod[: -len(".__init__")] if mod.endswith(".__init__") else mod


def _qual(path: str, qualname: str) -> str:
    """'pkg/a.py', 'C.m.<locals>.<genexpr>' -> 'pkg.a.C.m' (comprehensions belong to their function)."""
    parts = [p for p in qualname.split(".") if not p.startswith("<")]
    return ".".join([_module(path), *parts])


def observed_edges(raw: list) -> set:
    edges = set()
    for caller_file, caller, callee_file, callee, module in raw:
        if is_test_path(caller_file) or is_test_path(callee_file):
            continue
        if callee.split(".")[-1].startswith("<"):
            continue  # lambdas and generator expressions
        u = _qual(caller_file, caller)
        v = f"{module}.{callee}" if module else _qual(callee_file, callee)
        if v.endswith(".__init__"):
            v = v[: -len(".__init__")]  # creating an object = depending on its class
        if u != v:
            edges.add((u, v))
    return edges


def _reached(callers: dict, start: set) -> set:
    """Every function on an observed call chain that ends in `start`."""
    seen, frontier = set(start), set(start)
    while frontier:
        frontier = {u for v in frontier for u in callers.get(v, ())} - seen
        seen |= frontier
    return seen


def score(name: str, raw: list, repo: Path) -> dict:
    t0 = time.perf_counter()
    doctor = CodebaseDoctor(str(repo), llm=OfflineProvider())
    doctor.scan()
    scan_s = time.perf_counter() - t0
    symbols = doctor.graph.symbols_by_name

    truth = {(u, v) for u, v in observed_edges(raw) if u in symbols and v in symbols}
    called = defaultdict(lambda: defaultdict(set))  # caller -> short name -> real targets
    for u, v in truth:
        called[u][v.rsplit(".", 1)[-1]].add(v)

    predicted = set()
    for u, v, data in doctor.graph.graph.edges(data=True):
        if data["edge_type"] in ("CALLS", "INSTANTIATES") and u in symbols and v in symbols:
            v = v[: -len(".__init__")] if v.endswith(".__init__") else v
            predicted.add((u, v))

    by_name = defaultdict(set)
    for q, s in symbols.items():
        if s.symbol_type != SymbolType.MODULE and not is_test_path(s.file_path):
            by_name[s.name].add(q)
    baseline = {
        (e.source, q)
        for edges in doctor.edges_by_file.values()
        for e in edges
        if e.edge_type.value in ("CALLS", "INSTANTIATES")
        for q in by_name.get(e.metadata.get("raw_call", "").rsplit(".", 1)[-1], ())
    }

    def confirmed(edges: set) -> tuple:
        ran = {(u, v) for u, v in edges if u in called}
        return len(ran & truth), len(ran)

    def precision(edges: set) -> tuple:
        judged = [(u, v) for u, v in edges if v.rsplit(".", 1)[-1] in called.get(u, {})]
        return sum(v in called[u][v.rsplit(".", 1)[-1]] for u, v in judged), len(judged)

    doctor.impact_analyzer.test_planner = None  # only the list of files is scored
    # File-level impact, for every file that was called from another file at runtime.
    callers = defaultdict(set)
    called_in = defaultdict(set)
    for u, v in truth:
        callers[v].add(u)
        called_in[symbols[v].file_path].add(v)
    prod = {f for f in doctor.graph.symbols_by_file if not is_test_path(f)}
    found = expected = n_files = 0
    listed = 0.0
    for f, start in called_in.items():
        want = {symbols[q].file_path for q in _reached(callers, start)} - {f}
        want = {w for w in want if Path(w).name != "__init__.py"}
        if want:
            got = set(doctor.analyze_change(f).affected_files)
            n_files += 1
            found += len(want & got)
            expected += len(want)
            listed += len(got) / max(len(prod) - 1, 1)

    def protocol(v: str) -> bool:  # operators, len(), iteration, pickling: called by the interpreter, not by name
        return v.rsplit(".", 1)[-1].startswith("__")

    return {
        "named_calls": sum(not protocol(v) for _, v in truth),
        "named_hit": sum(not protocol(v) for _, v in truth & predicted),
        "files": len(prod),
        "scan_seconds": round(scan_s, 1),
        "observed_calls": len(truth),
        "tool": {"hit": len(truth & predicted), "precision": precision(predicted), "confirmed": confirmed(predicted)},
        "name_match": {"hit": len(truth & baseline), "precision": precision(baseline), "confirmed": confirmed(baseline)},
        "impact": {"found": found, "expected": expected, "avg_listed": listed / max(n_files, 1)},
        "misses": sorted(truth - predicted),
        "wrong": sorted((u, v, *sorted(called[u][v.rsplit(".", 1)[-1]])[:1]) for u, v in predicted
                        if v.rsplit(".", 1)[-1] in called.get(u, {}) and v not in called[u][v.rsplit(".", 1)[-1]]),
    }


def run_one(name: str, work: Path, pool: ThreadPoolExecutor, cache: Path) -> dict:
    repo = prepare(name, work)
    raw_path = cache / f"{name}.trace.json"
    if not raw_path.exists():
        raw, n_tests = trace(name, repo, pool)
        raw_path.write_text(json.dumps({"tests": n_tests, "edges": raw}), encoding="utf-8")
    n_tests = json.loads(raw_path.read_text(encoding="utf-8"))["tests"]
    # Separate process: scanning is CPU-bound, and threads would share one core.
    proc = subprocess.run(
        [sys.executable, __file__, "--score", name, str(raw_path), str(repo)],
        capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "CODEBASE_DOCTOR_CACHE_DIR": str(work / "cache"), "PYTHONIOENCODING": "utf-8"},
    )
    if proc.returncode:
        raise RuntimeError(proc.stderr[-3000:])
    return {**json.loads(proc.stdout.splitlines()[-1]), "tests": n_tests}


def pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f}%" if b else "-"


def _total(results: list) -> dict:
    def add(*path):
        values = []
        for r in results:
            for key in path:
                r = r[key]
            values.append(r)
        return sum(values)

    return {
        **{k: add(k) for k in ("files", "observed_calls", "named_calls", "named_hit")},
        **{t: {"hit": add(t, "hit"), "precision": (add(t, "precision", 0), add(t, "precision", 1)),
               "confirmed": (add(t, "confirmed", 0), add(t, "confirmed", 1))}
           for t in ("tool", "name_match")},
        "impact": {"found": add("impact", "found"), "expected": add("impact", "expected"),
                   "avg_listed": add("impact", "avg_listed") / len(results)},
    }


def _row(name: str, r: dict) -> str:
    t, b, i = r["tool"], r["name_match"], r["impact"]
    return "| " + " | ".join([
        name, str(r["files"]), str(r["observed_calls"]),
        pct(t["hit"], r["observed_calls"]), pct(r["named_hit"], r["named_calls"]), pct(*t["precision"]), pct(*t["confirmed"]),
        pct(b["hit"], r["observed_calls"]), pct(*b["precision"]),
        pct(i["found"], i["expected"]), f"{i['avg_listed']:.0%}",
    ]) + " |"


def report(results: dict) -> str:
    rows = ["| Package | Files | Observed calls | Recall | Recall, named calls | Precision | Confirmed | Name-match recall | Name-match precision | Impact recall | Files listed |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for title, names in (("Developed on", [n for n in results if n not in HELD_OUT]),
                         ("Held out", [n for n in results if n in HELD_OUT])):
        for name in names:
            rows.append(_row(name, results[name]))
        if len(names) > 1:
            rows.append(_row(f"**{title}, all**", _total([results[n] for n in names])))
    return "\n".join(rows)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--score":
        _, _, name, raw_path, repo = sys.argv
        print(json.dumps(score(name, json.loads(Path(raw_path).read_text(encoding="utf-8"))["edges"], Path(repo))))
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", choices=list(PROJECTS), default=list(PROJECTS))
    ap.add_argument("--misses", type=int, default=0, help="print this many missed and wrong edges per package")
    ap.add_argument("--json", type=Path, help="write full results here")
    ap.add_argument("--traces", type=Path, help="keep runtime traces here and reuse them (tracing is the slow part)")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="cd_bench_", ignore_cleanup_errors=True) as tmp:
        cache = args.traces or Path(tmp)
        cache.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(max_workers=WORKERS) as tests, ThreadPoolExecutor(max_workers=len(args.only)) as pool:
            jobs = {n: pool.submit(run_one, n, Path(tmp), tests, cache) for n in args.only}
            results = {n: j.result() for n, j in jobs.items()}
    print(report(results))
    for n, r in results.items():
        print(f"\n{n}: {r['tests']} tests traced; scan {r['scan_seconds']}s")
        if args.misses:
            step = max(len(r["misses"]) // args.misses, 1)
            for u, v in r["misses"][::step][: args.misses]:
                print(f"  missed {u} -> {v}")
            step = max(len(r["wrong"]) // args.misses, 1)
            for row in r["wrong"][::step][: args.misses]:
                print(f"  wrong  {row[0]} -> {row[1]}  (really {row[2]})")
    if args.json:
        args.json.write_text(json.dumps(results, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
