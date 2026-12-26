"""
Mutation benchmark for the generated contract tests.

Takes functions, methods and constructors that another file of an installed
package was seen calling at runtime (traced from the package's own tests, see
callgraph.py), changes one signature at a time, and checks whether the tests
generated from the original source notice.

Breaking mutations (a test should fail):
  add_required     insert a required parameter after the existing required ones
  rename_param     rename a parameter that an observed caller passes by keyword
  remove_param     delete a parameter that an observed caller passes
  rename_function  rename the function or method, including uses in its own file

Harmless mutations (no test should fail):
  add_optional     add a parameter with a default at the end
  change_body      insert a statement, signature untouched
  rename_unused    rename a parameter that no call in the package passes by keyword

Targets and labels come from the runtime trace and the caller's syntax tree at
the observed call; codebase_doctor.contracts is not consulted. Mutants whose
effect is not clear-cut (star arguments, two callees with the same name in one
caller, targets taking **kwargs, decorators that name the parameter) are left out.

  caught           a generated test fails that passed on the original source
  import checks    caught by the "module still imports" tests alone
  attribution      of the call sites reported broken, in callers whose calls were
                   observed, the share that really call the mutated function

--verify also runs the package tests that reached the function on every mutant, to
check the breaking/harmless labels independently (slow).

    python benchmarks/mutation.py [--only joblib] [--seed 0] [--per-kind 6]
                                  [--misses] [--verify] [--traces DIR] [--json out.json]
"""

import argparse
import ast
import importlib
import json
import os
import py_compile
import queue
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from callgraph import HELD_OUT, PROJECTS, WORKERS, pct, prepare, trace  # noqa: E402

from codebase_doctor.doctor import CodebaseDoctor  # noqa: E402
from codebase_doctor.llm_provider import OfflineProvider  # noqa: E402
from codebase_doctor.models import is_test_path  # noqa: E402

BREAKING = ("add_required", "rename_param", "remove_param", "rename_function")
HARMLESS = ("add_optional", "change_body", "rename_unused")
NEW = "cd_mutant"  # name used for everything a mutation introduces
FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


# ------------------------------------------------------------------ source edits

class Skip(Exception):
    """This mutation can't be applied cleanly, or its effect is unclear."""


def _edit(source: bytes, edits: list) -> bytes:
    """Applies (line, col, end_line, end_col, text) replacements; positions as in ast."""
    lines = source.splitlines(keepends=True)
    for l1, c1, l2, c2, text in sorted(edits, reverse=True):
        lines[l1 - 1:l2] = [lines[l1 - 1][:c1] + text.encode() + lines[l2 - 1][c2:]]
        lines = b"".join(lines).splitlines(keepends=True)
    return b"".join(lines)


def _insert(line: int, col: int, text: str) -> tuple:
    return line, col, line, col, text


def _params(fn) -> list:
    """(arg, default or None, kind) in source order, kind being pos, var, kw or varkw."""
    a = fn.args
    pos = [*a.posonlyargs, *a.args]
    defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
    out = [(p, d, "pos") for p, d in zip(pos, defaults)]
    if a.vararg:
        out.append((a.vararg, None, "var"))
    out += [(p, d, "kw") for p, d in zip(a.kwonlyargs, a.kw_defaults)]
    if a.kwarg:
        out.append((a.kwarg, None, "varkw"))
    return out


def _end(param: tuple) -> tuple:
    node = param[1] or param[0]
    return node.end_lineno, node.end_col_offset


def _open_paren(source: bytes, fn) -> tuple:
    line = source.splitlines()[fn.lineno - 1]
    return fn.lineno, line.index(b"(", line.index(fn.name.encode(), fn.col_offset)) + 1


def _body_insert(source: bytes, fn, statement: str) -> tuple:
    """Edit that runs `statement` first in the function, after any docstring."""
    body = fn.body[1:] if ast.get_docstring(fn, clean=False) is not None else fn.body
    if not body:
        raise Skip("empty body")
    first = body[0]
    line = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", []))])
    text = source.splitlines()[line - 1]
    indent = text[: len(text) - len(text.lstrip())]
    if line == first.lineno and len(indent) != first.col_offset:
        raise Skip("one-line body")
    return _insert(line, 0, f"{indent.decode()}{statement}\n")


def add_required(source: bytes, tree, fn, _) -> bytes:
    params = _params(fn)
    if fn.args.vararg:
        at = next(p for p in params if p[2] == "var")
        return _edit(source, [_insert(*_end(at), f", {NEW}")])  # keyword-only and required
    required = [p for p in params if p[2] == "pos" and p[1] is None]
    if required:
        return _edit(source, [_insert(*_end(required[-1]), f", {NEW}")])
    return _edit(source, [_insert(*_open_paren(source, fn), f"{NEW}, " if params else NEW)])


def add_optional(source: bytes, tree, fn, _) -> bytes:
    params = [p for p in _params(fn) if p[2] != "varkw"]
    if not params:
        return _edit(source, [_insert(*_open_paren(source, fn), f"{NEW}=None" + (", " if fn.args.kwarg else ""))])
    return _edit(source, [_insert(*_end(params[-1]), f", {NEW}=None")])


def change_body(source: bytes, tree, fn, _) -> bytes:
    return _edit(source, [_body_insert(source, fn, f"{NEW} = None")])


def rename_param(source: bytes, tree, fn, name: str) -> bytes:
    param = next(p for p in _params(fn) if p[0].arg == name)[0]
    edits = [(param.lineno, param.col_offset, param.lineno, param.col_offset + len(name.encode()), NEW)]
    for node in (n for stmt in fn.body for n in ast.walk(stmt)):
        if isinstance(node, ast.arg) and node.arg == name or isinstance(node, (ast.Nonlocal, ast.Global)):
            raise Skip("name is rebound in a nested scope")
        if isinstance(node, ast.Name):
            if node.id == name:
                edits.append((node.lineno, node.col_offset, node.end_lineno, node.end_col_offset, NEW))
            elif node.id in ("locals", "vars", "eval", "exec"):
                raise Skip("body inspects its own variables")
    return _edit(source, edits)


def remove_param(source: bytes, tree, fn, name: str) -> bytes:
    params = _params(fn)
    i = next(i for i, p in enumerate(params) if p[0].arg == name)
    if i:
        region = (*_end(params[i - 1]), *_end(params[i]))
    elif len(params) > 1:
        region = (params[0][0].lineno, params[0][0].col_offset, params[1][0].lineno, params[1][0].col_offset)
    else:
        region = (params[0][0].lineno, params[0][0].col_offset, *_end(params[0]))
    return _edit(source, [(*region, ""), _body_insert(source, fn, f"{name} = None")])


def rename_function(source: bytes, tree, fn, owner) -> bytes:
    """Renames the definition and, as an author would, its uses in the same file."""
    new = f"{fn.name}_{NEW}"
    line = source.splitlines()[fn.lineno - 1]
    col = line.index(fn.name.encode(), line.index(b"def", fn.col_offset) + 3)
    edits = [(fn.lineno, col, fn.lineno, col + len(fn.name.encode()), new)]
    if owner:  # method: self.name / cls.name inside the class
        for node in ast.walk(owner):
            if isinstance(node, ast.Attribute) and node.attr == fn.name and ast.unparse(node.value) in ("self", "cls"):
                edits.append((node.end_lineno, node.end_col_offset - len(fn.name.encode()),
                              node.end_lineno, node.end_col_offset, new))
        return _edit(source, edits)
    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and node.arg == fn.name:
            raise Skip("name is also a parameter")
        if isinstance(node, ast.Name) and node.id == fn.name:
            if not isinstance(node.ctx, ast.Load):
                raise Skip("name is rebound")
            edits.append((node.lineno, node.col_offset, node.end_lineno, node.end_col_offset, new))
        elif isinstance(node, (ast.Assign, ast.AugAssign)) and "__all__" in ast.unparse(node).split("=")[0]:
            for c in ast.walk(node.value):
                if isinstance(c, ast.Constant) and c.value == fn.name:
                    edits.append((c.lineno, c.col_offset, c.end_lineno, c.end_col_offset, repr(new)))
    return _edit(source, edits)


MUTATE = {
    "add_required": add_required, "rename_param": rename_param, "remove_param": remove_param,
    "rename_function": rename_function, "add_optional": add_optional, "change_body": change_body,
    "rename_unused": rename_param,
}


# ------------------------------------------------- targets, callers and labels

class Package:
    """Parsed files of one package plus what the trace saw, keyed by definition."""

    def __init__(self, repo: Path, raw: list):
        self.repo = repo
        self.targets = defaultdict(set)  # (file, qualname) -> {(caller file, caller qualname, called name)}
        self.called = defaultdict(set)  # (caller file, caller qualname, called name) -> targets
        for caller_file, caller, callee_file, callee, module in raw:
            if is_test_path(caller_file) or is_test_path(callee_file) or "<" in callee:
                continue
            name = callee.split(".")[-1]
            if name == "__init__":
                name = callee.split(".")[-2]
                if module:
                    callee = self._defining_init(module, callee) or callee
            target = (callee_file, callee)
            site = (caller_file, ".".join(p for p in caller.split(".") if not p.startswith("<")), name)
            self.called[site].add(target)
            if caller_file != callee_file:
                self.targets[target].add(site)
        self.calls = [n for f in sorted(repo.rglob("*.py")) for n in ast.walk(self.tree(f.relative_to(repo).as_posix()))
                      if isinstance(n, ast.Call)]

    @staticmethod
    def _class(module: str, qualname: str):
        obj = importlib.import_module(module)
        for part in qualname.split("."):
            obj = getattr(obj, part)
        return obj

    @lru_cache(maxsize=None)
    def _defining_init(self, module: str, callee: str):
        """Sub.__init__ -> Base.__init__ when Sub inherits its constructor."""
        try:
            mro = self._class(module, callee.rpartition(".")[0]).__mro__
            return next(f"{c.__qualname__}.__init__" for c in mro if "__init__" in vars(c))
        except Exception:
            return None

    @lru_cache(maxsize=None)
    def source(self, path: str) -> bytes:
        return (self.repo / path).read_bytes()

    @lru_cache(maxsize=None)
    def tree(self, path: str) -> ast.Module:
        try:
            return ast.parse(self.source(path))
        except SyntaxError:
            return ast.Module(body=[], type_ignores=[])

    def find(self, path: str, qualname: str):
        """(definition, enclosing class or None); None if missing or defined more than once."""
        owner, node = None, self.tree(path)
        for part in filter(None, qualname.split(".")):
            owner = node if isinstance(node, ast.ClassDef) else None
            found, stack = [], list(ast.iter_child_nodes(node))
            while stack:
                n = stack.pop()
                if isinstance(n, (*FUNCS, ast.ClassDef)):
                    if n.name == part:
                        found.append(n)
                elif not isinstance(n, ast.Lambda):
                    stack.extend(ast.iter_child_nodes(n))
            if len(found) != 1:
                return None, None
            node = found[0]
        return node, (node and owner)

    def matching_calls(self, site: tuple):
        """Calls inside the observed caller that use the callee's name (or an import alias of it)."""
        path, caller, name = site
        node, _ = self.find(path, caller)
        if node is None:
            return []
        names = {name} | {a.asname for n in ast.walk(self.tree(path)) if isinstance(n, (ast.Import, ast.ImportFrom))
                          for a in n.names if a.asname and a.name.split(".")[-1] == name}
        stack, out = [node], []
        while stack:
            n = stack.pop()
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Name) and f.id in names or isinstance(f, ast.Attribute) and f.attr == name:
                    out.append(n)
            # Module-level code doesn't include function bodies.
            stack.extend(c for c in ast.iter_child_nodes(n) if caller or not isinstance(c, FUNCS))
        return out

    def candidates(self) -> list:
        """(file, qualname, definition, enclosing class) for public targets with an observed caller in another file."""
        out = []
        for path, qualname in sorted(self.targets):
            parts = qualname.split(".")
            if any(p.startswith("_") and p != "__init__" for p in parts):
                continue
            fn, owner = self.find(path, qualname)
            if not isinstance(fn, FUNCS) or (len(parts) > 1 and owner is None):
                continue
            if any(re.search(r"property|setter|getter|overload", ast.unparse(d)) for d in fn.decorator_list):
                continue
            out.append((path, qualname, fn, owner))
        return out

    # -- labels: each returns the parameter names (or [None]) the mutation may be applied to

    def options(self, kind: str, path: str, qualname: str, fn, owner) -> list:
        if kind in ("add_required", "add_optional", "change_body"):
            return [None]
        sites = self.targets[(path, qualname)]
        if kind == "rename_function":
            return [None] if self._rename_breaks(path, qualname, fn, sites) else []

        # In decorators, strings may name a parameter and integers may index one.
        constants = [c.value for d in fn.decorator_list for c in ast.walk(d) if isinstance(c, ast.Constant)]
        if fn.args.kwarg or fn.args.vararg:
            return []
        params = _params(fn)
        static = any(ast.unparse(d) == "staticmethod" for d in fn.decorator_list)
        if owner and not static:
            params = params[1:]
        names = [p[0].arg for p in params if p[0].arg not in constants]

        if kind == "rename_unused":
            if any(ast.unparse(d) not in ("staticmethod", "classmethod") for d in fn.decorator_list):
                return []
            called_as = {fn.name if fn.name != "__init__" else owner.name, "partial", "super", *(s[2] for s in sites)}
            calls = [c for c in self.calls if (getattr(c.func, "id", None) or getattr(c.func, "attr", None)) in called_as
                     or fn.name == "__init__" and getattr(c.func, "attr", None) == "__init__"]
            if any(k.arg is None for c in calls for k in c.keywords):
                return []
            passed = {k.arg for c in calls for k in c.keywords}
            return [n for n in names if n not in passed]

        positional = [p[0].arg for p in params if p[2] == "pos"]
        passes = set()
        for site in sorted(sites):
            calls = self.matching_calls(site)
            if not calls or len(self.called[site]) != 1:
                continue
            if any(isinstance(a, ast.Starred) for c in calls for a in c.args) or any(
                    k.arg is None for c in calls for k in c.keywords):
                continue
            per_call = []
            for c in calls:
                passed = {k.arg for k in c.keywords}
                if kind == "remove_param":
                    passed |= set(positional[: len(c.args)])
                per_call.append(passed)
            passes |= set.intersection(*per_call)
        if kind == "remove_param" and any(isinstance(c, int) for c in constants):
            return []
        return [n for n in names if n in passes]

    def _rename_breaks(self, path: str, qualname: str, fn, sites) -> bool:
        if fn.name == "__init__" or not any(self.matching_calls(s) for s in sites):
            return False  # reached through a variable or callback: the caller never says the name
        if "." not in qualname:
            return True
        try:
            mro = self._class(path[:-3].replace("/", ".").removesuffix(".__init__"), qualname.rpartition(".")[0]).__mro__
        except Exception:
            return False
        # If a base class has the method too, or attributes are dynamic, the call would still resolve.
        return not any(fn.name in vars(c) for c in mro[1:]) and not any("__getattr__" in vars(c) for c in mro)


def signature_ok(kind: str, before, after_src: bytes, qualname: str, arg) -> bool:
    """The mutated file parses and the signature changed exactly as intended."""
    after = Package.__new__(Package)
    after.tree = lambda _: ast.parse(after_src)
    if kind == "rename_function":
        qualname += f"_{NEW}"
    try:
        fn, _ = after.find("", qualname)
    except SyntaxError:
        return False
    if fn is None:
        return False
    old, new = ([p[0].arg for p in _params(f)] for f in (before, fn))
    if kind in ("rename_function", "change_body"):
        return old == new
    if kind == "remove_param":
        return [n for n in old if n != arg] == new
    if kind in ("rename_param", "rename_unused"):
        return [NEW if n == arg else n for n in old] == new
    return [n for n in new if n != NEW] == old and NEW in new


def plan(name: str, repo: Path, raw: list, out: Path, seed: int, per_kind: int) -> dict:
    """Picks the mutants and writes the generated tests for every target file."""
    sys.path.insert(0, str(repo))
    pkg = Package(repo, raw)
    pool = pkg.candidates()
    mutants = []
    for kind in (*BREAKING, *HARMLESS):
        rng = random.Random(f"{seed}/{name}/{kind}")
        picked = 0
        for path, qualname, fn, owner in rng.sample(pool, len(pool)):
            options = pkg.options(kind, path, qualname, fn, owner)
            if not options:
                continue
            arg = rng.choice(options)
            try:
                mutated = MUTATE[kind](pkg.source(path), pkg.tree(path), fn, owner if kind == "rename_function" else arg)
            except Skip:
                continue
            if not signature_ok(kind, fn, mutated, qualname, arg):
                continue
            mid = f"{name}-{kind}-{picked}"
            (out / f"{mid}.py").write_bytes(mutated)
            mutants.append({"id": mid, "package": name, "kind": kind, "file": path, "target": qualname, "param": arg,
                            "decorated": bool(fn.decorator_list),
                            "callers": sorted(pkg.targets[(path, qualname)])})
            picked += 1
            if picked == per_kind:
                break

    doctor = CodebaseDoctor(str(repo), llm=OfflineProvider())
    doctor.scan()
    tests = {}
    for path in sorted({m["file"] for m in mutants}):
        report = doctor.analyze_change(path)
        _, test = doctor.test_generator.generate_tests_for_impact(report, output_dir=out / re.sub(r"\W", "_", path))
        tests[path] = {"test": str(test), "affected": sorted(report.affected_files)}
    for m in mutants:
        m["test"] = tests[m["file"]]["test"]
        reached = set(tests[m["file"]]["affected"])
        m["callers_in_impact"] = [c for c in m["callers"] if c[0] in reached]
    return {"mutants": mutants, "pool": len(pool),
            "called": [[*site, sorted(t)] for site, t in sorted(pkg.called.items())]}


# ------------------------------------------------------------------- execution

def run_pytest(repo: Path, args: list, xml: Path, timeout: int = 300) -> dict:
    """{test name: failure message, or None if it passed or was skipped}."""
    env = {**os.environ, "PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    xml.unlink(missing_ok=True)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", "--import-mode=importlib",
         f"--junitxml={xml}", *map(str, args)],
        cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if not xml.exists():
        raise RuntimeError(f"pytest did not run: {proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")
    out = {}
    for case in ET.parse(xml).iter("testcase"):
        bad = [*case.findall("failure"), *case.findall("error")]
        key = f"{case.get('classname')}::{case.get('name')}"
        out[key] = " ".join(f"{b.get('message') or ''} {b.text or ''}" for b in bad) if bad else out.get(key)
    return out


def localise(test: Path, original: Path, repo: Path, out: Path) -> Path:
    """Copy of a generated test that points at another checkout of the same package."""
    code = test.read_text(encoding="utf-8")
    here, there = str(original.resolve()), str(repo.resolve())
    moved = code.replace(repr(here), repr(there)).replace(f'r"{here}"', repr(there))
    assert moved != code
    out.write_text(moved, encoding="utf-8")
    return out


CALL_SITE = re.compile(r"([\w./-]+\.py):(\d+) calls ")


def enclosing(tree, line: int) -> str:
    """Qualified name of the innermost function containing a line."""
    parts, node = [], tree
    while node is not None:
        node, prev = None, node
        stack = list(ast.iter_child_nodes(prev))
        while stack:
            n = stack.pop()
            if isinstance(n, (*FUNCS, ast.ClassDef)):
                if n.lineno <= line <= n.end_lineno:
                    parts.append(n.name)
                    node = n
                    break
            else:
                stack.extend(ast.iter_child_nodes(n))
    return ".".join(parts)


def judge(m: dict, before: dict, after: dict, repo: Path, called: dict) -> None:
    """Fills in the outcome of one mutant from the test results before and after it."""
    new = {t: msg for t, msg in after.items() if msg and not before.get(t)}
    m["caught"] = bool(new)
    m["by_import"] = any("::test_import_" in t for t in new)
    m["by_contract"] = any("::test_import_" not in t for t in new)
    m["failures"] = sorted(new)[:5]
    # Were the blamed call sites really calls to this function? Judged where the trace saw that caller.
    right = judged = 0
    if m["kind"] in BREAKING:
        name = m["target"].split(".")[-1]
        name = m["target"].split(".")[-2] if name == "__init__" else name
        for msg in new.values():
            hit = CALL_SITE.search(msg)
            if hit and "test_import_" not in msg[: hit.start()]:
                caller = enclosing(ast.parse((repo / hit[1]).read_bytes()), int(hit[2]))
                truth = called.get((hit[1], caller, name))
                if truth:
                    judged += 1
                    right += [m["file"], m["target"]] in truth
    m["blamed"], m["blamed_right"] = judged, right


def why_missed(m: dict, repo: Path) -> str:
    """Rough reason an undetected breaking mutant got through, from its observed callers."""
    if not m["callers_in_impact"]:
        return "caller not listed in impact"
    code = Path(m["test"]).read_text(encoding="utf-8")
    parts = m["target"].split(".")
    short = parts[-2] if parts[-1] == "__init__" else parts[-1]
    if re.search(rf"calls (\w+\.)*{re.escape(short)}\(", code):
        return "call checked, but it still matches the changed signature"
    pkg = Package(repo, [])
    shapes = Counter()
    for site in m["callers_in_impact"]:
        calls = pkg.matching_calls(tuple(site))
        if not calls:
            shapes["called through a variable, callback or alias"] += 1
        for c in calls:
            if any(isinstance(a, ast.Starred) for a in c.args) or any(k.arg is None for k in c.keywords):
                shapes["call uses *args or **kwargs"] += 1
            elif isinstance(c.func, ast.Name):
                shapes["direct call, name not traced to the target"] += 1
            elif ast.unparse(c.func.value) in ("self", "cls") or ast.unparse(c.func.value).startswith("super("):
                shapes["self/super call to an inherited method"] += 1
            elif len(parts) == 1:
                shapes["called as an attribute of a package or object"] += 1
            else:
                shapes["method on an object of unknown type"] += 1
    return shapes.most_common(1)[0][0]


def run_mutants(plans: dict, work: Path, jobs: int, verify: bool) -> list:
    """Runs the generated tests on every mutant, each worker in its own copy of the package."""
    slots: queue.Queue = queue.Queue()
    for i in range(jobs):
        slots.put(i)
    pristine = {name: work / "pristine" / name for name in plans}
    called = {name: {tuple(k): v for *k, v in p["called"]} for name, p in plans.items()}

    def checkout(slot: int, name: str) -> Path:
        repo = work / f"w{slot}" / name
        if not repo.exists():
            shutil.copytree(pristine[name], repo)
        return repo

    def in_slot(fn, *args):
        slot = slots.get()
        try:
            return fn(slot, *args)
        finally:
            slots.put(slot)

    def tests_for(slot: int, name: str, test: str, repo: Path) -> Path:
        d = work / f"w{slot}" / "tests"
        d.mkdir(parents=True, exist_ok=True)
        return localise(Path(test), pristine[name], repo, d / Path(test).name)

    def baseline(slot: int, name: str, test: str) -> dict:
        repo = checkout(slot, name)
        return run_pytest(repo, [tests_for(slot, name, test, repo)], work / f"w{slot}" / "out.xml")

    def own_tests(repo: Path, name: str, files: list, slot: int) -> dict:
        return run_pytest(repo, [*PROJECTS[name].get("args", []), *(repo / name / f for f in files)], work / f"w{slot}" / "own.xml", timeout=600)

    def mutant(slot: int, m: dict) -> dict:
        name = m["package"]
        repo = checkout(slot, name)
        path = repo / m["file"]
        original = path.read_bytes()
        try:
            path.write_bytes((work / "plan" / name / f"{m['id']}.py").read_bytes())
            after = run_pytest(repo, [tests_for(slot, name, m["test"], repo)], work / f"w{slot}" / "out.xml")
            judge(m, before[(name, m["test"])], after, repo, called[name])
            if verify:
                own = own_tests(repo, name, m["own_tests"], slot)
                known = own_before[(name, tuple(m["own_tests"]))]
                m["own_tests_fail"] = not own or any(msg and not known.get(t) for t, msg in own.items())
        finally:
            path.write_bytes(original)
        if m["kind"] in BREAKING and not m["caught"]:
            m["reason"] = why_missed(m, repo)
        return m

    mutants = [m for p in plans.values() for m in p["mutants"]]
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        files = sorted({(m["package"], m["test"]) for m in mutants})
        before = dict(zip(files, pool.map(lambda f: in_slot(baseline, *f), files)))
        if verify:
            own = sorted({(m["package"], tuple(m["own_tests"])) for m in mutants})
            own_before = dict(zip(own, pool.map(
                lambda k: in_slot(lambda s: own_tests(checkout(s, k[0]), k[0], list(k[1]), s)), own)))
        done = list(pool.map(lambda m: in_slot(mutant, m), mutants))
    for (name, _), result in before.items():
        plans[name].setdefault("checks", 0)
        plans[name]["checks"] += len(result)
        plans[name].setdefault("fail_on_original", []).extend(f"{t}: {msg[:300]}" for t, msg in result.items() if msg)
    return done


def prepare_package(name: str, work: Path, traces: Path, pool: ThreadPoolExecutor, args) -> dict:
    cached = traces / f"{name}.trace.json"
    if not cached.exists():
        traced = prepare(name, traces)
        edges, n_tests = trace(name, traced, pool)
        by_test = {t: json.loads((traces / f"{name}.{i}.json").read_text(encoding="utf-8"))
                   for i, t in enumerate(PROJECTS[name]["tests"])}
        cached.write_text(json.dumps({"tests": n_tests, "edges": edges, "by_test": by_test}), encoding="utf-8")
    repo = prepare(name, work / "pristine")
    # Hash-checked bytecode: imports stay fast, and a mutated file is never served from a stale .pyc.
    for f in repo.rglob("*.py"):
        try:
            py_compile.compile(str(f), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        except py_compile.PyCompileError:
            pass
    out = work / "plan" / name
    out.mkdir(parents=True)
    proc = subprocess.run(
        [sys.executable, __file__, "--plan", name, str(repo), str(cached), str(out), str(args.seed), str(args.per_kind)],
        capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "CODEBASE_DOCTOR_CACHE_DIR": str(work / "cache"), "PYTHONIOENCODING": "utf-8",
             "PYTHONDONTWRITEBYTECODE": "1"})
    if proc.returncode:
        raise RuntimeError(proc.stderr[-3000:])
    result = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    by_test = json.loads(cached.read_text(encoding="utf-8")).get("by_test")  # absent if callgraph.py wrote the file
    for m in result["mutants"]:
        m["own_tests"] = PROJECTS[name]["tests"] if by_test is None else [
                          t for t, raw in by_test.items()
                          if any(e[2] == m["file"] and e[3].split(".")[-1] == m["target"].split(".")[-1]
                                 and e[0] != e[2] and not is_test_path(e[0]) for e in raw)]
    return result


# ---------------------------------------------------------------------- report

def table(first: str, groups: dict) -> str:
    rows = [f"| {first} | Breaking | Caught | By import checks alone | Harmless | False alarms | Attribution |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for label, ms in groups.items():
        bad = [m for m in ms if m["kind"] in BREAKING]
        ok = [m for m in ms if m["kind"] in HARMLESS]
        caught, imp = sum(m["caught"] for m in bad), sum(m["by_import"] for m in bad)
        right, judged = sum(m["blamed_right"] for m in bad), sum(m["blamed"] for m in bad)
        rows.append(f"| {label} | {len(bad) or '-'} | {f'{caught} ({pct(caught, len(bad))})' if bad else '-'} "
                    f"| {f'{imp} ({pct(imp, len(bad))})' if bad else '-'} | {len(ok) or '-'} "
                    f"| {sum(m['caught'] for m in ok) if ok else '-'} | {f'{right}/{judged}' if judged else '-'} |")
    return "\n".join(rows)


def grouped(mutants: list, key: str, order) -> dict:
    return {k: [m for m in mutants if m[key] == k] for k in order}


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--plan":
        _, _, name, repo, traced, out, seed, per_kind = sys.argv
        raw = json.loads(Path(traced).read_text(encoding="utf-8"))["edges"]
        result = plan(name, Path(repo), raw, Path(out), int(seed), int(per_kind))
        (Path(out) / "plan.json").write_text(json.dumps(result), encoding="utf-8")
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", choices=list(PROJECTS), default=[p for p in PROJECTS if p not in HELD_OUT],
                    help=f"packages to use; {' and '.join(HELD_OUT)} are held out and only run when named")
    ap.add_argument("--seed", type=int, default=0, help="which functions and parameters are picked")
    ap.add_argument("--per-kind", type=int, default=6, help="mutants per package for each of the 7 mutation kinds")
    ap.add_argument("--jobs", type=int, default=WORKERS)
    ap.add_argument("--misses", action="store_true", help="list every breaking mutant that was not caught")
    ap.add_argument("--verify", action="store_true", help="check the labels with the packages' own tests (slow)")
    ap.add_argument("--traces", type=Path, help="keep runtime traces here and reuse them")
    ap.add_argument("--json", type=Path, help="write full results here")
    args = ap.parse_args()

    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="cd_mut_", ignore_cleanup_errors=True) as tmp:
        work = Path(tmp).resolve()
        traces = (args.traces or work / "traces").resolve()
        traces.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(max_workers=args.jobs) as tests, ThreadPoolExecutor(max_workers=len(args.only)) as pool:
            jobs = {n: pool.submit(prepare_package, n, work, traces, tests, args) for n in args.only}
            plans = {n: j.result() for n, j in jobs.items()}
        mutants = run_mutants(plans, work, args.jobs, args.verify)

    print(table("Package", {**grouped(mutants, "package", args.only), "**All**": mutants}))
    print("\n" + table("Mutation", grouped(mutants, "kind", (*BREAKING, *HARMLESS))))
    missed = [m for m in mutants if m["kind"] in BREAKING and not m["caught"]]
    print("\nWhy breaking changes were missed:")
    for reason, n in Counter(m["reason"] for m in missed).most_common():
        print(f"  {n:3}  {reason}")
    if args.misses:
        for m in missed:
            print(f"  missed {m['id']}: {m['file']} {m['target']} {m['param'] or ''} - {m['reason']}; "
                  f"called by {m['callers'][0][0]} {m['callers'][0][1]}")
    print()
    for name, p in plans.items():
        print(f"{name}: {p['pool']} candidate functions; {p['checks']} generated checks, "
              f"{len(p['fail_on_original'])} fail on the original source")
        for line in p["fail_on_original"][:5]:
            print(f"    {line}")
    for m in mutants:
        if m["kind"] in HARMLESS and m["caught"]:
            print(f"false alarm {m['id']}: {m['file']} {m['target']} {m['param'] or ''}: {m['failures']}")
    if args.verify:
        for label, kinds in (("breaking", BREAKING), ("harmless", HARMLESS)):
            ms = [m for m in mutants if m["kind"] in kinds]
            print(f"labels: {sum(m['own_tests_fail'] for m in ms)} of {len(ms)} {label} mutants fail the package's own tests")
    print(f"{time.perf_counter() - start:.0f}s with {args.jobs} workers, seed {args.seed}")
    if args.json:
        args.json.write_text(json.dumps({"seed": args.seed, "plans": plans}, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
