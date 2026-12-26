"""
Opening repositories from Git URLs. Nothing here uses the network: git itself rewrites
https://github.com/acme/shop to a local bare repository (url.<base>.insteadOf), and only
the file:// protocol is allowed, so any other URL fails.
"""

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from codebase_doctor import repo_manager
from codebase_doctor.cli import main
from codebase_doctor.index_store import cache_dir
from codebase_doctor.repo_manager import RepoManager

URL = "https://github.com/acme/shop"


def git(cwd, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    res = subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True)
    return res.stdout.strip()


def commit(work, path, text):
    (work / path).write_text(text, encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-m", path)
    return git(work, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """A remote with three commits on main, a branch called feature/tax, and a tag v1."""
    root = tmp_path_factory.mktemp("template")
    work, bare = root / "work", root / "shop.git"
    (work / "src").mkdir(parents=True)
    git(work, "init", "--template=")
    git(work, "checkout", "-b", "main")
    first = commit(work, "src/lib.py", "def area(w, h):\n    return w * h\n")
    git(work, "tag", "v1")
    commit(work, "src/app.py", "from lib import area\n\n\ndef show():\n    return area(2, 3)\n")
    commit(work, "setup.py", "NAME = 'shop'\n")
    git(work, "checkout", "-b", "feature/tax")
    commit(work, "src/tax.py", "RATE = 0.2\n")
    git(work, "checkout", "main")
    git(root, "clone", "--bare", "--template=", str(work), str(bare))
    git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
    return root, first


@pytest.fixture
def remote(template, tmp_path, monkeypatch):
    root, first = template
    shutil.copytree(root, tmp_path / "remote")
    work, bare = tmp_path / "remote" / "work", tmp_path / "remote" / "shop.git"

    monkeypatch.setattr(RepoManager, "GIT_PROTOCOLS", "file")
    monkeypatch.setattr(RepoManager, "parse_git_url", classmethod(_parse_as_usual(RepoManager.parse_git_url)))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{bare.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", URL)
    return SimpleNamespace(
        work=work, first=first,
        commit=lambda path, text: commit(work, path, text),
        push=lambda: git(work, "push", "--force", "--all", str(bare)),
    )


def _parse_as_usual(parse):
    """URL validation with the real protocol list, while git may only use file://."""
    def wrapper(cls, url):
        allowed, cls.GIT_PROTOCOLS = cls.GIT_PROTOCOLS, "https:http:ssh:git"
        try:
            return parse(url)
        finally:
            cls.GIT_PROTOCOLS = allowed
    return wrapper


def files(mgr):
    return [mgr.get_relative_path(f) for f in mgr.get_source_files()]


def clones():
    folder = cache_dir() / "repos"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


# ----------------------------------------------------------------------- parsing

@pytest.mark.parametrize("url, expected", [
    ("https://github.com/o/r", ("https://github.com/o/r", "")),
    ("  https://GitHub.com/o/r/  ", ("https://github.com/o/r", "")),
    ("github.com/o/r", ("https://github.com/o/r", "")),
    ("https://github.com/o/r.git", ("https://github.com/o/r.git", "")),
    ("https://github.com/o/r?tab=readme-ov-file#usage", ("https://github.com/o/r", "")),
    ("https://github.com/o/r/issues/3", ("https://github.com/o/r", "")),
    ("https://github.com/o/r/tree/main", ("https://github.com/o/r", "main")),
    ("https://github.com/o/r/tree/main/src/core/", ("https://github.com/o/r", "main/src/core")),
    ("https://github.com/o/r/blob/main/my%20app.py?plain=1#L10", ("https://github.com/o/r", "main/my app.py")),
    ("https://gitlab.com/group/sub/r/-/tree/dev/lib", ("https://gitlab.com/group/sub/r", "dev/lib")),
    ("https://git.example.org:8443/g/r/-/blob/main/a.py", ("https://git.example.org:8443/g/r", "main/a.py")),
    ("https://bitbucket.org/o/r/src/main/lib", ("https://bitbucket.org/o/r", "main/lib")),
    ("https://git.example.org/a/tree/b", ("https://git.example.org/a/tree/b", "")),
    ("git@github.com:o/r.git", ("git@github.com:o/r.git", "")),
    ("ssh://git@github.com/o/r.git", ("ssh://git@github.com/o/r.git", "")),
])
def test_parse_git_url(url, expected):
    assert RepoManager._is_git_url(url.strip())
    assert RepoManager.parse_git_url(url) == expected


@pytest.mark.parametrize("url", [
    "ext::sh -c touch% pwned.git", "file:///etc/repo", "ftp://example.org/r.git", "https://", "https://github.com/",
    "ssh://-oProxyCommand=calc/r", "--upload-pack=calc.git", "git@-oProxyCommand=calc:r.git",
])
def test_unsafe_urls_never_reach_git(url, monkeypatch):
    monkeypatch.setattr(repo_manager.subprocess, "run", lambda *a, **k: pytest.fail("git was called"))
    with pytest.raises(ValueError, match="Unsupported Git URL"):
        RepoManager(url)


def test_a_local_path_is_not_a_url(tmp_path):
    folder = tmp_path / "project.git"
    folder.mkdir()
    mgr = RepoManager(str(folder))
    assert mgr.root_path == folder.resolve() and not mgr.is_cloned
    with pytest.raises(FileNotFoundError):
        RepoManager(str(tmp_path / "missing"))


# ----------------------------------------------------------------------- scopes

def test_whole_repository(remote):
    mgr = RepoManager(URL)
    assert files(mgr) == ["setup.py", "src/app.py", "src/lib.py"]
    assert mgr.is_cloned and mgr.is_git_repo() and mgr.focus_file is None
    assert git(mgr.root_path, "rev-list", "--count", "HEAD") == "1"  # shallow


def test_tree_url_limits_the_analysis_to_a_folder(remote):
    mgr = RepoManager(f"{URL}/tree/main/src")
    assert mgr.root_path.name == "src" and files(mgr) == ["app.py", "lib.py"]
    assert mgr.is_git_repo()


def test_branch_names_with_slashes(remote):
    assert "src/tax.py" in files(RepoManager(f"{URL}/tree/feature/tax"))
    assert files(RepoManager(f"{URL}/tree/feature/tax/src")) == ["app.py", "lib.py", "tax.py"]
    assert len(clones()) == 1  # both use the same clone


def test_blob_url_selects_a_file(remote):
    mgr = RepoManager(f"{URL}/blob/feature/tax/src/tax.py#L1")
    assert mgr.focus_file == "src/tax.py" and "setup.py" in files(mgr)


@pytest.mark.parametrize("ref", ["v1", "commit"])
def test_tags_and_commit_hashes(remote, ref):
    ref = remote.first if ref == "commit" else ref
    assert files(RepoManager(f"{URL}/tree/{ref}")) == ["src/lib.py"]
    assert files(RepoManager(f"{URL}/tree/{ref}/src", refresh=True)) == ["lib.py"]


def test_unknown_branch_and_path(remote):
    with pytest.raises(ValueError, match="no branch, tag or full commit hash for 'nope/src'"):
        RepoManager(f"{URL}/tree/nope/src")
    with pytest.raises(RuntimeError, match="nope"):
        RepoManager(f"{URL}/tree/nope")
    assert clones() == []
    with pytest.raises(FileNotFoundError, match="'nope' does not exist"):
        RepoManager(f"{URL}/tree/main/nope")


@pytest.mark.parametrize("path", ["../..", "src/../../..", "%2e%2e/%2e%2e", "..%5C..", "C:/Windows", "%2Fetc"])
def test_subpaths_stay_inside_the_clone(remote, path):
    with pytest.raises((ValueError, FileNotFoundError), match="outside the repository|does not exist"):
        RepoManager(f"{URL}/tree/main/{path}")


def test_links_out_of_the_clone_are_not_followed(remote, tmp_path):
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "key.py").write_text("KEY = 1\n", encoding="utf-8")
    mgr = RepoManager(f"{URL}/tree/main")
    root = mgr.root_path
    try:
        os.symlink(tmp_path / "secret", root / "folder", target_is_directory=True)
        os.symlink(tmp_path / "secret" / "key.py", root / "key.py")
        os.symlink(root / "setup.py", root / "alias.py")
    except OSError:
        pytest.skip("symlinks need extra rights on Windows")
    with pytest.raises(ValueError, match="outside the repository"):
        RepoManager(f"{URL}/tree/main/folder")
    found = [p.name for p in mgr.get_source_files()]
    assert "key.py" not in found and "alias.py" in found


@pytest.mark.parametrize("ref", ["-uevil", "--upload-pack=x", "a:b", "a*", "a b", "a..b", ""])
def test_ref_names_that_git_could_misread(ref):
    with pytest.raises(ValueError, match="Invalid branch"):
        RepoManager._check_ref_name(ref)


def test_option_like_branch_is_rejected(remote):
    with pytest.raises(ValueError, match="Invalid branch"):
        RepoManager(f"{URL}/tree/--upload-pack=calc")


# ----------------------------------------------------------------------- cache

def test_clone_is_reused_until_refreshed(remote, monkeypatch):
    root = RepoManager(URL).root_path
    assert root.parent == (cache_dir() / "repos").resolve() and root.name.startswith("shop-")
    remote.commit("new.py", "X = 1\n")
    remote.push()

    with monkeypatch.context() as offline:
        offline.setattr(RepoManager, "_git", lambda *a, **k: pytest.fail("used the network"))
        assert "new.py" not in files(RepoManager(URL))

    (root / "setup.py").write_text("edited\n", encoding="utf-8")
    mgr = RepoManager(URL, refresh=True)
    assert mgr.root_path == root and "new.py" in files(mgr)
    assert mgr.read_file("setup.py") == "NAME = 'shop'\n"


def test_refresh_follows_a_rewritten_branch(remote):
    RepoManager(f"{URL}/tree/feature/tax")
    git(remote.work, "checkout", "-B", "feature/tax", "v1")
    remote.commit("src/other.py", "Y = 1\n")
    remote.push()
    assert files(RepoManager(f"{URL}/tree/feature/tax", refresh=True)) == ["src/lib.py", "src/other.py"]


def test_failed_clone_leaves_nothing_behind(remote, tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="Failed to fetch https://github.com/acme/other"):
        RepoManager("https://user:secret@github.com/acme/other")

    # Killed halfway, with read-only files already written.
    def interrupted(cls, url, ref, target):
        target.mkdir(exist_ok=True)
        (target / "pack").write_text("x", encoding="utf-8")
        os.chmod(target / "pack", 0o444)
        raise KeyboardInterrupt

    monkeypatch.setattr(RepoManager, "_clone", classmethod(interrupted))
    for clone_dir in (None, str(tmp_path / "mine")):
        with pytest.raises(KeyboardInterrupt):
            RepoManager(URL, clone_dir=clone_dir)
    assert clones() == [] and not (tmp_path / "mine").exists()


def test_credentials_are_not_shown(remote):
    with pytest.raises(RuntimeError) as error:
        RepoManager("https://user:secret@github.com/acme/other")
    assert "secret" not in str(error.value)


def test_git_never_prompts_and_times_out(monkeypatch):
    def run(cmd, **kwargs):
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0" and "ext" not in kwargs["env"]["GIT_ALLOW_PROTOCOL"]
        assert "GIT_DIR" not in kwargs["env"] and kwargs["stdin"] == subprocess.DEVNULL
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setenv("GIT_DIR", "elsewhere")
    monkeypatch.setattr(repo_manager.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="clone timed out"):
        RepoManager(URL)
    assert clones() == []


def test_clone_into_a_chosen_directory(remote, tmp_path):
    result = CliRunner().invoke(main, ["clone", URL, "--target", str(tmp_path / "mine")])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "mine" / "setup.py").exists() and clones() == []
    again = CliRunner().invoke(main, ["clone", URL, "--target", str(tmp_path / "mine")])
    assert again.exit_code == 1 and "already exists" in again.output
    assert (tmp_path / "mine" / "setup.py").exists()


# ----------------------------------------------------------------------- diffs

@pytest.mark.parametrize("base, changed", [
    ("main", ["src/tax.py"]),
    ("origin/main", ["src/tax.py"]),
    ("v1", ["setup.py", "src/app.py", "src/tax.py"]),
    ("HEAD~1", ["src/tax.py"]),
    ("HEAD^^", ["setup.py", "src/tax.py"]),
    ("main~1", ["setup.py", "src/tax.py"]),
    (None, ["src/tax.py"]),  # a clean tree is compared with the commit before
])
def test_diff_fetches_a_missing_base(remote, base, changed):
    mgr = RepoManager(f"{URL}/tree/feature/tax")
    assert mgr.get_changed_files(base_ref=base) == changed


def test_diff_against_a_commit_hash_in_a_folder(remote):
    mgr = RepoManager(f"{URL}/tree/feature/tax/src")
    assert mgr.get_changed_files(base_ref=remote.first) == ["app.py", "tax.py"]


def test_refresh_also_updates_the_base(remote):
    url = f"{URL}/tree/feature/tax"
    RepoManager(url).get_changed_files(base_ref="main")
    git(remote.work, "checkout", "main")
    remote.commit("late.py", "Z = 1\n")
    remote.push()
    assert "late.py" in RepoManager(url, refresh=True).get_changed_files(base_ref="main")


@pytest.mark.parametrize("base", ["nope", "HEAD~50", "--output=x", "main:setup.py"])
def test_diff_with_a_base_that_cannot_be_fetched(remote, base):
    with pytest.raises(ValueError, match="not found or invalid"):
        RepoManager(URL).get_changed_files(base_ref=base)


def test_a_users_own_shallow_clone_is_left_alone(remote, tmp_path):
    git(tmp_path, "clone", "--depth=1", "--branch=feature/tax", URL, "own")
    with pytest.raises(ValueError, match="shallow clone"):
        RepoManager(str(tmp_path / "own")).get_changed_files(base_ref="main")


# ----------------------------------------------------------------------- command line

def run(*args):
    return CliRunner().invoke(main, [str(a) for a in args])


def test_impact_of_a_file_url_needs_no_target(remote):
    result = run("impact", "--no-tests", "--repo", f"{URL}/blob/main/src/lib.py")
    assert result.exit_code == 0, result.output
    assert "lib.py" in result.output and "show" in result.output


def test_refresh_option(remote):
    assert run("scan", "--repo", URL).exit_code == 0
    remote.commit("new.py", "X = 1\n")
    remote.push()
    assert "No file or symbol named 'new.py'" in run("impact", "new.py", "--no-tests", "--repo", URL).output
    result = run("impact", "new.py", "--no-tests", "--repo", URL, "--refresh")
    assert result.exit_code == 0, result.output


def test_diff_of_a_branch_url(remote):
    url = f"{URL}/tree/feature/tax"
    result = run("diff", "--repo", url, "--base", "main", "--no-tests")
    assert result.exit_code == 0 and "src/tax.py" in result.output, result.output
    result = run("diff", "--repo", url, "--base", "nope", "--no-tests")
    assert result.exit_code == 1 and "'nope' not found" in result.output


# ----------------------------------------------------------------------- dashboard

def test_dashboard_opens_urls_without_running_their_code(remote):
    testing = pytest.importorskip("streamlit.testing.v1")
    app = testing.AppTest.from_file(str(Path(__file__).parent.parent / "app.py"), default_timeout=60).run()
    assert [box.value for box in app.checkbox] == [True, True, True]  # the local demo_repo

    app.sidebar.text_input[0].set_value(f"{URL}/blob/main/setup.py").run()
    assert not app.exception and not app.error
    assert [box.value for box in app.selectbox if box.label == "File to change"] == ["setup.py"]
    assert [box.value for box in app.checkbox] == [False, False, False]


# ----------------------------------------------------------------------- files

def test_generated_files_are_skipped(tmp_path):
    for name in ("app.js", "app.min.js", "vendor.bundle.js", "site.min.css", "package-lock.json", "pnpm-lock.yaml"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    (tmp_path / "data.json").write_text("0" * (RepoManager.MAX_FILE_BYTES + 1), encoding="utf-8")
    assert files(RepoManager(str(tmp_path))) == ["app.js"]


def test_a_parent_folder_called_tests_does_not_hide_sources(tmp_path):
    root = tmp_path / "tests" / "project"
    root.mkdir(parents=True)
    (root / "app.py").write_text("X = 1\n", encoding="utf-8")
    (root / "test_app.py").write_text("Y = 1\n", encoding="utf-8")
    mgr = RepoManager(str(root))
    assert [f.name for f in mgr.get_source_files(exclude_tests=True)] == ["app.py"]
