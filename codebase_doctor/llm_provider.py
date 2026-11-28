"""
LLM Provider Integration
Supports Groq, Google Gemini, OpenAI, local Ollama, and a deterministic OfflineDoctorEngine.
"""

from dataclasses import dataclass
import os
import re
from abc import ABC
from typing import Any, Dict, List, Optional, Tuple

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


class LLMProviderError(RuntimeError):
    """Raised when an LLM provider fails due to configuration, HTTP status, or response issues."""

    def __init__(
        self,
        message: str,
        provider: str = "",
        status_code: Optional[int] = None,
    ):
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code


@dataclass(frozen=True)
class LLMResult:
    """Structured result container returned by provider helpers when metadata is needed."""

    text: str
    engine: str
    used_fallback: bool = False
    provider_error: Optional[str] = None


_IMPACT_PHRASES = (
    "what else could break",
    "what could break",
    "what will break",
    "what would break",
    "blast radius",
    "what happens if",
    "what will happen if",
    "if i modify",
    "if i change",
    "when modifying",
    "when changing",
    "depend on",
    "depends on",
    "who calls",
)

_IMPACT_WORD_RE = re.compile(
    r"\b(?:break|breaks|broken|impact|impacted|affected|ripple|modify|modifies|modifying|callers)\b"
)

_RISK_WORD_RE = re.compile(
    r"\b(?:risk|risks|security|vulnerabilit(?:y|ies)|bug|bugs|audit|unsafe|injection|overflow|flaw|flaws|smell|smells)\b"
)

_OVERVIEW_RE = re.compile(
    r"\b(?:what does (?:this|the) (?:repo|repository|project|codebase) do|"
    r"(?:repo|repository|project|codebase) (?:overview|summary|purpose|structure|architecture)|"
    r"how is (?:this|the|it) (?:repo|repository|project|codebase )?(?:structured|organized)|"
    r"summarize (?:this|the) (?:repo|repository|project|codebase)|"
    r"explain (?:this|the) (?:repo|repository|project|codebase|architecture)|"
    r"main (?:modules|components|entry points))\b"
)


def classify_query_intent(question: str) -> str:
    """Classifies user question intent into 'impact', 'risk', 'overview', or 'targeted'."""
    q_lower = re.sub(r"\s+", " ", (question or "").strip().lower())
    if not q_lower:
        return "overview"

    if any(phrase in q_lower for phrase in _IMPACT_PHRASES) or _IMPACT_WORD_RE.search(q_lower):
        return "impact"

    if _RISK_WORD_RE.search(q_lower):
        return "risk"

    if _OVERVIEW_RE.search(q_lower):
        return "overview"

    if (
        re.search(r"\b(?:repo|repository|project|codebase)\b", q_lower)
        and re.search(r"\b(?:do|does|about|overview|summary|structure|architecture|purpose|modules)\b", q_lower)
    ):
        return "overview"

    return "targeted"


class BaseLLMProvider(ABC):
    """Abstract base class for LLM providers with chat and single-prompt support."""

    provider_name: str = "base"

    def generate(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        """Generates a text completion for a single user prompt."""
        if type(self).generate_chat is BaseLLMProvider.generate_chat:
            raise NotImplementedError(f"{type(self).__name__} must implement generate() or generate_chat()")
        return self.generate_chat([{"role": "user", "content": prompt}], system_prompt=system_prompt)

    def generate_chat(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
    ) -> str:
        """Generates a response for a multi-turn chat message list."""
        if type(self).generate is BaseLLMProvider.generate:
            raise NotImplementedError(f"{type(self).__name__} must implement generate_chat() or generate()")
        if not messages:
            return self.generate("", system_prompt=system_prompt)
        if len(messages) == 1 and str(messages[0].get("role", "user")).lower() == "user":
            return self.generate(str(messages[0].get("content", "")), system_prompt=system_prompt)
        rendered = "\n\n".join(
            f"{str(msg.get('role', 'user')).capitalize()}: {msg.get('content', '')}"
            for msg in messages
        )
        return self.generate(rendered, system_prompt=system_prompt)

    def is_available(self) -> Tuple[bool, str]:
        """Returns (is_ready, status_message) for UI and diagnostics."""
        return True, "Ready"

    @staticmethod
    def _normalize_messages(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
        """Normalizes chat messages to valid role/content pairs."""
        normalized: List[Dict[str, str]] = []
        for msg in messages:
            role = str(msg.get("role", "user")).strip().lower()
            if role not in ("system", "user", "assistant"):
                role = "user"
            content = str(msg.get("content", ""))
            normalized.append({"role": role, "content": content})
        return normalized

    @staticmethod
    def _extract_error_detail(resp: Any) -> str:
        """Extracts a concise, readable error reason from an HTTP error response."""
        try:
            body = resp.json()
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, dict) and err.get("message"):
                    return str(err["message"])
                if isinstance(err, str) and err:
                    return err
                if body.get("message"):
                    return str(body["message"])
        except Exception:
            pass
        text = str(getattr(resp, "text", "") or "").strip()
        return text[:300] if text else "Unexpected HTTP error"

    def _post_json(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 30.0,
        provider_label: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Sends a JSON POST request and raises LLMProviderError on transport or HTTP failures."""
        label = provider_label or self.provider_name
        if httpx is None:
            raise LLMProviderError("httpx package is required for HTTP LLM providers.", provider=label)

        req_headers = headers or {"Content-Type": "application/json"}
        try:
            resp = httpx.post(url, headers=req_headers, json=payload, timeout=timeout)
        except Exception as exc:
            raise LLMProviderError(f"{label} request failed: {exc}", provider=label) from exc

        if resp.status_code < 200 or resp.status_code >= 300:
            detail = self._extract_error_detail(resp)
            raise LLMProviderError(
                f"{label} API error (HTTP {resp.status_code}): {detail}",
                provider=label,
                status_code=resp.status_code,
            )

        try:
            data = resp.json()
        except Exception as exc:
            raise LLMProviderError(
                f"{label} returned invalid JSON response: {exc}",
                provider=label,
                status_code=resp.status_code,
            ) from exc

        if not isinstance(data, dict):
            raise LLMProviderError(
                f"{label} returned unexpected non-object JSON payload.",
                provider=label,
                status_code=resp.status_code,
            )
        return data


class OfflineDoctorEngine(BaseLLMProvider):
    """
    Built-in deterministic reasoning engine requiring zero external API keys.
    Synthesizes answers strictly from parsed repository overview, symbols, graph edges, and static risks.
    """

    provider_name = "offline"

    _SECTION_HEADER_LOOKAHEAD = (
        r"(?=\n===[ \t]+(?:"
        r"Repository Overview\s*==="
        r"|(?:Symbol|Core Node):[^\n]+==="
        r"|Detected Static Risks\s*==="
        r"|User Question\s*==="
        r"|Response Guidelines\s*==="
        r")|\Z)"
    )

    def is_available(self) -> Tuple[bool, str]:
        return True, "Offline Heuristic Engine Ready"

    def generate_chat(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
    ) -> str:
        raw_content = ""
        for msg in reversed(messages):
            if str(msg.get("role", "user")).strip().lower() == "user":
                raw_content = str(msg.get("content", ""))
                break
        if not raw_content and messages:
            raw_content = str(messages[-1].get("content", ""))

        question = self._extract_user_question(raw_content)
        intent = classify_query_intent(question)
        overview = self._parse_overview_block(raw_content)
        symbol_blocks = self._parse_symbol_blocks(raw_content)
        static_risks = self._parse_static_risks(raw_content, symbol_blocks)

        if not overview and not symbol_blocks and not static_risks:
            return (
                "### Offline Analysis\n\n"
                f"No repository or graph context was supplied for question: `{question or '(empty)'}`.\n\n"
                "_Offline analysis (no external LLM configured)._"
            )

        if intent == "overview":
            body = self._render_overview_answer(question, overview, symbol_blocks, static_risks)
        elif intent == "impact":
            body = self._render_impact_answer(question, overview, symbol_blocks, static_risks)
        elif intent == "risk":
            body = self._render_risk_answer(question, overview, symbol_blocks, static_risks)
        else:
            body = self._render_targeted_answer(question, overview, symbol_blocks, static_risks)

        return (
            f"{body.rstrip()}\n\n"
            "_Offline analysis (no external LLM configured) — synthesized from repository structure, AST symbols, and dependency graph._"
        )

    @classmethod
    def _extract_user_question(cls, raw_content: str) -> str:
        """Extracts only the user's question text, excluding context and response guidelines."""
        section_match = re.search(
            rf"===\s*User Question\s*===\s*(.*?){cls._SECTION_HEADER_LOOKAHEAD}",
            raw_content,
            flags=re.DOTALL,
        )
        if section_match:
            return section_match.group(1).strip()

        line_match = re.search(
            r"User Question:\s*(.*?)(?=\n===[ \t]+(?:Repository Overview\s*===|(?:Symbol|Core Node):[^\n]+===|Detected Static Risks\s*===|User Question\s*===|Response Guidelines\s*===)|\nProvide a clear|\Z)",
            raw_content,
            flags=re.DOTALL,
        )
        if line_match:
            return line_match.group(1).strip()

        return raw_content.strip()

    @classmethod
    def _parse_overview_block(cls, raw_content: str) -> Dict[str, Any]:
        """Parses key fields from the === Repository Overview === section if present."""
        match = re.search(
            rf"===\s*Repository Overview\s*===\s*(.*?){cls._SECTION_HEADER_LOOKAHEAD}",
            raw_content,
            flags=re.DOTALL,
        )
        if not match:
            return {}

        block = match.group(1)
        data: Dict[str, Any] = {
            "top_symbols": [],
            "directory_entries": [],
            "readme_lines": [],
        }
        mode: Optional[str] = None

        for raw_line in block.splitlines():
            line = raw_line.rstrip()
            stripped = line.strip()
            if not stripped:
                continue

            if mode == "readme":
                data["readme_lines"].append(stripped)
                continue

            if stripped.startswith("Repository:"):
                data["repository"] = stripped.split(":", 1)[1].strip()
                mode = None
            elif stripped.startswith("Scope:"):
                data["scope"] = stripped.split(":", 1)[1].strip()
                mode = None
            elif stripped.startswith("Focus File:"):
                data["focus_file"] = stripped.split(":", 1)[1].strip()
                mode = None
            elif stripped.startswith("Stats:"):
                data["stats"] = stripped.split(":", 1)[1].strip()
                mode = None
            elif stripped.startswith("Languages:"):
                data["languages"] = stripped.split(":", 1)[1].strip()
                mode = None
            elif stripped.startswith("Circular Dependencies:"):
                data["cycles"] = stripped.split(":", 1)[1].strip()
                mode = None
            elif stripped == "Top Central Symbols:":
                mode = "top_symbols"
            elif stripped == "Directory Layout:":
                mode = "directory"
            elif stripped == "README Excerpt:":
                mode = "readme"
            elif mode == "top_symbols":
                data["top_symbols"].append(stripped.lstrip("- ").strip())
            elif mode == "directory":
                data["directory_entries"].append(stripped.lstrip("- ").strip())

        return data

    @classmethod
    def _parse_symbol_blocks(cls, raw_content: str) -> List[Dict[str, Any]]:
        """Parses retrieved === Symbol: ... === and === Core Node: ... === blocks."""
        blocks: List[Dict[str, Any]] = []
        pattern = re.compile(
            rf"===\s*(?:Symbol|Core Node):\s+(.+?)\s+\(([^)]+)\)\s+in\s+(.+?)\s*===\s*(.*?){cls._SECTION_HEADER_LOOKAHEAD}",
            flags=re.DOTALL,
        )
        for m in pattern.finditer(raw_content):
            qual_name = m.group(1).strip()
            meta = m.group(2).strip()
            file_path = m.group(3).strip()
            body = m.group(4)

            meta_parts = [p.strip() for p in meta.split(",")]
            sym_type = meta_parts[0] if meta_parts else "symbol"
            lang = meta_parts[1] if len(meta_parts) > 1 else ""

            params_m = re.search(r"^Parameters:\s*(.+)$", body, flags=re.MULTILINE)
            comp_m = re.search(r"^Complexity:\s*(.+)$", body, flags=re.MULTILINE)
            doc_m = re.search(r"^Docstring:\s*(.+)$", body, flags=re.MULTILINE)
            callers_m = re.search(r"^Direct Callers \(Depends on this\):\s*(.+)$", body, flags=re.MULTILINE)
            callees_m = re.search(r"^Calls \(Dependencies\):\s*(.+)$", body, flags=re.MULTILINE)
            risks_m = re.search(r"^Static Risks in [^:]+:\s*(.+)$", body, flags=re.MULTILINE)
            code_m = re.search(r"```[^\n]*\n(.*?)```", body, flags=re.DOTALL)

            callers_raw = callers_m.group(1).strip() if callers_m else ""
            callees_raw = callees_m.group(1).strip() if callees_m else ""

            callers = [
                c.strip()
                for c in callers_raw.split(",")
                if c.strip() and not c.strip().startswith("None")
            ]
            callees = [
                c.strip()
                for c in callees_raw.split(",")
                if c.strip() and not c.strip().startswith("None")
            ]

            blocks.append(
                {
                    "qualified_name": qual_name,
                    "symbol_type": sym_type,
                    "language": lang,
                    "file_path": file_path,
                    "parameters": params_m.group(1).strip() if params_m else "None",
                    "complexity": comp_m.group(1).strip() if comp_m else "1",
                    "docstring": doc_m.group(1).strip() if doc_m else "None",
                    "callers": callers,
                    "callees": callees,
                    "risks": risks_m.group(1).strip() if risks_m else "",
                    "source": code_m.group(1).strip() if code_m else "",
                }
            )
        return blocks

    @classmethod
    def _parse_static_risks(cls, raw_content: str, symbol_blocks: List[Dict[str, Any]]) -> List[str]:
        """Extracts deduplicated static risk lines from context sections."""
        risks: List[str] = []
        seen = set()

        section_m = re.search(
            rf"===\s*Detected Static Risks\s*===\s*(.*?){cls._SECTION_HEADER_LOOKAHEAD}",
            raw_content,
            flags=re.DOTALL,
        )
        if section_m:
            for line in section_m.group(1).splitlines():
                cleaned = line.strip().lstrip("- ").strip()
                if cleaned and not cleaned.startswith("None") and cleaned not in seen:
                    seen.add(cleaned)
                    risks.append(cleaned)

        for block in symbol_blocks:
            if block["risks"] and not block["risks"].startswith("None"):
                for item in block["risks"].split(";"):
                    cleaned = item.strip()
                    if cleaned and cleaned not in seen:
                        seen.add(cleaned)
                        risks.append(f"{cleaned} (`{block['file_path']}`)")

        return risks

    @staticmethod
    def _strip_html_tags_outside_code(text: str) -> str:
        """Removes HTML tags and comments outside inline backtick code spans."""
        parts = re.split(r"(`+[^`]*`+)", text)
        cleaned_parts: List[str] = []
        for idx, part in enumerate(parts):
            if idx % 2 == 1:
                cleaned_parts.append(part)
            else:
                no_comments = re.sub(r"<!--.*?-->", " ", part)
                cleaned_parts.append(re.sub(r"</?[a-zA-Z][^>]*>", " ", no_comments))
        return "".join(cleaned_parts)

    @classmethod
    def _summarize_readme(cls, readme_lines: List[str]) -> str:
        """Condenses README lines into a readable short summary without raw markdown or HTML clutter."""
        if not readme_lines:
            return ""
        meaningful: List[str] = []
        in_code_fence = False
        in_html_comment = False
        in_multiline_tag = False

        for line in readme_lines:
            raw = line.strip()
            if not raw:
                continue

            if raw.startswith(("```", "~~~")):
                in_code_fence = not in_code_fence
                continue
            if in_code_fence:
                continue

            if in_html_comment:
                if "-->" in raw:
                    in_html_comment = False
                    raw = raw.split("-->", 1)[1].strip()
                else:
                    continue
            if "<!--" in raw:
                if "-->" not in raw:
                    in_html_comment = True
                    raw = raw.split("<!--", 1)[0].strip()
                    if not raw:
                        continue

            if in_multiline_tag:
                if ">" in raw:
                    in_multiline_tag = False
                    raw = raw.split(">", 1)[1].strip()
                else:
                    continue

            if re.match(r"^<[a-zA-Z][^>]*$", raw):
                in_multiline_tag = True
                continue

            if raw.startswith(("![", "[![")) or re.match(r"^\[[^\]]+\]:\s+\S+", raw):
                continue
            if raw.startswith("..") or re.match(r"^:[a-zA-Z0-9_-]+:\s*", raw):
                continue

            cleaned = cls._strip_html_tags_outside_code(raw)
            cleaned = cleaned.lstrip("#").strip()
            cleaned = " ".join(cleaned.split())
            if not cleaned or cleaned.startswith(("![", "[![")):
                continue
            if re.fullmatch(r"[-=*~_^`]{3,}", cleaned):
                continue

            meaningful.append(cleaned)
            if len(" ".join(meaningful)) >= 360 or len(meaningful) >= 4:
                break
        return " ".join(meaningful)

    def _render_overview_answer(
        self,
        question: str,
        overview: Dict[str, Any],
        symbol_blocks: List[Dict[str, Any]],
        static_risks: List[str],
    ) -> str:
        repo_label = overview.get("repository", "Repository")
        lines: List[str] = [f"### Repository Overview: `{repo_label}`", ""]

        readme_summary = self._summarize_readme(overview.get("readme_lines", []))
        if readme_summary:
            lines.append(f"**Purpose (from README):** {readme_summary}")
            lines.append("")

        if overview.get("scope"):
            lines.append(f"- **Scoped Path:** `{overview['scope']}`")
        if overview.get("focus_file"):
            lines.append(f"- **Focus File:** `{overview['focus_file']}`")
        if overview.get("stats"):
            lines.append(f"- **Codebase Metrics:** {overview['stats']}")
        if overview.get("languages"):
            lines.append(f"- **Languages:** {overview['languages']}")
        if overview.get("cycles") and overview["cycles"] != "None":
            lines.append(f"- **Circular Dependencies:** {overview['cycles']}")

        lines.append("")
        if symbol_blocks:
            lines.append("#### Key Code Components")
            for blk in symbol_blocks[:6]:
                doc_part = f" — {blk['docstring']}" if blk["docstring"] != "None" else ""
                lines.append(
                    f"- **`{blk['qualified_name']}`** ({blk['symbol_type']}) in `{blk['file_path']}`{doc_part}"
                )
            lines.append("")
        elif overview.get("top_symbols"):
            lines.append("#### Key Central Symbols")
            for sym_line in overview["top_symbols"][:6]:
                lines.append(f"- {sym_line}")
            lines.append("")

        dir_entries = overview.get("directory_entries", [])
        if dir_entries:
            lines.append("#### Directory Structure Highlights")
            for entry in dir_entries[:12]:
                lines.append(f"- `{entry}`")
            if len(dir_entries) > 12:
                lines.append(f"- ... ({len(dir_entries) - 12} more listed in context)")
            lines.append("")

        if static_risks:
            lines.append("#### Flagged Static Risks")
            for risk in static_risks[:5]:
                lines.append(f"- {risk}")

        return "\n".join(lines)

    def _render_impact_answer(
        self,
        question: str,
        overview: Dict[str, Any],
        symbol_blocks: List[Dict[str, Any]],
        static_risks: List[str],
    ) -> str:
        primary = symbol_blocks[0] if symbol_blocks else None
        target_display = f"`{primary['qualified_name']}`" if primary else "Target Component"
        lines: List[str] = [f"### Change Impact Analysis for {target_display}", ""]

        if primary:
            lines.append(
                f"**Target:** `{primary['qualified_name']}` ({primary['symbol_type']}) in `{primary['file_path']}`"
            )
            lines.append(f"**Parameters:** `{primary['parameters']}`")
            lines.append("")

        lines.append("#### 1. Blast Radius & Dependent Callers")
        all_callers: List[str] = []
        seen_callers = set()
        for blk in symbol_blocks:
            for caller in blk["callers"]:
                if caller not in seen_callers:
                    seen_callers.add(caller)
                    all_callers.append(caller)

        if all_callers:
            for caller in all_callers:
                lines.append(
                    f"- **`{caller}`**: Upstream dependent referencing the target contract; signature or return-value changes can break this caller."
                )
        else:
            lines.append(
                "- No upstream callers recorded in the current dependency graph (likely an entry point, interface handler, or dynamically invoked symbol)."
            )

        all_callees: List[str] = []
        seen_callees = set()
        for blk in symbol_blocks:
            for callee in blk["callees"]:
                if callee not in seen_callees:
                    seen_callees.add(callee)
                    all_callees.append(callee)
        if all_callees:
            lines.append(f"- **Downstream Dependencies:** {', '.join(f'`{c}`' for c in all_callees[:8])}")
        lines.append("")

        lines.append("#### 2. Structural & Static Risks")
        risk_notes: List[str] = list(static_risks)
        for blk in symbol_blocks:
            try:
                if int(blk["complexity"]) >= 10:
                    risk_notes.append(
                        f"High cyclomatic complexity (`{blk['complexity']}`) in `{blk['qualified_name']}`"
                    )
            except ValueError:
                pass
        if overview.get("cycles") and overview["cycles"] != "None":
            risk_notes.append(f"Circular file dependencies present: {overview['cycles']}")

        if risk_notes:
            for item in risk_notes[:8]:
                lines.append(f"- {item}")
        else:
            lines.append("- No static security or logic risks were flagged in the retrieved symbols.")
        lines.append("")

        lines.append("#### 3. Verification Focus")
        if all_callers:
            caller_preview = ", ".join(f"`{c}`" for c in all_callers[:4])
            lines.append(f"- Exercise integration paths from upstream callers ({caller_preview}).")
        if primary and primary["parameters"] != "None":
            lines.append(f"- Validate input and return contract boundaries for parameters `{primary['parameters']}`.")
        if static_risks:
            lines.append("- Add regression tests covering the static risk findings listed above.")
        if not all_callers and (not primary or primary["parameters"] == "None") and not static_risks:
            lines.append("- Add contract and error-handling tests around the modified module interface.")

        return "\n".join(lines)

    def _render_risk_answer(
        self,
        question: str,
        overview: Dict[str, Any],
        symbol_blocks: List[Dict[str, Any]],
        static_risks: List[str],
    ) -> str:
        target_label = (
            f"`{symbol_blocks[0]['file_path']}`"
            if symbol_blocks
            else f"`{overview.get('repository', 'codebase')}`"
        )
        lines: List[str] = [f"### Risk & Static Audit Summary for {target_label}", ""]

        lines.append("#### Identified Static Risks")
        if static_risks:
            for item in static_risks:
                lines.append(f"- {item}")
        else:
            lines.append("- No static vulnerabilities or business-logic flaws were detected in the retrieved scope.")
        lines.append("")

        structural_notes: List[str] = []
        for blk in symbol_blocks:
            try:
                comp = int(blk["complexity"])
                if comp >= 10:
                    structural_notes.append(
                        f"`{blk['qualified_name']}` has cyclomatic complexity `{comp}` in `{blk['file_path']}`."
                    )
            except ValueError:
                pass
        if overview.get("cycles") and overview["cycles"] != "None":
            structural_notes.append(f"Circular file dependencies detected: {overview['cycles']}.")

        if structural_notes:
            lines.append("#### Structural & Complexity Signals")
            for note in structural_notes:
                lines.append(f"- {note}")
            lines.append("")

        if symbol_blocks:
            lines.append("#### Inspected Symbols")
            for blk in symbol_blocks[:6]:
                lines.append(f"- `{blk['qualified_name']}` ({blk['symbol_type']}) in `{blk['file_path']}`")

        return "\n".join(lines)

    def _render_targeted_answer(
        self,
        question: str,
        overview: Dict[str, Any],
        symbol_blocks: List[Dict[str, Any]],
        static_risks: List[str],
    ) -> str:
        if not symbol_blocks:
            return self._render_overview_answer(question, overview, symbol_blocks, static_risks)

        primary = symbol_blocks[0]
        lines: List[str] = [f"### Technical Explanation: `{primary['qualified_name']}`", ""]
        lines.append(
            f"- **Location:** `{primary['file_path']}` ({primary['symbol_type']}, {primary['language'] or 'code'})"
        )
        lines.append(f"- **Parameters:** `{primary['parameters']}`")
        lines.append(f"- **Complexity:** `{primary['complexity']}`")
        if primary["docstring"] != "None":
            lines.append(f"- **Docstring:** {primary['docstring']}")

        callers_txt = ", ".join(f"`{c}`" for c in primary["callers"]) if primary["callers"] else "None recorded"
        callees_txt = ", ".join(f"`{c}`" for c in primary["callees"]) if primary["callees"] else "None recorded"
        lines.append(f"- **Upstream Callers:** {callers_txt}")
        lines.append(f"- **Calls / Dependencies:** {callees_txt}")

        if primary["source"]:
            preview_lines = [ln for ln in primary["source"].splitlines() if ln.strip()][:6]
            if preview_lines:
                lines.append("")
                lines.append("#### Implementation Excerpt")
                lines.append(f"```{primary['language'] or ''}".rstrip())
                lines.extend(preview_lines)
                lines.append("```")

        if len(symbol_blocks) > 1:
            lines.append("")
            lines.append("#### Related Retrieved Symbols")
            for blk in symbol_blocks[1:]:
                doc_part = f" — {blk['docstring']}" if blk["docstring"] != "None" else ""
                callees_part = f" (calls: {', '.join(blk['callees'][:4])})" if blk["callees"] else ""
                lines.append(
                    f"- **`{blk['qualified_name']}`** in `{blk['file_path']}`{doc_part}{callees_part}"
                )

        if static_risks:
            lines.append("")
            lines.append("#### Static Risk Notes")
            for item in static_risks[:5]:
                lines.append(f"- {item}")

        return "\n".join(lines)


class _OpenAICompatibleProvider(BaseLLMProvider):
    """Shared chat completions implementation for OpenAI-compatible HTTP endpoints."""

    endpoint_url: str = ""
    env_var_name: str = ""
    provider_label: str = "OpenAI-Compatible"
    default_model: str = ""

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None):
        self.api_key = api_key or os.getenv(self.env_var_name)
        self.model = model or self.default_model
        self.provider_name = self.provider_label.lower()

    def is_available(self) -> Tuple[bool, str]:
        if self.api_key:
            return True, f"{self.provider_label} Connected ({self.model})"
        return False, f"Missing {self.env_var_name}"

    def generate_chat(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
    ) -> str:
        if not self.api_key:
            raise LLMProviderError(
                f"Missing {self.env_var_name}. Configure it in .env or provide an API key.",
                provider=self.provider_label,
            )

        api_messages: List[Dict[str, str]] = []
        if system_prompt:
            api_messages.append({"role": "system", "content": system_prompt})
        api_messages.extend(self._normalize_messages(messages))

        data = self._post_json(
            self.endpoint_url,
            payload={
                "model": self.model,
                "messages": api_messages,
                "temperature": 0.2,
            },
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            timeout=30.0,
            provider_label=self.provider_label,
        )

        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise LLMProviderError(f"{self.provider_label} returned no completion choices.", provider=self.provider_label)
        content = choices[0].get("message", {}).get("content")
        if not content:
            raise LLMProviderError(f"{self.provider_label} returned an empty response.", provider=self.provider_label)
        return str(content)


class GroqProvider(_OpenAICompatibleProvider):
    """Groq Cloud API integration for fast open-weights models."""

    endpoint_url = "https://api.groq.com/openai/v1/chat/completions"
    env_var_name = "GROQ_API_KEY"
    provider_label = "Groq"
    default_model = "llama-3.3-70b-versatile"

    def __init__(self, api_key: Optional[str] = None, model: str = "llama-3.3-70b-versatile"):
        super().__init__(api_key=api_key, model=model)

    def is_available(self) -> Tuple[bool, str]:
        if self.api_key:
            return True, f"Groq Cloud Connected ({self.model})"
        return False, "Missing GROQ_API_KEY"


class OpenAIProvider(_OpenAICompatibleProvider):
    """OpenAI API integration (gpt-4o-mini, gpt-4o)."""

    endpoint_url = "https://api.openai.com/v1/chat/completions"
    env_var_name = "OPENAI_API_KEY"
    provider_label = "OpenAI"
    default_model = "gpt-4o-mini"

    def __init__(self, api_key: Optional[str] = None, model: str = "gpt-4o-mini"):
        super().__init__(api_key=api_key, model=model)


class GeminiProvider(BaseLLMProvider):
    """Google Gemini API integration using native systemInstruction and multi-turn contents."""

    provider_name = "gemini"

    def __init__(self, api_key: Optional[str] = None, model: str = "gemini-2.0-flash"):
        self.api_key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        self.model = model

    def is_available(self) -> Tuple[bool, str]:
        if self.api_key:
            return True, f"Google Gemini Connected ({self.model})"
        return False, "Missing GEMINI_API_KEY or GOOGLE_API_KEY"

    def generate_chat(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
    ) -> str:
        if not self.api_key:
            raise LLMProviderError(
                "Missing GEMINI_API_KEY or GOOGLE_API_KEY.",
                provider="Gemini",
            )

        system_parts: List[str] = []
        if system_prompt:
            system_parts.append(system_prompt)

        contents: List[Dict[str, Any]] = []
        for msg in self._normalize_messages(messages):
            role = msg["role"]
            text = msg["content"]
            if role == "system":
                if text:
                    system_parts.append(text)
                continue
            gemini_role = "model" if role == "assistant" else "user"
            contents.append({"role": gemini_role, "parts": [{"text": text}]})

        if not contents:
            contents.append({"role": "user", "parts": [{"text": ""}]})

        payload: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": 0.2},
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        data = self._post_json(
            url,
            payload=payload,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
            timeout=35.0,
            provider_label="Gemini",
        )

        candidates = data.get("candidates") or []
        if candidates and isinstance(candidates[0], dict):
            parts = candidates[0].get("content", {}).get("parts", [])
            text_chunks = [str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("text")]
            if text_chunks:
                return "\n".join(text_chunks)

        raise LLMProviderError("Empty response from Gemini API.", provider="Gemini")


class OllamaProvider(BaseLLMProvider):
    """Local Ollama integration via /api/chat."""

    provider_name = "ollama"

    def __init__(self, base_url: str = "http://127.0.0.1:11434", model: str = "llama3"):
        self.base_url = base_url.rstrip("/")
        self.model = model

    def is_available(self, timeout: float = 0.5) -> Tuple[bool, str]:
        if httpx is None:
            return False, "httpx package not installed"
        try:
            resp = httpx.get(f"{self.base_url}/api/tags", timeout=timeout)
            if resp.status_code == 200:
                return True, f"Ollama Connected ({self.model})"
            return False, f"Ollama HTTP {resp.status_code}"
        except Exception:
            return False, f"Ollama offline at {self.base_url}"

    def generate_chat(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
    ) -> str:
        api_messages: List[Dict[str, str]] = []
        if system_prompt:
            api_messages.append({"role": "system", "content": system_prompt})
        api_messages.extend(self._normalize_messages(messages))

        data = self._post_json(
            f"{self.base_url}/api/chat",
            payload={
                "model": self.model,
                "messages": api_messages,
                "stream": False,
            },
            timeout=40.0,
            provider_label="Ollama",
        )

        message_obj = data.get("message")
        content = message_obj.get("content") if isinstance(message_obj, dict) else None
        if not content:
            content = data.get("response")
        if not content:
            raise LLMProviderError("Empty response from Ollama API.", provider="Ollama")
        return str(content)


def get_llm_provider(
    provider_name: str = "auto",
    api_key: Optional[str] = None,
    model_name: Optional[str] = None,
    probe_local: bool = False,
) -> BaseLLMProvider:
    """
    Factory returning the configured LLM provider.
    When provider_name='auto', skips network probing unless probe_local=True.
    """
    name = (provider_name or "auto").lower().strip()

    if "groq" in name:
        return GroqProvider(api_key=api_key, model=model_name or "llama-3.3-70b-versatile")

    if "gemini" in name or "google" in name:
        return GeminiProvider(api_key=api_key, model=model_name or "gemini-2.0-flash")

    if "openai" in name:
        return OpenAIProvider(api_key=api_key, model=model_name or "gpt-4o-mini")

    if "ollama" in name:
        return OllamaProvider(model=model_name or "llama3")

    if name == "offline":
        return OfflineDoctorEngine()

    if name == "auto":
        if api_key:
            return GroqProvider(api_key=api_key, model=model_name or "llama-3.3-70b-versatile")
        if os.getenv("GROQ_API_KEY"):
            return GroqProvider(model=model_name or "llama-3.3-70b-versatile")
        if os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"):
            return GeminiProvider(model=model_name or "gemini-2.0-flash")
        if os.getenv("OPENAI_API_KEY"):
            return OpenAIProvider(model=model_name or "gpt-4o-mini")
        if probe_local:
            ollama = OllamaProvider(base_url="http://127.0.0.1:11434", model=model_name or "llama3")
            is_up, _ = ollama.is_available(timeout=0.25)
            if is_up:
                return ollama

    return OfflineDoctorEngine()
