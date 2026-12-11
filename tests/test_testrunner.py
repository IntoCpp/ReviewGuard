"""Tests for test-suite execution, output parsing and regression detection."""

import sys

from reviewguard.testrunner import TestResult, detect_command, parse_output, regression, run_tests


def result(**kwargs) -> TestResult:
    """TestResult with a command set, for regression comparisons."""
    return TestResult(label="x", command="cmd", **kwargs)


def test_parse_pytest_output():
    """Goal: counts and failing test ids are extracted from pytest output.
    Expected: 2 failed, 10 passed, 1 skipped, 1 error; failing ids listed; total 13.
    On failure: investigate COUNT_RE / FAILING_RE in parse_output."""
    output = "FAILED tests/a.py::test_x - assert\nERROR tests/b.py::test_y\n" \
             "== 2 failed, 10 passed, 1 skipped, 1 error in 0.3s =="
    parsed = result()
    parse_output(output, parsed)
    assert (parsed.passed, parsed.failed, parsed.skipped, parsed.errors) == (10, 2, 1, 1)
    assert parsed.failing == ["tests/a.py::test_x", "tests/b.py::test_y"]
    assert parsed.total == 13


def test_parse_jest_summary_uses_last_summary_line():
    """Goal: Jest-style summaries are parsed from the last line that contains counts.
    Expected: 1 failed, 5 passed.
    On failure: investigate summary line selection in parse_output."""
    parsed = result()
    parse_output("Test Suites: 1 failed, 1 total\nTests:       1 failed, 5 passed, 6 total\n", parsed)
    assert (parsed.failed, parsed.passed) == (1, 5)


def test_run_tests_records_exit_code_counts_and_log(tmp_path):
    """Goal: the runner executes the command, keeps the full log and parses counts.
    Expected: exit code 1, 1 failed / 2 passed, log file written.
    On failure: investigate run_tests subprocess handling on this platform's shell."""
    script = tmp_path / "t.py"
    script.write_text("print('FAILED t::a')\nprint('1 failed, 2 passed in 0.1s')\nraise SystemExit(1)\n", encoding="utf-8")
    log = tmp_path / "logs" / "run.log"
    outcome = run_tests(tmp_path, f'"{sys.executable}" t.py', 60, "baseline", log)
    assert outcome.exit_code == 1 and outcome.failed == 1 and outcome.passed == 2
    assert "1 failed" in log.read_text(encoding="utf-8")


def test_run_tests_timeout_and_missing_command(tmp_path):
    """Goal: hung test suites and projects without tests are handled without exceptions.
    Expected: timeout -> exit_code None with a note; no command -> note and no execution.
    On failure: investigate the TimeoutExpired branch and the no-command branch of run_tests."""
    slow = run_tests(tmp_path, f'"{sys.executable}" -c "import time; time.sleep(5)"', 1, "x", tmp_path / "l.log")
    assert slow.exit_code is None and "timed out" in slow.note
    none = run_tests(tmp_path, None, 1, "x", tmp_path / "n.log")
    assert none.command is None and "no test command" in none.note


def test_regression_rules():
    """Goal: only failures introduced after the baseline count as regressions.
    Expected: passing -> none; new failing id -> regression; same pre-existing failures -> none;
    passing baseline then failing -> regression; no tests -> none.
    On failure: investigate regression()."""
    base_ok = result(exit_code=0, passed=3, failed=0)
    base_bad = result(exit_code=1, passed=2, failed=1, failing=["t::a"])
    assert regression(base_ok, result(exit_code=0, passed=3, failed=0)) == ""
    assert "t::b" in regression(base_bad, result(exit_code=1, failed=2, failing=["t::a", "t::b"]))
    assert regression(base_bad, result(exit_code=1, passed=2, failed=1, failing=["t::a"])) == ""
    assert "passed before" in regression(base_ok, result(exit_code=1))
    assert regression(None, TestResult(label="x", command=None)) == ""
    assert "no baseline" in regression(None, result(exit_code=1))


def test_detect_command(tmp_path):
    """Goal: a sensible test command is guessed from project markers.
    Expected: None for an empty project; a pytest command when tests/ exists; npm for package.json.
    On failure: investigate detect_command marker checks."""
    assert detect_command(tmp_path) is None
    (tmp_path / "tests").mkdir()
    assert "pytest" in detect_command(tmp_path)
    other = tmp_path / "js"
    other.mkdir()
    (other / "package.json").write_text('{"scripts": {"test": "jest"}}', encoding="utf-8")
    assert detect_command(other) == "npm test --silent"
