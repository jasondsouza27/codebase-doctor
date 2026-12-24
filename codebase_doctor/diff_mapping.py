"""
Maps a unified diff to the symbols it touches.

Editing one method shouldn't make every caller of every function in the file
look affected. Given `git diff -U0` output and the parsed symbols of the new
file, this returns the innermost symbols whose lines changed, or None when the
change has to be treated as whole-file (module-level code changed, a definition
was deleted, or the file is new).
"""

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from codebase_doctor.models import Symbol, SymbolType

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# A removed line that defined something: callers of it may now be broken, and the
# symbol no longer exists in the new file, so we can't narrow the change.
DEFINITION_RE = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|function|func|struct|interface|fn)\s+(\w+)")
COMMENT_PREFIXES = ("#", "//", "/*", "*", "--")


@dataclass
class FileDiff:
    path: str
    added: List[Tuple[int, int]] = field(default_factory=list)  # inclusive new-file line ranges
    deletion_points: List[int] = field(default_factory=list)  # new-file line after which lines were removed
    removed_definition: bool = False
    is_new: bool = False
    is_deleted: bool = False


def parse_unified_diff(text: str) -> Dict[str, FileDiff]:
    """Parses `git diff -U0` output into per-file changed line ranges."""
    files: Dict[str, FileDiff] = {}
    current: Optional[FileDiff] = None
    old_path: Optional[str] = None
    in_hunk = False
    removed, added = set(), set()  # names defined by the removed and added lines of the current hunk

    def close_hunk() -> None:
        # Editing a signature removes and adds the same name: not a deletion.
        if current is not None and removed - added:
            current.removed_definition = True
        removed.clear()
        added.clear()

    for line in text.splitlines():
        if line.startswith("diff --git "):
            close_hunk()
            current, old_path, in_hunk = None, None, False
            continue
        if not in_hunk and line.startswith("--- "):
            old_path = None if line[4:] == "/dev/null" else _strip_prefix(line[4:])
            continue
        if not in_hunk and line.startswith("+++ "):
            new = line[4:]
            if new == "/dev/null":
                if old_path:
                    current = files.setdefault(old_path, FileDiff(old_path))
                    current.is_deleted = True
            else:
                path = _strip_prefix(new)
                current = files.setdefault(path, FileDiff(path))
                current.is_new = old_path is None
            continue
        m = HUNK_RE.match(line)
        if m and current is not None:
            close_hunk()
            in_hunk = True
            new_start = int(m.group(3))
            new_len = int(m.group(4)) if m.group(4) is not None else 1
            if new_len > 0:
                current.added.append((new_start, new_start + new_len - 1))
            else:
                current.deletion_points.append(new_start)
            continue
        definition = DEFINITION_RE.match(line[1:]) if in_hunk else None
        if definition:
            (removed if line.startswith("-") else added).add(definition.group(1))
    close_hunk()
    return files


def _strip_prefix(path: str) -> str:
    path = path.strip().strip('"')
    return path[2:] if path[:2] in ("a/", "b/") else path


def _innermost(symbols: Sequence[Symbol], line: int) -> Optional[Symbol]:
    best = None
    for s in symbols:
        if s.line_start <= line <= s.line_end:
            if best is None or (s.line_end - s.line_start) < (best.line_end - best.line_start):
                best = s
    return best


def changed_symbols(
    diff: FileDiff,
    symbols: Sequence[Symbol],
    source_lines: Sequence[str],
) -> Optional[List[Symbol]]:
    """
    Innermost symbols touched by the diff, or None when the change must be
    treated as affecting the whole file.
    """
    if diff.is_new or diff.is_deleted or diff.removed_definition:
        return None
    scoped = [s for s in symbols if s.symbol_type != SymbolType.MODULE]
    found: Dict[str, Symbol] = {}

    for start, end in diff.added:
        for line_no in range(start, end + 1):
            text = source_lines[line_no - 1].strip() if 0 < line_no <= len(source_lines) else ""
            if not text or text.startswith(COMMENT_PREFIXES):
                continue
            sym = _innermost(scoped, line_no)
            if sym is None:
                return None  # module-level code changed
            found[sym.qualified_name] = sym

    for point in diff.deletion_points:
        # Lines were removed between new lines `point` and `point + 1`: blame the
        # innermost symbol that spans both.
        candidates = [s for s in scoped if s.line_start <= point and s.line_end >= point + 1]
        if not candidates:
            return None
        sym = min(candidates, key=lambda s: s.line_end - s.line_start)
        found[sym.qualified_name] = sym

    return sorted(found.values(), key=lambda s: s.line_start)
