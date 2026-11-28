"""
Report Generator
Formats and exports impact and changeset audit reports across terminal, Markdown, and HTML.
"""

import html
from pathlib import Path
from typing import List, Optional, Tuple

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from codebase_doctor.formatting import collect_prominent_components, format_dependency_tree
from codebase_doctor.models import ChangesetImpactReport, ImpactReport, TestSuiteExecution


class ReportGenerator:
    """Formats and exports audit reports across CLI, Markdown, and HTML."""

    def __init__(self, console: Optional[Console] = None):
        self.console = console or Console(highlight=False)

    @staticmethod
    def _single_report_components(report: ImpactReport, target_name: str) -> List[Tuple[str, int]]:
        return collect_prominent_components(
            affected_components=report.affected_components,
            affected_files=report.affected_files,
            excluded_names=[target_name],
        )

    @staticmethod
    def _changeset_components(report: ChangesetImpactReport) -> List[Tuple[str, int]]:
        excluded = [Path(f).stem for f in report.changed_files] + list(report.target_symbols)
        return collect_prominent_components(
            affected_components=report.affected_components,
            affected_files=report.affected_files,
            excluded_names=excluded,
        )

    def _print_test_table(self, test_execution: TestSuiteExecution) -> None:
        self.console.print("\n[bold magenta]Automated Test Execution Results:[/bold magenta]")
        skipped_note = f", {test_execution.skipped} Skipped" if test_execution.skipped else ""
        table = Table(
            title=(
                f"Pytest Execution: {test_execution.passed}/{test_execution.total} Passed"
                f"{skipped_note} ({test_execution.duration_sec}s)"
            )
        )
        table.add_column("Test Case", style="cyan")
        table.add_column("Status", style="bold")
        table.add_column("Message", style="dim")

        for res in test_execution.results:
            if res.passed:
                status_str = "[green]PASSED[/green]"
            elif res.skipped:
                status_str = "[yellow]SKIPPED[/yellow]"
            else:
                status_str = "[red]FAILED[/red]"
            table.add_row(res.test_name, status_str, res.error_message or "OK")

        self.console.print(table)

    def print_terminal_report(
        self,
        report: ImpactReport,
        test_execution: Optional[TestSuiteExecution] = None,
    ):
        """Prints a rich colored terminal report for a single target."""
        target_name = report.target_symbols[0] if report.target_symbols else Path(report.target_file).stem

        header = Text()
        header.append("Codebase Doctor - Impact & Risk Analysis\n", style="bold cyan")
        header.append(f"Target: {report.target_file} ({target_name})\n", style="bold white")
        header.append(f"Blast Radius Score: {report.blast_radius_score} / 100", style="bold yellow")
        self.console.print(Panel(header, border_style="cyan"))

        self.console.print("\n[bold green]Potentially affected:[/bold green]\n")
        items = self._single_report_components(report, target_name)
        tree_lines = format_dependency_tree(
            f"[bold white]{target_name}[/bold white]",
            [(f"[cyan]{name}[/cyan]", depth) for name, depth in items],
            show_depth=False,
        )
        self.console.print("\n".join(tree_lines))

        self.console.print("\n[bold red]Risk areas:[/bold red]")
        if report.risk_areas:
            for risk in report.risk_areas:
                self.console.print(f"- {risk}")
        else:
            self.console.print("[dim]- No static or structural risks detected[/dim]")

        self.console.print("\n[bold yellow]Suggested tests:[/bold yellow]")
        for test_name in report.suggested_tests:
            self.console.print(f"- [bold white]{test_name}[/bold white]")

        if test_execution:
            self._print_test_table(test_execution)

    def generate_markdown(
        self,
        report: ImpactReport,
        test_execution: Optional[TestSuiteExecution] = None,
    ) -> str:
        """Generates a GitHub-flavored Markdown report."""
        target_name = report.target_symbols[0] if report.target_symbols else Path(report.target_file).stem
        items = self._single_report_components(report, target_name)
        tree_lines = format_dependency_tree(target_name, items, show_depth=False)

        lines = [
            f"# Codebase Doctor Report: `{report.target_file}`",
            "",
            f"**Target Symbol**: `{target_name}`  ",
            f"**Blast Radius Score**: `{report.blast_radius_score} / 100`  ",
            f"**Files Impacted**: `{len(report.affected_files)}`  ",
            "",
            "## Potentially Affected Components",
            "```text",
            *tree_lines,
            "```",
            "",
            "## Risk Areas",
        ]
        if report.risk_areas:
            for risk in report.risk_areas:
                lines.append(f"- **{risk}**")
        else:
            lines.append("- *No static or structural risks detected.*")

        lines.append("")
        lines.append("## Suggested Tests")
        for test in report.suggested_tests:
            lines.append(f"- [ ] `{test}`")

        if test_execution:
            lines.append("")
            lines.append("## Automated Test Execution Results")
            skip_part = f" | **Skipped**: `{test_execution.skipped}`" if test_execution.skipped else ""
            lines.append(
                f"**Passed**: `{test_execution.passed}/{test_execution.total}`{skip_part} | **Duration**: `{test_execution.duration_sec}s`"
            )
            lines.append("")
            lines.append("| Test Function | Status | Error |")
            lines.append("| :--- | :--- | :--- |")
            for res in test_execution.results:
                status = "PASS" if res.passed else ("SKIPPED" if res.skipped else "FAIL")
                lines.append(f"| `{res.test_name}` | {status} | {res.error_message or '-'} |")

        return "\n".join(lines)

    def _render_html_report(
        self,
        page_title: str,
        heading: str,
        target_label: str,
        target_value: str,
        score_label: str,
        blast_radius_score: float,
        tree_section_title: str,
        tree_lines: List[str],
        risk_section_title: str,
        risk_areas: List[str],
        suggested_tests: List[str],
        test_execution: Optional[TestSuiteExecution] = None,
        extra_meta: Optional[List[Tuple[str, str]]] = None,
    ) -> str:
        """Builds a self-contained HTML report with all dynamic values escaped."""
        esc_page_title = html.escape(page_title, quote=True)
        esc_heading = html.escape(heading, quote=True)
        esc_target_label = html.escape(target_label, quote=True)
        esc_target_value = html.escape(target_value, quote=True)
        esc_score_label = html.escape(score_label, quote=True)
        esc_tree_title = html.escape(tree_section_title, quote=True)
        esc_risk_title = html.escape(risk_section_title, quote=True)

        if blast_radius_score >= 60:
            badge_class = "badge-high"
        elif blast_radius_score >= 30:
            badge_class = "badge-med"
        else:
            badge_class = "badge-low"

        extra_meta_html = ""
        if extra_meta:
            extra_meta_html = "".join(
                f"<p class='meta'><strong>{html.escape(k, quote=True)}:</strong> {html.escape(v, quote=True)}</p>"
                for k, v in extra_meta
            )

        tree_body = "\n".join(html.escape(line, quote=True) for line in tree_lines)

        if risk_areas:
            risks_html = "".join(f"<li>{html.escape(r, quote=True)}</li>" for r in risk_areas)
        else:
            risks_html = "<li class='muted'>No static or structural risks detected.</li>"

        if suggested_tests:
            tests_html = "".join(
                f"<li><code>{html.escape(t, quote=True)}</code></li>" for t in suggested_tests
            )
        else:
            tests_html = "<li class='muted'>No suggested tests generated.</li>"

        test_table_html = ""
        if test_execution:
            rows = "".join(
                (
                    "<tr>"
                    f"<td><code>{html.escape(r.test_name, quote=True)}</code></td>"
                    f"<td class='{'pass' if r.passed else ('skip' if r.skipped else 'fail')}'>{'PASS' if r.passed else ('SKIPPED' if r.skipped else 'FAIL')}</td>"
                    f"<td>{html.escape(r.error_message or 'OK', quote=True)}</td>"
                    "</tr>"
                )
                for r in test_execution.results
            )
            skip_summary = f", {test_execution.skipped} Skipped" if test_execution.skipped else ""
            test_table_html = f"""
    <section class="card">
        <h3>Automated Test Results ({test_execution.passed}/{test_execution.total} Passed{skip_summary} in {test_execution.duration_sec}s)</h3>
        <table>
            <thead><tr><th>Test</th><th>Status</th><th>Details</th></tr></thead>
            <tbody>{rows}</tbody>
        </table>
    </section>"""

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{esc_page_title}</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: #f8fafc;
            color: #0f172a;
            margin: 0;
            padding: 2rem;
            line-height: 1.5;
        }}
        .container {{ max-width: 960px; margin: 0 auto; }}
        h1 {{ font-size: 1.5rem; font-weight: 700; color: #0f172a; margin: 0 0 1.25rem 0; }}
        h2 {{ font-size: 1.1rem; font-weight: 600; color: #1e293b; margin: 0 0 0.75rem 0; }}
        h3 {{ font-size: 1rem; font-weight: 600; color: #1e293b; margin: 0 0 0.75rem 0; }}
        .card {{
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 1.25rem 1.5rem;
            margin-bottom: 1rem;
        }}
        .meta {{ margin: 0.35rem 0; color: #334155; font-size: 0.95rem; }}
        .muted {{ color: #64748b; }}
        code {{
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            background: #f1f5f9;
            color: #0f172a;
            padding: 0.15rem 0.35rem;
            border-radius: 4px;
            font-size: 0.9em;
        }}
        .badge {{
            display: inline-block;
            padding: 0.2rem 0.65rem;
            border-radius: 9999px;
            font-weight: 600;
            font-size: 0.875rem;
        }}
        .badge-high {{ background: #fee2e2; color: #991b1b; border: 1px solid #fecaca; }}
        .badge-med {{ background: #fef3c7; color: #92400e; border: 1px solid #fde68a; }}
        .badge-low {{ background: #dcfce7; color: #166534; border: 1px solid #bbf7d0; }}
        .tree {{
            background: #f1f5f9;
            border: 1px solid #e2e8f0;
            border-radius: 6px;
            padding: 1rem;
            margin: 0;
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            font-size: 0.875rem;
            color: #0f172a;
            overflow-x: auto;
            white-space: pre;
        }}
        ul {{ margin: 0; padding-left: 1.25rem; }}
        li {{ margin: 0.3rem 0; }}
        table {{ width: 100%; border-collapse: collapse; margin-top: 0.5rem; font-size: 0.9rem; }}
        th, td {{ padding: 0.6rem 0.75rem; text-align: left; border-bottom: 1px solid #e2e8f0; }}
        th {{ background: #f8fafc; color: #475569; font-weight: 600; }}
        .pass {{ color: #15803d; font-weight: 600; }}
        .skip {{ color: #b45309; font-weight: 600; }}
        .fail {{ color: #b91c1c; font-weight: 600; }}
        .footer {{ margin-top: 1.5rem; font-size: 0.8rem; color: #64748b; text-align: center; }}
    </style>
</head>
<body>
<div class="container">
    <h1>{esc_heading}</h1>
    <section class="card">
        <h2>{esc_target_label}: <code>{esc_target_value}</code></h2>
        {extra_meta_html}
        <p class="meta">{esc_score_label}: <span class="badge {badge_class}">{blast_radius_score} / 100</span></p>
    </section>

    <section class="card">
        <h3>{esc_tree_title}</h3>
        <pre class="tree">{tree_body}</pre>
    </section>

    <section class="card">
        <h3>{esc_risk_title}</h3>
        <ul>{risks_html}</ul>
    </section>

    <section class="card">
        <h3>Suggested Tests</h3>
        <ul>{tests_html}</ul>
    </section>
    {test_table_html}
    <footer class="footer">Generated by Codebase Doctor static impact analysis.</footer>
</div>
</body>
</html>"""

    def export_html(
        self,
        report: ImpactReport,
        output_file: Path,
        test_execution: Optional[TestSuiteExecution] = None,
    ):
        """Exports a self-contained HTML report for a single change target."""
        target_name = report.target_symbols[0] if report.target_symbols else Path(report.target_file).stem
        items = self._single_report_components(report, target_name)
        tree_lines = format_dependency_tree(target_name, items, show_depth=False)

        html_doc = self._render_html_report(
            page_title=f"Codebase Doctor - {target_name}",
            heading="Codebase Doctor Impact Report",
            target_label="Target",
            target_value=f"{report.target_file} ({target_name})",
            score_label="Blast Radius Score",
            blast_radius_score=report.blast_radius_score,
            tree_section_title="Potentially Affected Components",
            tree_lines=tree_lines,
            risk_section_title="Risk Areas",
            risk_areas=report.risk_areas,
            suggested_tests=report.suggested_tests,
            test_execution=test_execution,
            extra_meta=[("Impacted Files", str(len(report.affected_files)))],
        )
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(html_doc, encoding="utf-8")

    def print_terminal_changeset_report(
        self,
        report: ChangesetImpactReport,
        test_execution: Optional[TestSuiteExecution] = None,
    ):
        """Prints a rich colored terminal report for a multi-file git changeset."""
        file_count = len(report.changed_files)
        files_preview = ", ".join(Path(f).name for f in report.changed_files[:3])
        if file_count > 3:
            files_preview += f", +{file_count - 3} more"

        header = Text()
        header.append("Codebase Doctor - Changeset Impact & Risk Analysis\n", style="bold cyan")
        header.append(f"Changed Files ({file_count}): {files_preview}\n", style="bold white")
        if report.base_ref:
            header.append(f"Diff Base: {report.base_ref}\n", style="dim")
        header.append(f"Aggregated Blast Radius Score: {report.blast_radius_score} / 100", style="bold yellow")
        self.console.print(Panel(header, border_style="cyan"))

        files_table = Table(title="Modified Files in Changeset")
        files_table.add_column("File Path", style="cyan")
        files_table.add_column("Target Symbols / Scope", style="green")
        for f in report.changed_files:
            rep = report.per_file_reports.get(f)
            syms = ", ".join(rep.target_symbols[:3]) if rep and rep.target_symbols else "-"
            files_table.add_row(f, syms)
        self.console.print(files_table)

        self.console.print("\n[bold green]Potentially affected downstream dependents:[/bold green]\n")
        prominent = self._changeset_components(report)
        root_label = f"[bold white]Changeset ({file_count} files modified)[/bold white]"
        tree_lines = format_dependency_tree(
            root_label,
            [(f"[cyan]{name}[/cyan]", depth) for name, depth in prominent],
            show_depth=True,
            empty_label="[dim](No external downstream components affected)[/dim]",
        )
        self.console.print("\n".join(tree_lines))

        self.console.print("\n[bold red]Aggregated Risk areas:[/bold red]")
        if report.risk_areas:
            for risk in report.risk_areas:
                self.console.print(f"- {risk}")
        else:
            self.console.print("[dim]- No high-risk architectural patterns detected[/dim]")

        self.console.print("\n[bold yellow]Suggested verification tests:[/bold yellow]")
        for test_name in report.suggested_tests:
            self.console.print(f"- [bold white]{test_name}[/bold white]")

        if test_execution:
            self._print_test_table(test_execution)

    def generate_pr_markdown(
        self,
        report: ChangesetImpactReport,
        test_execution: Optional[TestSuiteExecution] = None,
        diff_stat: Optional[str] = None,
    ) -> str:
        """Generates a comprehensive GitHub PR review comment in Markdown."""
        file_count = len(report.changed_files)
        base_desc = report.base_ref or "working tree (uncommitted)"

        badge_color = "red" if report.blast_radius_score >= 60 else ("yellow" if report.blast_radius_score >= 30 else "green")
        badge = f"**{report.blast_radius_score} / 100** ({badge_color.upper()})"

        test_summary = "Not Run"
        test_status = "Manual"
        if test_execution:
            if test_execution.skipped:
                test_summary = (
                    f"{test_execution.passed}/{test_execution.total} Passed, "
                    f"{test_execution.skipped} Skipped ({test_execution.duration_sec}s)"
                )
            else:
                test_summary = f"{test_execution.passed}/{test_execution.total} Passed ({test_execution.duration_sec}s)"
            if test_execution.failed > 0:
                test_status = f"FAIL ({test_execution.failed})"
            elif test_execution.passed == 0 and test_execution.skipped > 0:
                test_status = f"SKIPPED ({test_execution.skipped})"
            else:
                test_status = "PASS"

        lines = [
            "# AI Codebase Doctor - PR Blast Radius Assessment",
            "",
            f"> Evaluated changeset against `{base_desc}` across **{file_count}** modified file{'s' if file_count != 1 else ''}.",
            "",
            "## Executive Summary",
            "| Metric | Value | Status |",
            "| :--- | :--- | :--- |",
            f"| **Aggregated Blast Radius** | {badge} | {'High Ripple Effect' if report.blast_radius_score >= 60 else ('Moderate' if report.blast_radius_score >= 30 else 'Contained')} |",
            f"| **Files Modified** | `{file_count}` files | Changeset |",
            f"| **Direct / Indirect Dependents** | `{len(report.affected_components)}` components | Impacted |",
            f"| **Downstream Files Impacted** | `{len(report.affected_files)}` files | Dependencies |",
            f"| **Risk Areas Identified** | `{len(report.risk_areas)}` areas | Warnings |",
            f"| **Test Verification Suite** | `{test_summary}` | {test_status} |",
            "",
            "### Modified Files in this Changeset:",
        ]

        for f in report.changed_files:
            rep = report.per_file_reports.get(f)
            sym_count = len(rep.target_symbols) if rep else 0
            lines.append(f"- `{f}` ({sym_count} symbols indexed)")

        if diff_stat or report.diff_stat:
            stat_content = diff_stat or report.diff_stat
            lines.extend([
                "",
                "<details>",
                "<summary><b>Git Diff Stat</b> (click to expand)</summary>",
                "",
                "```text",
                stat_content.strip(),
                "```",
                "</details>",
            ])

        prominent = self._changeset_components(report)
        files_label = ", ".join(Path(f).name for f in report.changed_files[:3])
        if file_count > 3:
            files_label += f", +{file_count - 3} more"
        tree_lines = format_dependency_tree(
            f"Changeset ({file_count} files: {files_label})",
            prominent,
            show_depth=True,
            empty_label="(No external downstream components affected)",
        )

        lines.extend([
            "",
            "## Combined Blast Radius & Ripple Effect",
            "```text",
            *tree_lines,
            "```",
            "",
            "## Identified Architectural & Logic Risk Areas",
        ])
        if report.risk_areas:
            for r in report.risk_areas:
                lines.append(f"- **{r}**")
        else:
            lines.append("- *No high-risk architectural anomalies detected.*")

        lines.extend([
            "",
            "## Suggested Verification Tests",
            "Reviewers and CI should ensure coverage for:",
        ])
        for t in report.suggested_tests:
            lines.append(f"- [ ] `{t}`")

        if test_execution:
            skip_part = f", {test_execution.skipped} Skipped" if test_execution.skipped else ""
            lines.extend([
                "",
                "## Automated Test Execution Results",
                f"**Result**: `{test_execution.passed}/{test_execution.total} Passed{skip_part}` in `{test_execution.duration_sec}s`",
                "",
                "| Test Function | Status | Error Details |",
                "| :--- | :--- | :--- |",
            ])
            for res in test_execution.results:
                status = "PASS" if res.passed else ("SKIPPED" if res.skipped else "FAIL")
                lines.append(f"| `{res.test_name}` | {status} | {res.error_message or '-'} |")

        lines.extend([
            "",
            "## Reviewer Recommendations",
            "- [ ] Check interface contract stability between modified files and downstream dependents.",
            "- [ ] Validate boundary conditions in detected risk areas before merging.",
            "- [ ] Ensure CI runs all generated and regression test suites.",
            "",
            "---",
            "*Generated by Codebase Doctor static impact analysis.*",
        ])

        return "\n".join(lines)

    def export_changeset_html(
        self,
        report: ChangesetImpactReport,
        output_file: Path,
        test_execution: Optional[TestSuiteExecution] = None,
    ):
        """Exports a self-contained HTML report for a git changeset."""
        file_count = len(report.changed_files)
        files_label = ", ".join(Path(f).name for f in report.changed_files[:3])
        if file_count > 3:
            files_label += f", +{file_count - 3} more"

        prominent = self._changeset_components(report)
        tree_lines = format_dependency_tree(
            f"Changeset ({file_count} files: {files_label})",
            prominent,
            show_depth=True,
            empty_label="(No external downstream components affected)",
        )

        extra_meta = [("Diff Base", report.base_ref or "working tree")]
        html_content = self._render_html_report(
            page_title="Codebase Doctor - Changeset Report",
            heading="Codebase Doctor - Changeset Report",
            target_label=f"Modified Files ({file_count})",
            target_value=", ".join(report.changed_files),
            score_label="Aggregated Blast Radius Score",
            blast_radius_score=report.blast_radius_score,
            tree_section_title="Potentially Affected Downstream Components",
            tree_lines=tree_lines,
            risk_section_title="Combined Risk Areas",
            risk_areas=report.risk_areas,
            suggested_tests=report.suggested_tests,
            test_execution=test_execution,
            extra_meta=extra_meta,
        )
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(html_content, encoding="utf-8")
