"""
Codebase Doctor CLI
Provides repository cloning, structural scanning, change impact analysis,
Graph-RAG Q&A, risk auditing, and git diff inspection.
"""

import sys
from pathlib import Path
from typing import Optional

import click
from rich.console import Console
from rich.table import Table

from codebase_doctor.doctor import CodebaseDoctor

console = Console(highlight=False)


def _configure_stdio_utf8() -> None:
    """Configures UTF-8 stdout/stderr on Windows during CLI execution (never at import time)."""
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8")
                except Exception:
                    pass


@click.group()
def main() -> None:
    """Codebase Knowledge Graph: Understand architecture, blast radiuses, and risks."""
    _configure_stdio_utf8()


@main.command()
@click.argument("url")
@click.option("--target", "-t", default=None, help="Target local directory to clone into")
@click.option("--refresh", is_flag=True, default=False, help="Refresh an already cached repository checkout")
def clone(url: str, target: Optional[str], refresh: bool) -> None:
    """Clones a remote GitHub/Git repository for analysis."""
    console.print(f"[bold cyan]Cloning repository:[/] {url}")
    from codebase_doctor.repo_manager import RepoManager

    mgr = RepoManager(root_path=url, clone_dir=target, refresh=refresh)
    console.print(f"[green]Repository ready at:[/] {mgr.root_path}")


@main.command()
@click.option("--repo", "-r", default=".", help="Path to repository root or remote Git URL")
@click.option("--incremental", "-i", is_flag=True, default=False, help="Perform incremental scan of changed files only")
@click.option("--refresh", is_flag=True, default=False, help="Force refresh of cached remote repository")
def scan(repo: str, incremental: bool, refresh: bool) -> None:
    """Parses codebase and prints architecture and graph statistics."""
    if any(str(repo).startswith(p) for p in ("http://", "https://", "git@", "github.com/", "gitlab.com/")):
        console.print(f"[bold yellow]Preparing remote repository:[/] {repo}")
    scan_mode = "Incremental" if incremental else "Full"
    console.print(f"[bold cyan]{scan_mode} scanning codebase at:[/] {repo}")
    doctor = CodebaseDoctor(repo_path=repo, console=console, refresh=refresh)
    stats = doctor.scan(incremental=incremental)

    if stats.get("incremental"):
        console.print(
            f"[bold green]Incremental delta:[/] "
            f"+{stats.get('added', 0)} added, "
            f"~{stats.get('modified', 0)} modified, "
            f"-{stats.get('deleted', 0)} deleted, "
            f"{stats.get('unchanged', 0)} unchanged."
        )

    table = Table(title="Codebase Architecture Overview")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", style="bold green")

    table.add_row("Total Files Indexed", str(stats["total_files"]))
    table.add_row("Total Code Symbols (Classes/Functions)", str(stats["total_nodes"]))
    table.add_row("Total Dependency Relationships", str(stats["total_edges"]))
    table.add_row("Inter-file Dependencies", str(stats["total_file_dependencies"]))
    table.add_row("Circular Import Cycles", str(stats["circular_dependencies_count"]))

    console.print(table)

    languages = stats.get("languages", {}) or doctor.repo_manager.get_languages()
    if languages:
        lang_table = Table(title="Polyglot Language Distribution")
        lang_table.add_column("Language", style="magenta")
        lang_table.add_column("Files", style="bold cyan")
        lang_table.add_column("Share", style="green")
        total_files = max(stats["total_files"], 1)
        for lang_name, count in languages.items():
            pct = f"{round(count / total_files * 100, 1)}%"
            lang_table.add_row(lang_name, str(count), pct)
        console.print(lang_table)

    top_symbols = doctor.graph.get_top_symbols(limit=5, exclude_tests=True)
    if top_symbols:
        central_table = Table(title="Top 5 Critical Core Components (PageRank Centrality)")
        central_table.add_column("Component", style="yellow")
        central_table.add_column("Location", style="dim")
        central_table.add_column("Centrality Score", style="bold white")
        for sym, score in top_symbols:
            central_table.add_row(sym.qualified_name, sym.file_path, f"{score:.4f}")
        console.print(central_table)


@main.command()
@click.argument("target")
@click.option("--repo", "-r", default=".", help="Path to repository root or remote Git URL")
@click.option("--run-tests/--no-tests", default=True, help="Automatically generate and run tests")
@click.option("--export-md", default=None, help="Path to export Markdown report")
@click.option("--export-html", default=None, help="Path to export HTML report")
@click.option("--refresh", is_flag=True, default=False, help="Force refresh of cached remote repository")
@click.option("--save-tests", is_flag=True, default=False, help="Save generated tests inside target repository tests/")
@click.option("--output-dir", default=None, help="Explicit directory to write generated tests")
def impact(
    target: str,
    repo: str,
    run_tests: bool,
    export_md: Optional[str],
    export_html: Optional[str],
    refresh: bool,
    save_tests: bool,
    output_dir: Optional[str],
) -> None:
    """Predicts blast radius, risk areas, and tests when modifying TARGET."""
    doctor = CodebaseDoctor(repo_path=repo, console=console, refresh=refresh)
    resolved_output_dir = Path(output_dir) if output_dir else None
    report, execution = doctor.run_full_diagnosis(
        target,
        auto_run_tests=run_tests,
        output_dir=resolved_output_dir,
        save_to_repo=save_tests,
    )

    if export_md:
        md_path = Path(export_md)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_content = doctor.reporter.generate_markdown(report, execution)
        md_path.write_text(md_content, encoding="utf-8")
        console.print(f"[green]Markdown report saved to:[/] {export_md}")

    if export_html:
        doctor.reporter.export_html(report, Path(export_html), execution)
        console.print(f"[green]HTML report saved to:[/] {export_html}")


@main.command()
@click.argument("question")
@click.option("--repo", "-r", default=".", help="Path to repository root or remote Git URL")
@click.option(
    "--provider",
    default="auto",
    help="LLM provider (auto, groq, gemini, openai, ollama, offline)",
)
@click.option("--model", default=None, help="Override model name for the selected provider")
@click.option("--refresh", is_flag=True, default=False, help="Force refresh of cached remote repository")
def ask(question: str, repo: str, provider: str, model: Optional[str], refresh: bool) -> None:
    """Ask an architectural question using Graph-Augmented RAG."""
    console.print(f"[bold cyan]Question:[/] {question}")
    doctor = CodebaseDoctor(
        repo_path=repo,
        console=console,
        provider=provider,
        model_name=model,
        refresh=refresh,
    )
    res = doctor.ask(question)

    if res.get("used_fallback") and res.get("provider_error"):
        console.print(
            f"[yellow]Provider fallback active ({res['provider_error']}). "
            "Showing offline structural analysis.[/yellow]"
        )

    console.print(f"[dim]Engine: {res.get('engine', type(doctor.llm).__name__)}[/dim]")
    console.print(f"\n[bold green]Answer:[/bold green]\n{res['answer']}")
    if res.get("retrieved_nodes"):
        console.print(f"\n[dim]Retrieved graph nodes: {', '.join(res['retrieved_nodes'])}[/dim]")
    if res.get("retrieved_files"):
        console.print(f"[dim]Cited files: {', '.join(res['retrieved_files'])}[/dim]")


@main.command()
@click.option("--repo", "-r", default=".", help="Path to repository root or remote Git URL")
@click.option("--refresh", is_flag=True, default=False, help="Force refresh of cached remote repository")
def risks(repo: str, refresh: bool) -> None:
    """Scans codebase for security, business-logic, and static risks."""
    doctor = CodebaseDoctor(repo_path=repo, console=console, refresh=refresh)
    all_risks = doctor.get_all_risks()

    if not all_risks:
        console.print("[green]No high-severity security or logic risks detected.[/green]")
        return

    table = Table(title=f"Detected Risks & Vulnerabilities ({len(all_risks)} issues)")
    table.add_column("Severity", style="bold")
    table.add_column("Category", style="cyan")
    table.add_column("Title", style="white")
    table.add_column("File:Line", style="dim")

    for r in all_risks:
        sev_color = "red" if r.severity.value in ("CRITICAL", "HIGH") else "yellow"
        table.add_row(
            f"[{sev_color}]{r.severity.value}[/{sev_color}]",
            r.category.value,
            r.title,
            f"{r.file_path}:{r.line_number or '-'}",
        )

    console.print(table)


@main.command()
@click.option("--repo", "-r", default=".", help="Path to repository root or remote Git URL")
@click.option("--base", "-b", default=None, help="Base Git ref or branch to diff against (e.g. main, HEAD~1)")
@click.option("--run-tests/--no-tests", default=True, help="Automatically generate and run tests for impacted components")
@click.option("--export-pr", default=None, help="Path to export GitHub PR comment markdown")
@click.option("--export-html", default=None, help="Path to export HTML report")
@click.option("--refresh", is_flag=True, default=False, help="Force refresh of cached remote repository")
@click.option("--save-tests", is_flag=True, default=False, help="Save generated tests inside target repository tests/")
@click.option("--output-dir", default=None, help="Explicit directory to write generated tests")
def diff(
    repo: str,
    base: Optional[str],
    run_tests: bool,
    export_pr: Optional[str],
    export_html: Optional[str],
    refresh: bool,
    save_tests: bool,
    output_dir: Optional[str],
) -> None:
    """Inspects git changes (working tree or branch diff) and calculates changeset blast radius."""
    doctor = CodebaseDoctor(repo_path=repo, console=console, refresh=refresh)

    if not doctor.repo_manager.is_git_repo():
        console.print(f"[bold red]Not a git repository:[/] {doctor.repo_root}")
        return

    desc = f"branch diff against '{base}'" if base else "uncommitted changes in working tree"
    console.print(f"[bold cyan]Inspecting git changeset ({desc}) at:[/] {doctor.repo_root}")

    resolved_output_dir = Path(output_dir) if output_dir else None
    try:
        report, execution = doctor.analyze_diff(
            base_ref=base,
            run_tests=run_tests,
            output_dir=resolved_output_dir,
            save_to_repo=save_tests,
        )
    except ValueError as e:
        console.print(f"[bold red]Git reference error:[/] {e}")
        return

    if not report.changed_files:
        console.print(
            f"[bold yellow]No changed files detected in git working tree or against '{base or 'HEAD'}'.[/]"
        )
        return

    doctor.reporter.print_terminal_changeset_report(report, execution)

    if export_pr:
        pr_md = doctor.generate_pr_markdown(report, execution)
        pr_path = Path(export_pr)
        pr_path.parent.mkdir(parents=True, exist_ok=True)
        pr_path.write_text(pr_md, encoding="utf-8")
        console.print(f"[green]GitHub PR comment markdown saved to:[/] {export_pr}")

    if export_html:
        doctor.reporter.export_changeset_html(report, Path(export_html), execution)
        console.print(f"[green]HTML report saved to:[/] {export_html}")


if __name__ == "__main__":
    main()
