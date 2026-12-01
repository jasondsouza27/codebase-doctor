"""
Codebase Knowledge Graph - Interactive Streamlit Dashboard
Web interface for Repository Q&A, Architecture Exploration, Change Impact Analysis,
Git Diff Review, Risk Auditing, and Report Exports.
"""

import html
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import streamlit as st

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.llm_provider import BaseLLMProvider, get_llm_provider
from codebase_doctor.rag import GraphRAG
from codebase_doctor.repo_manager import RepoManager

st.set_page_config(
    page_title="Codebase Knowledge Graph",
    page_icon=None,
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
    .ckg-header {
        padding-bottom: 0.75rem;
        border-bottom: 1px solid rgba(148, 163, 184, 0.25);
        margin-bottom: 1rem;
    }
    .ckg-title {
        font-size: 1.75rem;
        font-weight: 700;
        letter-spacing: -0.02em;
        margin: 0 0 0.25rem 0;
    }
    .ckg-subtitle {
        font-size: 0.92rem;
        opacity: 0.8;
        margin: 0;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


ENGINE_OPTIONS: List[str] = [
    "Offline Structural Analysis",
    "Groq",
    "Google Gemini",
    "OpenAI",
    "Ollama (Local)",
]

ENGINE_KEY_MAP: Dict[str, str] = {
    "Offline Structural Analysis": "offline",
    "Groq": "groq",
    "Google Gemini": "gemini",
    "OpenAI": "openai",
    "Ollama (Local)": "ollama",
}

PROVIDER_MODELS: Dict[str, List[str]] = {
    "groq": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
    "gemini": ["gemini-2.0-flash", "gemini-2.5-flash", "gemini-1.5-pro"],
    "openai": ["gpt-4o-mini", "gpt-4o"],
}


def _render_html_iframe(html_content: str, height: int = 540) -> None:
    """Renders standalone HTML via st.iframe, falling back to components.html on older Streamlit."""
    if hasattr(st, "iframe"):
        st.iframe(html_content, width="stretch", height=height)
    else:
        import streamlit.components.v1 as components

        components.html(html_content, height=height)


@st.cache_resource(show_spinner=False)
def load_indexed_repo(repo_input: str, refresh_nonce: int = 0) -> CodebaseDoctor:
    """Clones/opens and scans a repository independently of LLM provider settings."""
    doctor = CodebaseDoctor(repo_path=repo_input, refresh=(refresh_nonce > 0))
    doctor.scan()
    return doctor


def _default_engine_index() -> int:
    """Chooses configured cloud provider if an env key exists, otherwise Offline Structural Analysis."""
    if os.getenv("GROQ_API_KEY"):
        return ENGINE_OPTIONS.index("Groq")
    if os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"):
        return ENGINE_OPTIONS.index("Google Gemini")
    if os.getenv("OPENAI_API_KEY"):
        return ENGINE_OPTIONS.index("OpenAI")
    return 0


_REPO_SCOPED_STATE_KEYS: Tuple[str, ...] = (
    "single_impact_report",
    "single_impact_file",
    "single_impact_repo",
    "single_test_execution",
    "single_saved_path",
    "changeset_report",
    "changeset_exec",
    "changeset_base",
    "changeset_repo",
    "diff_sim_files",
    "sim_files_selected",
    "export_bundle",
    "last_inc_scan",
    "session_rags",
    "impact_lang_filter",
    "impact_target_file",
    "export_target_select",
    "risk_filter_severity",
    "risk_filter_category",
)


def _clear_repo_scoped_state() -> None:
    """Clears repo-scoped analysis, diff, sync, export, and widget filter state."""
    for state_key in _REPO_SCOPED_STATE_KEYS:
        st.session_state.pop(state_key, None)
    st.session_state["sync_count"] = 0


def _set_repo_input(value: str) -> None:
    """Callback to update the sidebar repository text box cleanly."""
    st.session_state["repo_input"] = value


def _resolve_sidebar_llm() -> BaseLLMProvider:
    """Renders AI engine sidebar controls and builds the active LLM provider without touching repo cache."""
    st.sidebar.markdown("---")
    st.sidebar.subheader("AI Engine")

    if "ai_engine_select" not in st.session_state:
        st.session_state["ai_engine_select"] = ENGINE_OPTIONS[_default_engine_index()]

    selected_label = st.sidebar.selectbox(
        "AI Engine",
        options=ENGINE_OPTIONS,
        key="ai_engine_select",
        help="Offline Structural Analysis runs deterministically with no API keys. Cloud providers add deeper prose synthesis.",
    )
    provider_key = ENGINE_KEY_MAP[selected_label]

    api_key = ""
    effective_model: Optional[str] = None

    if provider_key == "offline":
        st.sidebar.caption(
            "Deterministic Graph-RAG and AST synthesis using repository structure, symbols, and static risks."
        )
        return get_llm_provider("offline")

    if provider_key == "ollama":
        ollama_model = st.sidebar.text_input("Ollama Model", value="llama3", key="ollama_model_input").strip() or "llama3"
        custom_override = st.sidebar.text_input(
            "Custom Model Override",
            value="",
            placeholder="Optional custom Ollama tag",
            key="ollama_model_override",
        ).strip()
        effective_model = custom_override or ollama_model
        provider = get_llm_provider("ollama", model_name=effective_model)
        is_up, status_msg = provider.is_available()
        if is_up:
            st.sidebar.success(status_msg)
        else:
            st.sidebar.info(f"{status_msg}. Start Ollama locally or switch to Offline Structural Analysis.")
        return provider

    env_var_map = {
        "groq": ("GROQ_API_KEY",),
        "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "openai": ("OPENAI_API_KEY",),
    }
    placeholder_map = {
        "groq": "Paste gsk_... key",
        "gemini": "Paste AI Studio key",
        "openai": "Paste sk-... key",
    }
    env_names = env_var_map[provider_key]
    has_env = any(bool(os.getenv(name)) for name in env_names)

    model_options = PROVIDER_MODELS[provider_key]
    selected_model = st.sidebar.selectbox(
        f"{selected_label} Model",
        options=model_options,
        index=0,
        key=f"model_select_{provider_key}",
    )
    custom_override = st.sidebar.text_input(
        "Custom Model Override",
        value="",
        placeholder="Optional model ID",
        key=f"model_override_{provider_key}",
    ).strip()
    effective_model = custom_override or selected_model

    with st.sidebar.expander("API Key Configuration", expanded=False):
        user_key = st.text_input(
            f"{selected_label} API Key",
            value="",
            placeholder="Configured in .env" if has_env else placeholder_map[provider_key],
            type="password",
            key=f"api_key_input_{provider_key}",
            help="Reads from .env by default; enter here only to override for this session.",
        ).strip()

    env_val = next((os.getenv(name, "") for name in env_names if os.getenv(name)), "")
    api_key = user_key or env_val
    if api_key:
        source_label = "session key" if user_key else ".env"
        st.sidebar.success(f"{selected_label} ready: {effective_model} ({source_label})")
    else:
        st.sidebar.info(
            f"No {env_names[0]} configured. Add a key in API Key Configuration or answers will fall back to offline analysis."
        )

    return get_llm_provider(
        provider_name=provider_key,
        api_key=api_key or None,
        model_name=effective_model,
    )


def _compute_language_counts(doctor: CodebaseDoctor) -> Dict[str, int]:
    """Computes language counts from indexed file hashes without walking disk redundantly."""
    if doctor.file_hashes:
        counts: Dict[str, int] = {}
        for rel_path in doctor.file_hashes:
            lang = RepoManager.detect_language(rel_path)
            counts[lang] = counts.get(lang, 0) + 1
        return dict(sorted(counts.items(), key=lambda x: x[1], reverse=True))
    return doctor.repo_manager.get_languages()


def _build_starter_questions(doctor: CodebaseDoctor) -> List[str]:
    """Generates repository-aware starter questions grounded in focus_file or top central symbols."""
    focus_file = doctor.repo_manager.focus_file
    top_symbols = doctor.graph.get_top_symbols(limit=3, exclude_tests=True)

    questions: List[str] = ["What does this repository do and how is it structured?"]
    if focus_file:
        questions.append(f"Explain {focus_file} and what depends on it.")
        questions.append(f"What security or logic risks exist in {focus_file}?")
    elif top_symbols:
        primary = top_symbols[0][0]
        questions.append(f"How does {primary.qualified_name} work and what calls it?")
        questions.append("What are the highest risk areas in this codebase?")
    else:
        questions.append("Which modules are central in the dependency graph?")
        questions.append("What are the highest risk areas in this codebase?")
    return questions


def _default_file_index(
    files: List[str],
    focus_file: Optional[str],
    doctor: Optional[CodebaseDoctor] = None,
) -> int:
    """Returns focus_file index if set, otherwise the most central non-__init__ file."""
    if not files:
        return 0
    if focus_file:
        norm_focus = focus_file.replace("\\", "/").lstrip("/")
        for idx, f in enumerate(files):
            if f.replace("\\", "/") == norm_focus:
                return idx
        for idx, f in enumerate(files):
            if f.replace("\\", "/").endswith(f"/{norm_focus}"):
                return idx

    if doctor is not None and doctor.graph is not None:
        in_degrees: Dict[str, int] = {}
        for node in doctor.graph.file_level_graph.nodes:
            norm_n = str(node).replace("\\", "/")
            in_degrees[norm_n] = doctor.graph.file_level_graph.in_degree(node)

        best_idx: Optional[int] = None
        best_score = -1
        for idx, f in enumerate(files):
            norm_f = f.replace("\\", "/")
            if Path(norm_f).name == "__init__.py":
                continue
            deg = in_degrees.get(norm_f, 0)
            if deg > best_score:
                best_score = deg
                best_idx = idx

        if best_idx is not None and best_score > 0:
            return best_idx

        for sym, _ in doctor.graph.get_top_symbols(limit=10, exclude_tests=True):
            sym_f = (sym.file_path or "").replace("\\", "/")
            if not sym_f or Path(sym_f).name == "__init__.py":
                continue
            for idx, f in enumerate(files):
                if f.replace("\\", "/") == sym_f:
                    return idx

    for idx, f in enumerate(files):
        if Path(f.replace("\\", "/")).name != "__init__.py":
            return idx
    return 0


def _render_html_report_bytes(doctor: CodebaseDoctor, report: Any, execution: Any = None) -> str:
    """Generates standalone HTML report via ReportGenerator using a temporary file without mutating the repo."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_html = Path(tmp_dir) / "report.html"
        doctor.reporter.export_html(report, tmp_html, execution)
        return tmp_html.read_text(encoding="utf-8")


# --- Sidebar: Repository Loader ---
st.sidebar.title("Codebase Knowledge Graph")
st.sidebar.caption("Repository Q&A, architecture mapping, blast radius prediction, and risk auditing.")

if "repo_input" not in st.session_state:
    st.session_state["repo_input"] = "demo_repo"
if "refresh_nonces" not in st.session_state:
    st.session_state["refresh_nonces"] = {}
if "sync_count" not in st.session_state:
    st.session_state["sync_count"] = 0

repo_input = st.sidebar.text_input(
    "Repository Path or Git URL",
    key="repo_input",
    help="Enter a local path or GitHub/GitLab/Bitbucket URL (including /tree/..., /blob/..., /src/..., or ssh://...).",
).strip()

preset_col1, preset_col2 = st.sidebar.columns(2)
with preset_col1:
    st.button("Demo Repo", key="preset_demo_repo", on_click=_set_repo_input, args=("demo_repo",), width="stretch")
with preset_col2:
    st.button("Workspace Root", key="preset_workspace", on_click=_set_repo_input, args=(".",), width="stretch")

ctrl_col1, ctrl_col2 = st.sidebar.columns(2)
with ctrl_col1:
    load_clicked = st.button("Load Repository", key="btn_load_repo", type="primary", width="stretch")
with ctrl_col2:
    refresh_clicked = st.button(
        "Refresh",
        key="btn_refresh_repo",
        width="stretch",
        help="Re-fetch remote clone and force a fresh scan.",
    )

if refresh_clicked and repo_input:
    nonces = st.session_state["refresh_nonces"]
    nonces[repo_input] = nonces.get(repo_input, 0) + 1
    _clear_repo_scoped_state()

active_llm = _resolve_sidebar_llm()

if not repo_input:
    st.info("Enter a local repository path or Git URL in the sidebar to begin.")
    st.stop()

refresh_nonce = st.session_state["refresh_nonces"].get(repo_input, 0)

try:
    with st.spinner(f"Indexing repository '{repo_input}'..."):
        doctor = load_indexed_repo(repo_input, refresh_nonce)
    stats = doctor.graph.get_stats()
except Exception as exc:
    st.error(f"Failed to load repository '{repo_input}': {exc}")
    st.info("Verify the local path or Git URL, branch name, subpath, and Git/network access.")
    st.stop()

current_repo_signature = (
    repo_input,
    str(doctor.scan_root),
    str(doctor.repo_manager.focus_file or ""),
    refresh_nonce,
)
previous_repo_signature = st.session_state.get("active_repo_signature")
if previous_repo_signature is not None and previous_repo_signature != current_repo_signature:
    _clear_repo_scoped_state()
st.session_state["active_repo_signature"] = current_repo_signature

with st.sidebar.expander("Repository Status & Sync", expanded=False):
    st.caption(f"Root: `{doctor.repo_root}`")
    if doctor.repo_manager.scope_subpath:
        st.caption(f"Scoped subpath: `{doctor.repo_manager.scope_subpath}`")
    if doctor.repo_manager.branch:
        st.caption(f"Branch: `{doctor.repo_manager.branch}`")
    if doctor.repo_manager.focus_file:
        st.caption(f"Focus file: `{doctor.repo_manager.focus_file}`")
    if doctor.repo_manager.is_cloned:
        cache_state = "cached checkout" if doctor.repo_manager.from_cache else "fresh clone"
        st.caption(f"Source: remote Git ({cache_state})")

    if st.button("Incremental Sync", key="btn_incremental_sync", width="stretch"):
        try:
            inc_res = doctor.scan(incremental=True)
            st.session_state["last_inc_scan"] = inc_res
            st.session_state["sync_count"] = st.session_state.get("sync_count", 0) + 1
            stats = doctor.graph.get_stats()
        except Exception as exc:
            st.error(f"Incremental scan failed: {exc}")

    if "last_inc_scan" in st.session_state:
        inc = st.session_state["last_inc_scan"]
        if inc.get("changed"):
            st.success(f"Synced: +{inc.get('added', 0)} ~{inc.get('modified', 0)} -{inc.get('deleted', 0)}")
        else:
            st.caption(f"Up-to-date ({inc.get('unchanged', 0)} files unchanged)")

# --- Main Header ---
scope_parts = [
    f"Files: {stats['total_files']}",
    f"Symbols: {stats['total_nodes']}",
    f"Edges: {stats['total_edges']}",
]
if doctor.repo_manager.branch:
    scope_parts.append(f"Branch: {doctor.repo_manager.branch}")
if doctor.repo_manager.scope_subpath:
    scope_parts.append(f"Scope: {doctor.repo_manager.scope_subpath}")
if doctor.repo_manager.focus_file:
    scope_parts.append(f"Focus: {doctor.repo_manager.focus_file}")

repo_display = html.escape(str(doctor.repo_manager.remote_url or doctor.repo_root), quote=True)
escaped_scope = " | ".join(html.escape(part, quote=True) for part in scope_parts)
st.markdown(
    f"""
    <div class="ckg-header">
        <div class="ckg-title">Codebase Knowledge Graph</div>
        <p class="ckg-subtitle">Repository: <code>{repo_display}</code> | {escaped_scope}</p>
    </div>
    """,
    unsafe_allow_html=True,
)

# --- Tabs ---
tab_ask, tab_arch, tab_impact, tab_diff, tab_risks, tab_export = st.tabs([
    "Ask Repository",
    "Architecture & Graph",
    "Change Impact & Tests",
    "Git Diff Review",
    "Risk Audit",
    "Export Reports",
])

# TAB 1: Ask Repository (Primary)
with tab_ask:
    st.subheader("Ask Repository")
    st.caption(
        "Multi-turn Q&A grounded in repository structure, AST symbols, call-graph dependencies, and static risk findings."
    )

    repo_chat_key = f"{doctor.scan_root}::{doctor.repo_manager.focus_file or ''}"
    if "chat_histories" not in st.session_state:
        st.session_state["chat_histories"] = {}
    if repo_chat_key not in st.session_state["chat_histories"]:
        st.session_state["chat_histories"][repo_chat_key] = []

    chat_history: List[Dict[str, Any]] = st.session_state["chat_histories"][repo_chat_key]

    starter_questions = _build_starter_questions(doctor)
    starter_cols = st.columns(len(starter_questions))
    clicked_starter: Optional[str] = None
    for idx, q_text in enumerate(starter_questions):
        with starter_cols[idx]:
            if st.button(q_text, key=f"starter_q_{idx}", width="stretch"):
                clicked_starter = q_text

    if chat_history:
        if st.button("Clear Conversation", key="btn_clear_chat"):
            st.session_state["chat_histories"][repo_chat_key] = []
            st.rerun()

    user_prompt = st.chat_input("Ask about repository purpose, symbol interactions, change impact, or risks...")
    pending_question = clicked_starter or user_prompt

    if pending_question and pending_question.strip():
        clean_q = pending_question.strip()
        prior_turns = [
            {"role": m["role"], "content": m["content"]}
            for m in chat_history
            if m.get("role") in ("user", "assistant") and m.get("content")
        ]
        session_rags = st.session_state.setdefault("session_rags", {})
        rag_cache_key = (repo_chat_key, id(doctor.graph), st.session_state.get("sync_count", 0))
        session_rag = session_rags.get(rag_cache_key)
        if session_rag is None:
            session_rag = GraphRAG(
                graph=doctor.graph,
                llm=active_llm,
                repo_manager=doctor.repo_manager,
                risks_by_file=doctor.risks_by_file,
            )
            session_rags[rag_cache_key] = session_rag
        else:
            session_rag.llm = active_llm

        with st.spinner("Retrieving graph context and generating response..."):
            resp = session_rag.answer_query(clean_q, history=prior_turns)

        chat_history.append({"role": "user", "content": clean_q})
        chat_history.append({
            "role": "assistant",
            "content": resp["answer"],
            "engine": resp.get("engine", type(active_llm).__name__),
            "retrieved_nodes": resp.get("retrieved_nodes", []),
            "retrieved_files": resp.get("retrieved_files", []),
            "context_summary": resp.get("context_summary", ""),
            "context_block": resp.get("context_block", ""),
            "used_fallback": resp.get("used_fallback", False),
            "provider_error": resp.get("provider_error"),
        })

    if not chat_history:
        st.info("Select a starter question above or ask anything about this repository below.")
    else:
        for msg_idx, msg in enumerate(chat_history):
            with st.chat_message(msg["role"]):
                if msg["role"] == "assistant":
                    if msg.get("used_fallback") and msg.get("provider_error"):
                        st.warning(
                            f"Cloud provider failed ({msg['provider_error']}). Displaying offline structural analysis."
                        )
                    st.markdown(msg["content"])

                    cited_files = msg.get("retrieved_files") or []
                    cited_nodes = msg.get("retrieved_nodes") or []
                    meta_parts = [f"Engine: {msg.get('engine', 'OfflineDoctorEngine')}"]
                    if cited_files:
                        meta_parts.append(f"Files: {', '.join(cited_files[:6])}")
                    if cited_nodes:
                        meta_parts.append(f"Symbols: {', '.join(cited_nodes[:6])}")
                    st.caption(" | ".join(meta_parts))

                    with st.expander("Retrieved Context Inspector", expanded=False):
                        if msg.get("context_summary"):
                            st.caption(msg["context_summary"])
                        nodes_md = ", ".join(f"`{n}`" for n in cited_nodes) if cited_nodes else "None"
                        files_md = ", ".join(f"`{f}`" for f in cited_files) if cited_files else "None"
                        st.markdown(f"**Cited Nodes:** {nodes_md}")
                        st.markdown(f"**Cited Files:** {files_md}")
                        if msg.get("context_block"):
                            st.text_area(
                                "Context Block",
                                value=msg["context_block"],
                                height=220,
                                key=f"ctx_block_{msg_idx}",
                                disabled=True,
                            )
                else:
                    st.markdown(msg["content"])


# TAB 2: Architecture & Graph
with tab_arch:
    st.subheader("Architecture & Dependency Graph")

    col_s1, col_s2, col_s3, col_s4 = st.columns(4)
    with col_s1:
        st.metric("Source Files", stats["total_files"])
    with col_s2:
        st.metric("Defined Symbols", stats["total_nodes"])
    with col_s3:
        st.metric("Dependency Edges", stats["total_edges"])
    with col_s4:
        st.metric("Circular Cycles", stats["circular_dependencies_count"])

    repo_langs = _compute_language_counts(doctor)
    if repo_langs:
        st.markdown("### Language Distribution")
        lang_rows = [
            {
                "Language": lang_name,
                "Files": count,
                "Share": f"{round(count / max(stats['total_files'], 1) * 100, 1)}%",
            }
            for lang_name, count in repo_langs.items()
        ]
        st.dataframe(lang_rows, width="stretch", hide_index=True)

    top_symbols = doctor.graph.get_top_symbols(limit=15, exclude_tests=True)
    if top_symbols:
        st.markdown("### Top Architectural Components (PageRank)")
        pr_rows = [
            {
                "Symbol": sym.qualified_name,
                "Type": sym.symbol_type.value,
                "Language": sym.language,
                "File": sym.file_path,
                "Complexity": sym.complexity,
                "PageRank Score": round(score, 4),
            }
            for sym, score in top_symbols
        ]
        st.dataframe(pr_rows, width="stretch", hide_index=True)

    st.markdown("### Interactive Architecture Graph")
    st.caption(
        "Modules, classes, and core symbols weighted by PageRank centrality. "
        "Hover for metrics, click a node to isolate its neighborhood, or switch between Force and Tree views."
    )
    arch_graph_html = doctor.generate_architecture_graph(height=620)
    _render_html_iframe(arch_graph_html, height=640)


# TAB 3: Change Impact & Tests
with tab_impact:
    st.subheader("Change Impact & Verification Tests")
    st.caption("Select any source file to compute its upstream blast radius, risk flags, and ephemeral verification tests.")

    all_source_files = doctor.repo_manager.get_source_files(exclude_tests=True)
    languages_found = _compute_language_counts(doctor)
    lang_options = ["All Languages"] + sorted(languages_found.keys())

    col_filter, col_file, col_opt = st.columns([1.5, 3.5, 1.5])
    with col_filter:
        selected_lang = st.selectbox("Language Filter", options=lang_options, index=0, key="impact_lang_filter")

    with col_file:
        if selected_lang == "All Languages":
            files = [doctor.repo_manager.get_relative_path(f) for f in all_source_files]
        else:
            files = [
                doctor.repo_manager.get_relative_path(f)
                for f in all_source_files
                if RepoManager.detect_language(str(f)) == selected_lang
            ]

        def _format_file_label(rel_p: str) -> str:
            return f"{rel_p} ({RepoManager.detect_language(rel_p)})"

        if not files:
            st.warning(f"No source files found for language: {selected_lang}")
            selected_file = None
        else:
            default_idx = _default_file_index(files, doctor.repo_manager.focus_file, doctor=doctor)
            selected_file = st.selectbox(
                "Target File",
                options=files,
                format_func=_format_file_label,
                index=default_idx,
                key="impact_target_file",
            )

    with col_opt:
        auto_run = st.checkbox("Run Ephemeral Tests", value=True, key="impact_auto_run")

    if st.button("Diagnose Change Impact", type="primary", disabled=selected_file is None, key="btn_diagnose_impact"):
        if selected_file:
            with st.spinner("Computing graph blast radius and running ephemeral verification tests..."):
                report = doctor.analyze_change(selected_file)
                st.session_state["single_impact_report"] = report
                st.session_state["single_impact_file"] = selected_file
                st.session_state["single_impact_repo"] = current_repo_signature
                st.session_state.pop("single_saved_path", None)
                if auto_run:
                    test_execution, _ = doctor.generate_and_run_tests(report, save_to_repo=False)
                    st.session_state["single_test_execution"] = test_execution
                else:
                    st.session_state["single_test_execution"] = None

    if (
        "single_impact_report" in st.session_state
        and selected_file == st.session_state.get("single_impact_file")
        and st.session_state.get("single_impact_repo") == current_repo_signature
    ):
        report = st.session_state["single_impact_report"]
        test_execution = st.session_state.get("single_test_execution")

        col_m1, col_m2, col_m3 = st.columns(3)
        with col_m1:
            st.metric("Blast Radius Score", f"{report.blast_radius_score} / 100")
        with col_m2:
            st.metric("Affected Components", len(report.affected_components))
        with col_m3:
            st.metric("Impacted Files", len(report.affected_files))

        st.markdown("### Blast Radius Graph")
        st.caption(
            "Click a node to isolate its dependency neighborhood, hover for complexity and risks, or switch Force/Tree views."
        )
        graph_html = doctor.generate_visual_graph(report, height=540)
        _render_html_iframe(graph_html, height=560)

        c1, c2 = st.columns([1, 1])
        with c1:
            st.markdown("### Blast Radius Tree")
            tree_text = doctor.impact_analyzer.format_tree(report)
            st.code(tree_text, language="text")

            st.markdown("### Risk Areas")
            if report.risk_areas:
                for r in report.risk_areas:
                    st.markdown(f"- **{r}**")
            else:
                st.caption("No static or structural risks detected.")

        with c2:
            st.markdown("### Suggested Verification Tests")
            for t in report.suggested_tests:
                st.markdown(f"- `{t}`")

            if st.button("Save Generated Suite to tests/", key="btn_save_tests_to_repo"):
                saved_exec, saved_path = doctor.generate_and_run_tests(report, save_to_repo=True)
                st.session_state["single_test_execution"] = saved_exec
                st.session_state["single_saved_path"] = str(saved_path)
                test_execution = saved_exec

            if st.session_state.get("single_saved_path"):
                st.success(f"Saved test suite to `{st.session_state['single_saved_path']}`")

            if test_execution:
                st.markdown("### Automated Pytest Results")
                status_color = "green" if test_execution.failed == 0 else "red"
                st.markdown(
                    f"**Status:** :{status_color}[{test_execution.passed}/{test_execution.total} Passed] "
                    f"({test_execution.skipped} skipped) in `{test_execution.duration_sec}s`"
                )
                test_table = [
                    {
                        "Test Function": res.test_name,
                        "Status": "PASS" if res.passed else ("SKIPPED" if res.skipped else "FAIL"),
                        "Duration": f"{res.duration_sec}s",
                        "Message": res.error_message or "-",
                    }
                    for res in test_execution.results
                ]
                st.dataframe(test_table, width="stretch", hide_index=True)


# TAB 4: Git Diff Review
with tab_diff:
    st.subheader("Git Diff & Changeset Review")
    st.caption("Inspect working tree changes, diff against a base ref, or simulate a multi-file changeset.")

    is_git = doctor.repo_manager.is_git_repo()
    all_repo_files = [doctor.repo_manager.get_relative_path(f) for f in doctor.repo_manager.get_source_files(exclude_tests=True)]

    if not is_git:
        st.info(
            f"Repository at `{doctor.repo_root}` is not a Git repository. "
            "Use Simulated Multi-File Changeset below to inspect combined blast radius."
        )
        source_mode = "Simulated Multi-File Changeset"
    else:
        source_mode = st.radio(
            "Changeset Source",
            options=["Git Working Tree Changes", "Git Diff against Base Ref", "Simulated Multi-File Changeset"],
            index=0,
            horizontal=True,
        )

    base_ref_val: Optional[str] = None
    simulated_files: Optional[List[str]] = None

    if source_mode == "Git Working Tree Changes":
        st.caption("Inspects uncommitted changes, staged changes, and untracked files (falling back to HEAD~1 if clean).")
    elif source_mode == "Git Diff against Base Ref":
        base_ref_val = st.text_input("Base Git Ref / Branch", value="main", help="e.g. main, master, HEAD~1")
    else:
        default_sim = st.session_state.get("sim_files_selected", all_repo_files[:2] if len(all_repo_files) >= 2 else all_repo_files)
        simulated_files = st.multiselect(
            "Select Modified Files in Simulated Changeset",
            options=all_repo_files,
            default=[f for f in default_sim if f in all_repo_files],
            key="diff_sim_files",
            help="Select two or more files to compute their aggregated blast radius.",
        )

    col_btn, col_opt = st.columns([2, 4])
    with col_opt:
        diff_auto_run = st.checkbox("Run Ephemeral Verification Tests", value=True, key="diff_auto_run")
    with col_btn:
        btn_label = "Analyze Simulated Changeset" if source_mode == "Simulated Multi-File Changeset" else "Analyze Git Changeset"
        if st.button(btn_label, type="primary", key="btn_diff_analyze"):
            with st.spinner("Analyzing changeset blast radius..."):
                try:
                    if source_mode == "Simulated Multi-File Changeset":
                        cs_report, cs_exec = doctor.analyze_diff(
                            run_tests=diff_auto_run,
                            changed_files=simulated_files or [],
                            save_to_repo=False,
                        )
                        st.session_state["changeset_base"] = "simulation"
                    else:
                        cs_report, cs_exec = doctor.analyze_diff(
                            base_ref=base_ref_val,
                            run_tests=diff_auto_run,
                            save_to_repo=False,
                        )
                        st.session_state["changeset_base"] = base_ref_val

                    st.session_state["changeset_report"] = cs_report
                    st.session_state["changeset_exec"] = cs_exec
                    st.session_state["changeset_repo"] = current_repo_signature
                except ValueError as err:
                    st.error(f"Git Diff Error: {err}")
                except Exception as ex:
                    st.error(f"Analysis Error: {ex}")

    if "changeset_report" in st.session_state and st.session_state.get("changeset_repo") == current_repo_signature:
        cs_report = st.session_state["changeset_report"]
        cs_exec = st.session_state.get("changeset_exec")
        cs_base = st.session_state.get("changeset_base")

        if not cs_report.changed_files:
            st.info(f"No changed files detected against '{cs_base or 'HEAD'}'.")
        else:
            col_m1, col_m2, col_m3, col_m4 = st.columns(4)
            with col_m1:
                st.metric("Modified Files", len(cs_report.changed_files))
            with col_m2:
                st.metric("Aggregated Blast Radius", f"{cs_report.blast_radius_score} / 100")
            with col_m3:
                st.metric("Downstream Dependents", len(cs_report.affected_components))
            with col_m4:
                st.metric("Downstream Files", len(cs_report.affected_files))

            with st.expander(f"Modified Files & Git Diff ({len(cs_report.changed_files)} files)"):
                for cf in cs_report.changed_files:
                    st.markdown(f"- `{cf}` ({RepoManager.detect_language(cf)})")
                if cs_base != "simulation":
                    diff_text = doctor.repo_manager.get_git_diff(base_ref=cs_base)
                    if diff_text:
                        st.code(diff_text[:5000] + ("\n... (truncated)" if len(diff_text) > 5000 else ""), language="diff")

            st.markdown("### Changeset Blast Radius Graph")
            st.caption(
                "Click a node to isolate its dependency neighborhood, hover for details, or switch Force/Tree views."
            )
            cs_graph_html = doctor.generate_visual_graph(cs_report, height=540)
            _render_html_iframe(cs_graph_html, height=560)

            col_c1, col_c2 = st.columns([1, 1])
            with col_c1:
                st.markdown("### Combined Blast Radius Tree")
                tree_str = doctor.impact_analyzer.format_changeset_tree(cs_report)
                st.code(tree_str, language="text")

                st.markdown("### Aggregated Risk Areas")
                if cs_report.risk_areas:
                    for r in cs_report.risk_areas:
                        st.markdown(f"- **{r}**")
                else:
                    st.caption("No high-severity logic or security risks detected.")

            with col_c2:
                st.markdown("### Suggested Verification Tests")
                for t in cs_report.suggested_tests:
                    st.markdown(f"- `{t}`")

                if cs_exec:
                    st.markdown("### Automated Pytest Results")
                    status_color = "green" if cs_exec.failed == 0 else "red"
                    st.markdown(
                        f"**Status:** :{status_color}[{cs_exec.passed}/{cs_exec.total} Passed] "
                        f"({cs_exec.skipped} skipped) in `{cs_exec.duration_sec}s`"
                    )
                    test_table = [
                        {
                            "Test Function": res.test_name,
                            "Status": "PASS" if res.passed else ("SKIPPED" if res.skipped else "FAIL"),
                            "Duration": f"{res.duration_sec}s",
                            "Message": res.error_message or "-",
                        }
                        for res in cs_exec.results
                    ]
                    st.dataframe(test_table, width="stretch", hide_index=True)

            st.markdown("---")
            st.markdown("### PR Review Comment Export")
            pr_md = doctor.generate_pr_markdown(cs_report, cs_exec)
            col_d_btn, col_d_view = st.columns([1.5, 3.5])
            with col_d_btn:
                st.download_button(
                    label="Download PR Comment (Markdown)",
                    data=pr_md,
                    file_name="pr_blast_radius_report.md",
                    mime="text/markdown",
                    type="primary",
                    width="stretch",
                )
            with col_d_view:
                with st.expander("Preview GitHub PR Comment"):
                    st.code(pr_md, language="markdown")


# TAB 5: Risk Audit
with tab_risks:
    st.subheader("Static Security & Logic Risk Audit")
    st.caption("Displays scan-cached findings across Python, C/C++/Arduino, JavaScript/TypeScript, SQL, and Shell.")

    all_risks = doctor.get_all_risks()
    if not all_risks:
        st.success("No security or logic risks detected.")
    else:
        severities = sorted({r.severity.value for r in all_risks})
        categories = sorted({r.category.value for r in all_risks})

        flt_col1, flt_col2 = st.columns(2)
        with flt_col1:
            selected_severities = st.multiselect(
                "Filter by Severity",
                options=severities,
                default=severities,
                key="risk_filter_severity",
            )
        with flt_col2:
            selected_categories = st.multiselect(
                "Filter by Category",
                options=categories,
                default=categories,
                key="risk_filter_category",
            )

        filtered_risks = [
            r for r in all_risks
            if r.severity.value in selected_severities and r.category.value in selected_categories
        ]

        r_m1, r_m2, r_m3 = st.columns(3)
        with r_m1:
            st.metric("Total Matching Risks", len(filtered_risks))
        with r_m2:
            high_crit = sum(1 for r in filtered_risks if r.severity.value in ("CRITICAL", "HIGH"))
            st.metric("Critical / High", high_crit)
        with r_m3:
            st.metric("Affected Files", len({r.file_path for r in filtered_risks}))

        risk_rows = [
            {
                "Severity": r.severity.value,
                "Category": r.category.value,
                "Title": r.title,
                "File": r.file_path,
                "Language": RepoManager.detect_language(r.file_path),
                "Line": r.line_number or "-",
                "Remediation": r.remediation or "-",
            }
            for r in filtered_risks
        ]
        st.dataframe(risk_rows, width="stretch", hide_index=True)


# TAB 6: Export Reports
with tab_export:
    st.subheader("Export Executive Reports")
    st.caption("Generate self-contained Markdown and HTML impact reports without modifying the target repository.")

    all_export_files = [
        doctor.repo_manager.get_relative_path(f)
        for f in doctor.repo_manager.get_source_files(exclude_tests=True)
    ]

    if all_export_files:
        default_export_idx = _default_file_index(all_export_files, doctor.repo_manager.focus_file)
        export_target = st.selectbox(
            "Report Target",
            options=all_export_files,
            format_func=lambda x: f"{x} ({RepoManager.detect_language(x)})",
            index=default_export_idx,
            key="export_target_select",
        )
        include_tests = st.checkbox(
            "Run ephemeral verification tests and include results in export",
            value=False,
            key="export_include_tests",
        )

        sync_count = st.session_state.get("sync_count", 0)
        current_export_key = (
            repo_input,
            str(doctor.scan_root),
            refresh_nonce,
            sync_count,
            export_target,
            include_tests,
        )

        if st.button("Generate Export Reports", type="primary", key="btn_generate_exports"):
            with st.spinner("Generating Markdown and HTML reports..."):
                rep = doctor.analyze_change(export_target)
                exec_res = None
                if include_tests:
                    exec_res, _ = doctor.generate_and_run_tests(rep, save_to_repo=False)
                md_doc = doctor.reporter.generate_markdown(rep, exec_res)
                html_doc = _render_html_report_bytes(doctor, rep, exec_res)
                st.session_state["export_bundle"] = {
                    "key": current_export_key,
                    "target": export_target,
                    "md": md_doc,
                    "html": html_doc,
                    "has_tests": exec_res is not None,
                }

        bundle = st.session_state.get("export_bundle")
        if bundle and bundle.get("key") == current_export_key:
            dl_col1, dl_col2 = st.columns(2)
            with dl_col1:
                st.download_button(
                    label="Download Markdown Report",
                    data=bundle["md"],
                    file_name=f"codebase_doctor_report_{Path(export_target).stem}.md",
                    mime="text/markdown",
                    width="stretch",
                )
            with dl_col2:
                st.download_button(
                    label="Download HTML Report",
                    data=bundle["html"],
                    file_name=f"codebase_doctor_report_{Path(export_target).stem}.html",
                    mime="text/html",
                    width="stretch",
                )
        elif bundle is not None:
            st.info("Target, test option, or repository state changed. Click Generate Export Reports to update.")
        else:
            st.caption("Click Generate Export Reports to prepare Markdown and HTML downloads.")
    else:
        st.info("No source files available for report export.")
