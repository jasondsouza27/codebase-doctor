"""Codebase Doctor dashboard. Run with: streamlit run app.py"""

import os
from pathlib import Path

import streamlit as st

from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.llm_provider import get_llm_provider
from codebase_doctor.repo_manager import RepoManager
from codebase_doctor.reporter import (
    NO_RISKS, NO_TESTS, change_scope, dependents_tree, findings, md_code, md_text, outcome_rows, outcome_summary,
)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# label -> (provider key, default model, env var holding the API key)
PROVIDERS = {
    "Offline (graph only, no API key)": ("offline", "", None),
    "Anthropic": ("anthropic", "claude-sonnet-5-5", "ANTHROPIC_API_KEY"),
    "OpenAI": ("openai", "gpt-5-mini", "OPENAI_API_KEY"),
    "Groq": ("groq", "openai/gpt-oss-120b", "GROQ_API_KEY"),
    "Google Gemini": ("gemini", "gemini-2.5-flash", "GEMINI_API_KEY"),
    "Ollama (local)": ("ollama", "qwen2.5-coder", None),
}
BLAST_HELP = "Percentage of the other non-test files that could be affected."
RUN_TESTS = "Run generated tests"
RUN_TESTS_HELP = "Imports and runs code from the analysed repository. Leave off for code you don't trust."

st.set_page_config(page_title="Codebase Doctor", layout="wide")


# ------------------------------------------------------------------------- helpers
# Names, paths and messages come from the analysed repository: st.markdown and the
# st.error/st.info family render Markdown, so wrap them in md_code or md_text.

@st.cache_resource(show_spinner="Scanning repository...")
def load_doctor(repo_path: str, provider: str, api_key: str, model_name: str) -> CodebaseDoctor:
    llm = get_llm_provider(provider_name=provider, api_key=api_key or None, model_name=model_name or None)
    doctor = CodebaseDoctor(repo_path=repo_path, llm=llm)
    doctor.scan()
    return doctor


@st.cache_data(show_spinner="Checking for risks...")
def scan_risks(_doctor: CodebaseDoctor, repo_root: str, file_hashes: dict) -> list:
    """Findings for every file; repo_root and file_hashes are the cache key."""
    repo = _doctor.repo_manager
    risks = []
    for path in repo.get_source_files():
        rel = repo.get_relative_path(path)
        risks.extend(_doctor.risk_analyzer.analyze_file(rel, repo.read_file(str(path))))
    return risks


def show_graph(page: str, height: int) -> None:
    if hasattr(st, "iframe"):
        st.iframe(page, height=height)
    else:  # Streamlit before st.iframe took HTML
        import streamlit.components.v1 as components
        components.html(page, height=height)


def show_metrics(values: dict) -> None:
    for column, (label, value) in zip(st.columns(len(values)), values.items()):
        column.metric(label, value, help=BLAST_HELP if label == "Blast radius" else None)


def show_report(report, execution) -> None:
    """Graph, affected components, findings and generated tests, for one file or a changeset."""
    show_graph(doctor.generate_visual_graph(report, height=520), height=530)
    left, right = st.columns(2)
    with left:
        st.markdown("#### Affected components")
        st.code(dependents_tree(report), language="text")
        st.markdown("#### Risk findings")
        lines = [
            f"- {severity} {md_text(title)}" + (f" at {md_code(where)}" if where else "")
            for severity, title, where in findings(report)
        ]
        st.markdown("\n".join(lines) or NO_RISKS)
    with right:
        st.markdown("#### Generated tests")
        if not report.suggested_tests:
            st.caption(NO_TESTS)
        elif execution and execution.total:
            (st.error if execution.failed else st.success)(outcome_summary(execution))
            st.dataframe(
                [{"Status": s, "Test": name, "Reason": why} for s, name, why in outcome_rows(execution)],
                hide_index=True,
            )
        else:
            st.caption("Not run.")
            st.markdown("\n".join(f"- {md_code(t)}" for t in report.suggested_tests))


def run_tests_checkbox(tab: str) -> bool:
    """Off for a repository opened from a URL. The key names the repository, so a tick isn't kept for the next one."""
    return st.checkbox(RUN_TESTS, value=repo.remote_url is None, help=RUN_TESTS_HELP,
                       key=f"{tab}_run_tests:{doctor.repo_root}")


def with_language(rel_path: str) -> str:
    return f"{rel_path}  [{repo.detect_language(rel_path)}]"


# ------------------------------------------------------------------------- sidebar

st.sidebar.title("Codebase Doctor")
repo_choice = st.sidebar.text_input(
    "Repository path or Git URL", value="demo_repo",
    help="The URL of a branch or folder (.../tree/main/src) limits the analysis to it. "
         "The URL of a file (.../blob/main/app.py) selects that file.",
).strip()
provider, default_model, key_env = PROVIDERS[st.sidebar.selectbox(
    "LLM for the Ask tab", options=list(PROVIDERS),
    help="Only the Ask tab uses an LLM. Scanning, impact analysis and test generation do not.",
)]
api_key = model = ""
if provider != "offline":
    model = st.sidebar.text_input("Model", value=default_model)
if key_env:
    env_key = os.getenv(key_env, "")
    override = st.sidebar.text_input(
        f"{key_env} (optional override)", type="password",
        placeholder="read from environment" if env_key else "paste key",
    )
    api_key = override.strip() or env_key
    if not api_key:
        st.sidebar.warning(f"{key_env} is not set. Answers will come from the graph only.")
elif provider == "ollama":
    is_up, status = get_llm_provider(provider, model_name=model).is_available()
    (st.sidebar.success if is_up else st.sidebar.error)(md_text(status))

try:
    doctor = load_doctor(repo_choice, provider, api_key, model)
except Exception as exc:
    st.error(f"Could not scan {md_code(repo_choice)}: {md_text(exc)}")
    st.stop()
repo = doctor.repo_manager

# Results describe one scan of one repository; drop them when either changes.
RESULTS = ("impact", "diff", "export")
if st.session_state.get("repo_root") != str(doctor.repo_root):
    st.session_state["repo_root"] = str(doctor.repo_root)
    for key in RESULTS:
        st.session_state.pop(key, None)

rescan, rebuild = st.sidebar.columns(2)
if rescan.button("Rescan", help="Re-parse only the files whose content changed."):
    result = doctor.scan(incremental=True)
    for key in RESULTS:
        st.session_state.pop(key, None)
    st.sidebar.info(
        f"{result['added']} added, {result['modified']} modified, {result['deleted']} deleted, "
        f"{result['unchanged']} unchanged."
    )
if rebuild.button("Full rebuild", help="Discard the graph and parse every file again."):
    load_doctor.clear()
    st.session_state.pop("repo_root", None)
    st.rerun()
if repo.is_cloned and st.sidebar.button("Fetch latest", help="Update the cached clone of this URL."):
    try:
        with st.spinner("Fetching..."):
            RepoManager(repo_choice, refresh=True)
    except Exception as exc:
        st.sidebar.error(md_text(exc))
    else:
        load_doctor.clear()
        st.session_state.pop("repo_root", None)
        st.rerun()

stats = doctor.graph.get_stats()
source_files = [repo.get_relative_path(f) for f in repo.get_source_files(exclude_tests=True)]
if repo.focus_file in doctor.file_hashes and repo.focus_file not in source_files:
    source_files.append(repo.focus_file)  # the URL named a test file
imported_by = doctor.graph.file_level_graph.in_degree
most_used = sorted(source_files, key=lambda f: -(imported_by(f) if f in doctor.graph.file_level_graph else 0))

st.title("Codebase Doctor")
st.caption(f"{md_code(repo.remote_url or doctor.repo_root.name)}: {stats['total_files']} files, "
           f"{stats['total_nodes']} symbols, {stats['total_edges']} dependencies")

impact_tab, diff_tab, ask_tab, risks_tab, architecture_tab, export_tab = st.tabs(
    ["Impact", "Diff", "Ask", "Risks", "Architecture", "Export"]
)

with impact_tab:
    st.caption("Pick a file to see what depends on it.")
    language_col, file_col = st.columns([1, 3])
    language = language_col.selectbox("Language", ["All", *sorted(repo.get_languages())])
    choices = [f for f in source_files if language in ("All", repo.detect_language(f))]
    first = next((choices.index(f) for f in (repo.focus_file, *most_used) if f in choices), 0)
    target = file_col.selectbox("File to change", choices, index=first, format_func=with_language)
    run_tests = run_tests_checkbox("impact")

    if st.button("Analyze impact", type="primary", disabled=target is None, key="impact_button"):
        with st.spinner("Analyzing..."):
            report = doctor.analyze_change(target)
            execution = doctor.generate_and_run_tests(report)[0] if run_tests else None
            st.session_state["impact"] = (target, report, execution)

    if "impact" in st.session_state and st.session_state["impact"][0] == target:
        _, report, execution = st.session_state["impact"]
        show_metrics({
            "Blast radius": f"{report.blast_radius_score}%",
            "Affected files": len(report.affected_files),
            "Affected components": len(report.affected_components),
        })
        show_report(report, execution)

with diff_tab:
    st.caption("See what a set of changes affects, and export the result as a pull request comment.")
    WORKING_TREE, BASE_REF, CHOSEN = "Working tree changes", "Compare with a branch or commit", "Chosen files"
    if repo.is_git_repo():
        source = st.radio("Changes to analyze", [WORKING_TREE, BASE_REF, CHOSEN], horizontal=True)
    else:
        st.info("This is not a Git repository, so choose the files to treat as changed.")
        source = CHOSEN
    base_ref = st.text_input("Branch or commit", value="main") if source == BASE_REF else None
    chosen = st.multiselect("Changed files", source_files, default=most_used[:2]) if source == CHOSEN else None
    run_diff_tests = run_tests_checkbox("diff")

    if st.button("Analyze changes", type="primary", key="diff_button"):
        with st.spinner("Analyzing..."):
            try:
                result = doctor.analyze_diff(base_ref=base_ref, run_tests=run_diff_tests, changed_files=chosen)
                st.session_state["diff"] = (*result, source)
            except Exception as exc:
                st.session_state.pop("diff", None)
                st.error(f"Could not analyze the changes: {md_text(exc)}")

    if "diff" in st.session_state:
        report, execution, analyzed = st.session_state["diff"]
        if not report.changed_files:
            st.info("No changed files found.")
        else:
            show_metrics({
                "Changed files": len(report.changed_files),
                "Blast radius": f"{report.blast_radius_score}%",
                "Affected files": len(report.affected_files),
                "Affected components": len(report.affected_components),
            })
            with st.expander("Changed files and diff"):
                st.markdown("\n".join(
                    f"- {md_code(f)}: {md_text(change_scope(report.per_file_reports.get(f)))}"
                    for f in report.changed_files
                ))
                diff_text = repo.get_git_diff(base_ref=report.base_ref) if analyzed != CHOSEN else ""
                if diff_text:
                    st.code(diff_text[:5000] + ("\n... (truncated)" if len(diff_text) > 5000 else ""), language="diff")
            show_report(report, execution)

            comment = doctor.generate_pr_markdown(report, execution)
            st.markdown("#### Pull request comment")
            st.download_button("Download Markdown", comment, file_name="pr_comment.md", mime="text/markdown")
            with st.expander("Preview source"):
                st.code(comment, language="markdown")

with ask_tab:
    st.caption("Questions are matched to symbols in the graph. With an LLM selected, their callers, callees "
               "and source are sent to it; otherwise the graph facts are shown directly.")
    question = st.text_input("Question", placeholder="What calls process_payment?")
    if st.button("Ask", type="primary", key="ask_button") and question.strip():
        with st.spinner("Looking it up..."):
            response = doctor.ask(question)
        # Answers are Markdown and may quote the repository: don't let them load remote images.
        st.markdown(response["answer"].replace("![", "!\\["))
        with st.expander("Context used"):
            st.markdown("Matched symbols: " + ", ".join(map(md_code, response["retrieved_nodes"])))
            st.code(response["context_block"], language="text")

with risks_tab:
    st.caption("Rule-based checks. Expect false positives: these are places to look, not verdicts.")
    risks = scan_risks(doctor, str(doctor.repo_root), doctor.file_hashes)
    if not risks:
        st.success(NO_RISKS)
    else:
        st.markdown(f"{len(risks)} findings")
        st.dataframe([
            {
                "Severity": r.severity.value,
                "Category": r.category.value,
                "Finding": r.title,
                "File": r.file_path,
                "Line": r.line_number,
                "Suggested fix": r.remediation,
            }
            for r in risks
        ], hide_index=True)

with architecture_tab:
    show_metrics({
        "Source files": stats["total_files"],
        "Graph nodes": stats["total_nodes"],
        "Dependencies": stats["total_edges"],
        "Import cycles": stats["circular_dependencies_count"],
    })
    st.markdown("#### File dependencies")
    show_graph(doctor.generate_architecture_graph(height=600), height=610)
    left, right = st.columns(2)
    with left:
        st.markdown("#### Most central symbols")
        ranked = sorted(doctor.graph.compute_pagerank().items(), key=lambda item: -item[1])
        in_repo = [(name, score) for name, score in ranked if name in doctor.graph.symbols_by_name]
        st.dataframe([{"Symbol": n, "PageRank": round(score, 4)} for n, score in in_repo[:10]], hide_index=True)
    with right:
        st.markdown("#### Languages")
        st.dataframe([{"Language": k, "Files": n} for k, n in repo.get_languages().items()], hide_index=True)

with export_tab:
    st.caption("Save an impact report for one file.")
    export_target = st.selectbox("File", source_files, index=source_files.index(most_used[0]) if most_used else 0,
                                 format_func=with_language, key="export_file")
    run_export_tests = run_tests_checkbox("export")
    if st.button("Create report", type="primary", disabled=export_target is None, key="export_button"):
        with st.spinner("Analyzing..."):
            report = doctor.analyze_change(export_target)
            execution = doctor.generate_and_run_tests(report)[0] if run_export_tests else None
            st.session_state["export"] = (
                export_target,
                doctor.reporter.generate_markdown(report, execution),
                doctor.reporter.render_html(report, execution),
            )
    if "export" in st.session_state and st.session_state["export"][0] == export_target:
        _, markdown, page = st.session_state["export"]
        name = f"codebase_doctor_{Path(export_target).stem}"
        st.download_button("Download Markdown", markdown, file_name=f"{name}.md", mime="text/markdown", key="export_md")
        st.download_button("Download HTML", page, file_name=f"{name}.html", mime="text/html", key="export_html")
