"""Tests for call-site discovery and the generated contract tests."""

import ast
import textwrap
from pathlib import Path

from codebase_doctor import test_generator
from codebase_doctor.contracts import CallSite, find_call_sites, module_name_for, read_target_api
from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.llm_provider import BaseLLMProvider, LLMError
from codebase_doctor.models import ImpactReport
from codebase_doctor.rag import GraphRAG
from codebase_doctor.test_generator import TestGenerator


def _sites(target_src, caller_src, module="pkg.target", caller="pkg/caller.py"):
    api = read_target_api(textwrap.dedent(target_src), module)
    return find_call_sites(caller, textwrap.dedent(caller_src), api)


TARGET = """
    def fn(a, b=1): ...
    class Svc:
        def __init__(self, x): ...
        def run(self, y, *, flag=False): ...
        @staticmethod
        def util(z): ...
"""


def test_module_name_for():
    assert module_name_for("pkg/sub/mod.py") == "pkg.sub.mod"
    assert module_name_for("pkg/__init__.py") == "pkg"
    assert module_name_for("top.py") == "top"


def test_from_import_function_and_constructor():
    sites = _sites(TARGET, """
        from pkg.target import fn, Svc as S
        fn(1, b=2)
        s = S(3)
        s.run(4, flag=True)
    """)
    assert [(s.callee, s.n_positional, s.keywords) for s in sites] == [
        ("fn", 1, ("b",)),
        ("Svc", 1, ()),
        ("Svc.run", 1, ("flag",)),
    ]


def test_module_alias_and_self_attribute():
    sites = _sites(TARGET, """
        import pkg.target as t
        class C:
            def __init__(self):
                self.svc = t.Svc(1)
            def go(self):
                t.fn(1)
                return self.svc.util(2)
    """)
    assert {s.callee for s in sites} == {"Svc", "fn", "Svc.util"}


def test_method_on_constructor_result():
    sites = _sites(TARGET, "from pkg.target import Svc\nSvc(1).run(2)\n")
    assert {s.callee for s in sites} == {"Svc", "Svc.run"}


def test_relative_import():
    sites = _sites(TARGET, "from .target import fn\nfn(1, 2)\n")
    assert [s.callee for s in sites] == ["fn"]


def test_star_args_and_unrelated_calls_are_skipped():
    sites = _sites(TARGET, """
        from pkg.target import fn
        args = (1,)
        fn(*args)
        fn(**{"a": 1})
        print("fn")
        other.fn(1)
    """)
    assert sites == []


def _shapes(sites):
    return {(s.callee, s.n_positional, s.keywords) for s in sites}


def test_types_from_annotations_context_managers_and_attributes():
    sites = _sites(TARGET, """
        from typing import Optional
        from pkg.target import Svc

        def annotated(svc: Svc):
            svc.run(1)

        def optional(svc: Optional["Svc"] = None):
            svc.run(1, flag=True)

        def managed():
            with Svc(1) as s:
                s.util(2)

        class Holder:
            def __init__(self, svc: Svc):
                self.svc = svc

        def nested(holder: Holder):
            holder.svc.run(y=1)
    """)
    assert _shapes(sites) == {
        ("Svc.run", 1, ()), ("Svc.run", 1, ("flag",)), ("Svc", 1, ()), ("Svc.util", 1, ()), ("Svc.run", 0, ("y",)),
    }


def test_variables_do_not_leak_between_functions():
    sites = _sites(TARGET, """
        from pkg.target import Svc
        def one():
            s = Svc(1)
        def two(s):
            s.run()
    """)
    assert _shapes(sites) == {("Svc", 1, ())}


def test_inherited_super_and_unbound_calls():
    sites = _sites(TARGET, """
        from pkg.target import Svc
        class Sub(Svc):
            def __init__(self):
                super().__init__(1)
            def go(self):
                self.run(1, flag=True)
        class Old(Svc):
            def __init__(self):
                Svc.__init__(self, 1)
                Svc.run(self, y=2)
        class Plain(Svc):
            pass
        Plain(5)
    """)
    # `self` passed explicitly doesn't count as an argument; Plain(5) runs the inherited constructor.
    assert _shapes(sites) == {("Svc", 1, ()), ("Svc.run", 1, ("flag",)), ("Svc.run", 0, ("y",))}


def test_identical_calls_are_merged_and_keep_their_lines():
    sites = _sites(TARGET, "from pkg.target import fn\nfn(1)\nfn(2)\nfn(1, b=2)\n")
    assert [(s.line, s.also_at) for s in sites] == [(2, (3,)), (4, ())]
    assert sites[0].describe() == "pkg/caller.py:2 calls fn(<arg1>) (also line 3)"


def _generate(root: Path, files: dict, target: str):
    """Writes a repository, generates the tests for `target` and returns (doctor, test path, run function)."""
    repo = root / "repo"
    for name, source in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(textwrap.dedent(source), encoding="utf-8")
    doctor = CodebaseDoctor(repo_path=str(repo))
    doctor.scan()
    _, path = doctor.test_generator.generate_tests_for_impact(doctor.analyze_change(target), output_dir=root / "out")

    def failures():
        return {r.test_name for r in doctor.test_runner.run_tests(path).results
                if not r.passed and not (r.error_message or "").startswith("Skipped")}

    return repo, path, failures


def test_calls_through_package_reexports_are_checked(tmp_path):
    repo, path, failures = _generate(tmp_path, {
        "pkg/__init__.py": "from pkg.core import *\nfrom .shapes import area as size\n",
        "pkg/core.py": "__all__ = ['walk']\ndef walk(graph, depth=1): return depth\n",
        "pkg/shapes.py": "def area(w, h): return w * h\n",
        "app.py": "import pkg as p\ndef go():\n    return p.walk(1, depth=2) + p.size(1, 2)\n",
    }, "pkg/core.py")
    assert failures() == set()
    (repo / "pkg/core.py").write_text("__all__ = ['walk']\ndef walk(graph, limit=1): return limit\n", encoding="utf-8")
    assert failures() == {"test_app_l3_calls_walk"}


def test_arguments_that_silently_shift_are_reported(tmp_path):
    repo, path, failures = _generate(tmp_path, {
        "lib.py": "def f(a, b, c=0): return a\n",
        "app.py": "from lib import f\ndef go():\n    return f(1, 2)\n",
    }, "lib.py")
    lib = repo / "lib.py"
    for harmless in ("def f(a, b, c=0, d=1): return a\n", "def f(first, b, c=0): return first\n"):
        lib.write_text(harmless, encoding="utf-8")
        assert failures() == set(), harmless
    for breaking in ("def f(b, c=0): return b\n", "def f(b, a, c=0): return a\n", "def f(a, new=1, b=2): return a\n"):
        lib.write_text(breaking, encoding="utf-8")
        assert failures() == {"test_app_l3_calls_f"}, breaking


def test_wrong_guesses_about_untyped_values_are_dropped():
    sites = _sites(TARGET, """
        import pkg.target
        def go(anything, svc: pkg.target.Svc):
            anything.util(1)          # only Svc has a util(), and this fits it
            anything.util(1, 2, 3)    # doesn't fit: some other object
            svc.util(1, 2, 3)         # certain, so a broken call is worth reporting
    """)
    assert [(s.line, s.n_positional) for s in sites] == [(4, 1), (6, 3)]


def test_keyword_swallowed_by_a_wrapper_is_reported(tmp_path):
    lib = """
        import functools

        class dispatch:
            def __init__(self, fn):
                functools.update_wrapper(self, fn)
                self.fn = fn

            @property
            def __signature__(self):
                import inspect
                sig = inspect.signature(self.fn)
                extra = inspect.Parameter("extra", inspect.Parameter.VAR_KEYWORD)
                return sig.replace(parameters=[*sig.parameters.values(), extra])

            def __call__(self, *args, backend=None, **kwargs):
                return self.fn(*args, **kwargs)

        @dispatch
        def f(a, depth=1): return a
    """
    repo, path, failures = _generate(tmp_path, {
        "lib.py": lib,
        "app.py": "import lib\ndef go():\n    lib.f(1, depth=2)\n    lib.f(1, backend='x')\n",
    }, "lib.py")
    assert failures() == set()
    (repo / "lib.py").write_text(textwrap.dedent(lib).replace("depth", "limit"), encoding="utf-8")
    assert failures() == {"test_app_l3_calls_f"}


DECORATED = """
    import functools

    def logged(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            return fn(*args, **kwargs)
        return wrapper

    def with_session(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            return fn("session", *args, **kwargs)
        return wrapper

    @logged
    def plain(a): return a

    @with_session
    def load(session, key): return key
"""


def test_decorated_functions(tmp_path):
    repo, path, failures = _generate(tmp_path, {
        "lib.py": DECORATED,
        "app.py": "import lib\ndef go():\n    lib.plain(1)\n    lib.load('k')\n",
    }, "lib.py")
    # load('k') is right although its visible signature is (session, key).
    assert failures() == set()
    changed = textwrap.dedent(DECORATED).replace("def plain(a)", "def plain(a, b)").replace("def load(", "def fetch(")
    (repo / "lib.py").write_text(changed, encoding="utf-8")
    # Decorators don't hide a new required parameter, and a missing function is still noticed.
    assert failures() == {"test_app_l3_calls_plain", "test_app_l4_calls_load"}


def test_only_direct_dependents_are_read_and_only_once(tmp_path, monkeypatch):
    repo, path, _ = _generate(tmp_path, {
        "lib.py": "def f(a): return a\n",
        "near.py": "from lib import f\ndef g():\n    return f(1)\n",
        "far.py": "from near import g\ndef h():\n    return g()\n",
    }, "lib.py")
    doctor = CodebaseDoctor(repo_path=str(repo))
    doctor.scan()
    read = []
    collect = test_generator.collect_call_sites
    monkeypatch.setattr(test_generator, "collect_call_sites", lambda root, target, callers, linker: (
        read.append(callers), collect(root, target, callers, linker))[1])
    report = doctor.analyze_change("lib.py")
    assert report.affected_files == ["far.py", "near.py"]
    code, _ = doctor.test_generator.generate_tests_for_impact(report, output_dir=tmp_path / "out")
    assert read == [["near.py"]]
    tests = [n.name for n in ast.parse(code).body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]
    assert tests == report.suggested_tests == ["test_import_lib", "test_import_near", "test_near_l3_calls_f"]

    (repo / "near.py").write_text("from lib import f\n\n\nf(2)\n", encoding="utf-8")
    assert "test_near_l4_calls_f" in doctor.test_generator.planned_test_names("lib.py", report.affected_files)


def test_same_named_callers_each_get_a_test(tmp_path):
    caller = "from lib import f\ndef go():\n    f(1)\n"
    _, path, _ = _generate(tmp_path, {
        "lib.py": "def f(a): return a\n", "one/util.py": caller, "two/util.py": caller,
    }, "lib.py")
    code = path.read_text(encoding="utf-8")
    assert "def test_util_l3_calls_f():" in code and "def test_util_l3_calls_f__2():" in code


def test_files_that_run_on_import_or_need_another_platform(tmp_path):
    _, path, failures = _generate(tmp_path, {
        "lib/__init__.py": "",
        "lib/core.py": "def f(a): return a\n",
        "lib/__main__.py": "from lib.core import f\nraise SystemExit(f(3))\n",
        "lib/other_os.py": "import os\nfrom lib.core import f\nFLAG = os.NO_SUCH_FLAG\nf(1)\n",
    }, "lib/core.py")
    assert "test_import_lib___main__" not in path.read_text(encoding="utf-8")
    assert failures() == set()


def test_repo_root_init_is_not_a_target(tmp_path):
    _, path, _ = _generate(tmp_path, {
        "__init__.py": "def f(): pass\n", "app.py": "x = 1\n",
    }, "__init__.py")
    assert path is None


def test_repository_paths_cannot_inject_code(tmp_path):
    # Quotes are not allowed in Windows file names, so the hostile names are planned rather than created.
    evil = 'x"""\nimport os; os.abort()\n"""\\'
    generator = TestGenerator(tmp_path / "it's a {repo}")
    site = CallSite(f"{evil}.py", 3, None, "f", 1, ())
    generator.plan = lambda *_: (["lib", f"{evil}'); import evil; ('"], [site])
    report = ImpactReport(
        target_file=f"{evil}/lib.py", target_symbols=[], affected_components=[], affected_files=[],
        blast_radius_score=0.0, risk_areas=[], suggested_tests=[], whole_file=True,
    )
    code, _ = generator.generate_tests_for_impact(report, output_dir=tmp_path / "out")

    tree = ast.parse(code)
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported == {"ast", "importlib", "inspect", "sys", "types", "pytest"}
    strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)}
    assert {report.target_file, str(generator.repo_root), site.describe()} <= strings


def _make_repo(root: Path, target_src: str):
    (root / "lib.py").write_text(textwrap.dedent(target_src), encoding="utf-8")
    (root / "app.py").write_text(textwrap.dedent("""
        from lib import Client, total

        c = Client("key")
        c.fetch("/items", timeout=5)
        print(total([1, 2]))
    """), encoding="utf-8")


ORIGINAL = """
    def total(items): return sum(items)
    class Client:
        def __init__(self, key): self.key = key
        def fetch(self, path, timeout=10): return path
"""


def test_generated_tests_pass_then_catch_breaking_change(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _make_repo(repo, ORIGINAL)
    out = tmp_path / "out"

    doctor = CodebaseDoctor(repo_path=str(repo))
    doctor.scan()
    report = doctor.analyze_change("lib.py")
    execution, path = doctor.generate_and_run_tests(report, output_dir=out)
    assert path.parent == out
    assert execution.total == 5  # 2 imports + 3 call sites
    assert execution.failed == 0

    # Rename a keyword and add a required parameter: both callers must break.
    (repo / "lib.py").write_text(textwrap.dedent("""
        def total(items, start): return sum(items, start)
        class Client:
            def __init__(self, key): self.key = key
            def fetch(self, path, deadline=10): return path
    """), encoding="utf-8")
    execution = doctor.test_runner.run_tests(path)
    failed = {r.test_name for r in execution.results if not r.passed}
    # app.py calls total() at import time, so its import check fails too.
    assert failed == {"test_import_app", "test_app_l5_calls_client_fetch", "test_app_l6_calls_total"}


def test_generated_tests_fail_when_symbol_removed(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _make_repo(repo, ORIGINAL)
    doctor = CodebaseDoctor(repo_path=str(repo))
    doctor.scan()
    _, path = doctor.generate_and_run_tests(doctor.analyze_change("lib.py"), output_dir=tmp_path / "out")

    (repo / "lib.py").write_text("def total(items): return sum(items)\n", encoding="utf-8")
    execution = doctor.test_runner.run_tests(path)
    assert execution.failed >= 1
    assert "no longer exists" in execution.raw_output or "ImportError" in execution.raw_output


class FakeLLM(BaseLLMProvider):
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.prompts = reply, error, []

    def generate(self, prompt, system_prompt=None):
        self.prompts.append(prompt)
        if self.error:
            raise LLMError(self.error)
        return self.reply


def test_llm_tests_are_validated_and_written(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _make_repo(repo, ORIGINAL)
    llm = FakeLLM("Here you go:\n```python\nimport lib\n\ndef test_total():\n    assert lib.total([1, 2]) == 3\n```")
    doctor = CodebaseDoctor(repo_path=str(repo), llm=llm)
    doctor.scan()
    report = doctor.analyze_change("lib.py")

    execution, _ = doctor.generate_and_run_tests(report, output_dir=tmp_path / "out", use_llm=True)
    assert "app.py:5 calls Client.fetch" in llm.prompts[0]
    assert (tmp_path / "out" / "test_llm_lib.py").exists()
    assert execution.total == 6 and execution.failed == 0


def test_llm_tests_reject_invalid_code(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _make_repo(repo, ORIGINAL)
    doctor = CodebaseDoctor(repo_path=str(repo), llm=FakeLLM("```python\ndef test_x(:\n```"))
    doctor.scan()
    report = doctor.analyze_change("lib.py")
    try:
        doctor.test_generator.generate_llm_tests(report, output_dir=tmp_path / "out")
    except LLMError as exc:
        assert "invalid Python" in str(exc)
    else:
        raise AssertionError("expected LLMError")


def test_rag_falls_back_to_graph_answer_when_llm_fails():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()
    rag = GraphRAG(doctor.graph, FakeLLM(error="HTTP 500"))
    res = rag.answer_query("what calls process_payment?")
    assert res["used_llm"] is False
    assert "LLM call failed" in res["answer"]
    assert "OrderService.checkout" in res["answer"]


def test_rag_uses_llm_with_graph_context():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()
    llm = FakeLLM("model answer")
    res = GraphRAG(doctor.graph, llm).answer_query("what calls process_payment?")
    assert res["answer"] == "model answer"
    assert res["used_llm"] is True
    assert "Direct callers:" in llm.prompts[0] and "process_payment" in llm.prompts[0]


def test_project_in_a_subfolder_is_importable(tmp_path):
    # service/ is run from its own folder, so its files import each other without a prefix.
    repo, path, failures = _generate(tmp_path, {
        "service/__init__.py": "",
        "service/db.py": "def connect(): return 1\n",
        "service/pay.py": "from db import connect\n\ndef charge(amount): return connect() * amount\n",
        "service/shop.py": "from pay import charge\n\ndef buy():\n    return charge(amount=3)\n",
    }, "service/pay.py")
    assert failures() == set()
    (repo / "service/pay.py").write_text("from db import connect\n\ndef charge(value): return connect() * value\n", encoding="utf-8")
    assert failures() == {"test_shop_l4_calls_charge"}


def test_function_defined_only_on_some_platforms_is_not_reported(tmp_path):
    lib = "def plain(x): return x\nif False:\n    def special(x): return x\n"
    repo, path, failures = _generate(tmp_path, {
        "lib.py": lib,
        "app.py": "import lib\ndef go():\n    lib.plain(1)\n    lib.special(1)\n",
    }, "lib.py")
    assert "calls_special" in path.read_text(encoding="utf-8")
    assert failures() == set()
    (repo / "lib.py").write_text("def plain(x): return x\n", encoding="utf-8")
    assert failures() == {"test_app_l4_calls_special"}


def test_folder_named_like_a_missing_dependency_is_not_used_for_it(tmp_path):
    repo, path, failures = _generate(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/core.py": "def run(x): return x\n",
        "pkg/parse/__init__.py": "",
        "pkg/parse/notinstalled/__init__.py": "",
        "pkg/parse/reader.py": "from pkg.core import run\nimport notinstalled\nnotinstalled.Parser\ndef go(): run(1)\n",
        "pkg/parse/wrapped.py": "from pkg.core import run\ntry:\n    import notinstalled\n"
                                "except ImportError:\n    raise ImportError('please install it')\ndef go(): run(2)\n",
    }, "pkg/core.py")
    assert failures() == set()
    assert "IMPORT_ROOTS = [REPO_ROOT, REPO_ROOT / \"src\", *(REPO_ROOT / p for p in [])]" in path.read_text(encoding="utf-8")


def test_broken_import_is_tried_once(tmp_path):
    repo, path, failures = _generate(tmp_path, {
        "lib.py": "def f(x): return x\n",
        **{f"user{i}.py": "from lib import f\ndef go(): f(1)\n" for i in range(5)},
    }, "lib.py")
    assert failures() == set()
    (repo / "lib.py").write_text(
        "import pathlib\nlog = pathlib.Path(__file__).with_name('log')\nlog.open('a').write('x')\nraise RuntimeError('broken')\n",
        encoding="utf-8")
    assert len(failures()) == 11  # every check says so
    assert (repo / "log").read_text() == "x"


def test_class_that_understates_its_signature_is_not_reported(tmp_path):
    lib = """
        import inspect

        class Meta(type):
            @property
            def __signature__(cls):
                return inspect.Signature([inspect.Parameter("arg", inspect.Parameter.POSITIONAL_ONLY)])

        class Cos(metaclass=Meta):
            def __new__(cls, *args, **options): return object.__new__(cls)

        def plain(x): return x
    """
    repo, path, failures = _generate(tmp_path, {
        "lib.py": lib, "app.py": "from lib import Cos\ndef go(): return Cos(1, evaluate=False)\n",
    }, "lib.py")
    assert failures() == set()


def test_module_that_already_fails_on_import_is_not_reported(tmp_path):
    repo, path, failures = _generate(tmp_path, {
        "lib.py": "def f(x): return x\nLIMIT = 3\n",
        "script.py": "from lib import f, LIMIT\nraise RuntimeError('needs a server')\n",
        "user.py": "from lib import f, LIMIT\ndef go(): return f(LIMIT)\n",
    }, "lib.py")
    assert failures() == set()
    (repo / "lib.py").write_text("def f(x): return x\n", encoding="utf-8")  # LIMIT is gone: both notice
    assert failures() == {"test_import_script", "test_import_user"}
