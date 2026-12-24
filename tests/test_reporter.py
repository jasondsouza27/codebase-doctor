"""Tests for the terminal, Markdown and HTML reports."""

import io
import re
from html.parser import HTMLParser

import pytest
from rich.console import Console

from codebase_doctor.models import (
    ChangesetImpactReport, ImpactNode, ImpactReport, RiskCategory, RiskItem, RiskSeverity, SymbolType,
    TestResult, TestSuiteExecution,
)
from codebase_doctor.reporter import MAX_ROWS, ReportGenerator, md_block, md_cell, md_code, md_text

EVIL_FILE = "a|b`c</code><script>alert(1)</script>.py"
EVIL_NAME = "[red]Evil[/red]<img src=x onerror=alert(1)>"
EVIL_ERROR = "line one | <b>x</b>\n| FAKE | row |\n</details> [link](http://evil.test)\x1b[31m"


def single(**overrides):
    values = dict(
        target_file="pay.py", target_symbols=["Pay"], blast_radius_score=40.0,
        affected_components=[ImpactNode("Order", "order.py", SymbolType.CLASS, 1),
                             ImpactNode("Mail", "mail.py", SymbolType.CLASS, 2)],
        affected_files=["mail.py", "order.py"], risk_areas=["Weak hash"],
        suggested_tests=["test_import_pay", "test_order_l12_calls_pay_charge", "test_order_l7_calls_pay"],
        detailed_risks=[RiskItem(RiskCategory.SECURITY, RiskSeverity.HIGH, "Weak hash", "", "pay.py", 9)],
        affected_test_files=["tests/test_pay.py"],
    )
    return ImpactReport(**{**values, **overrides})


def changeset(rep, **overrides):
    values = dict(
        changed_files=[rep.target_file], target_symbols=rep.target_symbols,
        affected_components=rep.affected_components, affected_files=rep.affected_files,
        blast_radius_score=rep.blast_radius_score, risk_areas=rep.risk_areas, suggested_tests=rep.suggested_tests,
        detailed_risks=rep.detailed_risks, affected_test_files=rep.affected_test_files,
        per_file_reports={rep.target_file: rep}, base_ref="main", diff_stat=" pay.py | 2 +-",
    )
    return ChangesetImpactReport(**{**values, **overrides})


def execution(error="order.py:12 calls Pay.charge(): missing 'currency'"):
    results = [
        TestResult("test_import_pay", True, 0.1),
        TestResult("test_optional", False, 0.0, "Skipped: dependency not installed: x"),
        TestResult("test_order_l12_calls_pay_charge", False, 0.1, error),
    ]
    return TestSuiteExecution(total=3, passed=1, failed=1, skipped=1, duration_sec=0.42, results=results)


def evil_report():
    node = ImpactNode(EVIL_NAME, EVIL_FILE, SymbolType.CLASS, 1)
    risk = RiskItem(RiskCategory.SECURITY, RiskSeverity.HIGH, "<i>title</i> [bold]x", "", EVIL_FILE, 1)
    return single(
        target_file=EVIL_FILE, target_symbols=[EVIL_NAME], affected_components=[node], affected_files=[EVIL_FILE],
        detailed_risks=[risk], suggested_tests=[EVIL_NAME], affected_test_files=[EVIL_FILE],
        whole_file=False, changed_symbols=["x"],
    )


def terminal(report, execution=None):
    console = Console(file=io.StringIO(), width=250, highlight=False)
    ReportGenerator(console).print_terminal_report(report, execution)
    return console.file.getvalue()


class Page(HTMLParser):
    """Tags and text of a page as a browser would see them."""

    def __init__(self, source):
        super().__init__()
        self.tags, self.text = set(), ""
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)

    def handle_data(self, data):
        self.text += data


# ---------------------------------------------------------------------- escaping

@pytest.mark.parametrize("value, expected", [
    ("pay.py", "`pay.py`"),
    ("a`b``c", "``` a`b``c ```"),
    ("two\nlines", "`two lines`"),
    ("", "-"),
])
def test_md_code(value, expected):
    assert md_code(value) == expected


def test_md_cell_never_contains_a_pipe():
    for value in ("a|b", "a\\|b", "`|`"):
        assert "|" not in md_cell(value)
    assert md_cell("plain") == "`plain`"


def test_md_text_neutralises_markup_but_keeps_ordinary_names_readable():
    assert md_text("process_payment (order_service.py:12)") == "process_payment (order_service.py:12)"
    escaped = md_text("__init__ **b** [x](http://e) <img> | `c`")
    assert not set("*[]<>|`") & set(escaped)
    assert "__" not in escaped and "://" not in escaped


def test_md_block_fence_outlasts_backticks_in_the_text():
    assert md_block("a\n````\nb").splitlines()[0] == "`````text"


# ---------------------------------------------------------------------- terminal

def test_terminal_report_contents():
    out = terminal(single(), execution())
    assert "Target: pay.py (Pay)" in out
    assert "40.0% of other non-test files" in out
    assert "├── Order (order.py)" in out and "└── Mail (mail.py), depth 2" in out
    assert "HIGH Weak hash" in out and "pay.py:9" in out
    assert "1 of 3 passed, 1 failed, 1 skipped" in out
    assert out.index("FAIL") < out.index("SKIP") < out.index("PASS")
    assert "missing 'currency'" in out


def test_terminal_changeset_report_lists_changed_files():
    out = terminal(changeset(single(whole_file=False, target_symbols=["Pay.charge"], changed_symbols=["pay.Pay.charge"])))
    assert "Compared with: main" in out
    assert re.search(r"pay\.py\s+│ Pay\.charge", out)
    assert "(not run)" in out


def test_terminal_prints_repository_text_literally():
    for report in (evil_report(), changeset(evil_report())):
        out = terminal(report, execution(error="[bold]no[/bold] [/] \x1b[31m"))
        assert "Target: " in out and "└── [red]Evil[/red]" in out
        assert "<i>title</i> [bold]x" in out
        assert "[bold]no[/bold] [/]" in out
        assert "\x1b" not in out


# ---------------------------------------------------------------------- markdown

def test_markdown_report_sections():
    md = ReportGenerator().generate_markdown(single(), execution())
    assert md.startswith("# Codebase Doctor report: `pay.py`")
    assert [line for line in md.splitlines() if line.startswith("## ")] == [
        "## Affected components (2)", "## Risk findings (1)",
        "## Generated tests: 1 of 3 passed, 1 failed, 1 skipped (0.4s)",
    ]
    assert "- **HIGH** Weak hash at `pay.py:9`" in md


def test_pr_comment_puts_the_summary_and_checklist_before_the_details():
    md = ReportGenerator().generate_pr_markdown(changeset(single()), execution())
    top, details = md.split("<details>", 1)
    assert "**Blast Radius: 40.0%** of other non-test files (2 files)" in top
    assert "compared with `main`" in top
    checks = [line for line in top.splitlines() if line.startswith("- [ ] ")]
    assert checks == [
        "- [ ] Failing test `test_order_l12_calls_pay_charge`: `order.py:12 calls Pay.charge(): missing 'currency'`",
        "- [ ] `order.py` (`Order`) calls the changed code at lines 7, 12",
        "- [ ] `mail.py` (`Mail`) depends on the changed code indirectly",
        "- [ ] Run `tests/test_pay.py`, which uses the changed code",
    ]
    assert "<summary>Diff stat</summary>" in details
    assert md.count("<details>") == md.count("</details>") == 5


def test_pr_comment_with_no_dependents_has_no_checklist():
    alone = single(affected_components=[], affected_files=[], affected_test_files=[], detailed_risks=[],
                   risk_areas=[], suggested_tests=[])
    md = ReportGenerator().generate_pr_markdown(changeset(alone))
    assert "What to check" not in md
    assert "Nothing else in the repository depends on this." in md
    assert "No findings." in md and "No tests generated" in md


def test_call_lines_are_not_guessed_when_two_files_share_a_name():
    report = single(affected_components=[], affected_files=["a/order.py", "b/order.py"])
    md = ReportGenerator().generate_pr_markdown(changeset(report))
    assert "at line" not in md


def test_long_lists_are_capped():
    files = [f"m{i}.py" for i in range(MAX_ROWS + 30)]
    report = single(affected_files=files, affected_components=[], affected_test_files=[])
    md = ReportGenerator().generate_pr_markdown(changeset(report))
    assert md.count("- [ ] ") == MAX_ROWS
    assert "... and 30 more" in md


def test_markdown_cannot_be_injected():
    generator = ReportGenerator()
    for md in (
        generator.generate_markdown(evil_report(), execution(EVIL_ERROR)),
        generator.generate_pr_markdown(changeset(evil_report(), diff_stat="```\n</details><script>"), execution(EVIL_ERROR)),
    ):
        rows = [line for line in md.splitlines() if line.startswith("|")]
        assert len(rows) == 2 + 3 and all(row.count("|") == 4 for row in rows)  # header, rule, three tests
        assert "\x1b" not in md
        # Outside code, none of the repository's markup survives.
        prose = re.sub(r"^(`{3,}).*?^\1$", "", md, flags=re.S | re.M)
        prose = re.sub(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", "", prose)
        assert not re.search(r"<(script|img|b|i)\b|\]\(http", prose)
        assert prose.count("<details>") == prose.count("</details>")


# -------------------------------------------------------------------------- html

def test_html_report_contents(tmp_path):
    out = tmp_path / "new" / "report.html"
    ReportGenerator().export_html(single(), out, execution())
    text = Page(out.read_text(encoding="utf-8")).text
    for expected in ("pay.py (Pay)", "Blast radius: 40.0%", "Order", "Weak hash", "pay.py:9", "missing 'currency'"):
        assert expected in text


def test_changeset_html_report_contents(tmp_path):
    out = tmp_path / "report.html"
    ReportGenerator().export_changeset_html(changeset(single()), out)
    page = Page(out.read_text(encoding="utf-8"))
    assert "Changed files" in page.text and "whole file" in page.text and "test_import_pay" in page.text


def test_html_escapes_repository_text():
    expected = Page(ReportGenerator().render_html(changeset(single()), execution())).tags
    for report in (evil_report(), changeset(evil_report(), base_ref="<script>x</script>")):
        source = ReportGenerator().render_html(report, execution(EVIL_ERROR))
        page = Page(source)
        assert page.tags <= expected and not {"script", "img", "b", "i"} & page.tags
        assert EVIL_NAME in page.text and EVIL_FILE in page.text  # shown, as text
        assert "script-src" not in source and "default-src 'none'" in source


def test_html_placeholders_in_names_are_not_expanded():
    page = ReportGenerator().render_html(single(target_file="$body.py", target_symbols=["${title}"]))
    assert "<title>Codebase Doctor: $body.py (${title})</title>" in page
