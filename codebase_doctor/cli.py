"""Command line interface."""

import sys
from pathlib import Path
from typing import Optional

import click
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.repo_manager import RepoManager

if sys.platform == "win32":
    # Tree-drawing characters fail on legacy code pages when output is piped.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

console = Console(highlight=False)


def repo_options(command):
    """Adds --repo and --refresh."""
    command = click.option("--refresh", is_flag=True, help="Update the cached clone first (Git URLs only)")(command)
    return click.option(
        "--repo", "-r", default=".", show_default=True,
        help="Path to the repository, or a Git URL, also of a branch, folder or file (.../tree/main/src)",
    )(command)


run_tests_option = click.option(
    "--run-tests/--no-tests", default=None,
    help="Generate and run contract tests (Python). This runs the repository's code, so it is off for Git URLs by default",
)


def _open(repo: str, refresh: bool = False) -> CodebaseDoctor:
    try:
        if refresh:
            RepoManager(repo, refresh=True)  # the next line then finds the updated clone in the cache
        return CodebaseDoctor(repo_path=repo, console=console)
    except Exception as exc:
        raise click.ClickException(f"Can't open {repo}: {exc}") from exc


def _allowed(run_tests: Optional[bool], doctor: CodebaseDoctor) -> bool:
    """Testing imports the repository's code: don't do that to someone else's unless asked."""
    if run_tests is None and doctor.repo_manager.is_cloned:
        console.print("[dim]Not running this repository's code. Add --run-tests if you trust it.[/dim]")
        return False
    return run_tests is not False


def _save(path: Optional[str], text: str) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    console.print(f"Saved {escape(str(out))}")


@click.group()
@click.version_option(package_name="codebase-doctor")
def main():
    """Shows what a code change can break, and checks it."""


@main.command()
@click.argument("url")
@click.option("--target", "-t", default=None, help="Directory to clone into (default: the cache)")
def clone(url, target):
    """Clone a Git repository for analysis."""
    try:
        path = RepoManager(url, clone_dir=target).root_path
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    console.print(f"Cloned to {escape(str(path))}")


@main.command()
@repo_options
@click.option("--incremental", "-i", is_flag=True, help="Re-parse only files that changed since the last scan")
def scan(repo, refresh, incremental):
    """Index the repository and print graph statistics."""
    doctor = _open(repo, refresh)
    stats = doctor.scan(incremental=incremental)
    if stats["incremental"]:
        console.print(
            f"Re-parsed {stats['added'] + stats['modified']} files, "
            f"dropped {stats['deleted']}, reused {stats['unchanged']}."
        )
    elif incremental:
        console.print("No saved index for this repository yet, so this was a full scan.")

    table = Table(title="Repository")
    table.add_column("")
    table.add_column("", justify="right")
    for label, key in [
        ("Files", "total_files"),
        ("Symbols", "total_nodes"),
        ("Dependencies between symbols", "total_edges"),
        ("Dependencies between files", "total_file_dependencies"),
        ("Import cycle groups", "circular_dependencies_count"),
    ]:
        table.add_row(label, str(stats[key]))
    for language, count in sorted(stats["languages"].items(), key=lambda x: -x[1]):
        table.add_row(f"{language} files", str(count))
    console.print(table)

    ranked = sorted(
        ((n, s) for n, s in doctor.graph.compute_pagerank().items() if n in doctor.graph.symbols_by_name),
        key=lambda x: -x[1],
    )
    table = Table(title="Most depended-on symbols (PageRank)")
    table.add_column("Symbol")
    table.add_column("Score", justify="right")
    for name, score in ranked[:5]:
        table.add_row(escape(name), f"{score:.4f}")
    console.print(table)


@main.command()
@click.argument("target", required=False)
@repo_options
@run_tests_option
@click.option("--llm-tests", is_flag=True, help="Also ask the configured LLM for behaviour tests")
@click.option("--export-md", default=None, help="Write a Markdown report here")
@click.option("--export-html", default=None, help="Write an HTML report here")
def impact(target, repo, refresh, run_tests, llm_tests, export_md, export_html):
    """
    Show what depends on TARGET (a file or symbol) and test its call sites.

    TARGET can be left out if --repo is the URL of a file (.../blob/main/app.py).
    """
    doctor = _open(repo, refresh)
    target = target or doctor.repo_manager.focus_file
    if not target:
        raise click.UsageError("Missing argument 'TARGET'.")
    doctor.scan(incremental=True)
    if not doctor.impact_analyzer.knows(target):
        raise click.ClickException(f"No file or symbol named '{target}' in {doctor.repo_root}")
    report, execution = doctor.run_full_diagnosis(target, auto_run_tests=_allowed(run_tests, doctor), use_llm_tests=llm_tests)
    if export_md:
        _save(export_md, doctor.reporter.generate_markdown(report, execution))
    if export_html:
        doctor.reporter.export_html(report, Path(export_html), execution)
        console.print(f"Saved {escape(export_html)}")
    if execution and execution.failed:
        raise SystemExit(1)


@main.command()
@click.argument("question")
@repo_options
def ask(question, repo, refresh):
    """Answer a question from the graph (and an LLM, if one is configured)."""
    result = _open(repo, refresh).ask(question)
    console.print(escape(result["answer"]))
    if result["retrieved_nodes"]:
        console.print(f"\n[dim]Based on: {escape(', '.join(result['retrieved_nodes']))}[/dim]")


@main.command()
@repo_options
def risks(repo, refresh):
    """Run the static risk checks on every file."""
    doctor = _open(repo, refresh)
    found = []
    for path in doctor.repo_manager.get_source_files():
        rel = doctor.repo_manager.get_relative_path(path)
        found.extend(doctor.risk_analyzer.analyze_file(rel, doctor.repo_manager.read_file(str(path))))
    if not found:
        console.print("No findings.")
        return
    table = Table(title=f"{len(found)} findings")
    for column in ("Severity", "Category", "Finding", "Location"):
        table.add_column(column)
    order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    for r in sorted(found, key=lambda r: (order[r.severity.value], r.file_path, r.line_number or 0)):
        colour = "red" if order[r.severity.value] < 2 else "yellow"
        location = escape(f"{r.file_path}:{r.line_number or '-'}")
        table.add_row(f"[{colour}]{r.severity.value}[/]", r.category.value, escape(r.title), location)
    console.print(table)


@main.command()
@repo_options
@click.option("--base", "-b", default=None, help="Git ref to compare against, e.g. main (default: uncommitted changes)")
@run_tests_option
@click.option("--whole-files", is_flag=True, help="Treat changed files as fully changed, not just the edited symbols")
@click.option("--export-pr", default=None, help="Write a pull request comment (Markdown) here")
@click.option("--export-html", default=None, help="Write an HTML report here")
def diff(repo, refresh, base, run_tests, whole_files, export_pr, export_html):
    """Show what a Git change can break. Exits 1 if a contract test fails."""
    doctor = _open(repo, refresh)
    if not doctor.repo_manager.is_git_repo():
        raise click.ClickException(f"Not a Git repository: {doctor.repo_root}")
    try:
        report, execution = doctor.analyze_diff(
            base_ref=base, run_tests=_allowed(run_tests, doctor), whole_files=whole_files)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    if report.changed_files:
        doctor.reporter.print_terminal_changeset_report(report, execution)
    else:
        console.print(f"No source files changed against {escape(base or 'HEAD')}.")
    if export_pr:
        _save(export_pr, doctor.generate_pr_markdown(report, execution))
    if export_html and report.changed_files:
        doctor.reporter.export_changeset_html(report, Path(export_html), execution)
        console.print(f"Saved {escape(export_html)}")
    if execution and execution.failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
