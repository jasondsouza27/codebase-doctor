"""
Repository Manager
Handles parsing/cloning Git repositories, scanning local codebases, and inspecting git diffs.
"""

from dataclasses import dataclass
import hashlib
import os
import posixpath
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse


@dataclass(frozen=True)
class ParsedGitURL:
    """Normalized representation of a Git repository URL with optional branch and subpath."""

    canonical_url: str
    branch: Optional[str] = None
    subpath: Optional[str] = None
    url_kind: str = "repo"


class RepoManager:
    """Manages repository discovery, cloning, caching, scoping, and file reading."""

    DEFAULT_IGNORED_DIRS: Set[str] = {
        ".git",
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

    DEFAULT_IGNORED_FILENAMES: Set[str] = {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "Cargo.lock",
        "composer.lock",
        "Gemfile.lock",
    }

    IGNORED_FILE_SUFFIXES: Tuple[str, ...] = (".min.js", ".min.css", ".bundle.js")
    MAX_INDEX_FILE_BYTES: int = 512 * 1024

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
    GIT_URL_PREFIXES: Tuple[str, ...] = (
        "http://",
        "https://",
        "git://",
        "ssh://",
        "git@",
        "github.com/",
        "gitlab.com/",
        "bitbucket.org/",
    )
    README_FILENAMES: Tuple[str, ...] = ("readme.md", "readme.rst", "readme.txt", "readme")

    def __init__(
        self,
        root_path: str,
        supported_extensions: Optional[Set[str]] = None,
        clone_dir: Optional[str] = None,
        refresh: bool = False,
    ):
        root_str = str(root_path).strip()
        self.remote_url: Optional[str] = None
        self.is_cloned: bool = False
        self.from_cache: bool = False
        self.branch: Optional[str] = None
        self.scope_subpath: Optional[str] = None
        self.focus_file: Optional[str] = None

        if self._is_git_url(root_str):
            parsed = self.parse_git_url(root_str)
            self.remote_url = root_str
            self.branch = parsed.branch
            self.root_path, self.from_cache = self._clone_or_refresh_repo(
                parsed, clone_dir=clone_dir, refresh=refresh
            )
            self.is_cloned = True
            self.scan_root = self._apply_url_scope(parsed)
        else:
            self.root_path = Path(root_path).resolve()
            if not self.root_path.exists():
                raise FileNotFoundError(f"Repository path does not exist: {self.root_path}")
            self.scan_root = self.root_path

        self.supported_extensions = supported_extensions or self.DEFAULT_EXTENSIONS

    def _apply_url_scope(self, parsed: ParsedGitURL) -> Path:
        """Applies tree subpath scoping or blob focus validation against root_path."""
        if not parsed.subpath:
            return self.root_path

        norm_subpath = posixpath.normpath(parsed.subpath).lstrip("/")
        if norm_subpath in ("", ".") or norm_subpath.startswith(".."):
            raise ValueError(f"Invalid repository subpath: {parsed.subpath}")

        candidate = (self.root_path / norm_subpath).resolve()
        try:
            candidate.relative_to(self.root_path)
        except ValueError as exc:
            raise ValueError(f"Subpath escapes repository root: {parsed.subpath}") from exc

        if parsed.url_kind == "tree":
            if not candidate.exists() or not candidate.is_dir():
                raise FileNotFoundError(f"Scoped subpath does not exist: {candidate}")
            self.scope_subpath = norm_subpath
            return candidate

        if parsed.url_kind == "blob":
            self.focus_file = norm_subpath
            return self.root_path

        return self.root_path

    @classmethod
    def _is_git_url(cls, value: str) -> bool:
        """Returns True if value looks like a remote Git URL."""
        cleaned = (value or "").strip()
        lowered = cleaned.lower()
        return any(lowered.startswith(prefix) for prefix in cls.GIT_URL_PREFIXES) or lowered.endswith(".git")

    @classmethod
    def parse_git_url(cls, url: str) -> ParsedGitURL:
        """Parses GitHub/GitLab/Bitbucket web URLs and standard Git URLs into a canonical ParsedGitURL."""
        raw = str(url).strip()
        raw_lower = raw.lower()
        if raw_lower.startswith(("github.com/", "gitlab.com/", "bitbucket.org/")):
            raw = f"https://{raw}"
            raw_lower = raw.lower()

        if raw_lower.startswith("git@"):
            return ParsedGitURL(canonical_url=raw.rstrip("/"), branch=None, subpath=None, url_kind="repo")
        if raw_lower.startswith(("git://", "ssh://")):
            scheme, rest = raw.split("://", 1)
            return ParsedGitURL(
                canonical_url=f"{scheme.lower()}://{rest.rstrip('/')}",
                branch=None,
                subpath=None,
                url_kind="repo",
            )

        parsed = urlparse(raw)
        if not parsed.scheme or not parsed.netloc:
            return ParsedGitURL(canonical_url=raw.rstrip("/"), branch=None, subpath=None, url_kind="repo")

        host = parsed.netloc.lower()
        segments = [seg for seg in parsed.path.split("/") if seg]
        base_origin = f"{parsed.scheme.lower()}://{host}"

        def _strip_dot_git(name: str) -> str:
            return name[:-4] if name.lower().endswith(".git") else name

        if (host == "github.com" or host.endswith(".github.com")) and len(segments) >= 2:
            owner = segments[0]
            repo = _strip_dot_git(segments[1])
            canonical = f"{base_origin}/{owner}/{repo}"
            if len(segments) >= 4 and segments[2].lower() in ("tree", "blob"):
                url_kind = segments[2].lower()
                branch = segments[3]
                subpath = posixpath.normpath("/".join(segments[4:])) if len(segments) > 4 else None
                if subpath == ".":
                    subpath = None
                return ParsedGitURL(canonical_url=canonical, branch=branch, subpath=subpath, url_kind=url_kind)
            return ParsedGitURL(canonical_url=canonical, branch=None, subpath=None, url_kind="repo")

        if (host == "bitbucket.org" or host.endswith(".bitbucket.org")) and len(segments) >= 2:
            owner = segments[0]
            repo = _strip_dot_git(segments[1])
            canonical = f"{base_origin}/{owner}/{repo}"
            if len(segments) >= 4 and segments[2].lower() in ("src", "tree", "blob"):
                seg_kind = segments[2].lower()
                url_kind = "blob" if seg_kind == "blob" else "tree"
                branch = segments[3]
                subpath = posixpath.normpath("/".join(segments[4:])) if len(segments) > 4 else None
                if subpath == ".":
                    subpath = None
                return ParsedGitURL(canonical_url=canonical, branch=branch, subpath=subpath, url_kind=url_kind)
            return ParsedGitURL(canonical_url=canonical, branch=None, subpath=None, url_kind="repo")

        if "gitlab" in host and len(segments) >= 2:
            if "-" in segments:
                dash_idx = segments.index("-")
                if dash_idx >= 2 and dash_idx + 2 < len(segments) and segments[dash_idx + 1].lower() in ("tree", "blob"):
                    repo_parts = list(segments[:dash_idx])
                    repo_parts[-1] = _strip_dot_git(repo_parts[-1])
                    canonical = f"{base_origin}/{'/'.join(repo_parts)}"
                    url_kind = segments[dash_idx + 1].lower()
                    branch = segments[dash_idx + 2]
                    subpath = (
                        posixpath.normpath("/".join(segments[dash_idx + 3 :]))
                        if len(segments) > dash_idx + 3
                        else None
                    )
                    if subpath == ".":
                        subpath = None
                    return ParsedGitURL(canonical_url=canonical, branch=branch, subpath=subpath, url_kind=url_kind)

            repo_parts = list(segments)
            repo_parts[-1] = _strip_dot_git(repo_parts[-1])
            canonical = f"{base_origin}/{'/'.join(repo_parts)}"
            return ParsedGitURL(canonical_url=canonical, branch=None, subpath=None, url_kind="repo")

        clean_path = f"/{'/'.join(segments)}" if segments else ""
        return ParsedGitURL(canonical_url=f"{base_origin}{clean_path}", branch=None, subpath=None, url_kind="repo")

    @classmethod
    def _resolve_cache_dir(cls, parsed: ParsedGitURL) -> Path:
        """Returns deterministic local cache path for a parsed Git URL."""
        env_dir = os.environ.get("CODEBASE_DOCTOR_CACHE_DIR")
        cache_root = Path(env_dir).expanduser() if env_dir else (Path.home() / ".cache" / "codebase_doctor" / "repos")
        key_material = f"{parsed.canonical_url}@{parsed.branch or 'HEAD'}"
        digest = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:12]
        slug_raw = parsed.canonical_url.rstrip("/").split("/")[-1] or "repo"
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", slug_raw)
        return (cache_root / f"{slug}-{digest}").resolve()

    @classmethod
    def _git_env(cls) -> Dict[str, str]:
        """Returns subprocess environment with non-interactive git prompts disabled."""
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        return env

    @classmethod
    def _clone_or_refresh_repo(
        cls,
        parsed: ParsedGitURL,
        clone_dir: Optional[str] = None,
        refresh: bool = False,
    ) -> Tuple[Path, bool]:
        """Clones a remote repository or reuses/refreshes an existing cached checkout."""
        target = Path(clone_dir) if clone_dir else cls._resolve_cache_dir(parsed)
        env = cls._git_env()

        if (target / ".git").exists():
            if refresh:
                fetch_cmd = ["git", "fetch", "--depth", "1", "origin"]
                if parsed.branch:
                    fetch_cmd.append(parsed.branch)
                res = subprocess.run(
                    fetch_cmd,
                    cwd=str(target),
                    capture_output=True,
                    text=True,
                    check=False,
                    env=env,
                    timeout=60,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"Failed to refresh {parsed.canonical_url}: {res.stderr.strip()}")
                if parsed.branch:
                    subprocess.run(
                        ["git", "checkout", parsed.branch],
                        cwd=str(target),
                        capture_output=True,
                        text=True,
                        check=False,
                        env=env,
                        timeout=60,
                    )
                subprocess.run(
                    ["git", "reset", "--hard", "FETCH_HEAD"],
                    cwd=str(target),
                    capture_output=True,
                    text=True,
                    check=False,
                    env=env,
                    timeout=60,
                )
            return target.resolve(), True

        created_target = False
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            created_target = True
        elif not clone_dir and any(target.iterdir()):
            shutil.rmtree(target, ignore_errors=True)
            target.mkdir(parents=True, exist_ok=True)
            created_target = True

        cmd = ["git", "clone", "--depth", "1"]
        if parsed.branch:
            cmd.extend(["--branch", parsed.branch])
        cmd.extend([parsed.canonical_url, str(target)])

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                env=env,
                timeout=60,
            )
        except Exception as exc:
            if created_target and target.exists():
                shutil.rmtree(target, ignore_errors=True)
            raise RuntimeError(f"Failed to clone {parsed.canonical_url}: {exc}") from exc

        if result.returncode != 0:
            if created_target and target.exists():
                shutil.rmtree(target, ignore_errors=True)
            raise RuntimeError(f"Failed to clone {parsed.canonical_url}: {result.stderr.strip()}")

        return target.resolve(), False

    @classmethod
    def _clone_repo(cls, repo_url: str, clone_dir: Optional[str] = None) -> Path:
        """Clones a remote git repository into clone_dir or the cache directory."""
        parsed = cls.parse_git_url(repo_url)
        target, _ = cls._clone_or_refresh_repo(parsed, clone_dir=clone_dir, refresh=False)
        return target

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
    def from_github(
        cls,
        repo_url: str,
        clone_dir: Optional[str] = None,
        refresh: bool = False,
    ) -> "RepoManager":
        """Clones or opens a cached GitHub/GitLab repository and returns a RepoManager instance."""
        return cls(repo_url, clone_dir=clone_dir, refresh=refresh)

    @classmethod
    def is_test_file(cls, file_path: Union[Path, str]) -> bool:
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

    @classmethod
    def _is_ignored_filename(cls, file_name: str) -> bool:
        """Returns True for lockfiles and minified/bundled frontend artifacts."""
        if file_name in cls.DEFAULT_IGNORED_FILENAMES:
            return True
        lowered = file_name.lower()
        return lowered in cls.DEFAULT_IGNORED_FILENAMES or lowered.endswith(cls.IGNORED_FILE_SUFFIXES)

    def _is_oversized_file(self, file_path: Path) -> bool:
        """Returns True if file exceeds MAX_INDEX_FILE_BYTES."""
        try:
            return file_path.stat().st_size > self.MAX_INDEX_FILE_BYTES
        except OSError:
            return False

    def get_source_files(self, language: Optional[str] = None, exclude_tests: bool = False) -> List[Path]:
        """Discovers source code files within scan_root, ignoring non-source trees and artifacts."""
        source_files: List[Path] = []
        for root, dirs, files in os.walk(self.scan_root):
            # Prune ignored directories in-place
            dirs[:] = sorted(d for d in dirs if d not in self.DEFAULT_IGNORED_DIRS and not d.startswith("."))

            for file_name in files:
                if self._is_ignored_filename(file_name):
                    continue
                file_path = Path(root) / file_name
                is_supported = (
                    file_path.suffix.lower() in self.supported_extensions
                    or file_name.lower() in self.SPECIAL_FILENAMES
                )
                if not is_supported or self._is_oversized_file(file_path):
                    continue
                if exclude_tests:
                    try:
                        rel_for_test_check: Union[Path, str] = file_path.relative_to(self.scan_root)
                    except ValueError:
                        rel_for_test_check = self.get_relative_path(file_path)
                    if self.is_test_file(rel_for_test_check):
                        continue
                if language:
                    file_lang = self.detect_language(str(file_path)).lower()
                    if file_lang != language.lower():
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
        """Returns normalized POSIX relative path from scan_root (falling back to root_path)."""
        resolved = path.resolve()
        for base in (self.scan_root, self.root_path):
            try:
                rel = str(resolved.relative_to(base)).replace("\\", "/")
                return posixpath.normpath(rel)
            except ValueError:
                continue
        return str(path).replace("\\", "/")

    def _resolve_input_path(self, relative_or_abs_path: Union[str, Path]) -> Path:
        """Resolves a relative path against scan_root, falling back to root_path if absent."""
        path = Path(relative_or_abs_path)
        if path.is_absolute():
            return path
        candidate = self.scan_root / path
        if candidate.exists() or self.scan_root == self.root_path:
            return candidate
        fallback = self.root_path / path
        return fallback if fallback.exists() else candidate

    def read_file(self, relative_or_abs_path: str) -> str:
        """Reads file contents using UTF-8 with latin-1 fallback decoding."""
        path = self._resolve_input_path(relative_or_abs_path)
        if not path.exists():
            raise FileNotFoundError(f"File not found: {path}")

        try:
            return path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return path.read_text(encoding="latin-1")

    def compute_file_hash(self, file_path: Union[str, Path]) -> str:
        """Computes SHA-256 hash of a file's raw content."""
        path = self._resolve_input_path(file_path)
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

    def get_readme_content(self, max_chars: int = 3000) -> Optional[str]:
        """Returns up to max_chars of the repository README, checking scan_root then root_path."""
        search_dirs = [self.scan_root]
        if self.root_path != self.scan_root:
            search_dirs.append(self.root_path)

        for directory in search_dirs:
            if not directory.exists():
                continue
            entries = {entry.name.lower(): entry for entry in directory.iterdir() if entry.is_file()}
            for readme_name in self.README_FILENAMES:
                match = entries.get(readme_name)
                if match is not None:
                    try:
                        text = match.read_text(encoding="utf-8")
                    except UnicodeDecodeError:
                        text = match.read_text(encoding="latin-1")
                    except OSError:
                        continue
                    return text[:max_chars]
        return None

    def get_directory_summary(self, max_entries: int = 80) -> str:
        """Returns a clean listing of non-ignored repository files relative to scan_root."""
        entries: List[str] = []
        for root, dirs, files in os.walk(self.scan_root):
            dirs[:] = sorted(d for d in dirs if d not in self.DEFAULT_IGNORED_DIRS and not d.startswith("."))
            for file_name in sorted(files):
                if file_name.startswith(".") or self._is_ignored_filename(file_name):
                    continue
                rel = self.get_relative_path(Path(root) / file_name)
                entries.append(rel)

        entries.sort()
        if not entries:
            return "(empty)"
        if len(entries) <= max_entries:
            return "\n".join(entries)
        shown = entries[:max_entries]
        remaining = len(entries) - max_entries
        return "\n".join(shown + [f"... ({remaining} more entries)"])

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
        if (self.root_path / ".git").exists():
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
                if top_level == Path.home().resolve() and self.root_path.resolve() != Path.home().resolve():
                    return False
                return top_level == self.root_path.resolve() or (self.root_path / ".git").exists()
            return False
        except Exception:
            return False

    def _is_shallow_repo(self) -> bool:
        """Returns True if the git repository is a shallow clone."""
        res = subprocess.run(
            ["git", "rev-parse", "--is-shallow-repository"],
            cwd=str(self.root_path),
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0 and res.stdout.strip().lower() == "true"

    def _ref_exists(self, ref: str) -> bool:
        """Returns True if the given git revision resolves to a valid object."""
        res = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=str(self.root_path),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return True
        res_plain = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", ref],
            cwd=str(self.root_path),
            capture_output=True,
            text=True,
            check=False,
        )
        return res_plain.returncode == 0

    def _ensure_ref_available(self, ref: str, raise_if_missing: bool = True) -> bool:
        """
        Ensures a git reference exists, deepening a shallow clone on demand when needed.
        Raises ValueError if the reference remains unavailable when raise_if_missing is True,
        or when a shallow clone cannot resolve the reference.
        """
        if self._ref_exists(ref):
            return True

        shallow = self._is_shallow_repo()
        if shallow:
            env = self._git_env()
            if ref == "HEAD~1":
                fetch_cmds = [["git", "fetch", "--deepen=1"], ["git", "fetch", "--unshallow"]]
            elif ref.startswith(("HEAD~", "HEAD^")):
                fetch_cmds = [["git", "fetch", "--unshallow"]]
            else:
                fetch_cmds = [["git", "fetch", "origin", ref], ["git", "fetch", "--unshallow"]]

            for cmd in fetch_cmds:
                subprocess.run(
                    cmd,
                    cwd=str(self.root_path),
                    capture_output=True,
                    text=True,
                    check=False,
                    env=env,
                    timeout=60,
                )
                if self._ref_exists(ref):
                    return True

            if self._is_shallow_repo():
                raise ValueError(
                    f"Git base reference '{ref}' not found or invalid in shallow clone; "
                    "unable to fetch sufficient history."
                )

        if raise_if_missing:
            raise ValueError(f"Git base reference '{ref}' not found or invalid.")
        return False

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

        changed: Set[str] = set()
        git_cwd = str(self.scan_root)

        def _clean_and_add(lines: List[str]) -> None:
            for line in lines:
                cleaned = line.strip().replace("\\", "/")
                if not cleaned:
                    continue
                cleaned = posixpath.normpath(cleaned)
                parts = Path(cleaned).parts
                if any(part in self.DEFAULT_IGNORED_DIRS for part in parts):
                    continue
                if self._is_ignored_filename(Path(cleaned).name):
                    continue
                suffix = Path(cleaned).suffix.lower()
                is_supp = (
                    suffix in self.supported_extensions
                    or Path(cleaned).name.lower() in self.SPECIAL_FILENAMES
                )
                if is_supp:
                    changed.add(cleaned)

        try:
            if base_ref:
                self._ensure_ref_available(base_ref, raise_if_missing=True)
                cmd = ["git", "diff", "--relative", "--name-only", base_ref]
                res = subprocess.run(cmd, cwd=git_cwd, capture_output=True, text=True, check=False)
                if res.returncode != 0:
                    raise ValueError(f"Git base reference '{base_ref}' not found or invalid: {res.stderr.strip()}")
                _clean_and_add(res.stdout.splitlines())

                cmd_unstaged = ["git", "diff", "--relative", "--name-only"]
                res_unstaged = subprocess.run(cmd_unstaged, cwd=git_cwd, capture_output=True, text=True, check=False)
                if res_unstaged.returncode == 0:
                    _clean_and_add(res_unstaged.stdout.splitlines())

                cmd_staged = ["git", "diff", "--relative", "--name-only", "--cached"]
                res_staged = subprocess.run(cmd_staged, cwd=git_cwd, capture_output=True, text=True, check=False)
                if res_staged.returncode == 0:
                    _clean_and_add(res_staged.stdout.splitlines())
            else:
                cmd_unstaged = ["git", "diff", "--relative", "--name-only"]
                res_unstaged = subprocess.run(cmd_unstaged, cwd=git_cwd, capture_output=True, text=True, check=False)
                if res_unstaged.returncode == 0:
                    _clean_and_add(res_unstaged.stdout.splitlines())

                cmd_staged = ["git", "diff", "--relative", "--name-only", "--cached"]
                res_staged = subprocess.run(cmd_staged, cwd=git_cwd, capture_output=True, text=True, check=False)
                if res_staged.returncode == 0:
                    _clean_and_add(res_staged.stdout.splitlines())

                if not changed:
                    if self._ensure_ref_available("HEAD~1", raise_if_missing=False):
                        cmd_head = ["git", "diff", "--relative", "--name-only", "HEAD~1"]
                        res_head = subprocess.run(cmd_head, cwd=git_cwd, capture_output=True, text=True, check=False)
                        if res_head.returncode == 0:
                            _clean_and_add(res_head.stdout.splitlines())

            if include_untracked:
                cmd_untracked = ["git", "ls-files", "--others", "--exclude-standard"]
                res_untracked = subprocess.run(cmd_untracked, cwd=git_cwd, capture_output=True, text=True, check=False)
                if res_untracked.returncode == 0:
                    _clean_and_add(res_untracked.stdout.splitlines())

        except ValueError:
            raise
        except Exception:
            pass

        return sorted(changed)

    def get_changed_files_from_git(self, base_ref: str = "HEAD~1") -> List[str]:
        """Detects changed files from git diff if this is a git repo (backward compatibility)."""
        return self.get_changed_files(base_ref=base_ref)

    def get_git_diff(
        self,
        base_ref: Optional[str] = None,
        file_path: Optional[str] = None,
    ) -> str:
        """Returns the git diff for a specific file or the entire repository."""
        if not self.is_git_repo():
            return ""

        git_cwd = str(self.scan_root)
        try:
            if base_ref:
                self._ensure_ref_available(base_ref, raise_if_missing=True)
                cmd = ["git", "diff", "--relative", base_ref]
                if file_path:
                    cmd.extend(["--", file_path])
                res = subprocess.run(cmd, cwd=git_cwd, capture_output=True, text=True, check=False)
                return res.stdout

            cmd_unstaged = ["git", "diff", "--relative"]
            if file_path:
                cmd_unstaged.extend(["--", file_path])
            res1 = subprocess.run(cmd_unstaged, cwd=git_cwd, capture_output=True, text=True, check=False)

            cmd_staged = ["git", "diff", "--relative", "--cached"]
            if file_path:
                cmd_staged.extend(["--", file_path])
            res2 = subprocess.run(cmd_staged, cwd=git_cwd, capture_output=True, text=True, check=False)

            out = (res1.stdout or "") + ("\n" if res1.stdout and res2.stdout else "") + (res2.stdout or "")
            if not out.strip():
                if self._ensure_ref_available("HEAD~1", raise_if_missing=False):
                    cmd_head = ["git", "diff", "--relative", "HEAD~1"]
                    if file_path:
                        cmd_head.extend(["--", file_path])
                    res3 = subprocess.run(cmd_head, cwd=git_cwd, capture_output=True, text=True, check=False)
                    return res3.stdout or ""
            return out
        except ValueError:
            raise
        except Exception:
            return ""

    def get_diff_stats(self, base_ref: Optional[str] = None) -> Dict[str, Any]:
        """Calculates diff statistics (files changed, insertions, deletions)."""
        default_stats: Dict[str, Any] = {
            "files_changed": 0,
            "insertions": 0,
            "deletions": 0,
            "stat_text": "",
        }
        if not self.is_git_repo():
            return default_stats

        git_cwd = str(self.scan_root)
        try:
            if base_ref:
                self._ensure_ref_available(base_ref, raise_if_missing=True)
                res = subprocess.run(
                    ["git", "diff", "--relative", "--stat", base_ref],
                    cwd=git_cwd,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                output = res.stdout.strip()
            else:
                res = subprocess.run(
                    ["git", "diff", "--relative", "--stat", "HEAD"],
                    cwd=git_cwd,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                output = res.stdout.strip()
                if not output:
                    res_unstaged = subprocess.run(
                        ["git", "diff", "--relative", "--stat"],
                        cwd=git_cwd,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    res_staged = subprocess.run(
                        ["git", "diff", "--relative", "--stat", "--cached"],
                        cwd=git_cwd,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    output = f"{res_unstaged.stdout.strip()}\n{res_staged.stdout.strip()}".strip()

                if not output and self._ensure_ref_available("HEAD~1", raise_if_missing=False):
                    res_head = subprocess.run(
                        ["git", "diff", "--relative", "--stat", "HEAD~1"],
                        cwd=git_cwd,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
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
        except ValueError:
            raise
        except Exception:
            return default_stats

    def summary(self) -> Dict[str, Any]:
        """Generates summary metrics about the repository."""
        files = self.get_source_files()
        total_loc = 0
        for f in files:
            try:
                total_loc += len(self.read_file(str(f)).splitlines())
            except Exception:
                pass

        return {
            "root_path": str(self.root_path),
            "scan_root": str(self.scan_root),
            "total_files": len(files),
            "total_loc": total_loc,
            "languages": self.get_languages(),
            "is_git_repo": (self.root_path / ".git").exists(),
        }
