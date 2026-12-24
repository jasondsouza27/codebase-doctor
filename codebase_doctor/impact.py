"""
Change impact: what depends on a file or symbol, directly or through others.
"""

from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from codebase_doctor.graph import CodeGraph
from codebase_doctor.models import (
    ChangesetImpactReport,
    ImpactNode,
    ImpactReport,
    RiskItem,
    Symbol,
    SymbolType,
    is_test_path,
)
from codebase_doctor.risk_analyzer import RiskAnalyzer

CLASS_LIKE = (SymbolType.CLASS, SymbolType.STRUCT, SymbolType.INTERFACE)
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")

# (target file, affected files, changed symbols or None for the whole file) -> names of tests to generate
TestPlanner = Callable[[str, Sequence[str], Optional[List[str]]], List[str]]


class ImpactAnalyzer:
    def __init__(
        self,
        graph: CodeGraph,
        risk_analyzer: Optional[RiskAnalyzer] = None,
        repo_root: Optional[Path] = None,
        test_planner: Optional[TestPlanner] = None,
    ):
        self.graph = graph
        self.risk_analyzer = risk_analyzer or RiskAnalyzer()
        self.repo_root = Path(repo_root) if repo_root else Path.cwd()
        self.test_planner = test_planner

    # ------------------------------------------------------------------ targets

    def _resolve_file(self, target: str) -> Optional[str]:
        """Repo-relative path for a path, a path suffix or a bare file name."""
        files = self.graph.symbols_by_file
        if target in files:
            return target
        matches = [f for f in files if f.endswith("/" + target)]
        return min(matches, key=lambda f: (len(f), f)) if matches else None

    def knows(self, target: str) -> bool:
        """True if target names an indexed file or symbol."""
        target = target.replace("\\", "/")
        return self._resolve_file(target) is not None or self.graph.get_symbol(target) is not None

    # ----------------------------------------------------------------- one file

    def analyze_change(
        self,
        target: str,
        max_depth: int = 5,
        source_code: Optional[str] = None,
        only_symbols: Optional[List[Symbol]] = None,
    ) -> ImpactReport:
        """
        Impact of changing a file ('payment_service.py') or a symbol ('PaymentService').
        only_symbols narrows a file to the symbols a diff touched; an empty list
        means nothing changed that callers can notice.
        """
        target = target.replace("\\", "/")
        file = self._resolve_file(target)
        if file is None and only_symbols is None:
            symbol = self.graph.get_symbol(target)
            if symbol:
                file, only_symbols = symbol.file_path, [symbol]
        file = file or target
        in_file = self.graph.symbols_by_file.get(file, [])
        whole_file = only_symbols is None
        changed = in_file if whole_file else only_symbols

        starts = {s.qualified_name for s in changed}
        for cls in (s for s in changed if s.symbol_type in CLASS_LIKE):
            # The class body changed: that can affect users of any of its methods.
            starts |= {s.qualified_name for s in in_file if s.qualified_name.startswith(cls.qualified_name + ".")}

        nodes, tests = self._dependents(file, starts, max_depth)
        affected = sorted({n.file_path for n in nodes})
        changed_names = [s.qualified_name for s in changed]
        risks = self._risks(file, source_code, None if whole_file else changed)
        plan = self.test_planner(file, affected, None if whole_file else changed_names) if self.test_planner else []
        return ImpactReport(
            target_file=file,
            target_symbols=_headline(file, in_file) if whole_file else [local_name(s) for s in changed] or [Path(file).stem],
            affected_components=nodes,
            affected_files=affected,
            blast_radius_score=self._file_share(len(affected), changed_files=1),
            risk_areas=_risk_titles(risks),
            suggested_tests=plan,
            detailed_risks=risks,
            affected_test_files=tests,
            changed_symbols=[] if whole_file else changed_names,
            whole_file=whole_file,
        )

    def _dependents(self, file: str, starts: Iterable[str], max_depth: int) -> Tuple[List[ImpactNode], List[str]]:
        """Affected classes and functions outside `file` (nearest first), and affected test files."""
        found: Dict[Tuple[str, str], ImpactNode] = {}
        modules: Dict[str, ImpactNode] = {}
        tests = set()
        for name, (depth, path) in self.graph.upstream(starts, max_depth).items():
            symbol = self.graph.symbols_by_name.get(name)
            if symbol is None or symbol.file_path == file:
                continue
            if symbol.symbol_type == SymbolType.TEST or is_test_path(symbol.file_path):
                tests.add(symbol.file_path)
                continue
            if Path(symbol.file_path).name == "__init__.py" and symbol.symbol_type == SymbolType.MODULE:
                continue  # only re-exports it; real users have their own edges
            is_module = symbol.symbol_type == SymbolType.MODULE
            # Report a method as its class: that's the unit people recognise.
            shown = Path(symbol.file_path).stem if is_module else local_name(symbol).split(".")[0]
            owner = symbol.qualified_name[: len(symbol.qualified_name) - len(local_name(symbol))] + shown
            kind = self.graph.symbols_by_name.get(owner, symbol).symbol_type
            node = ImpactNode(shown, symbol.file_path, kind, depth, path, f"Depends on {path[-2]}")
            group, key = (modules, symbol.file_path) if is_module else (found, (symbol.file_path, shown))
            if key not in group or group[key].depth > depth:
                group[key] = node
        with_symbols = {n.file_path for n in found.values()}
        nodes = [*found.values(), *(n for f, n in modules.items() if f not in with_symbols)]
        return sorted(nodes, key=lambda n: (n.depth, n.symbol_name, n.file_path)), sorted(tests)

    def _risks(self, file: str, source: Optional[str], changed: Optional[List[Symbol]]) -> List[RiskItem]:
        """Findings in the changed code. Affected files didn't change, so theirs would only be noise."""
        risks = self.risk_analyzer.analyze_file(file, source or self._read(file))
        if changed is not None:
            spans = [(s.line_start, s.line_end) for s in changed]
            risks = [r for r in risks if r.line_number and any(a <= r.line_number <= b for a, b in spans)]
        return risks

    def _read(self, rel_path: str) -> str:
        try:
            return (self.repo_root / rel_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _file_share(self, n_affected: int, changed_files: int) -> float:
        """Percentage of the other non-test files that are affected."""
        total = sum(
            1 for f in self.graph.symbols_by_file if not is_test_path(f) and Path(f).name != "__init__.py"
        )
        return round(min(n_affected / max(total - changed_files, 1), 1.0) * 100, 1)

    # --------------------------------------------------------------- many files

    def analyze_changeset(
        self,
        changed_files: List[str],
        base_ref: Optional[str] = None,
        max_depth: int = 5,
        diff_stat: Optional[str] = None,
        file_contents: Optional[Dict[str, str]] = None,
        symbols_by_file: Optional[Dict[str, Optional[List[Symbol]]]] = None,
    ) -> ChangesetImpactReport:
        """Combined impact of several changed files. Changed files don't count as affected."""
        files = list(dict.fromkeys(f.replace("\\", "/") for f in changed_files if f.strip()))
        reports = {
            f: self.analyze_change(
                f,
                max_depth=max_depth,
                source_code=(file_contents or {}).get(f),
                only_symbols=(symbols_by_file or {}).get(f),
            )
            for f in files
        }
        changed = {r.target_file for r in reports.values()}

        components: Dict[Tuple[str, str], ImpactNode] = {}
        risks: Dict[Tuple, RiskItem] = {}
        for report in reports.values():
            for node in report.affected_components:
                key = (node.file_path, node.symbol_name)
                if node.file_path not in changed and (key not in components or components[key].depth > node.depth):
                    components[key] = node
            for r in report.detailed_risks:
                risks.setdefault((r.file_path, r.line_number, r.title), r)

        affected = sorted({f for r in reports.values() for f in r.affected_files} - changed)
        return ChangesetImpactReport(
            changed_files=files,
            target_symbols=_unique(s for r in reports.values() for s in r.target_symbols),
            affected_components=sorted(components.values(), key=lambda n: (n.depth, n.symbol_name, n.file_path)),
            affected_files=affected,
            blast_radius_score=self._file_share(len(affected), changed_files=len(changed)) if files else 0.0,
            risk_areas=_risk_titles(risks.values()),
            suggested_tests=_unique(t for r in reports.values() for t in r.suggested_tests),
            detailed_risks=list(risks.values()),
            affected_test_files=sorted({t for r in reports.values() for t in r.affected_test_files} - changed),
            per_file_reports=reports,
            base_ref=base_ref,
            diff_stat=diff_stat,
        )


def _unique(items: Iterable[str]) -> List[str]:
    return list(dict.fromkeys(items))


def _headline(file: str, symbols: List[Symbol]) -> List[str]:
    """Names for a whole-file change: the class the file is named after first, then the rest."""
    stem = Path(file).stem.replace("_", "").lower()
    classes = sorted((s for s in symbols if s.symbol_type in CLASS_LIKE), key=lambda s: s.name.lower() != stem)
    return _unique([*(s.name for s in classes), *(s.name for s in symbols)]) or [Path(file).stem]


def _risk_titles(risks: Iterable[RiskItem]) -> List[str]:
    """Distinct titles, most severe first."""
    return _unique(r.title for r in sorted(risks, key=lambda r: SEVERITIES.index(r.severity.value)))


def local_name(symbol: Symbol) -> str:
    """'pkg.mod.Class.method' -> 'Class.method'."""
    module = symbol.file_path.rsplit(".", 1)[0].replace("/", ".").removesuffix(".__init__")
    q = symbol.qualified_name
    return q[len(module) + 1:] if q.startswith(module + ".") else symbol.name
