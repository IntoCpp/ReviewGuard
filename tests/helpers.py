"""Shared helpers for ReviewGuard tests: temp Git projects and mocked agent output."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from reviewguard.config import Config
from reviewguard.workflow import Run

BASE_CALC = '''def divide(a, b):
    """Divide a by b."""
    return a / b
'''

CHANGED_CALC = BASE_CALC + '''

def average(values):
    total = 0
    for value in values:
        total += value
    count = len(values)
    result = total / count
    return result
'''

FIXED_CALC = BASE_CALC + '''

def average(values):
    """Return the arithmetic mean of values, or 0.0 for an empty sequence."""
    if not values:
        return 0.0
    total = 0
    for value in values:
        total += value
    count = len(values)
    result = total / count
    return result
'''

UTILS = '''def clamp(value, low, high):
    """Clamp value to [low, high]."""
    return max(low, min(value, high))
'''

# Fake test runner: fails while a file named BROKEN exists in the project root.
RUN_TESTS = '''import pathlib
if pathlib.Path("BROKEN").exists():
    print("FAILED tests/test_calc.py::test_average - AssertionError")
    print("1 failed, 2 passed in 0.01s")
    raise SystemExit(1)
print("3 passed in 0.01s")
'''


def git(cwd: Path, *args: str) -> str:
    """Run git with a throwaway identity and return stdout."""
    identity = ["-c", "user.name=ReviewGuard Test", "-c", "user.email=test@example.invalid", "-c", "core.autocrlf=false"]
    result = subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout


def make_repo(tmp_path: Path, push: bool = True) -> Path:
    """Create a project with one pushed commit (calc.py, utils.py, fake test runner)."""
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "src").mkdir()
    (root / "src" / "calc.py").write_text(BASE_CALC, encoding="utf-8")
    (root / "src" / "utils.py").write_text(UTILS, encoding="utf-8")
    (root / "run_tests.py").write_text(RUN_TESTS, encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "initial")
    if push:
        remote = tmp_path / "remote.git"
        git(tmp_path, "init", "-q", "--bare", str(remote))
        git(root, "remote", "add", "origin", str(remote))
        git(root, "push", "-q", "-u", "origin", "main")
    return root


def make_config(**overrides) -> Config:
    """Config whose test command is the fake runner (fast, deterministic)."""
    settings = {"test_command": f'"{sys.executable}" run_tests.py', "test_timeout": 60}
    settings.update(overrides)
    return Config(**settings)


def raw_finding(**overrides) -> dict:
    """A valid raw finding pointing at the division in `average`."""
    data = {
        "category": "logic", "title": "average divides by zero for an empty list",
        "description": "average([]) raises ZeroDivisionError because count is 0",
        "file": "src/calc.py", "line": 11, "end_line": 11, "snippet": "result = total / count",
        "evidence": "count = len(values) is 0 for an empty list and is used as a divisor",
        "impact": "Callers crash on empty input", "recommendation": "Return 0.0 when values is empty",
        "severity": "high", "confidence": "high",
    }
    if "line" in overrides and "end_line" not in overrides:
        overrides = {**overrides, "end_line": overrides["line"]}
    data.update(overrides)
    return data


def doc_finding(**overrides) -> dict:
    """A raw maintainability finding about the missing docstring of `average`."""
    data = raw_finding(
        category="maintainability", title="Function average has no docstring",
        description="average has more than 5 lines of code and no docstring",
        line=6, end_line=6, snippet="def average(values):", severity="low",
        evidence="No docstring present", recommendation="Add a one-line docstring",
    )
    if "line" in overrides and "end_line" not in overrides:
        overrides = {**overrides, "end_line": overrides["line"]}
    data.update(overrides)
    return data


def write_review(run: Run, reviewer: str, findings: list[dict] | None = None, resolutions: dict | None = None) -> None:
    """Mock a reviewer by writing its output file for the current round."""
    payload = {"reviewer": reviewer, "findings": findings or [],
               "resolutions": [{"id": k, "resolved": v, "evidence": "checked"} for k, v in (resolutions or {}).items()]}
    path = run.round_dir() / "reviews" / f"{reviewer}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")


def write_all_reviews(run: Run, outputs: dict[str, list[dict]] | None = None, resolutions: dict | None = None) -> None:
    """Mock every enabled reviewer; unspecified reviewers report nothing."""
    outputs = outputs or {}
    for reviewer in run.state.reviewers:
        write_review(run, reviewer, outputs.get(reviewer), (resolutions or {}).get(reviewer))


def write_confirmation(run: Run, reviewer: str, verdicts: dict[str, str]) -> None:
    """Mock a confirming reviewer's verdict file."""
    payload = {"reviewer": reviewer, "verdicts": [{"id": k, "verdict": v, "reason": "checked"} for k, v in verdicts.items()]}
    path = run.round_dir() / "confirmations" / f"{reviewer}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def write_fix_log(run: Run, entries: dict[str, str]) -> None:
    """Mock the fixer's log: `{finding_id: 'fixed' | 'skipped'}`."""
    fixes = [{"id": k, "status": v, "files": ["src/calc.py"], "note": f"{v} by test"} for k, v in entries.items()]
    (run.round_dir() / "fix_log.json").write_text(json.dumps({"fixes": fixes}), encoding="utf-8")
