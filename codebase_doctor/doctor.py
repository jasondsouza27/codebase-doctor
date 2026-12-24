"""Ties the parts together: scan a repository, then ask about it."""

from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from rich.console import Console

from codebase_doctor import index_store
from codebase_doctor.diff_mapping import changed_symbols, parse_unified_diff
from codebase_doctor.graph import CodeGraph
from codebase_doctor.impact import ImpactAnalyzer
from codebase_doctor.llm_provider import BaseLLMProvider, LLMError, get_llm_provider
from codebase_doctor.models import ChangesetImpactReport, DependencyEdge, ImpactReport, Symbol, TestSuiteExecution
from codebase_doctor.parser import CodeParser
from codebase_doctor.rag import GraphRAG
from codebase_doctor.repo_manager import RepoManager
from codebase_doctor.reporter import ReportGenerator
from codebase_doctor.risk_analyzer import RiskAnalyzer
from codebase_doctor.test_generator import TestGenerator
from codebase_doctor.test_runner import TestRunner
from codebase_doctor.visualizer import GraphVisualizer


class CodebaseDoctor:
    def __init__(
        self,
        repo_path: str = ".",
        llm: Optional[BaseLLMProvider] = None,
        console: Optional[Console] = None,
    ):
        self.repo_manager = RepoManager(repo_path)
        self.repo_root = self.repo_manager.root_path
        self.console = console or Console()
        self.llm = llm or get_llm_provider()

        self.parser = CodeParser(self.repo_root)
        self.graph = CodeGraph()
        self.risk_analyzer = RiskAnalyzer()
        self.test_generator = TestGenerator(self.repo_root, llm=self.llm)
        self.test_generator.graph = self.graph
        self.impact_analyzer = ImpactAnalyzer(
            self.graph,
            self.risk_analyzer,
            repo_root=self.repo_root,
            test_planner=self.test_generator.planned_test_names,
        )
        self.rag = GraphRAG(self.graph, self.llm, risk_analyzer=self.risk_analyzer)
        self.test_runner = TestRunner(self.repo_root)
        self.reporter = ReportGenerator(self.console)

        self.file_hashes: Dict[str, str] = {}
        self.edges_by_file: Dict[str, List[DependencyEdge]] = defaultdict(list)
        self.is_indexed = False
        self._loaded_from_cache = False

    def scan(self, incremental: bool = False) -> Dict[str, Any]:
        """
        Parses the repository and builds the dependency graph.

        With incremental=True, starts from the in-memory graph or, failing that,
        the on-disk index from a previous run, and re-parses only files whose
        content hash changed. Every scan updates the on-disk index.
        """
        if incremental and not self.is_indexed:
            self._load_index()
        if incremental and self.is_indexed:
            return self._incremental_scan()
        return self._full_scan()

    def _reset_graph(self) -> None:
        self.graph = CodeGraph()
        self.impact_analyzer.graph = self.graph
        self.test_generator.graph = self.graph
        self.rag.graph = self.graph
        self.edges_by_file = defaultdict(list)
        self.file_hashes = {}

    def _link(self) -> None:
        """(Re)adds every edge once all symbols are registered, then rebuilds derived graphs."""
        self.graph.link([edge for edges in self.edges_by_file.values() for edge in edges])
        self.graph.compute_pagerank()

    def _parse_into_graph(self, rel_path: str) -> None:
        file_path = self.repo_root / rel_path
        source_code = self.repo_manager.read_file(str(file_path))
        symbols, edges = self.parser.parse_file(file_path, source_code=source_code)
        for sym in symbols:
            self.graph.add_symbol(sym)
        self.edges_by_file[rel_path] = edges
        self.file_hashes[rel_path] = self.repo_manager.compute_file_hash(file_path)

    def _full_scan(self) -> Dict[str, Any]:
        self._reset_graph()
        files = [self.repo_manager.get_relative_path(f) for f in self.repo_manager.get_source_files()]
        # Pass 1 registers every symbol; pass 2 (_link) resolves edges against all of them.
        for rel_path in files:
            try:
                self._parse_into_graph(rel_path)
            except Exception as e:
                self.console.print(f"[yellow][warn] Failed to parse {rel_path}: {e}[/]")
        self._link()
        self.is_indexed = True
        self._save_index()
        return self._stats(incremental=False, changed=True, added=len(files))

    def _incremental_scan(self) -> Dict[str, Any]:
        changes = self.repo_manager.get_incremental_changes(self.file_hashes)
        added, modified, deleted = changes["added"], changes["modified"], changes["deleted"]
        unchanged = len(changes["unchanged"])
        if not (added or modified or deleted):
            return self._stats(incremental=True, changed=False, unchanged=unchanged)

        for rel_path in deleted + modified:
            self.graph.remove_file(rel_path)
            self.edges_by_file.pop(rel_path, None)
            self.file_hashes.pop(rel_path, None)
        for rel_path in added + modified:
            try:
                self._parse_into_graph(rel_path)
            except Exception as e:
                self.console.print(f"[yellow][warn] Failed to parse {rel_path}: {e}[/]")
        self._link()
        self._save_index()
        return self._stats(
            incremental=True, changed=True,
            added=len(added), modified=len(modified), deleted=len(deleted), unchanged=unchanged,
        )

    def _stats(self, incremental: bool, changed: bool, added: int = 0, modified: int = 0,
               deleted: int = 0, unchanged: int = 0) -> Dict[str, Any]:
        stats = self.graph.get_stats()
        stats.update({
            "incremental": incremental,
            "changed": changed,
            "added": added,
            "modified": modified,
            "deleted": deleted,
            "unchanged": unchanged,
            "from_cache": self._loaded_from_cache,
        })
        return stats

    def _load_index(self) -> bool:
        loaded = index_store.load(self.repo_root)
        if loaded is None:
            return False
        hashes, symbols_by_file, edges_by_file = loaded
        self._reset_graph()
        for syms in symbols_by_file.values():
            for sym in syms:
                self.graph.add_symbol(sym)
        self.edges_by_file.update(edges_by_file)
        self.file_hashes = dict(hashes)
        self._link()
        self.is_indexed = True
        self._loaded_from_cache = True
        return True

    def _save_index(self) -> None:
        index_store.save(self.repo_root, self.file_hashes, self.graph.symbols_by_file, self.edges_by_file)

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
            self.scan(incremental=True)

        # Read source code if target is a file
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

    def ask(self, question: str) -> Dict[str, Any]:
        """Answers architectural or code questions using Graph-Augmented RAG."""
        if not self.is_indexed:
            self.scan(incremental=True)
        return self.rag.answer_query(question)

    def generate_and_run_tests(
        self,
        report: ImpactReport,
        output_dir: Optional[Path] = None,
        use_llm: bool = False,
    ) -> Tuple[TestSuiteExecution, Optional[Path]]:
        """
        Writes the contract test file (and, with use_llm, LLM-written behaviour
        tests) and runs them. Returns an empty execution and None when the
        target isn't Python.
        """
        _, test_path = self.test_generator.generate_tests_for_impact(report, output_dir=output_dir)
        if test_path is None:
            return TestSuiteExecution(total=0, passed=0, failed=0, skipped=0, duration_sec=0.0), None

        paths = [test_path]
        if use_llm:
            try:
                llm_path = self.test_generator.generate_llm_tests(report, output_dir=output_dir)
                if llm_path:
                    paths.append(llm_path)
            except LLMError as exc:
                self.console.print(f"[yellow][warn] LLM test generation skipped: {exc}[/]")
        return self.test_runner.run_tests(paths), test_path

    def run_full_diagnosis(
        self,
        target: str,
        auto_run_tests: bool = True,
        use_llm_tests: bool = False,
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
            self.scan(incremental=True)

        report = self.analyze_change(target)
        test_execution = None

        if auto_run_tests:
            test_execution, _ = self.generate_and_run_tests(report, use_llm=use_llm_tests)

        self.reporter.print_terminal_report(report, test_execution)
        return report, test_execution

    def analyze_diff(
        self,
        base_ref: Optional[str] = None,
        run_tests: bool = False,
        max_depth: int = 5,
        output_dir: Optional[Path] = None,
        changed_files: Optional[List[str]] = None,
        whole_files: bool = False,
    ) -> Tuple[ChangesetImpactReport, Optional[TestSuiteExecution]]:
        """
        Analyzes the aggregated multi-file blast radius across git changes:
        - If base_ref is provided: diffs against base_ref.
        - If base_ref is None: inspects uncommitted changes (working tree & staged).
        - If changed_files is provided explicitly: analyzes those files directly.
        Changes read from git are narrowed to the symbols whose lines changed,
        unless whole_files is set or changed_files is given.
        """
        if not self.is_indexed:
            self.scan(incremental=True)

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

        symbols_by_file = None
        if changed_files is None and not whole_files and self.repo_manager.is_git_repo():
            symbols_by_file = self._changed_symbols(base_ref, files_to_analyze, file_contents)

        report = self.impact_analyzer.analyze_changeset(
            changed_files=files_to_analyze,
            base_ref=base_ref,
            max_depth=max_depth,
            diff_stat=diff_stats.get("stat_text"),
            file_contents=file_contents,
            symbols_by_file=symbols_by_file,
        )

        test_execution = None
        if run_tests and (report.changed_files or report.suggested_tests):
            test_execution, _ = self.generate_and_run_tests_for_changeset(report, output_dir=output_dir)

        return report, test_execution

    def _changed_symbols(
        self, base_ref: Optional[str], files: List[str], contents: Dict[str, str]
    ) -> Dict[str, List[Symbol]]:
        """Per file, the symbols a git diff touched. Files missing from the result are whole-file changes."""
        diff_text, untracked = self.repo_manager.get_line_diff(base_ref)
        diffs = parse_unified_diff(diff_text)
        untracked_set = set(untracked)
        out: Dict[str, List[Symbol]] = {}
        for f in files:
            if f in untracked_set or f not in diffs or f not in contents:
                continue
            syms = changed_symbols(diffs[f], self.graph.symbols_by_file.get(f, []), contents[f].splitlines())
            if syms is not None:
                out[f] = syms
        return out

    def generate_and_run_tests_for_changeset(
        self,
        report: ChangesetImpactReport,
        output_dir: Optional[Path] = None,
    ) -> Tuple[TestSuiteExecution, Optional[Path]]:
        """Writes and runs contract tests for every changed Python file."""
        if not report.changed_files:
            empty_exec = TestSuiteExecution(total=0, passed=0, failed=0, skipped=0, duration_sec=0.0)
            return empty_exec, None

        # One contract file per changed Python file, run together.
        paths: List[Path] = []
        first: Optional[Path] = None
        for f, rep in report.per_file_reports.items():
            _, path = self.test_generator.generate_tests_for_impact(rep, output_dir=output_dir)
            if path:
                paths.append(path)
                first = first or path
        if not paths:
            return TestSuiteExecution(total=0, passed=0, failed=0, skipped=0, duration_sec=0.0), None
        return self.test_runner.run_tests(paths), first

    def generate_visual_graph(
        self,
        report: Union[ImpactReport, ChangesetImpactReport],
        height: int = 580,
    ) -> str:
        """Interactive HTML graph of a change and what it affects."""
        if not self.is_indexed:
            self.scan(incremental=True)
        return GraphVisualizer.generate_impact_graph_html(self.graph, report, height=height)

    def generate_architecture_graph(self, height: int = 650) -> str:
        """Interactive HTML graph of the whole repository."""
        if not self.is_indexed:
            self.scan(incremental=True)
        return GraphVisualizer.generate_architecture_graph_html(self.graph, height=height)

    def generate_pr_markdown(
        self,
        report: ChangesetImpactReport,
        test_execution: Optional[TestSuiteExecution] = None,
    ) -> str:
        """Pull request comment in Markdown."""
        return self.reporter.generate_pr_markdown(report, test_execution)
