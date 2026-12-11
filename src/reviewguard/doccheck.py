"""Deterministic check of the mandatory documentation rules for Python code.

Rules: every function with more than 5 lines of code has a docstring, and every test
documents its goal, expected results and what to investigate when it fails.
"""

from __future__ import annotations

import ast
from pathlib import PurePosixPath

from .scope import Range, overlaps

MAX_UNDOCUMENTED_LINES = 5
REVIEWER_NAME = "doccheck"


def is_test_file(path: str) -> bool:
    """Heuristic: pytest-style test module or a file under a tests directory."""
    pure = PurePosixPath(path)
    return pure.name.startswith("test_") or pure.name.endswith("_test.py") or "tests" in pure.parts[:-1]


def code_line_count(node: ast.FunctionDef | ast.AsyncFunctionDef, lines: list[str]) -> int:
    """Count non-blank, non-comment body lines, excluding the docstring."""
    body = node.body
    if ast.get_docstring(node) is not None:
        body = body[1:]
    if not body:
        return 0
    start, end = body[0].lineno, node.end_lineno or body[-1].lineno
    return sum(1 for text in lines[start - 1:end] if text.strip() and not text.strip().startswith("#"))


def _finding(path: str, node: ast.AST, lines: list[str], title: str, evidence: str, recommendation: str) -> dict:
    """Build a raw finding in reviewer-output format."""
    return {
        "category": "maintainability", "title": title, "description": title + ".",
        "file": path, "line": node.lineno, "end_line": node.lineno,
        "snippet": lines[node.lineno - 1].strip(), "evidence": evidence,
        "impact": "Violates the project's mandatory documentation rule; intent is harder to verify.",
        "recommendation": recommendation, "severity": "low", "confidence": "high",
        "key": f"doccheck:{path}:{node.name}",
    }


def check_source(path: str, source: str, ranges: list[Range] | None, test_markers: tuple[str, ...]) -> list[dict]:
    """Return raw findings for functions in `ranges` that break the documentation rules."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    test_file = is_test_file(path)
    findings = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not overlaps(ranges, node.lineno, node.end_lineno or node.lineno):
            continue
        docstring = ast.get_docstring(node) or ""
        if test_file and node.name.startswith("test"):
            missing = [m for m in test_markers if m not in docstring.lower()]
            if missing:
                findings.append(_finding(
                    path, node, lines, f"Test `{node.name}` does not document goal, expected results and failure investigation",
                    f"Docstring is missing the required marker(s): {', '.join(missing)}.",
                    "Add a docstring stating the goal, the expected results and what to investigate if it fails.",
                ))
        elif not docstring and (count := code_line_count(node, lines)) > MAX_UNDOCUMENTED_LINES:
            findings.append(_finding(
                path, node, lines, f"Function `{node.name}` has no docstring",
                f"Function body has {count} lines of code (> {MAX_UNDOCUMENTED_LINES}) and no docstring.",
                "Add a one-line docstring explaining the function's purpose.",
            ))
    return findings
