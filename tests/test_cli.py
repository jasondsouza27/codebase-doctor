import subprocess

import pytest
from click.testing import CliRunner

from codebase_doctor.cli import main
from codebase_doctor.repo_manager import RepoManager


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "lib.py").write_text("def area(w, h):\n    return w * h\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("from lib import area\n\n\ndef show():\n    return area(2, 3)\n", encoding="utf-8")
    for args in (["init"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"], ["add", "."], ["commit", "-m", "x"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    return tmp_path


def run(*args):
    return CliRunner().invoke(main, [str(a) for a in args])


def test_impact_lists_dependents_and_passes(repo):
    result = run("impact", "lib.py", "--repo", repo)
    assert result.exit_code == 0, result.output
    assert "test_app_l5_calls_area" in result.output


def test_unknown_target_fails(repo):
    result = run("impact", "nope.py", "--repo", repo)
    assert result.exit_code == 1 and "No file or symbol named 'nope.py'" in result.output


def test_impact_needs_a_target_for_a_whole_repository(repo):
    result = run("impact", "--repo", repo)
    assert result.exit_code == 2 and "Missing argument 'TARGET'" in result.output


def test_diff_fails_when_a_caller_breaks(repo):
    (repo / "lib.py").write_text("def area(w, h, unit):\n    return w * h\n", encoding="utf-8")
    result = run("diff", "--repo", repo, "--export-pr", repo / "out" / "pr.md")
    assert result.exit_code == 1
    comment = (repo / "out" / "pr.md").read_text(encoding="utf-8")
    assert "lib.py" in comment and "app.py" in comment


def test_diff_rejects_a_bad_base(repo):
    result = run("diff", "--repo", repo, "--base", "no-such-branch")
    assert result.exit_code == 1 and "no-such-branch" in result.output


@pytest.mark.parametrize("command", [["scan"], ["scan", "--incremental"], ["risks"], ["risks", "--refresh"], ["ask", "what calls area?"]])
def test_other_commands_run(repo, command):
    result = run(command[0], *command[1:], "--repo", repo)
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("flags, runs", [([], False), (["--run-tests"], True), (["--no-tests"], False)])
def test_code_from_a_url_is_only_run_when_asked(repo, monkeypatch, flags, runs):
    (repo / "app.py").write_text(
        "import pathlib\nfrom lib import area\npathlib.Path(__file__).with_name('ran').touch()\n\ndef show(): area(1, 2)\n",
        encoding="utf-8")
    original = RepoManager.__init__

    def as_if_cloned(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.is_cloned = True

    monkeypatch.setattr(RepoManager, "__init__", as_if_cloned)
    result = run("impact", "lib.py", "--repo", repo, *flags)
    assert result.exit_code == 0, result.output
    assert (repo / "ran").exists() is runs
