"""
Graph-augmented question answering.

Finds the symbols a question is about, pulls their callers, callees and source
from the code graph, and hands that context to an LLM. Without an LLM (or if
the call fails) it returns the same context as a plain summary, so answers are
always grounded in what the graph actually contains.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from codebase_doctor.graph import CodeGraph
from codebase_doctor.llm_provider import BaseLLMProvider, LLMError, get_llm_provider
from codebase_doctor.models import RiskItem, Symbol, SymbolType
from codebase_doctor.risk_analyzer import RiskAnalyzer

SYSTEM_PROMPT = (
    "You are a senior engineer reviewing an unfamiliar codebase. Answer using only the "
    "code and dependency graph provided. Name concrete files and symbols. If the context "
    "doesn't contain the answer, say so instead of guessing."
)

FILENAME_RE = re.compile(r"[\w\-/]+\.(?:py|js|jsx|ts|tsx|java|go|rs|c|cpp|h|hpp|ino|sql|rb|php|kt|cs)\b", re.I)


@dataclass
class SymbolContext:
    symbol: Symbol
    direct_callers: List[str] = field(default_factory=list)
    transitive_callers: List[str] = field(default_factory=list)
    callees: List[str] = field(default_factory=list)
    risks: List[RiskItem] = field(default_factory=list)

    def to_prompt(self, max_source: int = 1500) -> str:
        s = self.symbol
        lang = s.language or "text"
        return (
            f"### {s.qualified_name} ({s.symbol_type.value}) in {s.file_path}:{s.line_start}\n"
            f"Parameters: {', '.join(s.parameters) or 'none'}\n"
            f"Docstring: {s.docstring or 'none'}\n"
            f"Direct callers: {', '.join(self.direct_callers) or 'none found'}\n"
            f"Transitive callers: {', '.join(self.transitive_callers) or 'none found'}\n"
            f"Calls: {', '.join(self.callees) or 'none found'}\n"
            + (
                "Static findings:\n" + "\n".join(f"- {r.severity.value}: {r.title} (line {r.line_number})" for r in self.risks) + "\n"
                if self.risks
                else ""
            )
            + f"```{lang}\n{s.source_code[:max_source]}\n```\n"
        )


class GraphRAG:
    STOPWORDS: Set[str] = {
        "a", "an", "the", "and", "or", "if", "i", "this", "that", "what", "else", "could", "would",
        "break", "breaks", "modify", "modifies", "changing", "change", "function", "class", "method",
        "service", "file", "code", "in", "on", "at", "to", "for", "with", "about", "how", "does",
        "do", "is", "are", "why", "we", "my", "our", "which", "who", "where", "when", "happens",
    }

    def __init__(
        self,
        graph: CodeGraph,
        llm: Optional[BaseLLMProvider] = None,
        risk_analyzer: Optional[RiskAnalyzer] = None,
    ):
        self.graph = graph
        self.llm = llm or get_llm_provider()
        self.risk_analyzer = risk_analyzer or RiskAnalyzer()

    def answer_query(self, question: str, top_k: int = 3) -> Dict[str, Any]:
        contexts = [self._build_context(s) for s in self._find_relevant_symbols(question)[:top_k]]
        if not contexts:
            contexts = [self._build_context(s) for s in self._central_symbols(top_k)]

        context_block = "\n".join(c.to_prompt() for c in contexts)
        note = None
        answer = None
        if not self.llm.offline and contexts:
            prompt = f"Codebase context:\n\n{context_block}\nQuestion: {question}"
            try:
                answer = self.llm.generate(prompt, system_prompt=SYSTEM_PROMPT)
            except LLMError as exc:
                note = f"LLM call failed ({exc}); showing graph-only answer."
        if answer is None:
            answer = self._offline_answer(contexts, header=note or "No LLM configured, so this is what the code graph says:")

        return {
            "question": question,
            "answer": answer,
            "retrieved_nodes": [c.symbol.qualified_name for c in contexts],
            "context_summary": f"Retrieved {len(contexts)} symbols with graph relationships.",
            "context_block": context_block,
            "used_llm": not self.llm.offline and note is None and bool(contexts),
        }

    # ------------------------------------------------------------------ context

    def _build_context(self, sym: Symbol) -> SymbolContext:
        upstream = self.graph.get_upstream_dependents(sym.qualified_name, max_depth=3)
        direct = [n for n, depth, _ in upstream if depth == 1 and not _is_test(n)]
        transitive = [n for n, depth, _ in upstream if depth > 1 and not _is_test(n)]
        callees = [
            n for n, _ in self.graph.get_downstream_dependencies(sym.qualified_name, max_depth=1)
            if n in self.graph.symbols_by_name  # skip builtins and unresolved names
        ]
        risks: List[RiskItem] = []
        if sym.source_code:
            # Only findings inside this symbol's own lines.
            offset = max(sym.line_start - 1, 0)
            for r in self.risk_analyzer.analyze_file(sym.file_path, sym.source_code):
                if r.line_number is not None:
                    r.line_number += offset
                risks.append(r)
        return SymbolContext(sym, direct[:10], transitive[:10], callees[:10], risks)

    def _central_symbols(self, k: int) -> List[Symbol]:
        ranked = sorted(self.graph.compute_pagerank().items(), key=lambda x: x[1], reverse=True)
        out = []
        for name, _ in ranked:
            sym = self.graph.get_symbol(name)
            if sym and sym.symbol_type != SymbolType.MODULE and not _is_test(sym.file_path):
                out.append(sym)
            if len(out) == k:
                break
        return out

    @staticmethod
    def _offline_answer(contexts: List[SymbolContext], header: str) -> str:
        if not contexts:
            return "No matching symbols found in the code graph."
        lines = [f"_{header}_\n"]
        for c in contexts:
            s = c.symbol
            lines.append(f"**{s.qualified_name}** ({s.symbol_type.value}, {s.file_path}:{s.line_start})")
            if c.direct_callers:
                lines.append(f"- Called directly by: {', '.join(c.direct_callers)}")
            if c.transitive_callers:
                lines.append(f"- Reached indirectly from: {', '.join(c.transitive_callers)}")
            if not (c.direct_callers or c.transitive_callers):
                lines.append("- No callers found in the graph (entry point, dead code, or called dynamically).")
            if c.callees:
                lines.append(f"- Depends on: {', '.join(c.callees)}")
            for r in c.risks:
                lines.append(f"- {r.severity.value}: {r.title} (line {r.line_number})")
            lines.append("")
        lines.append("Changing a symbol's signature or return shape can break its callers listed above.")
        return "\n".join(lines)

    # ---------------------------------------------------------------- retrieval

    def _find_relevant_symbols(self, query: str) -> List[Symbol]:
        query_lower = query.lower()
        filenames = [m.group().lower() for m in FILENAME_RE.finditer(query)]
        stems = [fn.rsplit("/", 1)[-1].rsplit(".", 1)[0] for fn in filenames]
        words = {
            w for w in re.split(r"[\s_?!.,:;()`'\"]+", query_lower)
            if w and w not in self.STOPWORDS and len(w) > 2
        }

        scored: List[Tuple[Symbol, int]] = []
        for sym in self.graph.symbols_by_name.values():
            name = sym.name.lower()
            qual = sym.qualified_name.lower()
            path = (sym.file_path or "").lower().replace("\\", "/")
            score = 0

            score += sum(30 for fn in filenames if path.endswith(fn))
            score += sum(25 for st in stems if st in name or st in qual)
            if name in query_lower and name not in self.STOPWORDS and len(name) > 2:
                score += 20
            for w in words:
                if w == name:
                    score += 15
                elif w in name:
                    score += 10
                elif w in qual:
                    score += 5
                elif sym.docstring and w in sym.docstring.lower():
                    score += 3

            if score == 0:
                continue
            if sym.symbol_type in (SymbolType.FUNCTION, SymbolType.METHOD):
                score += 4
            elif sym.symbol_type == SymbolType.CLASS:
                score += 2
            elif sym.symbol_type == SymbolType.MODULE:
                score -= 1
            if _is_test(path) or sym.symbol_type == SymbolType.TEST:
                if "test" not in words:
                    score -= 20
            if score > 0:
                scored.append((sym, score))

        scored.sort(key=lambda x: x[1], reverse=True)
        return [s for s, _ in scored]


def _is_test(name: str) -> bool:
    n = name.lower().replace("\\", "/")
    return "/tests/" in f"/{n}" or n.rsplit("/", 1)[-1].startswith("test_") or ".test_" in n
