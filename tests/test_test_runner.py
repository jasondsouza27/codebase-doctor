"""
Tests for TestRunner: outcomes, messages and durations read from pytest's JUnit report.
"""

import os
import textwrap

import pytest

from codebase_doctor.test_runner import TestRunner


@pytest.fixture
def run(tmp_path):
    def _run(timeout_seconds=60, **files):
        paths = []
        for name, code in files.items():
            path = tmp_path / f"{name}.py"
            path.write_text(textwrap.dedent(code), encoding="utf-8")
            paths.append(path)
        return TestRunner(tmp_path).run_tests(paths, timeout_seconds=timeout_seconds)
    return _run


def _counts(execution):
    return execution.total, execution.passed, execution.failed, execution.skipped


def test_pass_has_real_duration_and_bare_name(run):
    execution = run(test_a="""
        import time
        def test_slow(): time.sleep(0.2)
        class TestGroup:
            def test_method(self): print("printed text")
    """)
    assert _counts(execution) == (2, 2, 0, 0)
    slow, method = execution.results
    assert (slow.test_name, slow.passed, slow.error_message) == ("test_slow", True, None)
    assert slow.duration_sec >= 0.2 > method.duration_sec
    assert method.test_name == "test_method"
    assert execution.duration_sec >= slow.duration_sec
    assert "2 passed" in execution.raw_output


def test_fail_reports_one_line_message(run):
    execution = run(test_a="""
        def test_bad():
            assert [1] == [2], "values PASSED through"
        def test_raises():
            raise KeyError("missing")
    """)
    assert _counts(execution) == (2, 0, 2, 0)
    bad, raises = (r.error_message for r in execution.results)
    assert "values PASSED through" in bad and "\n" not in bad
    assert raises == "KeyError: 'missing'"
    assert "assert [1] == [2]" in execution.raw_output


def test_skip_and_xfail_are_not_failures(run):
    execution = run(test_a="""
        import pytest
        @pytest.mark.skip(reason="not on this platform")
        def test_skipped(): pass
        @pytest.mark.xfail(reason="known bug")
        def test_known(): assert False
        def test_ok(): pass
    """)
    assert _counts(execution) == (3, 1, 0, 2)
    messages = {r.test_name: r.error_message for r in execution.results}
    assert messages == {
        "test_skipped": "Skipped: not on this platform", "test_known": "Skipped: known bug", "test_ok": None,
    }


def test_fixture_error_counts_as_failure(run):
    execution = run(test_a="""
        import pytest
        @pytest.fixture
        def broken(): raise RuntimeError("no database")
        def test_uses_it(broken): pass
    """)
    assert _counts(execution) == (1, 0, 1, 0)
    assert execution.results[0].test_name == "test_uses_it"
    assert "no database" in execution.results[0].error_message


def test_collection_error_names_the_exception(run):
    execution = run(test_a="import module_that_does_not_exist\n")
    assert _counts(execution) == (1, 0, 1, 0)
    assert execution.results[0].test_name == "test_a"
    assert execution.results[0].error_message == (
        "Collection error: ModuleNotFoundError: No module named 'module_that_does_not_exist'"
    )


def test_timeout(run):
    execution = run(timeout_seconds=3, test_a="""
        import time
        def test_hangs(): time.sleep(30)
    """)
    assert _counts(execution) == (1, 0, 1, 0)
    assert execution.duration_sec < 20
    assert execution.results[0].error_message == "Test execution timed out after 3s"
    assert "timed out" in execution.raw_output


def test_run_that_never_starts_is_a_failure(tmp_path):
    execution = TestRunner(tmp_path).run_tests(tmp_path / "test_missing.py")
    assert _counts(execution) == (1, 0, 1, 0)
    assert "not found" in execution.results[0].error_message


def test_no_tests_collected_is_empty(run):
    assert _counts(run(test_a="x = 1\n")) == (0, 0, 0, 0)


def test_an_edit_that_keeps_size_and_time_is_still_seen(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    # Python reuses a .pyc when the source has the same size and modification second.
    lib = tmp_path / "lib_same_size.py"
    test = tmp_path / "test_it.py"
    lib.write_text("VALUE = 1\n", encoding="utf-8")
    test.write_text("import lib_same_size\n\ndef test_value():\n    assert lib_same_size.VALUE == 1\n", encoding="utf-8")
    stamp = lib.stat().st_mtime
    runner = TestRunner(tmp_path)
    assert runner.run_tests(test).passed == 1

    lib.write_text("VALUE = 2\n", encoding="utf-8")
    os.utime(lib, (stamp, stamp))
    assert runner.run_tests(test).failed == 1
