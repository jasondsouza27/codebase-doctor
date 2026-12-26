"""
On-disk cache of parsed symbols and edges, so later runs only re-parse files
whose content hash changed.

The index lives in a per-user cache directory (CODEBASE_DOCTOR_CACHE_DIR, else
%LOCALAPPDATA%/codebase_doctor or ~/.cache/codebase_doctor), never inside the
analyzed repo, so a cloned repository can't supply its own index. It's JSON,
not pickle, so a damaged or hostile file can at worst produce a wrong graph.
It is discarded whenever the parser's source changes.
"""

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from codebase_doctor.models import DependencyEdge, EdgeType, Symbol, SymbolType

FORMAT_VERSION = 1


def cache_dir() -> Path:
    override = os.getenv("CODEBASE_DOCTOR_CACHE_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32" and os.getenv("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "codebase_doctor"
    return Path(os.getenv("XDG_CACHE_HOME", Path.home() / ".cache")) / "codebase_doctor"


def index_path(repo_root: Path) -> Path:
    key = hashlib.sha256(str(Path(repo_root).resolve()).encode("utf-8")).hexdigest()[:16]
    return cache_dir() / "index" / f"{key}.json"


def _fingerprint() -> str:
    """Changes whenever the code that produces the index changes."""
    h = hashlib.sha256(str(FORMAT_VERSION).encode())
    here = Path(__file__).parent
    for name in (*sorted(p.name for p in here.glob("*parser*.py")), "python_flow.py", "models.py", "index_store.py"):
        try:
            h.update((here / name).read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:16]


def _symbol_to_json(s: Symbol) -> dict:
    d = s.to_dict()
    d["source_code"] = s.source_code
    return d


def _symbol_from_json(d: dict) -> Symbol:
    return Symbol(
        name=d["name"],
        qualified_name=d["qualified_name"],
        symbol_type=SymbolType(d["symbol_type"]),
        file_path=d["file_path"],
        line_start=d["line_start"],
        line_end=d["line_end"],
        docstring=d.get("docstring"),
        parameters=list(d.get("parameters") or []),
        return_type=d.get("return_type"),
        decorators=list(d.get("decorators") or []),
        complexity=d.get("complexity", 1),
        source_code=d.get("source_code", ""),
        language=d.get("language", "python"),
    )


def _edge_from_json(d: dict) -> DependencyEdge:
    return DependencyEdge(
        source=d["source"],
        target=d["target"],
        edge_type=EdgeType(d["edge_type"]),
        line_number=d.get("line_number"),
        metadata=dict(d.get("metadata") or {}),
    )


def save(
    repo_root: Path,
    file_hashes: Dict[str, str],
    symbols_by_file: Dict[str, List[Symbol]],
    edges_by_file: Dict[str, List[DependencyEdge]],
) -> Optional[Path]:
    """Writes the index atomically. Returns the path, or None if it couldn't be written."""
    data = {
        "format": FORMAT_VERSION,
        "fingerprint": _fingerprint(),
        "repo_root": str(Path(repo_root).resolve()),
        "files": {
            f: {
                "hash": h,
                "symbols": [_symbol_to_json(s) for s in symbols_by_file.get(f, [])],
                "edges": [e.to_dict() for e in edges_by_file.get(f, [])],
            }
            for f, h in file_hashes.items()
        },
    }
    path = index_path(repo_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, default=str), encoding="utf-8")
        os.replace(tmp, path)
        return path
    except OSError:
        return None


def load(
    repo_root: Path,
) -> Optional[Tuple[Dict[str, str], Dict[str, List[Symbol]], Dict[str, List[DependencyEdge]]]]:
    """Returns (file_hashes, symbols_by_file, edges_by_file), or None if there's no usable index."""
    path = index_path(repo_root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("format") != FORMAT_VERSION
        or data.get("fingerprint") != _fingerprint()
        or data.get("repo_root") != str(Path(repo_root).resolve())
    ):
        return None
    try:
        hashes, symbols, edges = {}, {}, {}
        for f, entry in data["files"].items():
            hashes[f] = entry["hash"]
            symbols[f] = [_symbol_from_json(s) for s in entry["symbols"]]
            edges[f] = [_edge_from_json(e) for e in entry["edges"]]
        return hashes, symbols, edges
    except (KeyError, TypeError, ValueError):
        return None
