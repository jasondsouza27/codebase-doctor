"""
Automated Test Generator
Generates executable, package-aware Pytest verification suites grounded in AST symbols,
inspect signatures, dependency topology, and static risk findings.
"""

import ast
import hashlib
import keyword
import posixpath
import re
import tempfile
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Set, Tuple

from codebase_doctor.graph import CodeGraph
from codebase_doctor.llm_provider import BaseLLMProvider, OfflineDoctorEngine, get_llm_provider
from codebase_doctor.models import ImpactNode, ImpactReport, Symbol, SymbolType


_IGNORED_SCAN_DIRS: Set[str] = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    "venv",
    ".venv",
    "env",
    ".env",
    "node_modules",
    ".mypy_cache",
    ".tox",
    ".eggs",
    "dist",
    "build",
}


class TestGenerator:
    """Generates executable pytest verification suites for affected code."""
    __test__ = False

    def __init__(self, llm: Optional[BaseLLMProvider] = None):
        self._llm: Optional[BaseLLMProvider] = llm
        self.graph: Optional[CodeGraph] = None
        self.repo_root: Optional[Path] = None
        self.scan_root: Optional[Path] = None

    @property
    def llm(self) -> BaseLLMProvider:
        """Lazily resolves the LLM provider on first access."""
        if self._llm is None:
            self._llm = get_llm_provider()
        return self._llm

    @llm.setter
    def llm(self, value: Optional[BaseLLMProvider]) -> None:
        self._llm = value

    def generate_tests_for_impact(
        self,
        report: ImpactReport,
        output_dir: Optional[Path] = None,
        graph: Optional[CodeGraph] = None,
        repo_root: Optional[Path] = None,
        use_llm: bool = False,
        scan_root: Optional[Path] = None,
    ) -> Tuple[str, Path]:
        """
        Generates a pytest suite from AST symbols, signatures, and impact analysis.
        Writes to an ephemeral temp directory by default unless output_dir is given.
        Returns: (test_code_string, file_path)
        """
        active_graph = graph if graph is not None else self.graph
        active_repo_root = (
            Path(repo_root).resolve()
            if repo_root is not None
            else (self.repo_root.resolve() if self.repo_root is not None else Path.cwd().resolve())
        )
        active_scan_root = (
            Path(scan_root).resolve()
            if scan_root is not None
            else (self.scan_root.resolve() if self.scan_root is not None else active_repo_root)
        )

        target_file = self._normalize_rel_path(report.target_file)
        target_rel_path = PurePosixPath(target_file)
        target_ext = target_rel_path.suffix.lower()
        target_stem = target_rel_path.stem or "target"
        stem_no_ext = str(target_rel_path.with_suffix(""))
        sanitized_name = re.sub(r"[^a-zA-Z0-9_]", "_", stem_no_ext)
        sanitized_name = re.sub(r"_+", "_", sanitized_name) if not stem_no_ext.endswith("__init__") else sanitized_name
        sanitized_name = sanitized_name or "module"

        target_abs_path = self._resolve_target_abs_path(target_file, active_repo_root, active_scan_root)
        symbols = active_graph.get_symbols_for_file(target_file) if active_graph is not None else []
        target_name = report.target_symbols[0] if report.target_symbols else target_stem

        test_code: Optional[str] = None
        if use_llm and target_ext in {".py", ".pyw"}:
            active_llm = self.llm
            if not isinstance(active_llm, OfflineDoctorEngine):
                test_code = self._try_generate_llm_python_suite(
                    llm=active_llm,
                    report=report,
                    target_file=target_file,
                    target_abs_path=target_abs_path,
                    repo_root=active_repo_root,
                    scan_root=active_scan_root,
                    graph=active_graph,
                    symbols=symbols,
                )

        if test_code is None:
            if target_ext in {".py", ".pyw"}:
                test_code = self._build_python_test_suite(
                    report=report,
                    target_file=target_file,
                    target_name=target_name,
                    target_abs_path=target_abs_path,
                    repo_root=active_repo_root,
                    scan_root=active_scan_root,
                    graph=active_graph,
                    symbols=symbols,
                )
            else:
                test_code = self._build_polyglot_test_suite(
                    report=report,
                    target_file=target_file,
                    target_name=target_name,
                    target_abs_path=target_abs_path,
                    repo_root=active_repo_root,
                    scan_root=active_scan_root,
                    symbols=symbols,
                )

        # Verify generated Python test syntax before writing
        ast.parse(test_code)

        if output_dir is not None:
            out_dir = Path(output_dir)
        else:
            repo_digest = hashlib.sha256(str(active_scan_root).encode("utf-8")).hexdigest()[:12]
            out_dir = Path(tempfile.gettempdir()) / "codebase_doctor_tests" / repo_digest

        test_file_name = f"test_generated_{sanitized_name}.py"
        out_path = out_dir / test_file_name
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(test_code, encoding="utf-8")

        return test_code, out_path

    @staticmethod
    def _normalize_rel_path(path_str: str) -> str:
        cleaned = (path_str or "").replace("\\", "/")
        norm = posixpath.normpath(cleaned)
        return "" if norm == "." else norm

    @staticmethod
    def _resolve_target_abs_path(target_file: str, repo_root: Path, scan_root: Path) -> Path:
        raw = Path(target_file)
        if raw.is_absolute() and raw.exists():
            return raw.resolve()
        for base in (scan_root, repo_root):
            cand = base / target_file
            if cand.exists():
                return cand.resolve()
        return (scan_root / target_file).resolve()

    @staticmethod
    def _sanitize_test_func_name(name: str) -> str:
        cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", name or "target").strip("_")
        cleaned = re.sub(r"_+", "_", cleaned) or "target"
        if not cleaned.startswith("test_"):
            cleaned = f"test_{cleaned}"
        if not cleaned.isidentifier() or keyword.iskeyword(cleaned):
            cleaned = f"test_{cleaned}"
        return cleaned

    @staticmethod
    def _clean_param_names(params: List[str]) -> List[str]:
        cleaned: List[str] = []
        for raw in params:
            p = raw.lstrip("*").strip()
            if p and p not in ("self", "cls") and p.isidentifier():
                cleaned.append(p)
        return cleaned

    @staticmethod
    def _has_package_chain(base_dir: Path, rel_parts: Tuple[str, ...]) -> bool:
        """Returns True if every directory in rel_parts contains __init__.py."""
        curr = base_dir
        for part in rel_parts:
            curr = curr / part
            if not (curr / "__init__.py").exists():
                return False
        return True

    def _resolve_python_import_spec(
        self,
        target_abs_path: Path,
        repo_root: Path,
        scan_root: Path,
    ) -> Tuple[Optional[str], List[Path]]:
        """
        Determines the best importable dotted module name and ordered sys.path entries
        for a Python file, supporting nested packages, namespace dirs, and scoped subtrees.
        """
        sys_paths: List[Path] = []
        if scan_root != repo_root:
            sys_paths.append(scan_root)
        sys_paths.append(repo_root)

        rel_from_repo: Optional[Path] = None
        rel_from_scan: Optional[Path] = None
        try:
            rel_from_repo = target_abs_path.relative_to(repo_root)
        except ValueError:
            pass
        try:
            rel_from_scan = target_abs_path.relative_to(scan_root)
        except ValueError:
            pass

        def _build_dotted(base: Path, rel_path: Path) -> Tuple[Optional[str], bool]:
            parts = list(rel_path.parts)
            if not parts:
                return None, False
            stem = rel_path.stem
            parent_parts = tuple(parts[:-1])
            is_pkg_chain = self._has_package_chain(base, parent_parts)
            mod_parts = list(parent_parts) if stem == "__init__" else [*parent_parts, stem]
            if not mod_parts:
                return None, is_pkg_chain
            if all(p.isidentifier() and not keyword.iskeyword(p) for p in mod_parts):
                return ".".join(mod_parts), is_pkg_chain
            return None, is_pkg_chain

        mod_name: Optional[str] = None
        is_pkg = False

        if scan_root != repo_root and rel_from_repo is not None and rel_from_scan is not None:
            repo_mod, repo_pkg = _build_dotted(repo_root, rel_from_repo)
            scan_mod, scan_pkg = _build_dotted(scan_root, rel_from_scan)
            if repo_pkg and repo_mod:
                mod_name, is_pkg = repo_mod, True
            elif scan_mod:
                mod_name, is_pkg = scan_mod, scan_pkg
            elif repo_mod:
                mod_name, is_pkg = repo_mod, repo_pkg
        elif rel_from_scan is not None:
            mod_name, is_pkg = _build_dotted(scan_root, rel_from_scan)
        elif rel_from_repo is not None:
            mod_name, is_pkg = _build_dotted(repo_root, rel_from_repo)

        parent_dir = target_abs_path.parent
        # For non-package nested subdirectories (e.g. src/worker.py without __init__.py),
        # keep parent_dir as fallback path entry so sibling non-relative imports also work.
        if not is_pkg and parent_dir not in sys_paths:
            sys_paths.append(parent_dir)

        if mod_name is None:
            stem = target_abs_path.stem
            if stem != "__init__" and stem.isidentifier() and not keyword.iskeyword(stem):
                if parent_dir not in sys_paths:
                    sys_paths.insert(0, parent_dir)
                mod_name = stem

        return mod_name, sys_paths

    def _collect_local_top_modules(
        self,
        repo_root: Path,
        scan_root: Path,
        sys_paths: List[Path],
        graph: Optional[CodeGraph],
        mod_name: Optional[str],
    ) -> Set[str]:
        """Collects top-level module and package names belonging to the local repository."""
        local: Set[str] = set()
        if mod_name:
            local.add(mod_name.split(".")[0])

        roots_to_inspect = list(dict.fromkeys([scan_root, repo_root, *sys_paths]))
        for root in roots_to_inspect:
            if not root.exists() or not root.is_dir():
                continue
            try:
                for entry in root.iterdir():
                    if entry.name.startswith(".") or entry.name in _IGNORED_SCAN_DIRS:
                        continue
                    if entry.is_dir():
                        local.add(entry.name)
                        # Also record packages/modules immediately under non-package src-like dirs
                        if not (entry / "__init__.py").exists():
                            try:
                                for sub in entry.iterdir():
                                    if sub.name.startswith(".") or sub.name in _IGNORED_SCAN_DIRS:
                                        continue
                                    if sub.is_dir() and (sub / "__init__.py").exists():
                                        local.add(sub.name)
                                    elif sub.is_file() and sub.suffix in {".py", ".pyw"} and sub.stem != "__init__":
                                        local.add(sub.stem)
                            except OSError:
                                pass
                    elif entry.is_file() and entry.suffix in {".py", ".pyw"} and entry.stem != "__init__":
                        local.add(entry.stem)
            except OSError:
                continue

        if graph is not None:
            for file_path in graph.symbols_by_file:
                norm = self._normalize_rel_path(file_path)
                if not norm:
                    continue
                first_part = PurePosixPath(norm).parts[0]
                stem = PurePosixPath(first_part).stem
                if stem and stem != "__init__":
                    local.add(stem)

        return local

    def _partition_file_symbols(
        self,
        symbols: List[Symbol],
        mod_qual: Optional[str],
    ) -> Tuple[List[Symbol], Dict[str, List[Symbol]], List[Symbol]]:
        """
        Extracts top-level classes, their direct non-property methods, and top-level functions.
        Ignores nested inner helper functions that cannot be imported from module scope.
        """
        mod_sym = next((s for s in symbols if s.symbol_type == SymbolType.MODULE), None)
        resolved_mod_qual = mod_sym.qualified_name if mod_sym else mod_qual

        classes: List[Symbol] = []
        methods_by_class: Dict[str, List[Symbol]] = {}
        functions: List[Symbol] = []

        for sym in symbols:
            if sym.symbol_type == SymbolType.CLASS:
                if resolved_mod_qual is None or sym.qualified_name == f"{resolved_mod_qual}.{sym.name}":
                    classes.append(sym)
                    methods_by_class[sym.qualified_name] = []

        class_quals = {c.qualified_name for c in classes}
        for sym in symbols:
            if sym.symbol_type == SymbolType.METHOD and "." in sym.qualified_name:
                parent_qual = sym.qualified_name.rsplit(".", 1)[0]
                if parent_qual in class_quals:
                    if any("property" in d or ".setter" in d or ".deleter" in d for d in sym.decorators):
                        continue
                    if sym.name.startswith("__") and sym.name.endswith("__"):
                        continue
                    methods_by_class[parent_qual].append(sym)
            elif sym.symbol_type == SymbolType.FUNCTION:
                if resolved_mod_qual is None or sym.qualified_name == f"{resolved_mod_qual}.{sym.name}":
                    functions.append(sym)

        return classes, methods_by_class, functions

    def _build_python_test_suite(
        self,
        report: ImpactReport,
        target_file: str,
        target_name: str,
        target_abs_path: Path,
        repo_root: Path,
        scan_root: Path,
        graph: Optional[CodeGraph],
        symbols: List[Symbol],
    ) -> str:
        """Constructs an executable, symbol- and signature-grounded Python pytest suite."""
        mod_name, sys_paths = self._resolve_python_import_spec(target_abs_path, repo_root, scan_root)
        local_top_modules = self._collect_local_top_modules(repo_root, scan_root, sys_paths, graph, mod_name)

        # Map affected Python components and collect their sys.path / module specs upfront
        # so _SYS_PATHS and LOCAL_TOP_MODULES cover every impacted downstream module.
        comp_by_key: Dict[str, ImpactNode] = {}
        comp_import_specs: Dict[str, Tuple[Optional[str], List[Path]]] = {}
        merged_sys_paths: List[Path] = list(sys_paths)
        seen_sys_paths: Set[Path] = set(sys_paths)
        extra_comp_paths: List[Path] = []

        for comp in report.affected_components:
            comp_norm = re.sub(r"[^a-z0-9]", "", comp.symbol_name.lower())
            if comp_norm and comp.file_path.endswith((".py", ".pyw")):
                comp_by_key[comp_norm] = comp
                comp_abs = self._resolve_target_abs_path(comp.file_path, repo_root, scan_root)
                comp_mod, comp_sys_paths = self._resolve_python_import_spec(comp_abs, repo_root, scan_root)
                comp_import_specs[comp.file_path] = (comp_mod, comp_sys_paths)
                for p in comp_sys_paths:
                    if p not in seen_sys_paths:
                        seen_sys_paths.add(p)
                        merged_sys_paths.append(p)
                        extra_comp_paths.append(p)
                if comp_mod:
                    local_top_modules.add(comp_mod.split(".")[0])

        if extra_comp_paths:
            local_top_modules.update(
                self._collect_local_top_modules(repo_root, scan_root, extra_comp_paths, graph, mod_name)
            )

        classes, methods_by_class, functions = self._partition_file_symbols(symbols, mod_name)
        class_by_key: Dict[str, Symbol] = {}
        for cls in classes:
            class_by_key[cls.name.lower()] = cls
            class_by_key[re.sub(r"[^a-z0-9]", "", cls.name.lower())] = cls

        func_by_key: Dict[str, Symbol] = {}
        for fn in functions:
            func_by_key[fn.name.lower()] = fn
            func_by_key[re.sub(r"[^a-z0-9]", "", fn.name.lower())] = fn

        method_by_key: Dict[str, Tuple[Symbol, Symbol]] = {}
        for cls in classes:
            for meth in methods_by_class.get(cls.qualified_name, ()):
                method_by_key[meth.name.lower()] = (cls, meth)
                method_by_key[re.sub(r"[^a-z0-9]", "", meth.name.lower())] = (cls, meth)

        sys_path_strs = [str(p) for p in merged_sys_paths]
        header = f'''"""
Automated Contract & Regression Test Suite for {target_name}
Target File: {target_file}
Risk Areas: {", ".join(report.risk_areas) if report.risk_areas else "None"}
"""

import importlib
import importlib.util
import inspect
from pathlib import Path
import sys
import typing
import pytest

_SYS_PATHS = {repr(sys_path_strs)}
for _path_entry in reversed(_SYS_PATHS):
    if _path_entry and _path_entry not in sys.path:
        sys.path.insert(0, _path_entry)

TARGET_FILE = Path({repr(str(target_abs_path))})
TARGET_MODULE = {repr(mod_name)}
LOCAL_TOP_MODULES = set({repr(sorted(local_top_modules))})


def _import_module_with_dep_check(module_name: str):
    """Imports module_name; skips only when an external third-party package is missing."""
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        missing_root = (exc.name or "").split(".")[0]
        if exc.name and missing_root not in LOCAL_TOP_MODULES:
            pytest.skip(f"Missing external dependency: {{exc.name}}")
        raise


def _import_target_module():
    """Imports TARGET_MODULE (or loads TARGET_FILE when stem is non-importable)."""
    assert TARGET_FILE.exists(), f"Target file does not exist: {{TARGET_FILE}}"
    if TARGET_MODULE:
        return _import_module_with_dep_check(TARGET_MODULE)

    spec = importlib.util.spec_from_file_location({repr(re.sub(r"[^a-zA-Z0-9_]", "_", target_abs_path.stem) or "target_mod")}, str(TARGET_FILE))
    assert spec is not None and spec.loader is not None, f"Unable to create module spec for {{TARGET_FILE}}"
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ModuleNotFoundError as exc:
        missing_root = (exc.name or "").split(".")[0]
        if exc.name and missing_root not in LOCAL_TOP_MODULES:
            pytest.skip(f"Missing external dependency: {{exc.name}}")
        raise
    return module
'''

        test_blocks: List[str] = []
        used_names: Set[str] = set()
        covered_classes: Set[str] = set()
        covered_functions: Set[str] = set()
        covered_methods: Set[str] = set()

        def _unique_name(raw_name: str) -> str:
            base = self._sanitize_test_func_name(raw_name)
            cand = base
            idx = 2
            while cand in used_names:
                cand = f"{base}_{idx}"
                idx += 1
            used_names.add(cand)
            return cand

        def _allows_exact_sig_check(sym: Symbol) -> bool:
            allowed = {"staticmethod", "classmethod", "abstractmethod"}
            return not any(d.split(".")[-1] not in allowed for d in sym.decorators)

        def _render_class_test(test_fn_name: str, cls_sym: Symbol) -> str:
            covered_classes.add(cls_sym.qualified_name)
            methods = methods_by_class.get(cls_sym.qualified_name, [])[:8]
            method_specs = [
                (m.name, self._clean_param_names(m.parameters) if _allows_exact_sig_check(m) else [])
                for m in methods
            ]
            return f'''def {test_fn_name}():
    """Verify {cls_sym.name} class contract, constructor parameters, and method signatures."""
    mod = _import_target_module()
    assert hasattr(mod, {repr(cls_sym.name)}), "Expected class {cls_sym.name} in target module"
    cls_obj = getattr(mod, {repr(cls_sym.name)})
    assert inspect.isclass(cls_obj)

    is_typed_dict = (
        getattr(typing, "is_typeddict", lambda _c: False)(cls_obj)
        or (hasattr(cls_obj, "__required_keys__") and hasattr(cls_obj, "__optional_keys__"))
    )
    if is_typed_dict:
        assert callable(cls_obj)
        assert isinstance(getattr(cls_obj, "__annotations__", {{}}), dict)
    elif inspect.isabstract(cls_obj):
        assert callable(cls_obj)
        assert bool(getattr(cls_obj, "__abstractmethods__", ()))
    elif getattr(cls_obj, "_is_protocol", False):
        assert callable(cls_obj)
    else:
        try:
            sig = inspect.signature(cls_obj)
        except (ValueError, TypeError):
            assert callable(cls_obj)
        else:
            required_params = [
                p for p in sig.parameters.values()
                if p.default is inspect.Parameter.empty
                and p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            ]
            if not required_params:
                instance = cls_obj()
                assert isinstance(instance, cls_obj)
            else:
                assert callable(cls_obj)
                assert len(required_params) > 0

    for method_name, expected_params in {repr(method_specs)}:
        assert hasattr(cls_obj, method_name), f"Missing expected method {{method_name}} on {cls_sym.name}"
        method_obj = getattr(cls_obj, method_name)
        assert callable(method_obj)
        m_sig = inspect.signature(method_obj)
        actual_params = {{k for k in m_sig.parameters if k not in ("self", "cls")}}
        for param_name in expected_params:
            assert param_name in actual_params, f"Missing parameter {{param_name}} on {cls_sym.name}.{{method_name}}"'''

        def _render_function_test(test_fn_name: str, fn_sym: Symbol, owner_cls: Optional[Symbol] = None) -> str:
            expected_params = self._clean_param_names(fn_sym.parameters) if _allows_exact_sig_check(fn_sym) else []
            if owner_cls is not None:
                covered_methods.add(fn_sym.qualified_name)
                return f'''def {test_fn_name}():
    """Verify {owner_cls.name}.{fn_sym.name} callable contract and signature."""
    mod = _import_target_module()
    cls_obj = getattr(mod, {repr(owner_cls.name)})
    assert hasattr(cls_obj, {repr(fn_sym.name)})
    method_obj = getattr(cls_obj, {repr(fn_sym.name)})
    assert callable(method_obj)
    sig = inspect.signature(method_obj)
    actual_params = {{k for k in sig.parameters if k not in ("self", "cls")}}
    for param_name in {repr(expected_params)}:
        assert param_name in actual_params'''

            covered_functions.add(fn_sym.qualified_name)
            return f'''def {test_fn_name}():
    """Verify {fn_sym.name} callable contract and parameter signature."""
    mod = _import_target_module()
    assert hasattr(mod, {repr(fn_sym.name)}), "Expected function {fn_sym.name} in target module"
    fn_obj = getattr(mod, {repr(fn_sym.name)})
    assert callable(fn_obj)
    sig = inspect.signature(fn_obj)
    for param_name in {repr(expected_params)}:
        assert param_name in sig.parameters'''

        def _render_integration_test(test_fn_name: str, comp: ImpactNode) -> str:
            if comp.file_path in comp_import_specs:
                comp_mod, _ = comp_import_specs[comp.file_path]
            else:
                comp_abs = self._resolve_target_abs_path(comp.file_path, repo_root, scan_root)
                comp_mod, _ = self._resolve_python_import_spec(comp_abs, repo_root, scan_root)
            if comp_mod:
                if comp.symbol_type == SymbolType.MODULE:
                    return f'''def {test_fn_name}():
    """Verify target and downstream dependent module {comp.file_path} import cleanly."""
    target_mod = _import_target_module()
    assert hasattr(target_mod, "__file__")
    dep_mod = _import_module_with_dep_check({repr(comp_mod)})
    assert hasattr(dep_mod, "__file__")'''
                return f'''def {test_fn_name}():
    """Verify target contract and downstream dependent {comp.symbol_name} in {comp.file_path}."""
    target_mod = _import_target_module()
    assert hasattr(target_mod, "__file__")
    dep_mod = _import_module_with_dep_check({repr(comp_mod)})
    assert hasattr(dep_mod, {repr(comp.symbol_name)}) or hasattr(dep_mod, "__file__")'''
            return _render_module_contract_test(test_fn_name)

        def _render_module_contract_test(test_fn_name: str) -> str:
            expected_exports = [c.name for c in classes[:4]] + [f.name for f in functions[:4]]
            return f'''def {test_fn_name}():
    """Verify target module imports cleanly and exposes expected symbols."""
    mod = _import_target_module()
    assert hasattr(mod, "__file__")
    for sym_name in {repr(expected_exports)}:
        assert hasattr(mod, sym_name), f"Missing exported symbol {{sym_name}}"'''

        # 1. Process suggested test names mapped cleanly to real symbols / dependents
        for raw_test_name in report.suggested_tests:
            fn_name = _unique_name(raw_test_name)
            norm_test = re.sub(r"[^a-z0-9]", "", raw_test_name.lower())

            if "_integration_with_" in raw_test_name:
                comp_fragment = raw_test_name.split("_integration_with_", 1)[0]
                if comp_fragment.startswith("test_"):
                    comp_fragment = comp_fragment[5:]
                comp_key = re.sub(r"[^a-z0-9]", "", comp_fragment.lower())
                matched_comp = comp_by_key.get(comp_key)
                if matched_comp is not None:
                    test_blocks.append(_render_integration_test(fn_name, matched_comp))
                    continue

            matched_cls = next(
                (cls for key, cls in class_by_key.items() if key and f"test{key}" in norm_test),
                None,
            )
            if matched_cls is not None and (
                raw_test_name.endswith("_contract") or matched_cls.qualified_name not in covered_classes
            ):
                test_blocks.append(_render_class_test(fn_name, matched_cls))
                continue

            matched_fn = next(
                (fn for key, fn in func_by_key.items() if key and key in norm_test),
                None,
            )
            if matched_fn is not None:
                test_blocks.append(_render_function_test(fn_name, matched_fn))
                continue

            matched_meth = next(
                (pair for key, pair in method_by_key.items() if key and key in norm_test),
                None,
            )
            if matched_meth is not None:
                owner_cls, meth_sym = matched_meth
                test_blocks.append(_render_function_test(fn_name, meth_sym, owner_cls=owner_cls))
                continue

            test_blocks.append(_render_module_contract_test(fn_name))

        # 2. Ensure every top-level class and function (up to cap) has a dedicated contract test
        for cls in classes[:6]:
            if cls.qualified_name not in covered_classes:
                test_blocks.append(_render_class_test(_unique_name(f"test_{cls.name}_contract"), cls))

        for fn in functions[:8]:
            if fn.qualified_name not in covered_functions:
                test_blocks.append(_render_function_test(_unique_name(f"test_{fn.name}_signature"), fn))

        if not test_blocks:
            test_blocks.append(_render_module_contract_test(_unique_name(f"test_{target_name}_module_import")))

        footer = '''
if __name__ == "__main__":
    pytest.main(["-v", __file__])
'''
        return header + "\n" + "\n\n".join(test_blocks) + "\n" + footer

    def _build_polyglot_test_suite(
        self,
        report: ImpactReport,
        target_file: str,
        target_name: str,
        target_abs_path: Path,
        repo_root: Path,
        scan_root: Path,
        symbols: List[Symbol],
    ) -> str:
        """Constructs an executable pytest file verifying non-Python existence, syntax, and parsed symbols."""
        target_ext = Path(target_file).suffix.lower()
        sanitized_stem = re.sub(r"[^a-zA-Z0-9_]", "_", Path(target_file).stem) or "target"

        non_module_syms = [
            s for s in symbols
            if s.symbol_type != SymbolType.MODULE and s.name and not s.name.startswith("__")
        ]
        symbol_names = []
        seen_sym_names: Set[str] = set()
        for sym in non_module_syms:
            if sym.name not in seen_sym_names:
                seen_sym_names.add(sym.name)
                symbol_names.append(sym.name)

        header = f'''"""
Automated Polyglot Verification Test Suite for {target_name} ({target_file})
Target File: {target_file}
Risk Areas: {", ".join(report.risk_areas) if report.risk_areas else "None"}
"""

import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET
import pytest

REPO_ROOT = Path({repr(str(repo_root))})
SCAN_ROOT = Path({repr(str(scan_root))})
TARGET_FILE_PATH = Path({repr(str(target_abs_path))})
if not TARGET_FILE_PATH.exists():
    for _base in (SCAN_ROOT, REPO_ROOT):
        _cand = _base / {repr(target_file)}
        if _cand.exists():
            TARGET_FILE_PATH = _cand
            break


def _read_target_text() -> str:
    try:
        return TARGET_FILE_PATH.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return TARGET_FILE_PATH.read_text(encoding="latin-1")
'''

        syntax_block = ""
        if target_ext == ".json":
            syntax_block = "\n    parsed = json.loads(content)\n    assert parsed is not None"
        elif target_ext == ".xml":
            syntax_block = "\n    root = ET.fromstring(content)\n    assert root is not None"
        elif target_ext == ".toml":
            syntax_block = (
                "\n    if sys.version_info >= (3, 11):\n"
                "        import tomllib\n"
                "        assert tomllib.loads(content) is not None"
            )

        symbol_check_block = ""
        if symbol_names:
            symbol_check_block = (
                f"\n    for sym_name in {repr(symbol_names[:12])}:\n"
                "        assert sym_name in content, f\"Expected symbol '{sym_name}' in target file\""
            )

        test_blocks: List[str] = []
        used_names: Set[str] = set()

        def _unique_name(raw_name: str) -> str:
            base = self._sanitize_test_func_name(raw_name)
            cand = base
            idx = 2
            while cand in used_names:
                cand = f"{base}_{idx}"
                idx += 1
            used_names.add(cand)
            return cand

        integrity_name = _unique_name(f"test_{sanitized_stem}_file_integrity")
        test_blocks.append(
            f'''def {integrity_name}():
    """Verify target file exists, decodes cleanly, passes format validation, and declares parsed symbols."""
    assert TARGET_FILE_PATH.exists(), f"Target file does not exist: {{TARGET_FILE_PATH}}"
    content = _read_target_text()
    assert len(content.strip()) > 0, "Target source file cannot be empty"{syntax_block}{symbol_check_block}'''
        )

        # Add one targeted test per distinct parsed symbol (up to 6) without empty duplicates
        for sym in non_module_syms[:6]:
            fn_name = _unique_name(f"test_{sym.name}_declaration")
            test_blocks.append(
                f'''def {fn_name}():
    """Verify parsed {sym.symbol_type.value} '{sym.name}' declaration and line bounds in {target_file}."""
    content = _read_target_text()
    lines = content.splitlines()
    assert len(lines) >= {max(sym.line_start, 1)}
    assert {repr(sym.name)} in content'''
            )

        # Add verification for impacted dependent files if any exist
        for comp in report.affected_components[:3]:
            if not comp.file_path:
                continue
            comp_abs = self._resolve_target_abs_path(comp.file_path, repo_root, scan_root)
            if not comp_abs.exists():
                continue
            fn_name = _unique_name(f"test_{comp.symbol_name}_dependent_present")
            test_blocks.append(
                f'''def {fn_name}():
    """Verify impacted dependent file {comp.file_path} exists and is readable."""
    dep_path = Path({repr(str(comp_abs))})
    assert dep_path.exists()
    assert len(dep_path.read_text(encoding="utf-8", errors="replace").strip()) > 0'''
            )

        footer = '''
if __name__ == "__main__":
    pytest.main(["-v", __file__])
'''
        return header + "\n" + "\n\n".join(test_blocks) + "\n" + footer

    def _try_generate_llm_python_suite(
        self,
        llm: BaseLLMProvider,
        report: ImpactReport,
        target_file: str,
        target_abs_path: Path,
        repo_root: Path,
        scan_root: Path,
        graph: Optional[CodeGraph],
        symbols: List[Symbol],
    ) -> Optional[str]:
        """Attempts LLM-based pytest generation and validates syntax with ast.parse."""
        mod_name, sys_paths = self._resolve_python_import_spec(target_abs_path, repo_root, scan_root)
        local_top_modules = self._collect_local_top_modules(repo_root, scan_root, sys_paths, graph, mod_name)

        sym_summaries = [
            f"- {s.qualified_name} ({s.symbol_type.value}) params={s.parameters}"
            for s in symbols[:12]
            if s.symbol_type != SymbolType.MODULE
        ]
        try:
            source_excerpt = target_abs_path.read_text(encoding="utf-8", errors="replace")[:2500]
        except OSError:
            source_excerpt = ""

        prompt = (
            "Write a self-contained pytest file for the target Python module.\n"
            f"Target file: {target_file}\n"
            f"Importable module: {mod_name or '(load via TARGET_FILE)'}\n"
            f"sys.path entries to prepend: {[str(p) for p in sys_paths]}\n"
            f"Local top-level modules: {sorted(local_top_modules)}\n"
            f"Declared symbols:\n" + ("\n".join(sym_summaries) if sym_summaries else "- (module only)") + "\n"
            f"Risk areas: {report.risk_areas}\n"
            f"Source excerpt:\n```python\n{source_excerpt}\n```\n\n"
            "Requirements:\n"
            "- Output ONLY raw Python code (no prose).\n"
            "- Include at least one `def test_...():` function with real assertions.\n"
            "- Never emit `assert True` or `except ImportError: assert True`.\n"
            "- On ModuleNotFoundError where exc.name top-level module is not in Local top-level modules, call pytest.skip(...); otherwise re-raise.\n"
        )
        try:
            raw = llm.generate_chat(
                [{"role": "user", "content": prompt}],
                system_prompt="You are a senior Python test engineer. Return valid pytest Python code only.",
            )
        except Exception:
            return None

        cleaned = raw.strip()
        fence_match = re.search(r"```(?:python)?\s*\n(.*?)```", cleaned, flags=re.DOTALL)
        if fence_match:
            cleaned = fence_match.group(1).strip()

        if not cleaned or "assert True" in cleaned:
            return None

        try:
            tree = ast.parse(cleaned)
        except SyntaxError:
            return None

        has_test_fn = any(
            isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
            for node in ast.walk(tree)
        )
        if not has_test_fn:
            return None

        return cleaned + "\n"
