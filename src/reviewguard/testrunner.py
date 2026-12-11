"""Running the project's test suite and comparing results against the baseline."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

COUNT_RE = re.compile(r"(\d+) (passed|failed|errors?|skipped)")
FAILING_RE = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)


@dataclass
class TestResult:
    """Outcome of one test-suite execution."""

    __test__ = False  # not a pytest test class

    label: str
    command: str | None
    exit_code: int | None = None
    passed: int | None = None
    failed: int | None = None
    errors: int | None = None
    skipped: int | None = None
    failing: list[str] = field(default_factory=list)
    duration: float = 0.0
    note: str = ""

    @property
    def total(self) -> int | None:
        """Number of tests executed, when counts could be parsed."""
        counts = [self.passed, self.failed, self.errors]
        return sum(c or 0 for c in counts) if any(c is not None for c in counts) else None

    @property
    def ok(self) -> bool:
        """True when the suite ran and exited successfully."""
        return self.exit_code == 0

    def to_dict(self) -> dict:
        """Serialise to a JSON-compatible dict."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> TestResult:
        """Rebuild from `to_dict` output."""
        return cls(**data)


def detect_command(root: Path) -> str | None:
    """Guess the test command from common project markers."""
    has_python_tests = (root / "tests").is_dir() or (root / "pytest.ini").is_file() or (root / "conftest.py").is_file()
    if (root / "pyproject.toml").is_file() and shutil.which("uv"):
        return "uv run pytest -q" if has_python_tests or _mentions_pytest(root) else None
    if has_python_tests:
        return "python -m pytest -q"
    if (root / "package.json").is_file() and '"test"' in (root / "package.json").read_text(encoding="utf-8", errors="replace"):
        return "npm test --silent"
    if (root / "Cargo.toml").is_file():
        return "cargo test"
    if (root / "go.mod").is_file():
        return "go test ./..."
    return None


def _mentions_pytest(root: Path) -> bool:
    """True when pyproject.toml references pytest."""
    return "pytest" in (root / "pyproject.toml").read_text(encoding="utf-8", errors="replace")


def parse_output(output: str, result: TestResult) -> None:
    """Fill counts and failing test ids from runner output (pytest/jest-style summaries)."""
    summary = [line for line in output.splitlines() if COUNT_RE.search(line)]
    if summary:
        counts = {kind.rstrip("s") if kind.startswith("error") else kind: int(n) for n, kind in COUNT_RE.findall(summary[-1])}
        result.passed = counts.get("passed", 0)
        result.failed = counts.get("failed", 0)
        result.errors = counts.get("error", 0)
        result.skipped = counts.get("skipped", 0)
    result.failing = sorted(set(FAILING_RE.findall(output)))


def run_tests(root: Path, command: str | None, timeout: int, label: str, log_path: Path) -> TestResult:
    """Run the configured test command, saving the full log; never raises for test failures."""
    result = TestResult(label=label, command=command)
    if not command:
        result.note = "no test command configured or detected"
        return result
    started = time.monotonic()
    try:
        # The command comes from the user's own config or project markers, so shell use is intended.
        proc = subprocess.run(command, cwd=root, shell=True, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
        output = proc.stdout + proc.stderr
        result.exit_code = proc.returncode
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        result.note = f"timed out after {timeout}s"
    result.duration = round(time.monotonic() - started, 2)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(output, encoding="utf-8")
    parse_output(output, result)
    return result


def regression(baseline: TestResult | None, current: TestResult | None) -> str:
    """Describe a regression of `current` versus `baseline`; empty string when none."""
    if current is None or current.command is None:
        return ""
    if current.exit_code is None:
        return current.note or "test run did not complete"
    if current.ok:
        return ""
    if baseline is None or baseline.exit_code is None:
        return "tests failing and no baseline is available"
    new_failures = sorted(set(current.failing) - set(baseline.failing))
    if new_failures:
        return "new failing tests: " + ", ".join(new_failures[:10])
    if current.failed is not None and baseline.failed is not None and current.failed > baseline.failed:
        return f"failed tests increased from {baseline.failed} to {current.failed}"
    if baseline.ok:
        return "test suite passed before fixes and fails now"
    return ""


def save_result(result: TestResult, path: Path) -> None:
    """Write a test result as JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
