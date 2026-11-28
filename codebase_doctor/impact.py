"""
Impact Analysis Engine (Blast Radius Predictor)
Computes the blast radius of a change using reverse dependency traversal,
identifies affected downstream components, risk areas, and suggested tests.
"""

import posixpath
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from codebase_doctor.formatting import (
    collect_prominent_components,
    component_name_from_file,
    format_dependency_tree,
    normalize_component_name,
)
from codebase_doctor.graph import CodeGraph
from codebase_doctor.models import (
    ChangesetImpactReport,
    ImpactNode,
    ImpactReport,
    RiskItem,
    RiskSeverity,
    Symbol,
    SymbolType,
)
from codebase_doctor.risk_analyzer import RiskAnalyzer


_SEVERITY_ORDER: Dict[RiskSeverity, int] = {
    RiskSeverity.CRITICAL: 0,
    RiskSeverity.HIGH: 1,
    RiskSeverity.MEDIUM: 2,
    RiskSeverity.LOW: 3,
}


def _slugify(text: str) -> str:
    """Converts CamelCase or arbitrary text into a clean lowercase snake_case identifier fragment."""
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", snake).strip("_").lower()
    cleaned = re.sub(r"_+", "_", cleaned)
    if not cleaned:
        return "target"
    if cleaned[0].isdigit():
        return f"item_{cleaned}"
    return cleaned


class ImpactAnalyzer:
    """Analyzes the blast radius and architectural impact of modifying code."""

    def __init__(
        self,
        graph: CodeGraph,
        risk_analyzer: Optional[RiskAnalyzer] = None,
        repo_root: Optional[Path] = None,
    ):
        self.graph = graph
        self.risk_analyzer = risk_analyzer or RiskAnalyzer()
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else None

    @staticmethod
    def _normalize_path(path_str: str) -> str:
        """Normalizes a file path to collapsed forward-slash POSIX form."""
        if not path_str:
            return path_str
        cleaned = path_str.replace("\\", "/")
        norm = posixpath.normpath(cleaned)
        return "" if norm == "." else norm

    def _read_repo_file(self, file_path: str) -> str:
        """Reads a file relative to repo_root first, falling back to CWD, with UTF-8/latin-1 fallback."""
        rel_paths: List[Path] = []
        norm_req = self._normalize_path(file_path)
        if norm_req:
            rel_paths.append(Path(norm_req))

        # Also check symbol's recorded file_path in case caller passed a basename
        syms = self.graph.get_symbols_for_file(norm_req or file_path)
        if syms:
            sym_norm = self._normalize_path(syms[0].file_path)
            if sym_norm and Path(sym_norm) not in rel_paths:
                rel_paths.append(Path(sym_norm))

        candidates: List[Path] = []
        if self.repo_root is not None:
            for p in rel_paths:
                if not p.is_absolute():
                    candidates.append(self.repo_root / p)

        for p in rel_paths:
            candidates.append(p)

        for cand in candidates:
            if cand.exists() and cand.is_file():
                try:
                    return cand.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    return cand.read_text(encoding="latin-1", errors="replace")
                except Exception:
                    return ""
        return ""

    def analyze_change(
        self,
        target: str,
        max_depth: int = 5,
        source_code: Optional[str] = None,
    ) -> ImpactReport:
        """
        Analyzes the impact of changing a specific file or symbol.
        target can be a file path (e.g. 'payment_service.py') or symbol ('PaymentService').
        """
        norm_target = self._normalize_path(target)

        # 1. Identify target symbols
        target_symbols: List[Symbol] = []
        is_file = (
            Path(norm_target).suffix != ""
            or norm_target in self.graph.file_level_graph.nodes
            or any(norm_target == f or Path(f).name == Path(norm_target).name for f in self.graph.symbols_by_file)
        )
        if is_file:
            target_symbols = self.graph.get_symbols_for_file(norm_target)
            stem = Path(norm_target).stem
            stem_camel = component_name_from_file(norm_target)
            classes = [
                s for s in target_symbols
                if s.symbol_type in (SymbolType.CLASS, SymbolType.STRUCT, SymbolType.INTERFACE)
            ]
            matched_cls = [
                s for s in classes
                if s.name.lower() == stem_camel.lower() or s.name.lower() == stem.lower()
            ]
            if matched_cls:
                target_name = matched_cls[0].name
            elif classes:
                target_name = classes[0].name
            else:
                target_name = stem_camel or stem
        else:
            sym = self.graph.get_symbol(norm_target)
            if sym:
                target_symbols = [sym]
                target_name = sym.name
            else:
                target_name = norm_target

        # 2. Reverse Graph Traversal for Upstream Dependents
        affected_nodes_map: Dict[str, ImpactNode] = {}
        affected_files: Set[str] = set()
        affected_test_files: List[str] = []

        target_qual_names = {s.qualified_name for s in target_symbols}
        target_qual_names.add(norm_target)
        target_qual_names.add(target_name)

        search_targets = [s.qualified_name for s in target_symbols] if target_symbols else [norm_target]

        for s_target in search_targets:
            deps = self.graph.get_upstream_dependents(s_target, max_depth=max_depth)
            for dep_name, depth, path in deps:
                if dep_name in target_qual_names:
                    continue
                dep_sym = self.graph.get_symbol(dep_name)
                dep_file = dep_sym.file_path if dep_sym else dep_name
                if dep_file == norm_target or Path(dep_file).name == Path(norm_target).name:
                    continue

                is_test_dep = (
                    "test" in dep_file.lower()
                    or (dep_sym and dep_sym.symbol_type == SymbolType.TEST)
                    or "test" in dep_name.lower()
                )
                if is_test_dep:
                    if dep_file not in affected_test_files:
                        affected_test_files.append(dep_file)
                    continue

                if dep_name.startswith("__") or Path(dep_file).stem.startswith("__"):
                    continue

                affected_files.add(dep_file)

                sym_type = dep_sym.symbol_type if dep_sym else SymbolType.MODULE
                clean_sym_name = dep_sym.name if dep_sym else dep_name.split(".")[-1]

                if dep_sym and dep_sym.symbol_type in (SymbolType.METHOD, SymbolType.FUNCTION) and "." in dep_name:
                    parts = dep_name.split(".")
                    if len(parts) >= 2 and parts[-2] and parts[-2][0].isupper():
                        clean_sym_name = parts[-2]
                        sym_type = SymbolType.CLASS
                elif dep_sym and dep_sym.symbol_type == SymbolType.MODULE:
                    file_classes = [
                        s for s in self.graph.get_symbols_for_file(dep_file)
                        if s.symbol_type in (SymbolType.CLASS, SymbolType.STRUCT, SymbolType.INTERFACE)
                    ]
                    if file_classes:
                        clean_sym_name = file_classes[0].name
                        sym_type = file_classes[0].symbol_type
                    else:
                        clean_sym_name = normalize_component_name(dep_sym.name)

                if clean_sym_name.startswith("__"):
                    continue

                if clean_sym_name not in affected_nodes_map or affected_nodes_map[clean_sym_name].depth > depth:
                    reason = f"Depends on {path[-2] if len(path) > 1 else s_target} (hop {depth})"
                    affected_nodes_map[clean_sym_name] = ImpactNode(
                        symbol_name=clean_sym_name,
                        file_path=dep_file,
                        symbol_type=sym_type,
                        depth=depth,
                        dependency_path=path,
                        impact_reason=reason,
                    )

        # File-level reverse dependents
        file_deps = self.graph._get_upstream_file_dependents(norm_target, max_depth=max_depth)
        for f_dep, depth, path in file_deps:
            if f_dep == norm_target or Path(f_dep).name == Path(norm_target).name:
                continue

            if "test" in f_dep.lower() or Path(f_dep).stem.startswith("__"):
                if "test" in f_dep.lower() and f_dep not in affected_test_files:
                    affected_test_files.append(f_dep)
                continue

            affected_files.add(f_dep)
            file_classes = [
                s for s in self.graph.get_symbols_for_file(f_dep)
                if s.symbol_type in (SymbolType.CLASS, SymbolType.STRUCT, SymbolType.INTERFACE)
            ]
            if file_classes:
                clean_name = file_classes[0].name
                sym_type = file_classes[0].symbol_type
            else:
                clean_name = component_name_from_file(f_dep)
                sym_type = SymbolType.MODULE

            if clean_name not in affected_nodes_map and clean_name.lower() != target_name.lower():
                affected_nodes_map[clean_name] = ImpactNode(
                    symbol_name=clean_name,
                    file_path=f_dep,
                    symbol_type=sym_type,
                    depth=depth,
                    dependency_path=path,
                    impact_reason=f"Directly or indirectly imports {path[-2] if len(path) > 1 else norm_target}",
                )

        # Clean and sort affected components
        seen_stems: Set[str] = {target_name.replace("_", "").lower()}
        clean_components: List[ImpactNode] = []
        for comp in sorted(affected_nodes_map.values(), key=lambda x: (x.depth, x.symbol_name)):
            norm_name = comp.symbol_name.replace("_", "").lower()
            if not norm_name or norm_name in seen_stems or "test" in norm_name:
                continue
            seen_stems.add(norm_name)
            clean_components.append(comp)

        affected_components = clean_components

        # 3. Calculate Blast Radius Score (0-100)
        pagerank = self.graph.compute_pagerank()
        target_centrality = (
            sum(pagerank.get(s.qualified_name, 0.01) for s in target_symbols)
            if target_symbols
            else 0.05
        )
        total_nodes = max(self.graph.graph.number_of_nodes(), 1)
        total_files = max(self.graph.file_level_graph.number_of_nodes(), 1)

        node_ratio = len(affected_components) / total_nodes
        file_ratio = len(affected_files) / total_files

        raw_score = (
            (file_ratio * 40.0)
            + (node_ratio * 25.0)
            + (min(target_centrality * 200.0, 25.0))
            + (min(len(affected_components) * 2.0, 10.0))
        )
        blast_radius_score = round(min(max(raw_score, 5.0), 98.0), 1)

        # 4. Identify Risk Areas strictly from static analysis & graph structure
        detailed_risks: List[RiskItem] = []
        target_files_to_check: Set[str] = set(affected_files)
        if is_file:
            target_files_to_check.add(norm_target)
        elif target_symbols:
            for s in target_symbols:
                target_files_to_check.add(s.file_path)

        for f in sorted(target_files_to_check):
            syms = self.graph.get_symbols_for_file(f)
            is_target_file = f == norm_target or (not is_file and any(s.file_path == f for s in target_symbols))
            code = source_code if (is_target_file and source_code) else ""
            if not code:
                code = self._read_repo_file(f)
            if not code and syms:
                code = "\n\n".join(s.source_code for s in syms if s.source_code)
            if code:
                detailed_risks.extend(self.risk_analyzer.analyze_file(f, code))

        ordered_risks: List[str] = []
        for risk in sorted(detailed_risks, key=lambda r: (_SEVERITY_ORDER.get(r.severity, 99), r.title)):
            if risk.title not in ordered_risks:
                ordered_risks.append(risk.title)

        # Structural signals (high centrality, circular dependencies, cyclomatic complexity >= 10)
        if target_symbols and self.graph.graph.number_of_nodes() >= 3:
            top_names = {sym.qualified_name for sym, _ in self.graph.get_top_symbols(limit=3)}
            has_high_centrality = (
                len(affected_components) >= 2
                and (target_centrality >= 0.08 or any(s.qualified_name in top_names for s in target_symbols))
            )
            if has_high_centrality:
                ordered_risks.append("High architectural centrality (core dependency)")

        cycles = self.graph.detect_circular_dependencies()
        if cycles:
            checked_names = {Path(f).name for f in target_files_to_check} | target_files_to_check
            if any(any(node in checked_names or Path(node).name in checked_names for node in cycle) for cycle in cycles):
                ordered_risks.append("Circular dependency cycle involving target module")

        complex_syms = [s for s in target_symbols if s.complexity >= 10]
        if complex_syms:
            max_comp = max(s.complexity for s in complex_syms)
            ordered_risks.append(f"High cyclomatic complexity (max {max_comp})")

        # 5. Suggested Tests derived strictly from symbols, detected risks, and affected components
        suggested_tests = self._generate_suggested_test_names(
            target_name=target_name,
            target_symbols=target_symbols,
            affected_components=affected_components,
            detailed_risks=detailed_risks,
        )

        symbols_list = [target_name] + [s.name for s in target_symbols if s.name != target_name]
        return ImpactReport(
            target_file=norm_target,
            target_symbols=symbols_list if symbols_list else [target_name],
            affected_components=affected_components,
            affected_files=sorted(list(affected_files)),
            blast_radius_score=blast_radius_score,
            risk_areas=ordered_risks,
            suggested_tests=suggested_tests,
            detailed_risks=detailed_risks,
            affected_test_files=affected_test_files,
        )

    def _generate_suggested_test_names(
        self,
        target_name: str,
        target_symbols: List[Symbol],
        affected_components: List[ImpactNode],
        detailed_risks: List[RiskItem],
    ) -> List[str]:
        """Generates test names strictly from target symbols, detected risks, and affected components."""
        tests: List[str] = []
        target_slug = _slugify(target_name)

        def _add(name: str) -> None:
            if name not in tests:
                tests.append(name)

        # 1. Target module/class and top symbols (skip MODULE/TEST symbols and private/dunder helpers)
        non_module_syms = [
            s for s in target_symbols
            if s.symbol_type not in (SymbolType.MODULE, SymbolType.TEST)
            and not s.name.startswith("__")
        ]
        target_is_class = any(
            s.name == target_name
            and s.symbol_type in (SymbolType.CLASS, SymbolType.STRUCT, SymbolType.INTERFACE, SymbolType.SCHEMA)
            for s in non_module_syms
        )
        _add(f"test_{target_slug}_contract" if target_is_class else f"test_{target_slug}_integrity")

        for sym in non_module_syms[:3]:
            sym_slug = _slugify(sym.name)
            if sym_slug == target_slug:
                continue
            if sym.symbol_type in (SymbolType.CLASS, SymbolType.STRUCT, SymbolType.INTERFACE, SymbolType.SCHEMA):
                _add(f"test_{sym_slug}_contract")
            else:
                _add(f"test_{sym_slug}_behavior")

        # 2. Detected static risks
        for risk in sorted(detailed_risks, key=lambda r: (_SEVERITY_ORDER.get(r.severity, 99), r.title)):
            subject = _slugify(risk.affected_symbol or Path(risk.file_path).stem or target_name)
            risk_slug = _slugify(risk.title)
            candidate = f"test_{subject}_{risk_slug}"
            if len(candidate) > 64:
                candidate = candidate[:64].rstrip("_")
            _add(candidate)
            if len(tests) >= 8:
                break

        # 3. Affected downstream components
        for comp in affected_components:
            name = comp.symbol_name
            if name.startswith("__") or "test" in name.lower():
                continue
            comp_slug = _slugify(name)
            if comp_slug != target_slug:
                _add(f"test_{comp_slug}_integration_with_{target_slug}")
            if len(tests) >= 8:
                break

        # Ensure at least two grounded tests for the target
        if len(tests) < 2:
            _add(f"test_{target_slug}_edge_cases")

        return tests[:8]

    def format_tree(self, report: ImpactReport) -> str:
        """Formats the affected components as a clean visual tree."""
        root_name = (
            report.target_symbols[0]
            if report.target_symbols
            else component_name_from_file(report.target_file)
        )
        items = collect_prominent_components(
            affected_components=report.affected_components,
            affected_files=report.affected_files,
            excluded_names=[root_name],
        )
        lines = format_dependency_tree(root_name, items, show_depth=False)
        return "\n".join(lines)

    def analyze_changeset(
        self,
        changed_files: List[str],
        base_ref: Optional[str] = None,
        max_depth: int = 5,
        diff_stat: Optional[str] = None,
        file_contents: Optional[Dict[str, str]] = None,
    ) -> ChangesetImpactReport:
        """
        Analyzes the aggregated multi-file blast radius across all changed files in a git changeset.
        Computes union of affected components, deduplicates downstream dependents keeping minimum depth,
        combines risk areas, and suggests verification tests.
        """
        norm_files = [self._normalize_path(f) for f in changed_files if f and f.strip()]
        norm_files = [f for f in norm_files if f]
        if not norm_files:
            return ChangesetImpactReport(
                changed_files=[],
                target_symbols=[],
                affected_components=[],
                affected_files=[],
                blast_radius_score=0.0,
                risk_areas=[],
                suggested_tests=[],
                base_ref=base_ref,
                diff_stat=diff_stat,
            )

        contents_map = file_contents or {}
        per_file_reports: Dict[str, ImpactReport] = {}

        for f in norm_files:
            code = contents_map.get(f)
            try:
                rep = self.analyze_change(target=f, max_depth=max_depth, source_code=code)
                per_file_reports[f] = rep
            except Exception:
                pass

        if not per_file_reports:
            return ChangesetImpactReport(
                changed_files=norm_files,
                target_symbols=[],
                affected_components=[],
                affected_files=[],
                blast_radius_score=5.0,
                risk_areas=[],
                suggested_tests=["test_changeset_regression"],
                base_ref=base_ref,
                diff_stat=diff_stat,
            )

        # 1. Target symbols across all changed files
        all_target_symbols: List[str] = []
        for rep in per_file_reports.values():
            for sym in rep.target_symbols:
                if sym not in all_target_symbols:
                    all_target_symbols.append(sym)

        changed_file_set = {f.lower() for f in norm_files}
        changed_file_names = {Path(f).name.lower() for f in norm_files}
        changed_file_stems = {Path(f).stem.lower() for f in norm_files}
        changed_symbol_set = {s.lower() for s in all_target_symbols}

        # 2. Union of affected components, deduplicated, keeping lowest depth
        components_by_name: Dict[str, ImpactNode] = {}
        for rep in per_file_reports.values():
            for comp in rep.affected_components:
                norm_c = comp.symbol_name.replace("_", "").lower()
                if (
                    norm_c in changed_symbol_set
                    or norm_c in changed_file_stems
                    or comp.file_path.lower() in changed_file_set
                    or Path(comp.file_path).name.lower() in changed_file_names
                ):
                    continue

                if norm_c not in components_by_name:
                    components_by_name[norm_c] = comp
                else:
                    existing = components_by_name[norm_c]
                    if comp.depth < existing.depth:
                        components_by_name[norm_c] = comp
                    elif (
                        comp.depth == existing.depth
                        and any(ch.isupper() for ch in comp.symbol_name)
                        and not any(ch.isupper() for ch in existing.symbol_name)
                    ):
                        components_by_name[norm_c] = comp

        affected_components = sorted(components_by_name.values(), key=lambda c: (c.depth, c.symbol_name))

        # 3. Union of affected files, excluding modified files
        affected_files_set: Set[str] = set()
        for rep in per_file_reports.values():
            for af in rep.affected_files:
                af_norm = self._normalize_path(af).lower()
                if af_norm not in changed_file_set and Path(af).name.lower() not in changed_file_names:
                    affected_files_set.add(af)
        affected_files = sorted(list(affected_files_set))

        # 4. Union of affected test files
        affected_test_files_set: Set[str] = set()
        for rep in per_file_reports.values():
            for tf in rep.affected_test_files:
                affected_test_files_set.add(tf)
        affected_test_files = sorted(list(affected_test_files_set))

        # 5. Union of detailed risks, deduplicated
        detailed_risks: List[RiskItem] = []
        seen_risk_keys: Set[Tuple[str, Optional[int], str]] = set()
        for rep in per_file_reports.values():
            for r in rep.detailed_risks:
                key = (r.file_path, r.line_number, r.title)
                if key not in seen_risk_keys:
                    seen_risk_keys.add(key)
                    detailed_risks.append(r)

        # 6. Combined risk areas ordered by severity of detailed risks, then structural signals
        combined_risks: List[str] = []
        for r in sorted(detailed_risks, key=lambda item: (_SEVERITY_ORDER.get(item.severity, 99), item.title)):
            if r.title not in combined_risks:
                combined_risks.append(r.title)
        for rep in per_file_reports.values():
            for ra in rep.risk_areas:
                if ra not in combined_risks:
                    combined_risks.append(ra)

        # 7. Combined suggested tests
        combined_tests: List[str] = []
        for rep in per_file_reports.values():
            for t in rep.suggested_tests:
                if t not in combined_tests:
                    combined_tests.append(t)

        if len(norm_files) > 1 and len(affected_components) > 0:
            target_stems = [_slugify(Path(f).stem) for f in norm_files[:2]]
            cross_test = f"test_changeset_{'_and_'.join(target_stems)}_integration"
            if cross_test not in combined_tests:
                combined_tests.insert(0, cross_test)

        # 8. Calculate combined blast radius score (0 - 100)
        if len(per_file_reports) == 1:
            blast_radius_score = list(per_file_reports.values())[0].blast_radius_score
        else:
            max_single = max(r.blast_radius_score for r in per_file_reports.values())
            total_nodes = max(self.graph.graph.number_of_nodes(), 1)
            total_files = max(self.graph.file_level_graph.number_of_nodes(), 1)
            node_factor = (len(affected_components) / total_nodes) * 20.0
            file_factor = (len(affected_files) / total_files) * 20.0
            changeset_factor = min(len(norm_files) * 3.0, 15.0)
            combined_score = max_single + node_factor + file_factor + changeset_factor
            blast_radius_score = round(min(max(combined_score, max_single), 99.0), 1)

        return ChangesetImpactReport(
            changed_files=norm_files,
            target_symbols=all_target_symbols,
            affected_components=affected_components,
            affected_files=affected_files,
            blast_radius_score=blast_radius_score,
            risk_areas=combined_risks,
            suggested_tests=combined_tests,
            detailed_risks=detailed_risks,
            affected_test_files=affected_test_files,
            per_file_reports=per_file_reports,
            base_ref=base_ref,
            diff_stat=diff_stat,
        )

    def format_changeset_tree(self, report: ChangesetImpactReport) -> str:
        """Formats the multi-file changeset affected components as a clean visual tree."""
        count = len(report.changed_files)
        files_summary = ", ".join(Path(f).name for f in report.changed_files[:3])
        if count > 3:
            files_summary += f", +{count - 3} more"
        root_name = f"Changeset ({count} file{'s' if count != 1 else ''}: {files_summary})"

        excluded = [Path(f).stem for f in report.changed_files] + list(report.target_symbols)
        prominent = collect_prominent_components(
            affected_components=report.affected_components,
            affected_files=report.affected_files,
            excluded_names=excluded,
        )
        lines = format_dependency_tree(root_name, prominent, show_depth=True)
        return "\n".join(lines)
