"""
Repository Manager
Handles opening repositories from a path or Git URL, listing source files, and inspecting git diffs.
"""

import hashlib
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from shutil import rmtree
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import unquote, urlsplit

from codebase_doctor.index_store import cache_dir

COMMIT_HASH = re.compile(r"[0-9a-f]{40}")
SCP_URL = re.compile(r"[\w.-]+@[A-Za-z0-9][\w.-]*:[^:-].*")  # git@host:owner/name


def _hide_credentials(text: str) -> str:
    return re.sub(r"://[^/@\s]+@", "://", text)


def _remove_tree(path: Path) -> None:
    """Deletes a clone. Git's object files are read-only, which stops rmtree on Windows."""
    if os.name == "nt":
        for root, _, files in os.walk(path):
            for name in files:
                try:
                    os.chmod(os.path.join(root, name), stat.S_IWRITE)
                except OSError:
                    pass
    rmtree(path, ignore_errors=True)


class RepoManager:
    """Manages repository discovery, cloning, and file reading."""

    DEFAULT_IGNORED_DIRS: Set[str] = {
        ".git",
        ".codebase_doctor",
        "__pycache__",
        ".pytest_cache",
        "venv",
        ".venv",
        "env",
        ".env",
        "node_modules",
        ".idea",
        ".vscode",
        "dist",
        "build",
        "target",
        "bin",
        "obj",
        ".gradle",
        ".cargo",
        ".next",
        ".nuxt",
        "vendor",
        "cmake-build-debug",
        ".mypy_cache",
        ".tox",
        ".eggs",
    }

    # Comprehensive polyglot language extension map
    LANGUAGE_MAP: Dict[str, str] = {
        ".py": "Python",
        ".pyw": "Python",
        ".js": "JavaScript",
        ".jsx": "JavaScript",
        ".mjs": "JavaScript",
        ".cjs": "JavaScript",
        ".ts": "TypeScript",
        ".tsx": "TypeScript",
        ".vue": "Vue",
        ".svelte": "Svelte",
        ".c": "C",
        ".h": "C/C++ Header",
        ".cpp": "C++",
        ".cc": "C++",
        ".cxx": "C++",
        ".hpp": "C++ Header",
        ".hxx": "C++ Header",
        ".ino": "Arduino/C++",
        ".java": "Java",
        ".kt": "Kotlin",
        ".scala": "Scala",
        ".go": "Go",
        ".rs": "Rust",
        ".cs": "C#",
        ".php": "PHP",
        ".rb": "Ruby",
        ".sh": "Shell",
        ".bash": "Shell",
        ".zsh": "Shell",
        ".ps1": "PowerShell",
        ".sql": "SQL",
        ".json": "JSON",
        ".yaml": "YAML",
        ".yml": "YAML",
        ".toml": "TOML",
        ".xml": "XML",
        ".env": "Config",
        ".ini": "Config",
        ".cfg": "Config",
        ".html": "HTML",
        ".css": "CSS",
    }

    DEFAULT_EXTENSIONS: Set[str] = set(LANGUAGE_MAP.keys())
    SPECIAL_FILENAMES: Set[str] = {"dockerfile", "makefile", "cmakelists.txt", "jenkinsfile"}
    # Generated files that would otherwise match a supported extension.
    IGNORED_FILE_NAMES: Set[str] = {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml"}
    IGNORED_FILE_SUFFIXES: Tuple[str, ...] = (".min.js", ".min.css", ".bundle.js")
    MAX_FILE_BYTES = 512 * 1024

    GIT_HOSTS: Tuple[str, ...] = ("github.com/", "gitlab.com/", "bitbucket.org/")  # accepted without a scheme
    GIT_PROTOCOLS = "https:http:ssh:git"  # leaves out ext::, which runs a command, and file://
    GIT_TIMEOUT = 600

    def __init__(
        self,
        root_path: str,
        supported_extensions: Optional[Set[str]] = None,
        clone_dir: Optional[str] = None,
        refresh: bool = False,
    ):
        """
        root_path is a local directory or a Git URL. A URL is cloned into the cache directory
        and reused from there; refresh=True updates that clone first. With clone_dir, it is
        cloned there instead.
        """
        root_str = str(root_path).strip()
        self.remote_url: Optional[str] = None
        self.is_cloned: bool = False
        self.focus_file: Optional[str] = None  # the file a /blob/ URL points at

        if self._is_git_url(root_str):
            self.remote_url = _hide_credentials(root_str)
            self.is_cloned = True
            self._clone_root, subpath = self._open_url(root_str, clone_dir, refresh)
            self.root_path = self._apply_subpath(subpath)
        else:
            self.root_path = Path(root_path).resolve()
            if not self.root_path.exists():
                raise FileNotFoundError(f"Repository path does not exist: {self.root_path}")

        self.supported_extensions = supported_extensions or self.DEFAULT_EXTENSIONS

    # ------------------------------------------------------------- Git URLs and clones

    @classmethod
    def _is_git_url(cls, text: str) -> bool:
        lowered = text.lower()
        return (
            "://" in text
            or lowered.startswith(cls.GIT_HOSTS)
            or bool(SCP_URL.fullmatch(text))
            or (lowered.endswith(".git") and not Path(text).exists())
        )

    @classmethod
    def parse_git_url(cls, url: str) -> Tuple[str, str]:
        """
        Splits a URL into (URL to clone, scope). The scope is what follows /tree/, /blob/
        or Bitbucket's /src/, i.e. "<branch>/<path>", and "" for a whole repository.
        """
        text = re.split(r"[?#]", url.strip())[0].rstrip("/")
        if SCP_URL.fullmatch(text):
            return text, ""
        if text.lower().startswith(cls.GIT_HOSTS):
            text = f"https://{text}"
        parts = urlsplit(text)
        host = parts.hostname or ""
        segments = [s for s in parts.path.split("/") if s]
        if (
            parts.scheme not in cls.GIT_PROTOCOLS.split(":")
            or not re.fullmatch(r"[a-z0-9][\w.-]*", host)
            or not segments
        ):
            raise ValueError(
                f"Unsupported Git URL: {_hide_credentials(url)} (use https://, ssh:// or git@host:owner/name)"
            )

        if "-" in segments:  # GitLab: group/subgroup/name/-/tree/...
            repo, rest = segments[: segments.index("-")], segments[segments.index("-") + 1:]
        elif "github" in host or host == "bitbucket.org":
            repo, rest = segments[:2], segments[2:]
        else:
            repo, rest = segments, []
        scope = "/".join(rest[1:]) if rest and rest[0] in ("tree", "blob", "src") else ""

        user, at, server = parts.netloc.rpartition("@")
        return f"{parts.scheme}://{user}{at}{server.lower()}/{'/'.join(repo)}", unquote(scope)

    @classmethod
    def _open_url(cls, url: str, clone_dir: Optional[str], refresh: bool) -> Tuple[Path, str]:
        """Clones a URL, or finds its clone in the cache. Returns (clone root, path inside it)."""
        clone_url, scope = cls.parse_git_url(url)
        parts = [p for p in scope.split("/") if p]
        # Branch names may contain slashes, so there are several ways to split "<branch>/<path>".
        splits = [("/".join(parts[:i]), "/".join(parts[i:])) for i in range(len(parts), 0, -1)] or [("", "")]

        if not clone_dir and not refresh:
            for ref, subpath in splits:
                cached = cls._cache_path(clone_url, ref)
                if (cached / ".git").is_dir():
                    return cached, subpath

        ref, subpath = splits[0] if len(splits) == 1 else cls._split_scope(clone_url, splits)
        if ref:
            cls._check_ref_name(ref)
        try:
            if clone_dir:
                target = Path(clone_dir).resolve()
                existed = target.exists()
                try:
                    cls._clone(clone_url, ref, target)
                except BaseException:
                    if not existed:
                        _remove_tree(target)
                    raise
            else:
                target = cls._cache_path(clone_url, ref)
                if (target / ".git").is_dir():
                    cls._refresh_clone(target, ref)
                else:
                    cls._clone_to_cache(clone_url, ref, target)
        except RuntimeError as exc:
            raise RuntimeError(f"Failed to fetch {_hide_credentials(clone_url)}: {exc}") from None
        return target, subpath

    @classmethod
    def _split_scope(cls, clone_url: str, splits: List[Tuple[str, str]]) -> Tuple[str, str]:
        """Picks the split whose first half is a commit hash, or a branch or tag of the remote."""
        if COMMIT_HASH.fullmatch(splits[-1][0]):
            return splits[-1]
        names = [f"refs/{kind}/{ref}" for ref, _ in splits for kind in ("heads", "tags")]
        listing = cls._git("ls-remote", "--", clone_url, *names)
        found = {line.partition("\t")[2] for line in listing.splitlines()}
        for ref, subpath in splits:
            if f"refs/heads/{ref}" in found or f"refs/tags/{ref}" in found:
                return ref, subpath
        raise ValueError(f"{_hide_credentials(clone_url)} has no branch, tag or full commit hash for '{splits[0][0]}'")

    @staticmethod
    def _check_ref_name(name: str) -> None:
        """Rejects names that git could read as an option, a refspec or a pattern."""
        if not name or name.startswith("-") or ".." in name or re.search(r"[\s\x00-\x1f~^:?*\[\\]", name):
            raise ValueError(f"Invalid branch, tag or commit: '{name}'")

    @staticmethod
    def _cache_path(clone_url: str, ref: str) -> Path:
        url = re.sub(r"\.git$", "", clone_url)
        name = re.sub(r"[^\w.-]", "_", re.split(r"[/:]", url)[-1])[:40]
        digest = hashlib.sha256(f"{url}@{ref}".encode("utf-8")).hexdigest()[:12]
        return (cache_dir() / "repos" / f"{name}-{digest}").resolve()

    @classmethod
    def _git(cls, *args: str, repo: Optional[Path] = None) -> str:
        """Runs a git command that may use the network, without prompting. Raises RuntimeError if it fails."""
        # A git hook sets these, and they would point the command at the wrong repository.
        env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        env.update(
            GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_ALLOW_PROTOCOL=cls.GIT_PROTOCOLS,
            GIT_HTTP_LOW_SPEED_LIMIT="1", GIT_HTTP_LOW_SPEED_TIME="60",  # give up on a stalled download
        )
        # Named explicitly, so that a damaged clone can't make git pick a repository further up.
        location = ["--git-dir", str(repo / ".git"), "--work-tree", str(repo)] if repo else []
        try:
            res = subprocess.run(
                ["git", *location, *args], cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=cls.GIT_TIMEOUT, check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"git {args[0]} timed out after {cls.GIT_TIMEOUT} seconds") from None
        except FileNotFoundError:
            raise RuntimeError("git is not installed or not on PATH") from None
        if res.returncode != 0:
            raise RuntimeError(_hide_credentials(res.stderr.strip()) or f"git {args[0]} failed")
        return res.stdout

    @classmethod
    def _clone(cls, url: str, ref: str, target: Path) -> None:
        """Makes a clone with only the latest commit of ref (default branch if empty)."""
        if COMMIT_HASH.fullmatch(ref):
            cls._git("clone", "--quiet", "--depth=1", "--no-checkout", "--", url, str(target))
            cls._git("fetch", "--depth=1", "origin", ref, repo=target)
            cls._git("checkout", "--detach", "FETCH_HEAD", repo=target)
        else:
            branch = [f"--branch={ref}"] if ref else []
            cls._git("clone", "--quiet", "--depth=1", *branch, "--", url, str(target))

    @classmethod
    def _clone_to_cache(cls, url: str, ref: str, target: Path) -> None:
        """Clones next to target and renames, so that an interrupted clone is never reused."""
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = Path(tempfile.mkdtemp(prefix=".partial-", dir=target.parent))
        try:
            cls._clone(url, ref, partial)
            try:
                os.replace(partial, target)
            except OSError:
                if not (target / ".git").is_dir():  # else another process was faster
                    raise
        finally:
            _remove_tree(partial)

    @classmethod
    def _refresh_clone(cls, repo: Path, ref: str) -> None:
        cls._git("fetch", "--depth=1", "origin", ref or "HEAD", repo=repo)
        cls._git("reset", "--hard", "FETCH_HEAD", repo=repo)
        # Other branches were fetched for a diff and are now out of date. They are fetched again on demand.
        for line in cls._git("for-each-ref", "--format=%(HEAD)%(refname)", repo=repo).splitlines():
            if not line.startswith("*"):
                cls._git("update-ref", "--no-deref", "-d", line[1:], repo=repo)

    def _apply_subpath(self, subpath: str) -> Path:
        """Returns the directory to analyze: the one the URL names, or the whole clone if it names a file."""
        target = (self._clone_root / subpath).resolve()
        if target != self._clone_root and self._clone_root not in target.parents:
            raise ValueError(f"'{subpath}' is outside the repository")
        if target.is_file():
            self.focus_file = target.relative_to(self._clone_root).as_posix()
            return self._clone_root
        if not target.is_dir():
            raise FileNotFoundError(
                f"'{subpath}' does not exist in {self.remote_url}. If it is new, refresh the cached clone."
            )
        return target

    @classmethod
    def from_github(cls, repo_url: str, clone_dir: Optional[str] = None) -> "RepoManager":
        """Clones a repository, or opens its cached clone."""
        return cls(repo_url, clone_dir=clone_dir)

    # ------------------------------------------------------------------------- files

    @classmethod
    def detect_language(cls, file_path: str) -> str:
        """Determines the programming language of a file."""
        name = Path(file_path).name.lower()
        if name in cls.SPECIAL_FILENAMES:
            if "dockerfile" in name:
                return "Dockerfile"
            if "make" in name or "cmake" in name:
                return "Build/Make"
            return "Config"

        suffix = Path(file_path).suffix.lower()
        return cls.LANGUAGE_MAP.get(suffix, "Unknown")

    @classmethod
    def is_test_file(cls, file_path: Path | str) -> bool:
        """Determines if a file is a test file based on directory and filename conventions."""
        p = Path(file_path)
        parts = [part.lower() for part in p.parts]
        test_dir_names = {"test", "tests", "__tests__", "spec", "specs"}
        if any(part in test_dir_names for part in parts[:-1]):
            return True
        stem = p.stem.lower()
        if stem.startswith("test_") or stem.endswith(("_test", ".test", ".spec")) or stem == "test":
            return True
        return False

    def _is_source_file(self, path: Path) -> bool:
        """True for supported files, except lockfiles, minified files and very large ones."""
        name = path.name.lower()
        if path.suffix.lower() not in self.supported_extensions and name not in self.SPECIAL_FILENAMES:
            return False
        if name in self.IGNORED_FILE_NAMES or name.endswith(self.IGNORED_FILE_SUFFIXES):
            return False
        try:
            # A link out of the repository could expose any file on this machine.
            if path.is_symlink() and self.root_path not in path.resolve().parents:
                return False
            return path.stat().st_size <= self.MAX_FILE_BYTES
        except OSError:
            return True  # e.g. deleted in a diff

    def get_source_files(self, language: Optional[str] = None, exclude_tests: bool = False) -> List[Path]:
        """Discovers all source code files within the repository, ignoring non-source trees."""
        source_files: List[Path] = []
        for root, dirs, files in os.walk(self.root_path):
            # Prune ignored directories in-place
            dirs[:] = [d for d in dirs if d not in self.DEFAULT_IGNORED_DIRS and not d.startswith(".")]

            for file_name in files:
                file_path = Path(root) / file_name
                if not self._is_source_file(file_path):
                    continue
                if exclude_tests and self.is_test_file(file_path.relative_to(self.root_path)):
                    continue
                if language and self.detect_language(file_name).lower() != language.lower():
                    continue
                source_files.append(file_path)

        return sorted(source_files)

    def get_languages(self) -> Dict[str, int]:
        """Counts discovered files per programming language."""
        counts: Dict[str, int] = {}
        for f in self.get_source_files():
            lang = self.detect_language(str(f))
            counts[lang] = counts.get(lang, 0) + 1
        return dict(sorted(counts.items(), key=lambda x: x[1], reverse=True))

    def get_relative_path(self, path: Path) -> str:
        """Returns relative path from the repository root."""
        try:
            return str(path.resolve().relative_to(self.root_path)).replace("\\", "/")
        except ValueError:
            return str(path).replace("\\", "/")

    def read_file(self, relative_or_abs_path: str) -> str:
        """Reads file contents using UTF-8 with fallback decoding."""
        path = Path(relative_or_abs_path)
        if not path.is_absolute():
            path = self.root_path / path

        if not path.exists():
            raise FileNotFoundError(f"File not found: {path}")

        try:
            return path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return path.read_text(encoding="latin-1")

    def compute_file_hash(self, file_path: Union[str, Path]) -> str:
        """Computes SHA-256 hash of a file's raw content."""
        path = Path(file_path)
        if not path.is_absolute():
            path = self.root_path / path
        if not path.exists() or path.is_dir():
            return ""
        hasher = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                while chunk := f.read(65536):
                    hasher.update(chunk)
            return hasher.hexdigest()
        except (OSError, PermissionError):
            return ""

    def get_file_state(
        self, language: Optional[str] = None, exclude_tests: bool = False
    ) -> Dict[str, str]:
        """
        Returns a mapping of relative file paths to their SHA-256 content hashes
        for all discovered source files in the repository.
        """
        state: Dict[str, str] = {}
        for f in self.get_source_files(language=language, exclude_tests=exclude_tests):
            rel_path = self.get_relative_path(f)
            h = self.compute_file_hash(f)
            if h:
                state[rel_path] = h
        return state

    def get_incremental_changes(
        self,
        previous_state: Dict[str, str],
        language: Optional[str] = None,
        exclude_tests: bool = False,
    ) -> Dict[str, List[str]]:
        """
        Compares current repository file hashes against previous_state.
        Returns a dict with 'added', 'modified', 'deleted', and 'unchanged' relative file paths.
        """
        current_state = self.get_file_state(language=language, exclude_tests=exclude_tests)
        added: List[str] = []
        modified: List[str] = []
        unchanged: List[str] = []
        deleted: List[str] = []

        for rel_path, curr_hash in current_state.items():
            if rel_path not in previous_state:
                added.append(rel_path)
            elif curr_hash != previous_state[rel_path]:
                modified.append(rel_path)
            else:
                unchanged.append(rel_path)

        for rel_path in previous_state:
            if rel_path not in current_state:
                deleted.append(rel_path)

        return {
            "added": sorted(added),
            "modified": sorted(modified),
            "deleted": sorted(deleted),
            "unchanged": sorted(unchanged),
        }

    def is_git_repo(self) -> bool:
        """Checks if the repository is a valid initialized git repository."""
        if self.is_cloned or (self.root_path / ".git").exists():
            return True
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=str(self.root_path),
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                top_level = Path(res.stdout.strip()).resolve()
                # Do not treat user's home directory as project git repo
                if top_level == Path.home().resolve() and self.root_path.resolve() != Path.home().resolve():
                    return False
                return top_level == self.root_path.resolve() or (self.root_path / ".git").exists()
            return False
        except Exception:
            return False

    def _has_commit(self, ref: str) -> bool:
        res = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
            cwd=str(self.root_path), capture_output=True, text=True, check=False,
        )
        return res.returncode == 0

    def _check_ref(self, ref: str) -> None:
        """
        Raises ValueError unless ref names a commit, so it can't be read as an option or a path pattern.
        If this is our own shallow clone, a missing commit is fetched first.
        """
        if self._has_commit(ref):
            return
        reason = ""
        if self.is_cloned:
            try:
                self._fetch_ref(ref)
            except (RuntimeError, ValueError) as exc:
                reason = f". Fetching it failed: {exc}"
            if self._has_commit(ref):
                return
        elif (self.root_path / ".git" / "shallow").exists():
            reason = ". This is a shallow clone, so it may have to be fetched first"
        raise ValueError(f"Git base reference '{ref}' not found or invalid{reason}")

    def _fetch_ref(self, ref: str) -> None:
        """Fetches a branch, tag or full commit hash, with as many ancestors as a suffix like ~2 needs."""
        name, suffix = re.fullmatch(r"([^~^]*)(.*)", ref, re.DOTALL).groups()
        self._check_ref_name(name)
        if not self._has_commit(name):
            if COMMIT_HASH.fullmatch(name):
                refspecs = [name]
            else:
                branch = name[len("origin/"):] if name.startswith("origin/") else name
                kind = "heads" if branch == name else "remotes/origin"
                refspecs = [f"+refs/heads/{branch}:refs/{kind}/{branch}", f"+refs/tags/{name}:refs/tags/{name}"]
            for refspec in refspecs:
                try:
                    self._git("fetch", "--depth=1", "origin", refspec, repo=self._clone_root)
                    break
                except RuntimeError:
                    if refspec == refspecs[-1]:
                        raise
        ancestors = sum(int(n or 1) if op == "~" else 1 for op, n in re.findall(r"([~^])(\d*)", suffix))
        if ancestors:
            commit = self._git("rev-parse", f"{name}^{{commit}}", repo=self._clone_root).strip()
            self._git("fetch", f"--deepen={ancestors}", "origin", commit, repo=self._clone_root)

    def get_changed_files(
        self,
        base_ref: Optional[str] = None,
        include_untracked: bool = True,
    ) -> List[str]:
        """
        Inspects git changes:
        - If base_ref is provided (e.g. 'main' or 'HEAD~1'): diffs against base_ref.
        - If base_ref is None: inspects uncommitted changes (unstaged + staged + untracked),
          falling back to HEAD~1 if working tree is clean.
        """
        if not self.is_git_repo():
            return []
        if base_ref:
            self._check_ref(base_ref)

        changed: Set[str] = set()

        def _clean_and_add(lines: List[str]):
            for line in lines:
                cleaned = line.strip().replace("\\", "/")
                if not cleaned:
                    continue
                parts = Path(cleaned).parts
                # Same rule as get_source_files: skip ignored and hidden directories.
                if any(part in self.DEFAULT_IGNORED_DIRS or part.startswith(".") for part in parts[:-1]):
                    continue
                if self._is_source_file(self.root_path / cleaned):
                    changed.add(cleaned)

        try:
            if base_ref:
                # Diff against specified base reference / branch
                cmd = ["git", "diff", "--relative", "--name-only", base_ref]
                res = subprocess.run(cmd, cwd=str(self.root_path), capture_output=True, text=True, check=False)
                if res.returncode != 0:
                    raise ValueError(f"Git base reference '{base_ref}' not found or invalid: {res.stderr.strip()}")
                _clean_and_add(res.stdout.splitlines())

                # Also include uncommitted working tree changes on top of base_ref
                cmd_unstaged = ["git", "diff", "--relative", "--name-only"]
                res_unstaged = subprocess.run(cmd_unstaged, cwd=str(self.root_path), capture_output=True, text=True, check=False)
                if res_unstaged.returncode == 0:
                    _clean_and_add(res_unstaged.stdout.splitlines())

                cmd_staged = ["git", "diff", "--relative", "--name-only", "--cached"]
                res_staged = subprocess.run(cmd_staged, cwd=str(self.root_path), capture_output=True, text=True, check=False)
                if res_staged.returncode == 0:
                    _clean_and_add(res_staged.stdout.splitlines())
            else:
                # 1. Unstaged changes in working tree
                cmd_unstaged = ["git", "diff", "--relative", "--name-only"]
                res_unstaged = subprocess.run(cmd_unstaged, cwd=str(self.root_path), capture_output=True, text=True, check=False)
                if res_unstaged.returncode == 0:
                    _clean_and_add(res_unstaged.stdout.splitlines())

                # 2. Staged changes
                cmd_staged = ["git", "diff", "--relative", "--name-only", "--cached"]
                res_staged = subprocess.run(cmd_staged, cwd=str(self.root_path), capture_output=True, text=True, check=False)
                if res_staged.returncode == 0:
                    _clean_and_add(res_staged.stdout.splitlines())

                # 3. If working tree clean, check last commit HEAD~1
                if not changed:
                    if self.is_cloned:
                        try:
                            self._check_ref("HEAD~1")  # not in a shallow clone until it is fetched
                        except ValueError:
                            pass
                    cmd_head = ["git", "diff", "--relative", "--name-only", "HEAD~1"]
                    res_head = subprocess.run(cmd_head, cwd=str(self.root_path), capture_output=True, text=True, check=False)
                    if res_head.returncode == 0:
                        _clean_and_add(res_head.stdout.splitlines())

            # 4. Untracked source files
            if include_untracked:
                cmd_untracked = ["git", "ls-files", "--others", "--exclude-standard"]
                res_untracked = subprocess.run(cmd_untracked, cwd=str(self.root_path), capture_output=True, text=True, check=False)
                if res_untracked.returncode == 0:
                    _clean_and_add(res_untracked.stdout.splitlines())

        except ValueError:
            raise
        except Exception:
            pass

        return sorted(list(changed))

    def get_line_diff(self, base_ref: Optional[str] = None) -> Tuple[str, List[str]]:
        """
        Returns (zero-context unified diff of base vs working tree, untracked files).
        Base is base_ref if given, else HEAD, else HEAD~1 when the tree is clean,
        matching get_changed_files().
        """
        if not self.is_git_repo():
            return "", []
        if base_ref:
            self._check_ref(base_ref)

        def run(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                ["git", "-c", "core.quotePath=false", *args],
                cwd=str(self.root_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )

        diff_args = ["diff", "-U0", "--relative", "--no-color", "--no-ext-diff"]
        if base_ref:
            res = run(*diff_args, base_ref)
            if res.returncode != 0:
                raise ValueError(f"Git base reference '{base_ref}' not found or invalid: {res.stderr.strip()}")
            text = res.stdout
        else:
            text = run(*diff_args, "HEAD").stdout
            if not text.strip():
                text = run(*diff_args, "HEAD~1").stdout

        untracked = run("ls-files", "--others", "--exclude-standard").stdout.splitlines()
        return text, [u.strip().replace("\\", "/") for u in untracked if u.strip()]

    def get_git_diff(
        self,
        base_ref: Optional[str] = None,
        file_path: Optional[str] = None,
    ) -> str:
        """Returns the git diff for a specific file or the entire repository."""
        if not self.is_git_repo():
            return ""
        if base_ref:
            self._check_ref(base_ref)

        try:
            if base_ref:
                cmd = ["git", "diff", "--relative", base_ref]
                if file_path:
                    cmd.extend(["--", file_path])
                res = subprocess.run(cmd, cwd=str(self.root_path), capture_output=True, text=True, check=False)
                return res.stdout

            # Uncommitted diff: combine unstaged + staged
            cmd_unstaged = ["git", "diff", "--relative"]
            if file_path:
                cmd_unstaged.extend(["--", file_path])
            res1 = subprocess.run(cmd_unstaged, cwd=str(self.root_path), capture_output=True, text=True, check=False)

            cmd_staged = ["git", "diff", "--relative", "--cached"]
            if file_path:
                cmd_staged.extend(["--", file_path])
            res2 = subprocess.run(cmd_staged, cwd=str(self.root_path), capture_output=True, text=True, check=False)

            out = (res1.stdout or "") + ("\n" if res1.stdout and res2.stdout else "") + (res2.stdout or "")
            if not out.strip():
                # Fallback to HEAD~1
                cmd_head = ["git", "diff", "--relative", "HEAD~1"]
                if file_path:
                    cmd_head.extend(["--", file_path])
                res3 = subprocess.run(cmd_head, cwd=str(self.root_path), capture_output=True, text=True, check=False)
                return res3.stdout or ""
            return out
        except Exception:
            return ""

    def get_diff_stats(self, base_ref: Optional[str] = None) -> Dict[str, Any]:
        """Calculates diff statistics (files changed, insertions, deletions)."""
        default_stats = {
            "files_changed": 0,
            "insertions": 0,
            "deletions": 0,
            "stat_text": "",
        }
        if not self.is_git_repo():
            return default_stats
        if base_ref:
            self._check_ref(base_ref)

        try:
            cmd = ["git", "diff", "--relative", "--stat"]
            if base_ref:
                cmd.append(base_ref)
            else:
                cmd.append("HEAD")

            res = subprocess.run(cmd, cwd=str(self.root_path), capture_output=True, text=True, check=False)
            output = res.stdout.strip()
            if not output and not base_ref:
                # Try unstaged + cached
                res_unstaged = subprocess.run(["git", "diff", "--relative", "--stat"], cwd=str(self.root_path), capture_output=True, text=True, check=False)
                res_staged = subprocess.run(["git", "diff", "--relative", "--stat", "--cached"], cwd=str(self.root_path), capture_output=True, text=True, check=False)
                output = f"{res_unstaged.stdout.strip()}\n{res_staged.stdout.strip()}".strip()

            if not output and not base_ref:
                # Fallback to HEAD~1
                res_head = subprocess.run(["git", "diff", "--relative", "--stat", "HEAD~1"], cwd=str(self.root_path), capture_output=True, text=True, check=False)
                if res_head.returncode == 0:
                    output = res_head.stdout.strip()

            if not output:
                return default_stats

            files_changed = 0
            insertions = 0
            deletions = 0

            m_files = re.search(r"(\d+)\s+file[s]?\s+changed", output)
            if m_files:
                files_changed = int(m_files.group(1))
            m_ins = re.search(r"(\d+)\s+insertion[s]?\(\+\)", output)
            if m_ins:
                insertions = int(m_ins.group(1))
            m_del = re.search(r"(\d+)\s+deletion[s]?\(-\)", output)
            if m_del:
                deletions = int(m_del.group(1))

            return {
                "files_changed": files_changed,
                "insertions": insertions,
                "deletions": deletions,
                "stat_text": output,
            }
        except Exception:
            return default_stats
