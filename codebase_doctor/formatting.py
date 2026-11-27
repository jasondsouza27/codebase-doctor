"""
Shared component name normalization and dependency tree formatting helpers.
Used by ImpactAnalyzer and ReportGenerator to ensure consistent output across
CLI, Markdown, and HTML reports.
"""

from pathlib import Path
import re
from typing import Any, Iterable, List, Optional, Sequence, Tuple


def normalize_component_name(name: str) -> str:
    """Normalizes snake_case identifiers to PascalCase while preserving existing casing."""
    cleaned = name.strip()
    if not cleaned:
        return ""
    if "_" in cleaned and not any(ch.isupper() for ch in cleaned):
        parts = [part for part in cleaned.split("_") if part]
        if parts:
            return "".join(part.capitalize() for part in parts)
    return cleaned


def component_name_from_file(file_path: str) -> str:
    """Derives a clean PascalCase component display name from a file path."""
    stem = Path(file_path).stem
    parts = [part for part in re.split(r"[_-]+", stem) if part]
    if not parts:
        return stem
    return "".join(part.capitalize() for part in parts)


def collect_prominent_components(
    affected_components: Sequence[Any],
    affected_files: Sequence[str],
    excluded_names: Iterable[str] = (),
) -> List[Tuple[str, int]]:
    """
    Deduplicates and normalizes affected components into `(display_name, depth)` pairs.
    Falls back to `affected_files` stems when no component symbols are present.
    """
    excluded_keys = {
        item.replace("_", "").lower()
        for item in excluded_names
        if item and item.strip()
    }

    by_key: dict[str, Tuple[str, int]] = {}
    ordered_keys: List[str] = []

    for comp in affected_components:
        raw_name = getattr(comp, "symbol_name", "") or ""
        depth = int(getattr(comp, "depth", 1) or 1)
        norm_key = raw_name.replace("_", "").lower()
        if (
            not raw_name
            or raw_name.startswith("__")
            or "test" in norm_key
            or norm_key in excluded_keys
        ):
            continue

        display_name = normalize_component_name(raw_name)
        if norm_key not in by_key:
            by_key[norm_key] = (display_name, depth)
            ordered_keys.append(norm_key)
        else:
            existing_name, existing_depth = by_key[norm_key]
            best_depth = min(existing_depth, depth)
            best_name = existing_name
            if any(ch.isupper() for ch in display_name) and not any(ch.isupper() for ch in existing_name):
                best_name = display_name
            by_key[norm_key] = (best_name, best_depth)

    if ordered_keys:
        return [by_key[key] for key in ordered_keys]

    fallback: List[Tuple[str, int]] = []
    seen_fallback = set(excluded_keys)
    for file_path in affected_files:
        stem = Path(file_path).stem
        if stem.startswith("__"):
            continue
        display_name = component_name_from_file(file_path)
        norm_key = display_name.replace("_", "").lower()
        if not display_name or "test" in norm_key or norm_key in seen_fallback:
            continue
        seen_fallback.add(norm_key)
        fallback.append((display_name, 1))

    return fallback


def format_dependency_tree(
    root_label: str,
    items: List[Tuple[str, int]],
    show_depth: bool = False,
    empty_label: Optional[str] = None,
) -> List[str]:
    """Formats a root label and `(name, depth)` items as ASCII box-drawing tree lines."""
    lines = [root_label]
    if not items:
        if empty_label:
            lines.append(f" └── {empty_label}")
        return lines

    total = len(items)
    for idx, (name, depth) in enumerate(items):
        prefix = " └── " if idx == total - 1 else " ├── "
        depth_suffix = f" (depth {depth})" if (show_depth and depth > 1) else ""
        lines.append(f"{prefix}{name}{depth_suffix}")

    return lines
