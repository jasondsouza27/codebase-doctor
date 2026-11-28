"""
Codebase Doctor Main Controller
Orchestrates repository ingestion, AST parsing, graph construction, impact analysis,
risk detection, Graph-RAG Q&A, and automated test generation & execution.
"""

from collections import defaultdict
import hashlib
from pathlib import Path
import tempfile
from typing import Any, Dict, List, Optional, Tuple, Union

from rich.console import Console

from codebase_doctor.graph import CodeGraph
from codebase_doctor.impact import ImpactAnalyzer
from codebase_doctor.llm_provider import BaseLLMProvider, get_llm_provider
from codebase_doctor.models import (
    ChangesetImpactReport,
    DependencyEdge,
    ImpactReport,
    RiskItem,
    Symbol,
    TestSuiteExecution,
)
from codebase_doctor.parser import CodeParser
from codebase_doctor.rag import GraphRAG
from codebase_doctor.repo_manager import RepoManager
from codebase_doctor.reporter import ReportGenerator
from codebase_doctor.risk_analyzer import RiskAnalyzer
from codebase_doctor.test_generator import TestGenerator
from codebase_doctor.test_runner import TestRunner
from codebase_doctor.visualizer import GraphVisualizer


_RISK_SEVERITY_ORDER: Dict[str, int] = {
    "CRITICAL": 0,
    "HIGH": 1,
    "MEDIUM": 2,
    "LOW": 3,
}


class CodebaseDoctor:
    """The complete AI Codebase Doctor system."""

    def __init__(
        self,
        repo_path: str = ".",
        llm: Optional[BaseLLMProvider] = None,
        console: Optional[Console] = None,
        provider: str = "auto",
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        refresh: bool = False,
    ):
        self.repo_manager = RepoManager(repo_path, refresh=refresh)
        self.repo_root = self.repo_manager.root_path
        self.scan_root = self.repo_manager.scan_root
        self.console = console or Console(highlight=False)

        self._llm: Optional[BaseLLMProvider] = llm
        self._provider_name: str = provider
        self._api_key: Optional[str] = api_key
        self._model_name: Optional[str] = model_name

        self.parser = CodeParser(self.scan_root)
        self.graph = CodeGraph()
        self.risk_analyzer = RiskAnalyzer()
        self.risks_by_file: Dict[str, List[RiskItem]] = {}
        self.impact_analyzer = ImpactAnalyzer(
            self.graph,
            self.risk_analyzer,
            repo_root=self.scan_root,
        )
        self.rag = GraphRAG(
            self.graph,
            llm=self._llm,
            repo_manager=self.repo_manager,
            risks_by_file=self.risks_by_file,
        )
        self.test_generator = TestGenerator(self._llm)
        self.test_generator.graph = self.graph
        self.test_generator.repo_root = self.repo_root
        self.test_generator.scan_root = self.scan_root

        self.test_runner = TestRunner(self.repo_root, scan_root=self.scan_root)
        self.reporter = ReportGenerator(self.console)

        self.file_hashes: Dict[str, str] = {}
        self.edges_by_file: Dict[str, List[DependencyEdge]] = defaultdict(list)
        self.is_indexed = False

    @property
    def llm(self) -> BaseLLMProvider:
        """Lazily resolves and caches the LLM provider on first access."""
        if self._llm is None:
            self._llm = get_llm_provider(
                provider_name=self._provider_name,
                api_key=self._api_key,
                model_name=self._model_name,
                probe_local=(self._provider_name == "auto"),
            )
        return self._llm

    @llm.setter
    def llm(self, value: Optional[BaseLLMProvider]) -> None:
        self._llm = value
        if hasattr(self, "rag") and self.rag is not None:
            self.rag.llm = value
        if hasattr(self, "test_generator") and self.test_generator is not None:
            self.test_generator.llm = value

    def _sync_indexed_state(self) -> None:
        """Keeps GraphRAG, ImpactAnalyzer, and TestGenerator synchronized with the active graph and risks."""
        self.impact_analyzer.graph = self.graph
        self.rag.graph = self.graph
        self.rag.repo_manager = self.repo_manager
        self.rag.risks_by_file = self.risks_by_file
        self.rag.invalidate_cache()
        self.test_generator.graph = self.graph
        self.test_generator.repo_root = self.repo_root
        self.test_generator.scan_root = self.scan_root

    def _resolve_test_output_dir(
        self,
        output_dir: Optional[Path] = None,
        save_to_repo: bool = False,
    ) -> Path:
        """Returns explicit output_dir, repo tests/ when save_to_repo=True, or an ephemeral temp directory."""
        if output_dir is not None:
            return Path(output_dir)
        if save_to_repo:
            return self.repo_root / "tests"
        repo_hash = hashlib.sha256(str(self.scan_root).encode("utf-8")).hexdigest()[:12]
        return Path(tempfile.gettempdir()) / "codebase_doctor_tests" / repo_hash

    def scan(self, incremental: bool = False) -> Dict[str, Any]:
        """
        Scans repository, parses ASTs, builds the dependency graph, and caches static risks.
        If incremental=True and the repository has already been indexed, only
        added, modified, or deleted files are re-parsed, re-audited, and re-linked.
        """
        if incremental and self.is_indexed and self.file_hashes:
            changes = self.repo_manager.get_incremental_changes(self.file_hashes)
            added_files = changes["added"]
            modified_files = changes["modified"]
            deleted_files = changes["deleted"]
            unchanged_files = changes["unchanged"]

            if not added_files and not modified_files and not deleted_files:
                stats = self.graph.get_stats()
                stats.update({
                    "incremental": True,
                    "changed": False,
                    "added": 0,
                    "modified": 0,
                    "deleted": 0,
                    "unchanged": len(unchanged_files),
                })
                return stats

            # 1. Clean up deleted and modified files from graph and caches
            for rel_path in deleted_files + modified_files:
                self.graph.remove_file(rel_path)
                self.edges_by_file.pop(rel_path, None)
                self.file_hashes.pop(rel_path, None)
                self.risks_by_file.pop(rel_path, None)

            # 2. Re-parse and re-audit added and modified files
            files_to_parse = added_files + modified_files
            for rel_path in files_to_parse:
                file_path = self.scan_root / rel_path
                try:
                    source_code = self.repo_manager.read_file(str(file_path))
                    symbols, edges = self.parser.parse_file(file_path, source_code=source_code)
                    for sym in symbols:
                        self.graph.add_symbol(sym)
                    self.edges_by_file[rel_path] = edges
                    self.file_hashes[rel_path] = self.repo_manager.compute_file_hash(file_path)
                    file_risks = self.risk_analyzer.analyze_file(rel_path, source_code)
                    if file_risks:
                        self.risks_by_file[rel_path] = file_risks
                    else:
                        self.risks_by_file.pop(rel_path, None)
                except Exception as e:
                    self.console.print(f"[yellow]Warning: Failed to parse {rel_path}: {e}[/]")

            # 3. Re-link surviving edges and prune degree-0 orphan nodes
            self.graph.graph.clear_edges()
            for edges in self.edges_by_file.values():
                for edge in edges:
                    self.graph.add_edge(edge)

            self.graph.prune_orphan_nodes()
            self.graph.rebuild_file_level_graph()
            self.graph.compute_pagerank()
            self._sync_indexed_state()

            stats = self.graph.get_stats()
            stats.update({
                "incremental": True,
                "changed": True,
                "added": len(added_files),
                "modified": len(modified_files),
                "deleted": len(deleted_files),
                "unchanged": len(unchanged_files),
            })
            return stats

        # Full scan (Pass 1 & Pass 2)
        source_files = self.repo_manager.get_source_files()
        self.graph = CodeGraph()
        self.edges_by_file.clear()
        self.file_hashes.clear()
        self.risks_by_file.clear()
        all_parsed: List[Tuple[str, List[Symbol], List[DependencyEdge]]] = []

        # Pass 1: Parse all files, cache static risks, and register all symbols first
        for file_path in source_files:
            rel_path = self.repo_manager.get_relative_path(file_path)
            source_code = self.repo_manager.read_file(str(file_path))
            symbols, edges = self.parser.parse_file(file_path, source_code=source_code)
            for sym in symbols:
                self.graph.add_symbol(sym)
            self.edges_by_file[rel_path] = edges
            self.file_hashes[rel_path] = self.repo_manager.compute_file_hash(file_path)

            file_risks = self.risk_analyzer.analyze_file(rel_path, source_code)
            if file_risks:
                self.risks_by_file[rel_path] = file_risks

            all_parsed.append((rel_path, symbols, edges))

        # Pass 2: With all symbols known across the repo, resolve and add all edges
        for _, _, edges in all_parsed:
            for edge in edges:
                self.graph.add_edge(edge)

        self.graph.rebuild_file_level_graph()
        self.graph.compute_pagerank()
        self.is_indexed = True
        self._sync_indexed_state()

        stats = self.graph.get_stats()
        stats.update({
            "incremental": False,
            "changed": True,
            "added": len(source_files),
            "modified": 0,
            "deleted": 0,
            "unchanged": 0,
        })
        return stats

    def get_all_risks(self) -> List[RiskItem]:
        """Returns all cached static RiskItems sorted by severity and file location."""
        if not self.is_indexed:
            self.scan()
        all_risks: List[RiskItem] = []
        for items in self.risks_by_file.values():
            all_risks.extend(items)
        all_risks.sort(
            key=lambda r: (
                _RISK_SEVERITY_ORDER.get(r.severity.value, 99),
                r.file_path,
                r.line_number or 0,
                r.title,
            )
        )
        return all_risks

    def analyze_change(
        self,
        target: str,
        max_depth: int = 5,
    ) -> ImpactReport:
        """
        Analyzes the blast radius and risk areas when modifying a file or symbol.
        e.g. target='payment_service.py' or 'PaymentService'
        """
        if not self.is_indexed:
            self.scan()

        source_code = None
        try:
            source_code = self.repo_manager.read_file(target)
        except Exception:
            pass

        return self.impact_analyzer.analyze_change(
            target=target,
            max_depth=max_depth,
            source_code=source_code,
        )

    def ask(
        self,
        question: str,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Answers architectural or code questions using Graph-Augmented RAG."""
        if not self.is_indexed:
            self.scan()
        self.rag.llm = self.llm
        return self.rag.answer_query(question, history=history)

    def generate_and_run_tests(
        self,
        report: ImpactReport,
        output_dir: Optional[Path] = None,
        save_to_repo: bool = False,
        use_llm: bool = False,
    ) -> Tuple[TestSuiteExecution, Path]:
        """Generates a pytest suite in an ephemeral dir (unless output_dir or save_to_repo=True) and runs it."""
        out_dir = self._resolve_test_output_dir(output_dir=output_dir, save_to_repo=save_to_repo)
        if use_llm:
            self.test_generator.llm = self.llm
        _, test_path = self.test_generator.generate_tests_for_impact(
            report,
            output_dir=out_dir,
            graph=self.graph,
            repo_root=self.repo_root,
            use_llm=use_llm,
            scan_root=self.scan_root,
        )
        execution = self.test_runner.run_tests(test_path)
        return execution, test_path

    def run_full_diagnosis(
        self,
        target: str,
        auto_run_tests: bool = True,
        output_dir: Optional[Path] = None,
        save_to_repo: bool = False,
    ) -> Tuple[ImpactReport, Optional[TestSuiteExecution]]:
        """
        Executes end-to-end diagnosis:
        1. Scan codebase & build graph
        2. Analyze blast radius of target
        3. Identify risks
        4. Auto-generate tests
        5. Run tests automatically
        6. Print formatted report
        """
        if not self.is_indexed:
            self.scan()

        report = self.analyze_change(target)
        test_execution = None

        if auto_run_tests:
            test_execution, _ = self.generate_and_run_tests(
                report,
                output_dir=output_dir,
                save_to_repo=save_to_repo,
            )

        self.reporter.print_terminal_report(report, test_execution)
        return report, test_execution

    def analyze_diff(
        self,
        base_ref: Optional[str] = None,
        run_tests: bool = False,
        max_depth: int = 5,
        output_dir: Optional[Path] = None,
        changed_files: Optional[List[str]] = None,
        save_to_repo: bool = False,
    ) -> Tuple[ChangesetImpactReport, Optional[TestSuiteExecution]]:
        """
        Analyzes the aggregated multi-file blast radius across git changes:
        - If base_ref is provided: diffs against base_ref.
        - If base_ref is None: inspects uncommitted changes (working tree & staged).
        - If changed_files is provided explicitly: analyzes those files directly.
        """
        if not self.is_indexed:
            self.scan()

        files_to_analyze = (
            changed_files
            if changed_files is not None
            else self.repo_manager.get_changed_files(base_ref=base_ref)
        )
        diff_stats = (
            self.repo_manager.get_diff_stats(base_ref=base_ref)
            if self.repo_manager.is_git_repo()
            else {}
        )

        file_contents: Dict[str, str] = {}
        for f in files_to_analyze:
            try:
                file_contents[f] = self.repo_manager.read_file(f)
            except Exception:
                pass

        report = self.impact_analyzer.analyze_changeset(
            changed_files=files_to_analyze,
            base_ref=base_ref,
            max_depth=max_depth,
            diff_stat=diff_stats.get("stat_text"),
            file_contents=file_contents,
        )

        test_execution = None
        if run_tests and (report.changed_files or report.suggested_tests):
            test_execution, _ = self.generate_and_run_tests_for_changeset(
                report,
                output_dir=output_dir,
                save_to_repo=save_to_repo,
            )

        return report, test_execution

    def generate_and_run_tests_for_changeset(
        self,
        report: ChangesetImpactReport,
        output_dir: Optional[Path] = None,
        save_to_repo: bool = False,
        use_llm: bool = False,
    ) -> Tuple[TestSuiteExecution, Optional[Path]]:
        """Generates and executes tests for the changeset blast radius."""
        if not report.changed_files:
            empty_exec = TestSuiteExecution(total=0, passed=0, failed=0, skipped=0, duration_sec=0.0)
            return empty_exec, None

        primary_file = report.changed_files[0]
        primary_report = ImpactReport(
            target_file=primary_file,
            target_symbols=report.target_symbols,
            affected_components=report.affected_components,
            affected_files=report.affected_files,
            blast_radius_score=report.blast_radius_score,
            risk_areas=report.risk_areas,
            suggested_tests=report.suggested_tests,
            detailed_risks=report.detailed_risks,
            affected_test_files=report.affected_test_files,
        )

        out_dir = self._resolve_test_output_dir(output_dir=output_dir, save_to_repo=save_to_repo)
        if use_llm:
            self.test_generator.llm = self.llm
        _, test_path = self.test_generator.generate_tests_for_impact(
            primary_report,
            output_dir=out_dir,
            graph=self.graph,
            repo_root=self.repo_root,
            use_llm=use_llm,
            scan_root=self.scan_root,
        )
        execution = self.test_runner.run_tests(test_path)
        return execution, test_path

    def generate_visual_graph(
        self,
        report: Union[ImpactReport, ChangesetImpactReport],
        height: int = 580,
    ) -> str:
        """Generates interactive force-directed graph HTML for a change or changeset."""
        if not self.is_indexed:
            self.scan()
        return GraphVisualizer.generate_impact_graph_html(self.graph, report, height=height)

    def generate_architecture_graph(self, height: int = 650) -> str:
        """Generates interactive force-directed architecture graph HTML for the entire codebase."""
        if not self.is_indexed:
            self.scan()
        return GraphVisualizer.generate_architecture_graph_html(self.graph, height=height)

    def generate_pr_markdown(
        self,
        report: ChangesetImpactReport,
        test_execution: Optional[TestSuiteExecution] = None,
    ) -> str:
        """Generates GitHub PR review comment in Markdown."""
        return self.reporter.generate_pr_markdown(report, test_execution)
