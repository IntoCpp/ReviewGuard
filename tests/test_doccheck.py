"""Tests for the deterministic documentation-rule checker."""

from reviewguard.doccheck import check_source, code_line_count, is_test_file

MARKERS = ("goal", "expect", "fail")

LONG_UNDOCUMENTED = '''def long_one(x):
    a = 1
    b = 2
    # comment lines do not count

    c = 3
    d = 4
    e = 5
    return a + b + c + d + e + x
'''

SHORT_UNDOCUMENTED = '''def short_one(x):
    y = x + 1
    return y
'''


def test_long_function_without_docstring_is_flagged():
    """Goal: functions with more than 5 lines of code need a docstring.
    Expected: one low-severity maintainability finding with a stable key and the def line as snippet.
    On failure: investigate code_line_count and the docstring branch in check_source."""
    findings = check_source("src/m.py", LONG_UNDOCUMENTED, None, MARKERS)
    assert len(findings) == 1
    assert findings[0]["key"] == "doccheck:src/m.py:long_one"
    assert findings[0]["snippet"] == "def long_one(x):"
    assert findings[0]["severity"] == "low"


def test_short_or_documented_functions_pass():
    """Goal: short functions and documented long functions are compliant.
    Expected: no findings.
    On failure: investigate MAX_UNDOCUMENTED_LINES and docstring detection."""
    documented = LONG_UNDOCUMENTED.replace("def long_one(x):\n", 'def long_one(x):\n    """Sum things."""\n')
    assert check_source("src/m.py", SHORT_UNDOCUMENTED + documented, None, MARKERS) == []


def test_code_line_count_ignores_blank_comment_and_docstring_lines():
    """Goal: only real code lines count toward the 5-line threshold.
    Expected: 6 code lines for LONG_UNDOCUMENTED.
    On failure: investigate code_line_count."""
    import ast
    node = ast.parse(LONG_UNDOCUMENTED).body[0]
    assert code_line_count(node, LONG_UNDOCUMENTED.splitlines()) == 6


def test_tests_must_document_goal_expectation_and_failure():
    """Goal: every test documents goal, expected results and failure investigation.
    Expected: undocumented and partially documented tests are flagged; the complete one is not.
    On failure: investigate the test branch of check_source and is_test_file."""
    source = '''def test_none():
    assert True

def test_partial():
    """Goal: something."""
    assert True

def test_full():
    """Goal: x. Expected: y. On failure: check z."""
    assert True
'''
    flagged = {f["key"].rsplit(":", 1)[1] for f in check_source("tests/test_a.py", source, None, MARKERS)}
    assert flagged == {"test_none", "test_partial"}


def test_only_changed_ranges_are_checked_and_syntax_errors_ignored():
    """Goal: in diff mode, untouched legacy functions are not flagged; broken files do not crash.
    Expected: no findings when the range misses the function; [] for invalid syntax.
    On failure: investigate the overlaps filter and SyntaxError handling."""
    assert check_source("src/m.py", LONG_UNDOCUMENTED, [(50, 60)], MARKERS) == []
    assert check_source("src/m.py", "def broken(:\n", None, MARKERS) == []


def test_is_test_file():
    """Goal: recognise pytest-style test modules.
    Expected: test_*.py, *_test.py and files under tests/ are test files; others are not.
    On failure: investigate is_test_file."""
    assert is_test_file("tests/helpers.py")
    assert is_test_file("pkg/test_x.py")
    assert is_test_file("pkg/x_test.py")
    assert not is_test_file("src/testing_utils.py")
