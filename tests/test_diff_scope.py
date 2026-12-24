"""Diff-to-symbol mapping: a change to one method should only implicate its callers."""

import subprocess
import textwrap

from codebase_doctor.diff_mapping import changed_symbols, parse_unified_diff
from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.models import Symbol, SymbolType


def _sym(q, kind, start, end):
    return Symbol(name=q.rsplit(".", 1)[-1], qualified_name=q, symbol_type=kind, file_path="m.py", line_start=start, line_end=end)


SYMBOLS = [
    _sym("m", SymbolType.MODULE, 1, 20),
    _sym("m.C", SymbolType.CLASS, 3, 12),
    _sym("m.C.a", SymbolType.METHOD, 4, 6),
    _sym("m.C.b", SymbolType.METHOD, 8, 12),
    _sym("m.f", SymbolType.FUNCTION, 15, 20),
]
LINES = ["import x", "", "class C:", "  def a(self):", "    return 1", "", "", "  def b(self):",
         "    y = 2", "    return y", "", "", "", "", "def f():", "  pass", "", "", "", ""]


def _diff(*hunks, removed=()):
    body = "\n".join(hunks) + ("\n" + "\n".join("-" + r for r in removed) if removed else "")
    return f"diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n{body}\n"


def test_parse_hunks():
    d = parse_unified_diff(_diff("@@ -5 +5,2 @@", "@@ -9,2 +10,0 @@"))["m.py"]
    assert d.added == [(5, 6)] and d.deletion_points == [10]
    assert not d.is_new and not d.removed_definition


def test_edit_inside_method_maps_to_method_only():
    d = parse_unified_diff(_diff("@@ -9 +9 @@"))["m.py"]
    assert [s.qualified_name for s in changed_symbols(d, SYMBOLS, LINES)] == ["m.C.b"]


def test_blank_and_comment_lines_are_ignored():
    d = parse_unified_diff(_diff("@@ -7 +7 @@"))["m.py"]  # line 7 is blank, between methods
    assert changed_symbols(d, SYMBOLS, LINES) == []


def test_module_level_change_is_whole_file():
    d = parse_unified_diff(_diff("@@ -1 +1 @@"))["m.py"]
    assert changed_symbols(d, SYMBOLS, LINES) is None


def test_removed_definition_is_whole_file():
    d = parse_unified_diff(_diff("@@ -13,3 +12,0 @@", removed=["  def gone(self):"]))["m.py"]
    assert d.removed_definition
    assert changed_symbols(d, SYMBOLS, LINES) is None


def test_edited_signature_is_not_a_removed_definition():
    d = parse_unified_diff(_diff("@@ -8 +8 @@", removed=["  def b(self, old):"]) + "+  def b(self):\n")["m.py"]
    assert not d.removed_definition
    assert [s.qualified_name for s in changed_symbols(d, SYMBOLS, LINES)] == ["m.C.b"]


def test_renamed_function_is_whole_file():
    d = parse_unified_diff(_diff("@@ -8 +8 @@", removed=["  def before(self):"]) + "+  def b(self):\n")["m.py"]
    assert d.removed_definition


def test_new_file_is_whole_file():
    text = "diff --git a/n.py b/n.py\nnew file mode 100644\n--- /dev/null\n+++ b/n.py\n@@ -0,0 +1,2 @@\n+a\n+b\n"
    d = parse_unified_diff(text)["n.py"]
    assert d.is_new and changed_symbols(d, [], ["a", "b"]) is None


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=str(repo), capture_output=True, check=True)


def test_analyze_diff_narrows_to_edited_method(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "svc.py").write_text(textwrap.dedent("""
        class Svc:
            def pay(self, amount):
                return amount

            def refund(self, amount):
                return -amount
    """), encoding="utf-8")
    (repo / "orders.py").write_text("from svc import Svc\n\ndef checkout():\n    return Svc().pay(10)\n", encoding="utf-8")
    (repo / "returns.py").write_text("from svc import Svc\n\ndef give_back():\n    return Svc().refund(5)\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    src = (repo / "svc.py").read_text(encoding="utf-8")
    (repo / "svc.py").write_text(src.replace("return -amount", "return -abs(amount)"), encoding="utf-8")

    doctor = CodebaseDoctor(repo_path=str(repo))
    report, _ = doctor.analyze_diff()
    rep = report.per_file_reports["svc.py"]
    assert rep.whole_file is False
    assert rep.changed_symbols == ["svc.Svc.refund"]
    assert report.affected_files == ["returns.py"]
    assert "test_returns_l4_calls_svc_refund" in report.suggested_tests
    assert not any("calls_svc_pay" in t for t in report.suggested_tests)

    whole, _ = doctor.analyze_diff(whole_files=True)
    assert whole.affected_files == ["orders.py", "returns.py"]
