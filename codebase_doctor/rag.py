"""
Graph-Augmented Retrieval (Graph-RAG) Engine
Combines repository structure, README context, lexical/identifier symbol scoring,
graph topology (callers, callees, PageRank, cycles), and static risks for multi-turn Q&A.
"""

import posixpath
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from codebase_doctor.graph import CodeGraph
from codebase_doctor.llm_provider import (
    BaseLLMProvider,
    LLMProviderError,
    OfflineDoctorEngine,
    classify_query_intent,
    get_llm_provider,
)
from codebase_doctor.models import RiskItem, RiskSeverity, Symbol, SymbolType
from codebase_doctor.repo_manager import RepoManager
from codebase_doctor.risk_analyzer import RiskAnalyzer

_IDENT_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|$|\d)|[A-Z]?[a-z]+|[A-Z]+|\d+")
_FILENAME_RE = re.compile(
    r"(?:^|[\s`'\"(])([\w./\\-]*\.(?:py|pyw|js|jsx|ts|tsx|mjs|cjs|vue|svelte|java|kt|scala|"
    r"go|rs|c|cc|cpp|cxx|h|hpp|hxx|ino|sql|rb|php|cs|sh|bash|ps1|yaml|yml|json|toml|xml|ini|cfg|md))\b",
    re.IGNORECASE,
)

_CONFIG_EXTENSIONS: Set[str] = {".yaml", ".yml", ".json", ".toml", ".ini", ".cfg", ".xml", ".env"}
_CONFIG_QUERY_TERMS: Set[str] = {
    "config",
    "yaml",
    "yml",
    "json",
    "toml",
    "docker",
    "dockerfile",
    "makefile",
    "env",
    "ini",
    "settings",
    "readthedocs",
}
_SEVERITY_ORDER: Dict[str, int] = {
    RiskSeverity.CRITICAL.value: 0,
    RiskSeverity.HIGH.value: 1,
    RiskSeverity.MEDIUM.value: 2,
    RiskSeverity.LOW.value: 3,
}


class GraphRAG:
    """Answers architectural and code queries by fusing repo metadata, AST symbols, and graph topology."""

    STOPWORDS: Set[str] = {
        "a", "an", "and", "about", "all", "any", "are", "as", "at", "be", "break", "breaks", "broken",
        "bug", "bugs", "by", "can", "change", "changes", "changing", "class", "code", "codebase",
        "could", "critical", "depend", "depends", "do", "does", "else", "entire", "explain", "file",
        "files", "flow", "for", "from", "function", "functions", "general", "happens", "have", "high",
        "highest", "how", "i", "if", "impact", "impacted", "in", "into", "is", "it", "its", "known",
        "low", "main", "major", "me", "medium", "method", "methods", "minor", "modifies", "modify",
        "modifying", "module", "modules", "my", "of", "on", "or", "our", "overall", "overview",
        "potential", "project", "repo", "repository", "risk", "risks", "security", "service",
        "severe", "severity", "show", "structure", "structured", "summarize", "summary", "tell",
        "that", "the", "this", "to", "top", "used", "using", "vulnerabilities", "vulnerability",
        "we", "what", "when", "where", "which", "who", "whole", "why", "with", "work", "working",
        "works", "would",
    }

    def __init__(
        self,
        graph: CodeGraph,
        llm: Optional[BaseLLMProvider] = None,
        repo_manager: Optional[RepoManager] = None,
        risks_by_file: Optional[Dict[str, List[RiskItem]]] = None,
    ):
        self.graph = graph
        self.llm = llm or get_llm_provider()
        self.repo_manager = repo_manager
        self._has_explicit_risk_cache = risks_by_file is not None
        self.risks_by_file: Dict[str, List[RiskItem]] = self._normalize_risk_map(risks_by_file or {})
        self._repo_context_cache: Optional[str] = None
        self._repo_context_signature: Optional[Tuple[Any, ...]] = None

    @staticmethod
    def _normalize_path(path_value: str) -> str:
        cleaned = (path_value or "").replace("\\", "/")
        norm = posixpath.normpath(cleaned)
        return "" if norm == "." else norm

    @classmethod
    def _normalize_risk_map(cls, raw_map: Dict[str, List[RiskItem]]) -> Dict[str, List[RiskItem]]:
        normalized: Dict[str, List[RiskItem]] = {}
        for path_key, items in raw_map.items():
            normalized[cls._normalize_path(path_key)] = list(items)
        return normalized

    def invalidate_cache(self) -> None:
        """Clears cached repository overview context."""
        self._repo_context_cache = None
        self._repo_context_signature = None

    def _current_cache_signature(self) -> Tuple[Any, ...]:
        stats = self.graph.get_stats()
        repo_id = id(self.repo_manager) if self.repo_manager is not None else None
        scan_root = str(getattr(self.repo_manager, "scan_root", "")) if self.repo_manager is not None else ""
        focus_file = getattr(self.repo_manager, "focus_file", None) if self.repo_manager is not None else None
        risk_count = sum(len(v) for v in self.risks_by_file.values())
        return (
            id(self.graph),
            stats.get("total_nodes", 0),
            stats.get("total_edges", 0),
            stats.get("total_files", 0),
            stats.get("total_file_dependencies", 0),
            stats.get("circular_dependencies_count", 0),
            tuple(sorted(self.graph.symbols_by_file.keys())),
            repo_id,
            scan_root,
            focus_file,
            risk_count,
        )

    @classmethod
    def _tokenize_identifier(cls, text: str) -> List[str]:
        """Splits snake_case, kebab-case, dotted paths, and camelCase/PascalCase identifiers."""
        tokens: List[str] = []
        for chunk in re.split(r"[^A-Za-z0-9]+", text or ""):
            if not chunk:
                continue
            parts = _IDENT_SPLIT_RE.findall(chunk)
            if parts:
                tokens.extend(p.lower() for p in parts)
            else:
                tokens.append(chunk.lower())
        return tokens

    @classmethod
    def _extract_query_tokens(cls, text: str) -> List[str]:
        raw_tokens = cls._tokenize_identifier(text)
        return [tok for tok in raw_tokens if len(tok) >= 2 and tok not in cls.STOPWORDS]

    @staticmethod
    def _is_config_or_generic_symbol(sym: Symbol) -> bool:
        lang = (getattr(sym, "language", "") or "").lower()
        file_lower = (sym.file_path or "").lower()
        if lang in ("config", "generic"):
            return True
        if sym.symbol_type == SymbolType.ENDPOINT and Path(file_lower).suffix in _CONFIG_EXTENSIONS:
            return True
        return Path(file_lower).suffix in _CONFIG_EXTENSIONS

    @staticmethod
    def _is_test_symbol(sym: Symbol) -> bool:
        file_lower = (sym.file_path or "").replace("\\", "/").lower()
        base = posixpath.basename(file_lower)
        return (
            sym.symbol_type == SymbolType.TEST
            or sym.name.lower().startswith("test_")
            or base.startswith("test_")
            or base.endswith(("_test.py", ".test.js", ".test.ts", ".test.tsx", ".spec.js", ".spec.ts"))
            or "/tests/" in f"/{file_lower}/"
            or "/test/" in f"/{file_lower}/"
            or "/__tests__/" in f"/{file_lower}/"
        )

    def _build_repo_context(self) -> str:
        """Builds and caches repository overview metadata, directory summary, central symbols, and README."""
        signature = self._current_cache_signature()
        if self._repo_context_cache is not None and self._repo_context_signature == signature:
            return self._repo_context_cache

        stats = self.graph.get_stats()
        languages = dict(stats.get("languages") or {})
        if not languages and self.repo_manager is not None:
            languages = self.repo_manager.get_languages()

        if self.repo_manager is not None:
            repo_label = (
                self.repo_manager.remote_url
                or self.repo_manager.root_path.name
                or str(self.repo_manager.root_path)
            )
            dir_summary = self.repo_manager.get_directory_summary(max_entries=80)
            readme_excerpt = self.repo_manager.get_readme_content(max_chars=1500)
            scope_subpath = self.repo_manager.scope_subpath
            focus_file = self.repo_manager.focus_file
            branch = self.repo_manager.branch
        else:
            repo_label = "Indexed Codebase"
            files_list = sorted(self.graph.symbols_by_file.keys())
            if not files_list:
                dir_summary = "(empty)"
            elif len(files_list) <= 80:
                dir_summary = "\n".join(files_list)
            else:
                dir_summary = "\n".join(files_list[:80] + [f"... ({len(files_list) - 80} more entries)"])
            readme_excerpt = None
            scope_subpath = None
            focus_file = None
            branch = None

        lang_summary = (
            ", ".join(f"{lang} ({count})" for lang, count in sorted(languages.items(), key=lambda x: x[1], reverse=True))
            if languages
            else "Unknown"
        )

        # Prioritize real code symbols ahead of config keys in central symbol summary
        ranked_symbols = self.graph.get_top_symbols(limit=24, exclude_tests=True)
        code_ranked = [(s, sc) for s, sc in ranked_symbols if not self._is_config_or_generic_symbol(s)]
        fallback_ranked = [(s, sc) for s, sc in ranked_symbols if self._is_config_or_generic_symbol(s)]
        ordered_top = (code_ranked if code_ranked else fallback_ranked)[:8]

        cycles = self.graph.detect_circular_dependencies()
        cycle_summary = (
            "; ".join(" -> ".join(c + [c[0]]) for c in cycles[:5])
            if cycles
            else "None"
        )

        lines: List[str] = [
            "=== Repository Overview ===",
            f"Repository: {repo_label}",
        ]
        if branch:
            lines.append(f"Branch: {branch}")
        if scope_subpath:
            lines.append(f"Scope: {scope_subpath}")
        if focus_file:
            lines.append(f"Focus File: {focus_file}")
        lines.extend(
            [
                (
                    f"Stats: {stats.get('total_files', 0)} files, "
                    f"{stats.get('total_nodes', 0)} defined symbols, "
                    f"{stats.get('total_edges', 0)} edges, "
                    f"{stats.get('circular_dependencies_count', 0)} circular cycles"
                ),
                f"Languages: {lang_summary}",
                f"Circular Dependencies: {cycle_summary}",
            ]
        )

        if ordered_top:
            lines.append("Top Central Symbols:")
            for sym, score in ordered_top:
                lines.append(
                    f"- {sym.qualified_name} ({sym.symbol_type.value}, {sym.language}) in {sym.file_path} [score={score:.4f}]"
                )

        lines.append("Directory Layout:")
        lines.append(dir_summary)

        if readme_excerpt:
            lines.append("README Excerpt:")
            lines.append(readme_excerpt.strip())

        overview_block = "\n".join(lines)
        self._repo_context_cache = overview_block
        self._repo_context_signature = signature
        return overview_block

    def _get_risks_for_file(self, file_path: str) -> List[RiskItem]:
        norm_path = self._normalize_path(file_path)
        if norm_path in self.risks_by_file:
            return self.risks_by_file[norm_path]
        # Never cross distinct directory prefixes via basename fallback
        if "/" in norm_path:
            return []

        target_name = norm_path
        matching_risk_keys = [
            key for key in self.risks_by_file if posixpath.basename(key) == target_name
        ]
        if len(matching_risk_keys) != 1:
            return []

        matching_graph_files = [
            f
            for f in self.graph.symbols_by_file
            if posixpath.basename(self._normalize_path(f)) == target_name
        ]
        if len(matching_graph_files) > 1:
            return []

        return self.risks_by_file[matching_risk_keys[0]]

    def _collect_risks_for_context(
        self,
        retrieved_files: List[str],
        intent: str,
        is_targeted: bool = True,
    ) -> List[RiskItem]:
        """Collects relevant static risks from cache, or computes on retrieved files if cache wasn't supplied."""
        collected: List[RiskItem] = []
        seen: Set[Tuple[str, Optional[int], str]] = set()

        def _append_items(items: List[RiskItem]) -> None:
            for item in items:
                sig = (self._normalize_path(item.file_path), item.line_number, item.title)
                if sig not in seen:
                    seen.add(sig)
                    collected.append(item)

        for fpath in retrieved_files:
            _append_items(self._get_risks_for_file(fpath))

        if intent == "risk":
            if not is_targeted and self.risks_by_file:
                for items in self.risks_by_file.values():
                    _append_items(items)
            elif not self._has_explicit_risk_cache and not self.risks_by_file:
                analyzer = RiskAnalyzer()
                for fpath in retrieved_files[:6]:
                    code = None
                    if self.repo_manager is not None:
                        try:
                            code = self.repo_manager.read_file(fpath)
                        except Exception:
                            code = None
                    if code is None:
                        syms = self.graph.get_symbols_for_file(fpath)
                        mod_sym = next((s for s in syms if s.symbol_type == SymbolType.MODULE and s.source_code), None)
                        code = mod_sym.source_code if mod_sym else "\n".join(s.source_code for s in syms if s.source_code)
                    if code:
                        _append_items(analyzer.analyze_file(fpath, code))

        collected.sort(key=lambda r: (_SEVERITY_ORDER.get(r.severity.value, 9), r.file_path, r.line_number or 0))
        return collected[:12]

    def _select_overview_symbols(self, max_symbols: int = 6) -> List[Symbol]:
        """Selects diverse, non-config central code symbols for repository overview queries."""
        ranked = self.graph.get_top_symbols(limit=40, exclude_tests=True)
        candidates: List[Symbol] = [sym for sym, _ in ranked]

        if not candidates:
            candidates = [
                sym
                for sym in self.graph.symbols_by_name.values()
                if not self._is_test_symbol(sym)
            ]

        code_candidates = [sym for sym in candidates if not self._is_config_or_generic_symbol(sym)]
        if code_candidates:
            candidates = code_candidates

        focus_norm = (
            self._normalize_path(self.repo_manager.focus_file).lower()
            if self.repo_manager and self.repo_manager.focus_file
            else ""
        )

        # Count non-module symbols per file so files with only a MODULE symbol still surface cleanly
        files_with_subsymbols: Set[str] = {
            self._normalize_path(s.file_path)
            for s in candidates
            if s.symbol_type != SymbolType.MODULE
        }

        def _sort_key(sym: Symbol) -> Tuple[int, int, int, int]:
            is_focus = 0 if (focus_norm and self._normalize_path(sym.file_path).lower() == focus_norm) else 1
            is_cfg = 1 if self._is_config_or_generic_symbol(sym) else 0
            norm_file = self._normalize_path(sym.file_path)
            if sym.symbol_type == SymbolType.MODULE and norm_file in files_with_subsymbols:
                is_module_deprio = 1
            else:
                is_module_deprio = 0
            type_rank = 0 if sym.symbol_type in (SymbolType.FUNCTION, SymbolType.METHOD, SymbolType.CLASS, SymbolType.STRUCT, SymbolType.INTERFACE) else 1
            return (is_focus, is_cfg, is_module_deprio, type_rank)

        ordered = sorted(candidates, key=_sort_key)
        return self._apply_diversity_cap(ordered, max_symbols=max_symbols, max_per_file=2)

    @classmethod
    def _apply_diversity_cap(
        cls,
        symbols: List[Symbol],
        max_symbols: int = 6,
        max_per_file: int = 2,
    ) -> List[Symbol]:
        """Caps per-file symbol hits so multiple modules appear while preserving top priority."""
        selected: List[Symbol] = []
        counts_by_file: Dict[str, int] = {}
        seen_qual: Set[str] = set()

        for sym in symbols:
            if sym.qualified_name in seen_qual:
                continue
            norm_file = cls._normalize_path(sym.file_path)
            if counts_by_file.get(norm_file, 0) >= max_per_file:
                continue
            selected.append(sym)
            seen_qual.add(sym.qualified_name)
            counts_by_file[norm_file] = counts_by_file.get(norm_file, 0) + 1
            if len(selected) >= max_symbols:
                break

        # If strict cap left slots unused and candidates remain, top up gently
        if len(selected) < max_symbols:
            for sym in symbols:
                if sym.qualified_name in seen_qual:
                    continue
                selected.append(sym)
                seen_qual.add(sym.qualified_name)
                if len(selected) >= max_symbols:
                    break

        return selected

    @staticmethod
    def _token_stem_matches(q_tok: str, cand_tokens: Set[str]) -> bool:
        """Checks stem/prefix similarity (e.g. 'authentication' <-> 'authenticate'/'auth')."""
        for c_tok in cand_tokens:
            if q_tok == c_tok:
                return True
            min_len = min(len(q_tok), len(c_tok))
            if min_len >= 4 and (c_tok.startswith(q_tok) or q_tok.startswith(c_tok)):
                return True
            if min_len >= 6 and q_tok[:6] == c_tok[:6]:
                return True
        return False

    def _find_relevant_symbols(
        self,
        query: str,
        intent: str = "targeted",
        max_symbols: int = 6,
    ) -> Tuple[List[Symbol], float]:
        """
        Matches symbols against query using filenames, focus_file, camelCase/PascalCase/snake_case
        tokens, docstrings, bounded source_code, and PageRank tie-breaking.
        Returns (selected_symbols, top_lexical_score).
        """
        if intent == "overview":
            return self._select_overview_symbols(max_symbols=max_symbols), 0.0

        query_lower = (query or "").lower()
        query_filenames = [m.group(1).replace("\\", "/").lower() for m in _FILENAME_RE.finditer(query or "")]
        bare_file_stems = [
            posixpath.basename(fn).rsplit(".", 1)[0]
            for fn in query_filenames
            if "/" not in fn
        ]
        # Strip explicit directory-qualified filenames and file suffixes so ".py" or "v2/routes.py"
        # doesn't match unrelated files via extension or shared basename tokens
        token_source = query or ""
        for fn in query_filenames:
            if "/" in fn:
                token_source = re.sub(re.escape(fn), " ", token_source, flags=re.IGNORECASE)
            else:
                suffix = Path(fn).suffix
                if suffix:
                    token_source = re.sub(re.escape(suffix) + r"\b", "", token_source, flags=re.IGNORECASE)
        query_tokens = self._extract_query_tokens(token_source)
        raw_query_words = {tok for tok in self._tokenize_identifier(token_source)}
        wants_config = _query_requests_config(query_lower, query_filenames)
        wants_tests = "test" in raw_query_words or "tests" in raw_query_words

        focus_norm = (
            self._normalize_path(self.repo_manager.focus_file).lower()
            if self.repo_manager and self.repo_manager.focus_file
            else ""
        )
        pagerank = self.graph.compute_pagerank()

        scored: List[Tuple[Symbol, float]] = []
        for sym in self.graph.symbols_by_name.values():
            lexical_score = 0.0
            sym_name_lower = sym.name.lower()
            sym_qual_lower = sym.qualified_name.lower()
            sym_file_lower = self._normalize_path(sym.file_path).lower()
            sym_base_lower = posixpath.basename(sym_file_lower)
            sym_file_stem_path = sym_file_lower.rsplit(".", 1)[0] if "." in sym_base_lower else sym_file_lower

            # 1. Explicit filename / path match (preserve directory specificity when "/" is given)
            for fn in query_filenames:
                if "/" in fn:
                    if sym_file_lower == fn or sym_file_lower.endswith(f"/{fn}"):
                        lexical_score += 40.0
                else:
                    if sym_file_lower == fn or sym_base_lower == fn:
                        lexical_score += 40.0
                    elif fn in sym_file_lower:
                        lexical_score += 25.0

            for stem in bare_file_stems:
                if stem and (stem == sym_name_lower or stem in sym_qual_lower.split(".")):
                    lexical_score += 20.0

            # 2. Focus file boost (from /blob/... URLs)
            if focus_norm and (sym_file_lower == focus_norm or sym_file_lower.endswith(f"/{focus_norm}")):
                lexical_score += 15.0 if not query_filenames else 5.0

            # 3. Exact symbol / qualified name match
            if len(sym_name_lower) >= 3 and sym_name_lower not in self.STOPWORDS:
                if re.search(rf"(?<![A-Za-z0-9_]){re.escape(sym_name_lower)}(?![A-Za-z0-9_])", query_lower):
                    lexical_score += 28.0
            if len(sym_qual_lower) >= 3 and sym_qual_lower in query_lower:
                lexical_score += 32.0

            # 4. camelCase / PascalCase / snake_case token matching
            name_tokens = set(self._tokenize_identifier(sym.name))
            qual_tokens = set(self._tokenize_identifier(sym.qualified_name))
            path_tokens = set(self._tokenize_identifier(sym_file_stem_path))
            doc_tokens = set(self._tokenize_identifier(sym.docstring or ""))
            src_tokens = set(self._tokenize_identifier((sym.source_code or "")[:2000]))

            src_hits = 0
            for tok in query_tokens:
                if tok in name_tokens:
                    lexical_score += 12.0
                elif self._token_stem_matches(tok, name_tokens):
                    lexical_score += 7.0
                elif tok in qual_tokens or tok in path_tokens:
                    lexical_score += 6.0
                elif self._token_stem_matches(tok, qual_tokens | path_tokens):
                    lexical_score += 4.0

                if tok in doc_tokens or self._token_stem_matches(tok, doc_tokens):
                    lexical_score += 4.0

                if src_hits < 5 and tok in src_tokens:
                    lexical_score += 2.0
                    src_hits += 1

            if lexical_score <= 0.0:
                continue

            total_score = lexical_score

            # 5. Query type hints and symbol granularity
            if ("function" in raw_query_words or "method" in raw_query_words) and sym.symbol_type in (
                SymbolType.FUNCTION,
                SymbolType.METHOD,
            ):
                total_score += 4.0
            elif ("class" in raw_query_words or "struct" in raw_query_words or "interface" in raw_query_words) and sym.symbol_type in (
                SymbolType.CLASS,
                SymbolType.STRUCT,
                SymbolType.INTERFACE,
            ):
                total_score += 4.0

            if sym.symbol_type in (SymbolType.FUNCTION, SymbolType.METHOD):
                total_score += 4.0
            elif sym.symbol_type in (SymbolType.CLASS, SymbolType.STRUCT, SymbolType.INTERFACE, SymbolType.SCHEMA):
                total_score += 3.0
            elif sym.symbol_type == SymbolType.MODULE:
                total_score -= 1.0

            # 6. Config vs code prioritization
            if self._is_config_or_generic_symbol(sym) and not wants_config:
                if sym.symbol_type == SymbolType.ENDPOINT:
                    total_score -= 20.0
                else:
                    total_score -= 12.0

            # 7. Test deprioritization unless query asks about tests
            if self._is_test_symbol(sym) and not wants_tests:
                total_score -= 25.0

            # 8. Small PageRank centrality tie-breaker
            total_score += min(pagerank.get(sym.qualified_name, 0.0) * 15.0, 4.0)

            if total_score > 0.0:
                scored.append((sym, total_score))

        if not scored:
            return self._select_overview_symbols(max_symbols=max_symbols), 0.0

        scored.sort(key=lambda item: item[1], reverse=True)
        top_score = scored[0][1]
        if top_score >= 30.0:
            min_threshold = top_score * 0.45
            scored = [item for item in scored if item[1] >= min_threshold]
        max_per_file = 4 if len(query_filenames) == 1 else 2
        selected = self._apply_diversity_cap(
            [sym for sym, _ in scored],
            max_symbols=max_symbols,
            max_per_file=max_per_file,
        )
        return selected, top_score

    def _build_symbol_snippet(self, sym: Symbol) -> str:
        """Formats symbol metadata, upstream callers, downstream calls, file risks, and bounded source."""
        callers = [
            u
            for u, _, _ in self.graph.get_upstream_dependents(sym.qualified_name, max_depth=2)[:5]
        ]
        callees = [
            v
            for v, _ in self.graph.get_downstream_dependencies(sym.qualified_name, max_depth=2)[:5]
        ]
        file_risks = self._get_risks_for_file(sym.file_path)
        risk_labels = [f"[{r.severity.value}] {r.title} (line {r.line_number or '-'})" for r in file_risks[:4]]

        lang_tag = getattr(sym, "language", "") or "text"
        params_str = ", ".join(sym.parameters) if sym.parameters else "None"
        callers_str = ", ".join(callers) if callers else "None (entry point or unreferenced)"
        callees_str = ", ".join(callees) if callees else "None"
        doc_str = sym.docstring.strip() if sym.docstring else "None"

        lines = [
            f"=== Symbol: {sym.qualified_name} ({sym.symbol_type.value}, {lang_tag}) in {sym.file_path} ===",
            f"Parameters: {params_str}",
            f"Complexity: {sym.complexity}",
            f"Docstring: {doc_str}",
            f"Direct Callers (Depends on this): {callers_str}",
            f"Calls (Dependencies): {callees_str}",
        ]
        if risk_labels:
            lines.append(f"Static Risks in {sym.file_path}: {'; '.join(risk_labels)}")
        lines.append(f"Source Implementation:\n```{lang_tag}\n{(sym.source_code or '')[:1200]}\n```")
        return "\n".join(lines)

    @staticmethod
    def _intent_guidelines(intent: str) -> str:
        if intent == "overview":
            return (
                "Provide a concise, grounded architectural overview covering:\n"
                "1. Repository purpose and capabilities (referencing README and top modules).\n"
                "2. Tech stack, languages, and directory layout.\n"
                "3. Core symbols and entry points."
            )
        if intent == "impact":
            return (
                "Provide a structured change impact analysis covering:\n"
                "1. Blast radius and affected upstream callers/dependents.\n"
                "2. Contract, state, or static risks in the retrieved symbols.\n"
                "3. Focused verification checks for the impacted edges."
            )
        if intent == "risk":
            return (
                "Provide a factual risk and security review covering:\n"
                "1. Specific static risks detected in the inspected files (with locations).\n"
                "2. Structural complexity or dependency cycle observations.\n"
                "3. Concrete remediation steps grounded in the code."
            )
        return (
            "Provide a clear, grounded technical explanation covering:\n"
            "1. How the retrieved symbols work and their signatures.\n"
            "2. Interactions with callers and downstream dependencies.\n"
            "3. Relevant edge cases or static risk notes."
        )

    @staticmethod
    def _normalize_history(history: Optional[List[Dict[str, str]]]) -> List[Dict[str, str]]:
        if not history:
            return []
        cleaned: List[Dict[str, str]] = []
        for item in history[-10:]:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).strip().lower()
            content = str(item.get("content", "")).strip()
            if role in ("user", "assistant") and content:
                cleaned.append({"role": role, "content": content})
        return cleaned

    def answer_query(
        self,
        question: str,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Answers an architectural, risk, impact, or targeted code question using Graph-RAG."""
        clean_history = self._normalize_history(history)
        intent = classify_query_intent(question)

        # 1. Retrieve relevant symbols (augment weak follow-up queries with prior user turn)
        matched_symbols, top_score = self._find_relevant_symbols(question, intent=intent, max_symbols=6)
        if intent != "overview" and top_score < 12.0 and clean_history:
            prior_user_msgs = [m["content"] for m in clean_history if m["role"] == "user"]
            if prior_user_msgs:
                augmented_query = f"{question} {prior_user_msgs[-1]}"
                aug_symbols, aug_score = self._find_relevant_symbols(
                    augmented_query, intent=intent, max_symbols=6
                )
                if aug_score > top_score:
                    matched_symbols = aug_symbols
                    top_score = aug_score

        # 2. Build repository overview + symbol snippets + risk context
        repo_overview = self._build_repo_context()
        context_nodes: List[str] = []
        retrieved_files: List[str] = []
        seen_files: Set[str] = set()
        symbol_snippets: List[str] = []

        for sym in matched_symbols[:6]:
            context_nodes.append(sym.qualified_name)
            norm_file = self._normalize_path(sym.file_path)
            if norm_file and norm_file not in seen_files:
                seen_files.add(norm_file)
                retrieved_files.append(norm_file)
            symbol_snippets.append(self._build_symbol_snippet(sym))

        has_explicit_filenames = bool(_FILENAME_RE.search(question or ""))
        asks_repo_wide = bool(
            re.search(r"\b(?:this|the|entire|whole)\s+(?:repo|repository|project|codebase)\b", (question or "").lower())
        )
        is_targeted_risk = (top_score > 0.0) and not (intent == "risk" and not has_explicit_filenames and asks_repo_wide)
        risks = self._collect_risks_for_context(retrieved_files, intent=intent, is_targeted=is_targeted_risk)
        risk_section = ""
        if risks:
            risk_lines = [
                f"- [{r.severity.value}] {r.title} ({self._normalize_path(r.file_path)}:{r.line_number or '-'}): {r.description}"
                for r in risks
            ]
            risk_section = "=== Detected Static Risks ===\n" + "\n".join(risk_lines)

        context_parts = [repo_overview]
        if symbol_snippets:
            context_parts.append("\n\n".join(symbol_snippets))
        if risk_section:
            context_parts.append(risk_section)
        context_block = "\n\n".join(context_parts)

        # 3. Assemble prompt & multi-turn chat payload
        system_prompt = (
            "You are an expert software architect analyzing a codebase using its repository overview, "
            "parsed AST symbols, dependency graph, and static risk findings. "
            "Ground every claim in the supplied context and cite exact file paths and symbol names."
        )
        user_prompt = (
            f"{context_block}\n\n"
            f"=== User Question ===\n"
            f"{question}\n\n"
            f"=== Response Guidelines ===\n"
            f"{self._intent_guidelines(intent)}"
        )

        chat_messages = list(clean_history)
        chat_messages.append({"role": "user", "content": user_prompt})

        # 4. Call LLM with structured error/fallback handling
        active_llm = self.llm or get_llm_provider()
        used_fallback = False
        provider_error: Optional[str] = None
        engine = type(active_llm).__name__

        try:
            answer = active_llm.generate_chat(chat_messages, system_prompt=system_prompt)
        except LLMProviderError as exc:
            used_fallback = True
            provider_error = str(exc)
            fallback_engine = OfflineDoctorEngine()
            engine = type(fallback_engine).__name__
            answer = fallback_engine.generate_chat(chat_messages, system_prompt=system_prompt)

        return {
            "question": question,
            "answer": answer,
            "retrieved_nodes": context_nodes,
            "retrieved_files": retrieved_files,
            "context_summary": (
                f"Intent: {intent} | Retrieved {len(context_nodes)} symbol(s) across {len(retrieved_files)} file(s)."
            ),
            "context_block": context_block,
            "engine": engine,
            "used_fallback": used_fallback,
            "provider_error": provider_error,
        }


def _query_requests_config(query_lower: str, query_filenames: List[str]) -> bool:
    """Returns True if the query explicitly asks about configuration files or settings."""
    if any(Path(fn).suffix in _CONFIG_EXTENSIONS or Path(fn).name in ("dockerfile", "makefile") for fn in query_filenames):
        return True
    tokens = set(re.findall(r"[a-z0-9_]+", query_lower))
    return bool(tokens & _CONFIG_QUERY_TERMS)
