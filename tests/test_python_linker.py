"""Python name resolution across files: what does each call really point at?"""

import textwrap

import pytest

from codebase_doctor.doctor import CodebaseDoctor


@pytest.fixture
def graph(tmp_path):
    def build(files):
        for name, source in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(source), encoding="utf-8")
        doctor = CodebaseDoctor(str(tmp_path))
        doctor.scan()
        return doctor.graph.graph

    return build


def calls(graph, source):
    return {v for _, v, d in graph.out_edges(source, data=True) if d["edge_type"] in ("CALLS", "INSTANTIATES")}


SHAPES = """
    class Shape:
        def __init__(self): self.unit = Unit()
        def area(self): return 0
        def describe(self): return self.area()

    class Square(Shape):
        def __init__(self): super().__init__()
        def area(self): return self.unit.scale(4)

    class Unit:
        def scale(self, n): return n
"""


def test_inherited_method_overrides_and_super(graph):
    g = graph({"shapes.py": SHAPES, "app.py": """
        from shapes import Square

        def show():
            return Square().describe()
    """})
    assert calls(g, "app.show") == {"shapes.Square", "shapes.Shape.describe"}
    # self.area() can land in a subclass, so changing Square.area affects describe().
    assert calls(g, "shapes.Shape.describe") == {"shapes.Shape.area", "shapes.Square.area"}
    assert calls(g, "shapes.Square.__init__") == {"shapes.Shape.__init__"}
    # An attribute set in the base class keeps its type in the subclass.
    assert calls(g, "shapes.Square.area") == {"shapes.Unit.scale"}


def test_names_reexported_by_a_package(graph):
    g = graph({
        "pkg/__init__.py": "from .core import *\nfrom .extra import helper as assist\n",
        "pkg/core.py": "def run(): ...\n",
        "pkg/extra.py": "def helper(): ...\n",
        "app.py": "import pkg as p\nfrom pkg import assist\n\ndef main():\n    p.run()\n    assist()\n",
    })
    assert calls(g, "app.main") == {"pkg.core.run", "pkg.extra.helper"}


def test_star_import_respects_dunder_all(graph):
    g = graph({
        "pkg/__init__.py": "from .paths import *\nfrom .flow import *\n",
        "pkg/paths.py": "__all__ = ['shortest']\n\ndef shortest(): ...\n",
        "pkg/flow.py": "from .paths import _basic as shortest\n__all__ = ['flow']\n\ndef flow(): ...\n",
        "app.py": "import pkg\n\ndef main():\n    pkg.shortest()\n    pkg.flow()\n",
    })
    assert calls(g, "app.main") == {"pkg.paths.shortest", "pkg.flow.flow"}


def test_builtins_and_local_variables_are_not_mistaken_for_repo_code(graph):
    g = graph({"m.py": """
        class Hasher:
            def hash(self, x): return hash(x)
            def feed(self, run): return run()

        def run(): ...
    """})
    assert calls(g, "m.Hasher.hash") == set()
    assert calls(g, "m.Hasher.feed") == set()


@pytest.mark.parametrize("body", [
    "def use(svc: Service): svc.go()",
    "def use(svc: 'Service | None'): svc.go()",
    "def use():\n    svc = Service()\n    svc.go()",
    "def use():\n    with Service() as svc:\n        svc.go()",
    "def use():\n    svc = make()\n    svc.go()",
    "def use():\n    default.go()",
])
def test_receiver_type_is_found(graph, body):
    g = graph({
        "service.py": """
            class Service:
                def go(self): ...
                def __enter__(self): return self

            class Other:
                def go(self): ...

            def make(): return Service()

            default = Service()
        """,
        "use.py": "from service import Service, make, default\n\n" + body + "\n",
    })
    assert "service.Service.go" in calls(g, "use.use")
    assert "service.Other.go" not in calls(g, "use.use")


def test_unknown_receiver_is_linked_only_when_unambiguous(graph):
    g = graph({
        "a.py": "class A:\n    def rebuild_index(self): ...\n    def refresh(self): ...\n    def append(self, x): ...\n",
        "b.py": "class B:\n    def refresh(self): ...\n",
        "c.py": "def f(x):\n    x.rebuild_index()\n    x.refresh()\n    x.append(1)\n",
    })
    # refresh() exists on two unrelated classes and append() on every list: no guess.
    assert calls(g, "c.f") == {"a.A.rebuild_index"}


def test_property_access_and_callbacks_are_dependencies(graph):
    g = graph({"m.py": """
        class Box:
            @property
            def size(self): return 1
            def show(self): return self.size

        def key(x): return x
        def order(xs): return sorted(xs, key=key)
    """})
    assert calls(g, "m.Box.show") == {"m.Box.size"}
    assert g.edges["m.order", "m.key"]["edge_type"] == "REFERENCES"


def test_import_cycle_between_reexports_terminates(graph):
    g = graph({"a.py": "from b import x\n", "b.py": "from a import x\n", "c.py": "import a\n\ndef f(): a.x()\n"})
    assert calls(g, "c.f") == set()


@pytest.mark.parametrize("body, expected", [
    # A dispatch table, read in every usual way.
    ("TABLE = {'a': on_a, 'b': on_b}\ndef go(k): TABLE[k](1)", {"on_a", "on_b"}),
    ("TABLE = {'a': on_a, 'b': on_b}\ndef go(k):\n    f = TABLE.get(k)\n    f(1)", {"on_a", "on_b"}),
    ("HOOKS = [on_a]\nHOOKS.append(on_b)\ndef go():\n    for hook in HOOKS:\n        hook(1)", {"on_a", "on_b"}),
    # Aliases, defaults, closures and partial application.
    ("alias = on_a if FLAG else on_b\ndef go(): alias(1)", {"on_a", "on_b"}),
    ("def go(f=on_a): f(1)", {"on_a"}),
    ("import functools\ndef go():\n    f = functools.partial(on_a, 1)\n    f()", {"on_a"}),
    # Passed in by a caller, by position or keyword, and through another function.
    ("def go(f, x=0): f(1)\ndef main(): go(on_a); go(x=1, f=on_b)", {"on_a", "on_b"}),
    ("def pick(): return on_a\ndef go():\n    f = pick()\n    f(1)", {"on_a"}),
    ("def go(f): f(1)\ndef relay(g): go(g)\ndef main(): relay(on_b)", {"on_b"}),
])
def test_functions_are_followed_through_variables(graph, body, expected):
    g = graph({"m.py": "FLAG = 1\ndef on_a(x=0): ...\ndef on_b(x=0): ...\n" + body + "\n"})
    assert calls(g, "m.go") == {f"m.{name}" for name in expected} | ({"m.pick"} if "pick()" in body else set())


def test_objects_are_followed_into_untyped_code(graph):
    g = graph({
        "jobs.py": """
            class Job:
                def __init__(self, on_done): self.on_done = on_done
                def run(self): return self.on_done(1)

            class Quiet(Job):
                def run(self): ...
        """,
        "app.py": """
            from jobs import Job, Quiet
            import work

            def report(x): ...

            def main():
                work.start(Job(report))

            def other(): work.start(Quiet(None))
        """,
        "work.py": "def start(job):\n    job.run()\n",
    })
    assert calls(g, "work.start") == {"jobs.Job.run", "jobs.Quiet.run"}
    assert calls(g, "jobs.Job.run") == {"app.report"}


def test_registering_decorator(graph):
    g = graph({"m.py": """
        COMMANDS = {}

        def command(f):
            COMMANDS[f.__name__] = f
            return f

        @command
        def build(): ...

        def main(name): COMMANDS[name]()
    """})
    assert calls(g, "m.main") == {"m.build"}


def test_changing_a_table_entry_reaches_the_dispatcher(tmp_path):
    (tmp_path / "rules.py").write_text("def minimum(v, limit): ...\n", encoding="utf-8")
    (tmp_path / "engine.py").write_text(
        "import rules\nRULES = {'min': rules.minimum}\n\ndef check(name, v):\n    return RULES[name](v, 3)\n", encoding="utf-8")
    doctor = CodebaseDoctor(str(tmp_path))
    doctor.scan()
    report = doctor.analyze_change("rules.minimum")
    assert "test_engine_l5_calls_minimum" in report.suggested_tests

    execution, path = doctor.generate_and_run_tests(report, output_dir=tmp_path / "out")
    assert execution.failed == 0
    (tmp_path / "rules.py").write_text("def minimum(v, limit, strict): ...\n", encoding="utf-8")
    failed = {r.test_name for r in doctor.test_runner.run_tests(path).results if not r.passed}
    assert failed == {"test_engine_l5_calls_minimum"}


def test_a_variable_that_could_be_anything_is_dropped(graph):
    names = [f"f{i}" for i in range(80)]
    g = graph({"m.py": "\n".join(f"def {n}(): ..." for n in names) + f"\nALL = [{', '.join(names)}]\ndef go(i): ALL[i]()\n"})
    assert calls(g, "m.go") == set()


def test_standard_library_is_not_confused_with_a_file_of_the_same_name(graph):
    g = graph({
        "pkg/__init__.py": "",
        "pkg/core/__init__.py": "",
        "pkg/core/random.py": "class Random: ...\ndef shuffle(xs): ...\n",
        "pkg/line.py": "import random\n\ndef point():\n    random.shuffle([])\n    return random.Random(1)\n",
        "pkg/own.py": "from pkg.core.random import shuffle\n\ndef mix(): shuffle([])\n",
    })
    assert calls(g, "pkg.line.point") == set()
    assert calls(g, "pkg.own.mix") == {"pkg.core.random.shuffle"}
