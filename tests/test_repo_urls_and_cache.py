"""
Tests for Git URL parsing, subpath scoping, clone caching, large/lockfile filtering,
README/directory summaries, and shallow-clone diff handling.
"""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from codebase_doctor.repo_manager import ParsedGitURL, RepoManager


def _init_git_repo(path: Path) -> None:
    """Initialize a real git repository in path."""
    subprocess.run(["git", "init"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(path), capture_output=True, check=True)


def test_parse_git_url_variants():
    cases = [
        (
            "https://github.com/owner/repo",
            ParsedGitURL("https://github.com/owner/repo", None, None, "repo"),
        ),
        (
            "https://github.com/owner/repo/tree/main",
            ParsedGitURL("https://github.com/owner/repo", "main", None, "tree"),
        ),
        (
            "https://github.com/owner/repo/tree/dev/packages/core",
            ParsedGitURL("https://github.com/owner/repo", "dev", "packages/core", "tree"),
        ),
        (
            "https://github.com/owner/repo/blob/main/src/app.py",
            ParsedGitURL("https://github.com/owner/repo", "main", "src/app.py", "blob"),
        ),
        (
            "https://gitlab.com/group/proj/-/tree/main/lib",
            ParsedGitURL("https://gitlab.com/group/proj", "main", "lib", "tree"),
        ),
        (
            "github.com/owner/repo#readme",
            ParsedGitURL("https://github.com/owner/repo", None, None, "repo"),
        ),
        (
            "https://gitlab.com/group/proj/-/blob/develop/pkg/util.py?plain=1#L10",
            ParsedGitURL("https://gitlab.com/group/proj", "develop", "pkg/util.py", "blob"),
        ),
    ]

    for url, expected in cases:
        assert RepoManager.parse_git_url(url) == expected


def test_clone_cache_reuse_and_refresh(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEBASE_DOCTOR_CACHE_DIR", str(tmp_path))

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[:2] == ["git", "clone"]:
            target = Path(cmd[-1])
            (target / ".git").mkdir(parents=True, exist_ok=True)
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)

    # First call: clones into cache
    mgr1 = RepoManager("https://github.com/octocat/Hello-World")
    assert mgr1.is_cloned is True
    assert mgr1.from_cache is False
    assert mgr1.root_path.parent == tmp_path.resolve()
    clone_calls = [c for c, _ in calls if c[:2] == ["git", "clone"]]
    assert len(clone_calls) == 1

    # Second call: reuses cache without calling git clone
    mgr2 = RepoManager("https://github.com/octocat/Hello-World")
    assert mgr2.is_cloned is True
    assert mgr2.from_cache is True
    assert mgr2.root_path == mgr1.root_path
    clone_calls_after = [c for c, _ in calls if c[:2] == ["git", "clone"]]
    assert len(clone_calls_after) == 1

    # Third call with refresh=True: fetches updates
    mgr3 = RepoManager("https://github.com/octocat/Hello-World", refresh=True)
    assert mgr3.from_cache is True
    fetch_calls = [c for c, _ in calls if c[:2] == ["git", "fetch"]]
    assert len(fetch_calls) == 1


def test_failed_clone_cleans_up_created_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEBASE_DOCTOR_CACHE_DIR", str(tmp_path))

    captured_kwargs = {}

    def fake_run(cmd, **kwargs):
        captured_kwargs.update(kwargs)
        return MagicMock(returncode=128, stdout="", stderr="fatal: repository not found")

    monkeypatch.setattr("subprocess.run", fake_run)

    with pytest.raises(RuntimeError, match="Failed to clone"):
        RepoManager("https://github.com/octocat/nonexistent-repo")

    assert list(tmp_path.iterdir()) == []
    assert captured_kwargs.get("env", {}).get("GIT_TERMINAL_PROMPT") == "0"
    assert captured_kwargs.get("timeout") == 60


def _populate_monorepo(repo_dir: Path) -> None:
    (repo_dir / ".git").mkdir(parents=True, exist_ok=True)
    (repo_dir / "packages" / "pkg_a").mkdir(parents=True, exist_ok=True)
    (repo_dir / "packages" / "pkg_b").mkdir(parents=True, exist_ok=True)
    (repo_dir / "packages" / "pkg_a" / "mod.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (repo_dir / "packages" / "pkg_b" / "other.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    (repo_dir / "README.md").write_text("# Monorepo\n\nOverview of packages.\n", encoding="utf-8")
    (repo_dir / "package-lock.json").write_text('{"lockfileVersion": 3}', encoding="utf-8")
    (repo_dir / "bundle.min.js").write_text("console.log('minified');", encoding="utf-8")
    (repo_dir / "huge.json").write_text("{" + '"k":' + '"x"' * (520 * 1024) + "}", encoding="utf-8")


def test_tree_subpath_scoping_and_blob_focus(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEBASE_DOCTOR_CACHE_DIR", str(tmp_path))

    base_url = "https://github.com/owner/monorepo"
    tree_url = "https://github.com/owner/monorepo/tree/main/packages/pkg_a"
    _populate_monorepo(RepoManager._resolve_cache_dir(RepoManager.parse_git_url(base_url)))
    _populate_monorepo(RepoManager._resolve_cache_dir(RepoManager.parse_git_url(tree_url)))

    # 1. Whole repo filtering + README / directory summary
    mgr_root = RepoManager(base_url)
    rel_files = {mgr_root.get_relative_path(p) for p in mgr_root.get_source_files()}
    assert "packages/pkg_a/mod.py" in rel_files
    assert "packages/pkg_b/other.py" in rel_files
    assert "package-lock.json" not in rel_files
    assert "bundle.min.js" not in rel_files
    assert "huge.json" not in rel_files

    readme = mgr_root.get_readme_content(max_chars=25)
    assert readme is not None
    assert readme.startswith("# Monorepo")
    assert len(readme) <= 25

    dir_summary = mgr_root.get_directory_summary(max_entries=50)
    assert "packages/pkg_a/mod.py" in dir_summary
    assert "packages/pkg_b/other.py" in dir_summary

    # 2. Subpath scoping via /tree/<branch>/<subpath>
    mgr_scoped = RepoManager("https://github.com/owner/monorepo/tree/main/packages/pkg_a")
    assert mgr_scoped.scope_subpath == "packages/pkg_a"
    assert mgr_scoped.focus_file is None
    assert mgr_scoped.branch == "main"
    assert mgr_scoped.scan_root == (mgr_scoped.root_path / "packages" / "pkg_a").resolve()

    scoped_files = mgr_scoped.get_source_files()
    scoped_rels = [mgr_scoped.get_relative_path(p) for p in scoped_files]
    assert scoped_rels == ["mod.py"]
    assert "def a()" in mgr_scoped.read_file("mod.py")
    # Fallback to root_path when reading repo-level README
    assert "Monorepo" in mgr_scoped.read_file("README.md")

    # 3. Blob focus via /blob/<branch>/<file>
    mgr_blob = RepoManager("https://github.com/owner/monorepo/blob/main/packages/pkg_b/other.py")
    assert mgr_blob.scope_subpath is None
    assert mgr_blob.focus_file == "packages/pkg_b/other.py"
    assert mgr_blob.branch == "main"
    assert mgr_blob.scan_root == mgr_blob.root_path

    blob_rels = {mgr_blob.get_relative_path(p) for p in mgr_blob.get_source_files()}
    assert "packages/pkg_a/mod.py" in blob_rels
    assert "packages/pkg_b/other.py" in blob_rels


def test_shallow_clone_diff_error_handling(tmp_path):
    source_repo = tmp_path / "source_repo"
    source_repo.mkdir()
    _init_git_repo(source_repo)

    app_py = source_repo / "app.py"
    app_py.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(source_repo), capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "Commit 1"], cwd=str(source_repo), capture_output=True, check=True)

    app_py.write_text("def greet():\n    return 'hello world'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(source_repo), capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "Commit 2"], cwd=str(source_repo), capture_output=True, check=True)

    # Create shallow clone with depth 1
    shallow_dir = tmp_path / "shallow_clone"
    subprocess.run(
        ["git", "clone", "--depth", "1", source_repo.as_uri(), str(shallow_dir)],
        capture_output=True,
        check=True,
    )

    # Create a second shallow clone without remote so deepening fails
    broken_shallow = tmp_path / "broken_shallow"
    subprocess.run(
        ["git", "clone", "--depth", "1", source_repo.as_uri(), str(broken_shallow)],
        capture_output=True,
        check=True,
    )
    subprocess.run(["git", "remote", "remove", "origin"], cwd=str(broken_shallow), capture_output=True, check=True)

    # 1. Reachable remote: deepening on demand resolves HEAD~1 and returns app.py
    mgr = RepoManager(str(shallow_dir))
    changed = mgr.get_changed_files()
    assert "app.py" in changed

    # 2. Missing explicit base ref raises ValueError mentioning the ref
    with pytest.raises(ValueError, match="nonexistent"):
        mgr.get_changed_files(base_ref="nonexistent")

    # 3. Unreachable remote on shallow clone: raises ValueError mentioning shallow instead of returning []
    broken_mgr = RepoManager(str(broken_shallow))
    with pytest.raises(ValueError, match="shallow"):
        broken_mgr.get_changed_files()


def test_parse_git_url_ssh_bitbucket_and_case_preservation():
    cases = [
        (
            "ssh://git@github.com/owner/repo.git",
            ParsedGitURL("ssh://git@github.com/owner/repo.git", None, None, "repo"),
        ),
        (
            "bitbucket.org/owner/repo",
            ParsedGitURL("https://bitbucket.org/owner/repo", None, None, "repo"),
        ),
        (
            "https://bitbucket.org/owner/repo/src/main",
            ParsedGitURL("https://bitbucket.org/owner/repo", "main", None, "tree"),
        ),
        (
            "https://bitbucket.org/owner/repo/src/main/packages/core",
            ParsedGitURL("https://bitbucket.org/owner/repo", "main", "packages/core", "tree"),
        ),
        (
            "https://bitbucket.org/owner/repo/tree/main",
            ParsedGitURL("https://bitbucket.org/owner/repo", "main", None, "tree"),
        ),
        (
            "GitHub.com/Owner/Repo",
            ParsedGitURL("https://github.com/Owner/Repo", None, None, "repo"),
        ),
        (
            "GitHub.com/Owner/Repo/tree/FeatureBranch/SubDir",
            ParsedGitURL("https://github.com/Owner/Repo", "FeatureBranch", "SubDir", "tree"),
        ),
        (
            "Bitbucket.org/Owner/Repo",
            ParsedGitURL("https://bitbucket.org/Owner/Repo", None, None, "repo"),
        ),
    ]

    for url, expected in cases:
        assert RepoManager._is_git_url(url) is True
        assert RepoManager.parse_git_url(url) == expected


def test_get_source_files_exclude_tests_ignores_ancestor_test_dir(tmp_path):
    fixture_repo = tmp_path / "tests" / "fixture_repo"
    (fixture_repo / "pkg").mkdir(parents=True)
    (fixture_repo / "tests").mkdir(parents=True)
    (fixture_repo / "spec").mkdir(parents=True)

    (fixture_repo / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (fixture_repo / "pkg" / "helper.py").write_text("def help_fn():\n    return 2\n", encoding="utf-8")
    (fixture_repo / "tests" / "test_app.py").write_text("def test_main():\n    assert True\n", encoding="utf-8")
    (fixture_repo / "spec" / "helper_spec.py").write_text("def check():\n    return True\n", encoding="utf-8")
    (fixture_repo / "test_smoke.py").write_text("def test_smoke():\n    assert True\n", encoding="utf-8")

    mgr = RepoManager(str(fixture_repo))
    non_test_rels = {mgr.get_relative_path(p) for p in mgr.get_source_files(exclude_tests=True)}
    assert non_test_rels == {"app.py", "pkg/helper.py"}

    all_rels = {mgr.get_relative_path(p) for p in mgr.get_source_files(exclude_tests=False)}
    assert all_rels == {
        "app.py",
        "pkg/helper.py",
        "tests/test_app.py",
        "spec/helper_spec.py",
        "test_smoke.py",
    }
