"""
Terminal, Markdown and HTML reports for single-file and changeset impact analyses.

File names, symbol names and test output come from the analysed repository, which
may be an untrusted clone, so everything is escaped for the format it is written to.
"""

import html
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from string import Template
from typing import Dict, List, NamedTuple, Optional, Tuple, Union

from rich.console import Console
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table

from codebase_doctor.models import ChangesetImpactReport, ImpactReport, TestSuiteExecution

Report = Union[ImpactReport, ChangesetImpactReport]

MAX_ROWS = 50  # per list; keeps PR comments under GitHub's 65,536 character limit
NO_TESTS = "No tests generated (Python targets only)."
NO_DEPENDENTS = "Nothing else in the repository depends on this."
NO_RISKS = "No findings."


# ---------------------------------------------------------------------- escaping

def one_line(value: object) -> str:
    """Collapses whitespace and drops control, bidi and other invisible characters."""
    cleaned = "".join(
        " " if unicodedata.category(c)[0] == "C" or unicodedata.category(c) in ("Zl", "Zp") else c
        for c in str(value)
    )
    return " ".join(cleaned.split())


def md_text(value: object) -> str:
    """Escapes text so it can't create Markdown, HTML, links or table cells."""
    text = re.sub(r"[\\`*\[\]<>&|~$#]", lambda m: f"&#{ord(m[0])};", one_line(value))
    text = re.sub(r"(?<![^\W_])_+|_+(?![^\W_])", lambda m: "&#95;" * len(m[0]), text)
    return text.replace("://", "&#58;//")


def md_code(value: object) -> str:
    """Inline code with a fence longer than any run of backticks in the text."""
    text = one_line(value)
    if "`" not in text:
        return f"`{text}`" if text else "-"
    fence = _fence(text, 1)
    return f"{fence} {text} {fence}"


def md_cell(value: object) -> str:
    """Inline code for a table cell, where a pipe would end the cell even inside backticks."""
    return f"<code>{md_text(value)}</code>" if "|" in str(value) else md_code(value)


def _fence(text: str, shortest: int) -> str:
    return "`" * max(shortest, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))


def md_block(text: str) -> str:
    """Fenced block whose fence is longer than any run of backticks inside it."""
    fence = _fence(text, 3)
    return f"{fence}text\n{text}\n{fence}"


def _h(value: object) -> str:
    return html.escape(one_line(value))


def _r(value: object) -> str:
    return rich_escape(one_line(value))


# ------------------------------------------------------- facts shared by all formats

class Dependent(NamedTuple):
    name: str
    depth: int  # 0 when unknown
    file: str

    def __str__(self) -> str:
        where = "" if self.name == self.file else f" ({self.file})"
        return f"{self.name}{where}" + (f", depth {self.depth}" if self.depth > 1 else "")


def _changed_files(report: Report) -> List[str]:
    return report.changed_files if isinstance(report, ChangesetImpactReport) else [report.target_file]


def _title(report: Report) -> str:
    if isinstance(report, ChangesetImpactReport):
        return _count(len(report.changed_files), "changed file")
    symbol = report.target_symbols[0] if report.target_symbols else ""
    return f"{report.target_file} ({symbol})" if symbol else report.target_file


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def dependents(report: Report) -> List[Dependent]:
    """Affected components, plus affected files that no component stands for."""
    found = [Dependent(c.symbol_name, c.depth, c.file_path) for c in report.affected_components]
    covered = {d.file for d in found}
    return found + [Dependent(f, 0, f) for f in report.affected_files if f not in covered]


def dependents_tree(report: Report) -> str:
    items = dependents(report)
    lines = [one_line(_title(report))]
    lines += [f" {'└──' if i == len(items) else '├──'} {one_line(d)}" for i, d in enumerate(items, 1)]
    return "\n".join(lines) if items else f"{lines[0]}\n └── {NO_DEPENDENTS}"


def change_scope(rep: Optional[ImpactReport]) -> str:
    """What changed in one file of a changeset."""
    if rep is None:
        return "not analyzed"
    if rep.whole_file:
        return "whole file"
    if not rep.changed_symbols:
        return "comments/whitespace only"
    names = rep.target_symbols[:4]
    more = len(rep.changed_symbols) - len(names)
    return ", ".join(names) + (f" (+{more} more)" if more > 0 else "")


def findings(report: Report) -> List[Tuple[str, str, str]]:
    """(severity, title, location) per static finding, or bare titles if there is no detail."""
    if not report.detailed_risks:
        return [("", title, "") for title in report.risk_areas]
    order = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
    ranked = sorted(report.detailed_risks, key=lambda r: order.index(r.severity.value))
    return [
        (r.severity.value, r.title, f"{r.file_path}:{r.line_number}" if r.line_number else r.file_path)
        for r in ranked
    ]


def outcome_rows(execution: TestSuiteExecution) -> List[Tuple[str, str, str]]:
    """(status, test name, reason) per test, failures first."""
    rows = [
        ("PASS" if res.passed else "SKIP" if (res.error_message or "").startswith("Skipped") else "FAIL",
         res.test_name, (res.error_message or "").removeprefix("Failed: "))
        for res in execution.results
    ]
    return sorted(rows, key=lambda row: ("FAIL", "SKIP", "PASS").index(row[0]))


def outcome_summary(execution: Optional[TestSuiteExecution]) -> str:
    if execution is None:
        return "not run"
    if not execution.total:
        return "none to run"
    failed = f", {execution.failed} failed" if execution.failed else ""
    skipped = f", {execution.skipped} skipped" if execution.skipped else ""
    return f"{execution.passed} of {execution.total} passed{failed}{skipped} ({execution.duration_sec:.1f}s)"


def _call_lines(report: Report) -> Dict[str, List[int]]:
    """Line numbers of call sites per affected file, read from the contract test names."""
    slugs = {f: re.sub(r"\W", "_", Path(f).stem, flags=re.A).lower() for f in report.affected_files}
    shared = Counter(slugs.values())  # a/util.py and b/util.py can't be told apart by test name
    lines = defaultdict(set)
    for f, slug in slugs.items():
        for test in report.suggested_tests if shared[slug] == 1 else ():
            match = re.match(rf"test_{re.escape(slug)}_l(\d+)_calls_", test)
            if match:
                lines[f].add(int(match[1]))
    return {f: sorted(found) for f, found in lines.items()}


def _capped(lines: List[str]) -> List[str]:
    hidden = len(lines) - MAX_ROWS
    return lines[:MAX_ROWS] + ([f"- ... and {hidden} more"] if hidden > 0 else [])


# ------------------------------------------------------------------------ reports

class ReportGenerator:
    """Writes impact reports to the terminal, Markdown and HTML."""

    def __init__(self, console: Optional[Console] = None):
        self.console = console or Console(highlight=False)

    # -------------------------------------------------------------------- terminal

    def print_terminal_report(self, report: Report, test_execution: Optional[TestSuiteExecution] = None):
        out = self.console.print
        base = getattr(report, "base_ref", None)
        out(Panel(
            f"[bold]Target:[/] {_r(_title(report))}\n"
            + (f"[bold]Compared with:[/] {_r(base)}\n" if base else "")
            + f"[bold]Blast radius:[/] {report.blast_radius_score}% of other non-test files",
            title="Codebase Doctor", title_align="left", border_style="cyan",
        ))

        if isinstance(report, ChangesetImpactReport):
            self._print_table("Changed files", ("File", "Changed"), [
                (f, change_scope(report.per_file_reports.get(f))) for f in report.changed_files
            ])

        out("\n[bold]Affected components[/]")
        out(rich_escape(dependents_tree(report)))

        out("\n[bold]Risk findings[/]")
        for severity, title, where in findings(report):
            out(f"- {_r(f'{severity} {title}')}" + (f" [dim]{_r(where)}[/]" if where else ""))
        if not findings(report):
            out(NO_RISKS)

        if test_execution and test_execution.total:
            out(f"\n[bold]Generated tests:[/] {outcome_summary(test_execution)}")
            rows = outcome_rows(test_execution)
            width = 3 if any(reason for *_, reason in rows) else 2
            self._print_table(None, ("Status", "Test", "Reason")[:width], [row[:width] for row in rows])
        elif report.suggested_tests:
            out("\n[bold]Generated tests[/] (not run)")
            for name in report.suggested_tests:
                out(f"  {_r(name)}")
        else:
            out(f"\n{NO_TESTS}")

    print_terminal_changeset_report = print_terminal_report

    def _print_table(self, title: Optional[str], columns: Tuple[str, ...], rows: List[Tuple[str, ...]]):
        styles = {"PASS": "green", "FAIL": "red", "SKIP": "yellow"}
        table = Table(*columns, title=title)
        for row in rows:
            table.add_row(*map(_r, row), style=styles.get(row[0]))
        self.console.print(table)

    # -------------------------------------------------------------------- markdown

    def generate_markdown(self, report: ImpactReport, test_execution: Optional[TestSuiteExecution] = None) -> str:
        lines = [f"# Codebase Doctor report: {md_code(report.target_file)}", "", self._md_summary(report, test_execution)]
        for title, body in self._md_sections(report, test_execution):
            lines += ["", f"## {title}", "", body]
        return "\n".join(lines) + "\n"

    def generate_pr_markdown(
        self,
        report: ChangesetImpactReport,
        test_execution: Optional[TestSuiteExecution] = None,
        diff_stat: Optional[str] = None,
    ) -> str:
        """GitHub PR comment: summary and checklist first, details collapsed."""
        lines = ["# Codebase Doctor: change impact", "", self._md_summary(report, test_execution)]
        checks = self._md_checklist(report, test_execution)
        if checks:
            lines += ["", "## What to check", "", *checks]

        sections = self._md_sections(report, test_execution)
        stat = (diff_stat or report.diff_stat or "").strip()
        if stat:
            sections.append(("Diff stat", md_block("\n".join(map(one_line, stat.splitlines()[:MAX_ROWS])))))
        for title, body in sections:
            lines += ["", "<details>", f"<summary>{title}</summary>", "", body, "", "</details>"]
        return "\n".join(lines + ["", "*Generated by codebase-doctor*", ""])

    @staticmethod
    def _md_summary(report: Report, execution: Optional[TestSuiteExecution]) -> str:
        files, against = _changed_files(report), ""
        if isinstance(report, ChangesetImpactReport):
            against = f", compared with {md_code(report.base_ref)}" if report.base_ref else ""
        changed = md_code(files[0]) if len(files) == 1 else _count(len(files), "file")
        return "\n".join([
            f"**Blast Radius: {report.blast_radius_score}%** of other non-test files "
            f"({_count(len(report.affected_files), 'file')}) could be affected.",
            "",
            f"- Changed: {changed}{against}",
            f"- Generated tests: {outcome_summary(execution)}",
            f"- Risk findings: {len(findings(report))}",
        ])

    @staticmethod
    def _md_checklist(report: ChangesetImpactReport, execution: Optional[TestSuiteExecution]) -> List[str]:
        """Failing tests, then the files that depend on the change, then the tests that cover it."""
        failing = [row for row in outcome_rows(execution) if row[0] == "FAIL"] if execution else []
        checks = [
            f"- [ ] Failing test {md_code(name)}" + (f": {md_code(reason)}" if reason else "")
            for _, name, reason in failing
        ]
        by_file: Dict[str, List[Dependent]] = defaultdict(list)
        for d in dependents(report):
            by_file[d.file].append(d)
        calls = _call_lines(report)
        # Files with known call sites first: those are where a signature change breaks.
        for f in sorted(by_file, key=lambda f: (f not in calls, min(d.depth for d in by_file[f]), f)):
            names = ", ".join(md_code(d.name) for d in by_file[f] if d.name != f)
            where = f"calls the changed code at line{'s' * (len(calls[f]) > 1)} " + ", ".join(map(str, calls[f])) if f in calls else (
                "depends on the changed code" + (" indirectly" if min(d.depth for d in by_file[f]) > 1 else "")
            )
            checks.append(f"- [ ] {md_code(f)}" + (f" ({names})" if names else "") + f" {where}")
        checks += [f"- [ ] Run {md_code(f)}, which uses the changed code" for f in report.affected_test_files]
        return _capped(checks)

    @staticmethod
    def _md_sections(report: Report, execution: Optional[TestSuiteExecution]) -> List[Tuple[str, str]]:
        sections = []
        if isinstance(report, ChangesetImpactReport):
            sections.append((f"Changed files ({len(report.changed_files)})", "\n".join(_capped([
                f"- {md_code(f)}: {md_text(change_scope(report.per_file_reports.get(f)))}" for f in report.changed_files
            ]))))

        tree = dependents_tree(report).splitlines()
        hidden = len(tree) - 1 - MAX_ROWS
        if hidden > 0:
            tree = tree[:MAX_ROWS + 1] + [f" ... and {hidden} more"]
        sections.append((f"Affected components ({len(dependents(report))})", md_block("\n".join(tree))))

        risks = [
            f"- {f'**{severity}** ' if severity else ''}{md_text(title)}" + (f" at {md_code(where)}" if where else "")
            for severity, title, where in findings(report)
        ]
        sections.append((f"Risk findings ({len(risks)})", "\n".join(_capped(risks)) or NO_RISKS))

        if execution and execution.results:
            rows = [f"| {s} | {md_cell(name)} | {md_cell(why)} |" for s, name, why in outcome_rows(execution)]
            tests = "\n".join(["| Status | Test | Reason |", "| :--- | :--- | :--- |", *rows[:MAX_ROWS]])
            if len(rows) > MAX_ROWS:
                tests += f"\n\n{len(rows) - MAX_ROWS} more not shown."
        else:
            tests = "\n".join(_capped([f"- {md_code(t)}" for t in report.suggested_tests])) or NO_TESTS
        sections.append((f"Generated tests: {outcome_summary(execution)}", tests))
        return sections

    # ------------------------------------------------------------------------ html

    def export_html(self, report: Report, output_file: Path, test_execution: Optional[TestSuiteExecution] = None):
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(self.render_html(report, test_execution), encoding="utf-8")

    export_changeset_html = export_html

    def render_html(self, report: Report, execution: Optional[TestSuiteExecution] = None) -> str:
        """Self-contained HTML page: no scripts and no external requests."""
        base = getattr(report, "base_ref", None)
        body = [
            "<h1>Codebase Doctor report</h1>",
            f"<p>Target: <code>{_h(_title(report))}</code>"
            + (f", compared with <code>{_h(base)}</code>" if base else "") + "</p>",
            f"<p><strong>Blast radius: {report.blast_radius_score}%</strong> of other non-test files "
            f"({_count(len(report.affected_files), 'file')}) could be affected.</p>",
        ]
        if isinstance(report, ChangesetImpactReport):
            body.append(_html_table("Changed files", ("File", "Changed"), [
                (f, change_scope(report.per_file_reports.get(f))) for f in report.changed_files
            ]))
        body.append(_html_table("Affected components", ("Component", "File", "Depth"), [
            (d.name, d.file, str(d.depth or "")) for d in dependents(report)
        ], NO_DEPENDENTS))
        body.append(_html_table("Risk findings", ("Severity", "Finding", "Location"), findings(report), NO_RISKS))
        if execution and execution.results:
            body.append(_html_table(
                f"Generated tests: {outcome_summary(execution)}", ("Status", "Test", "Reason"), outcome_rows(execution)
            ))
        else:
            body.append(_html_table(
                f"Generated tests: {outcome_summary(execution)}", ("Test",), [(t,) for t in report.suggested_tests], NO_TESTS
            ))
        return _PAGE.substitute(title=_h(_title(report)), body="\n".join(body))


def _html_table(title: str, columns: Tuple[str, ...], rows: List[Tuple[str, ...]], empty: str = "") -> str:
    if not rows:
        return f"<h2>{_h(title)}</h2>\n<p>{_h(empty)}</p>"
    head = "".join(f"<th>{_h(c)}</th>" for c in columns)
    body = "\n".join(
        (f'<tr class="{row[0].lower()}">' if row[0] in ("PASS", "FAIL", "SKIP") else "<tr>")
        + "".join(f"<td>{_h(cell)}</td>" for cell in row) + "</tr>"
        for row in rows
    )
    return f"<h2>{_h(title)}</h2>\n<table>\n<tr>{head}</tr>\n{body}\n</table>"


_PAGE = Template("""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Codebase Doctor: $title</title>
<style>
body { font: 15px/1.5 system-ui, sans-serif; color: #1e293b; max-width: 960px; margin: 2rem auto; padding: 0 1rem; }
h1 { font-size: 1.5rem; } h2 { font-size: 1.1rem; margin-top: 2rem; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 6px 10px; text-align: left; vertical-align: top; border-bottom: 1px solid #e2e8f0; overflow-wrap: anywhere; }
th { color: #475569; font-size: 0.85rem; }
td, code { font-family: ui-monospace, Consolas, monospace; font-size: 0.85rem; }
.pass td:first-child { color: #15803d; } .fail td:first-child { color: #b91c1c; } .skip td:first-child { color: #a16207; }
</style>
</head>
<body>
$body
</body>
</html>
""")
