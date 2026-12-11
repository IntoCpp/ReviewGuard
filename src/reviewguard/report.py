"""Final Markdown report of a ReviewGuard run."""

from __future__ import annotations

from .models import SEVERITIES, Finding, Status
from .testrunner import TestResult, regression
from .workflow import Run

STATUS_LABELS = {
    Status.FIXED_VERIFIED: "Fixed and verified",
    Status.FIXED_UNVERIFIED: "Fixed, verification incomplete",
    Status.NOT_FIXED: "Not fixed",
    Status.ESCALATED: "Not fixed (escalated to user)",
    Status.CONFIRMED: "Not fixed (pending)",
}


def final_status(finding: Finding, final_regression: str) -> tuple[str, str]:
    """Status and reason for the report, downgrading or upgrading on the final test run."""
    if finding.status == Status.FIXED_VERIFIED and final_regression:
        return Status.FIXED_UNVERIFIED, f"final test run regressed: {final_regression}"
    resolved = finding.verdicts and sum(finding.verdicts.values()) * 2 > len(finding.verdicts)
    if finding.status == Status.FIXED_UNVERIFIED and resolved and not final_regression:
        return Status.FIXED_VERIFIED, "re-review confirmed resolution; final tests show no regression"
    return finding.status, finding.reason


def _cell(text: str) -> str:
    """Escape a value for a Markdown table cell."""
    return str(text).replace("|", "\\|").replace("\n", " ")


def _scope_section(run: Run) -> list[str]:
    """Section 1: what was reviewed."""
    state = run.state
    lines = ["## 1. Review scope", "", f"- Project: `{state.root}`", f"- Mode: {state.base_description}",
             f"- Files reviewed initially: {len(state.files)}"]
    lines += [f"  - `{path}`" for path in state.files[:40]]
    if len(state.files) > 40:
        lines.append(f"  - ... and {len(state.files) - 40} more")
    return lines + [""]


def _reviewer_section(run: Run) -> list[str]:
    """Section 2: which reviewers ran and which failed."""
    lines = ["## 2. Reviewers executed", "",
             f"- Reviewers: {', '.join(run.state.reviewers)} (+ deterministic doccheck)" if run.config.doccheck
             else f"- Reviewers: {', '.join(run.state.reviewers)}",
             f"- Rounds: initial review + {run.state.fixes_done} fix/re-review round(s) (limit {run.state.max_fix_rounds})"]
    for record in run.state.rounds:
        for name, reason in record.get("failed", {}).items():
            lines.append(f"- Round {record['round']}: **{name} failed** - {reason}")
        rejected = len(record.get("rejected", []))
        if rejected:
            lines.append(f"- Round {record['round']}: {rejected} finding(s) rejected during validation (evidence or scope)")
    return lines + [""]


def _findings_section(reported: list[tuple[Finding, str, str]]) -> list[str]:
    """Sections 3 and 4: confirmed findings by severity, each with its fix status."""
    lines = ["## 3. Confirmed findings and fix status", ""]
    if not reported:
        return lines + ["No confirmed problems were found.", "", "## 4. Fix status details", "", "Nothing to fix.", ""]
    for severity in SEVERITIES:
        group = [item for item in reported if item[0].severity == severity]
        if not group:
            continue
        lines += [f"### {severity.capitalize()}", "", "| ID | Category | Location | Finding | Fix status |", "|---|---|---|---|---|"]
        for finding, status, _ in group:
            lines.append(f"| {finding.id} | {finding.category} | `{finding.location}` | {_cell(finding.title)} | {STATUS_LABELS[status]} |")
        lines.append("")
    lines += ["## 4. Fix status details", ""]
    for finding, status, reason in reported:
        lines.append(f"- **{finding.id}** {STATUS_LABELS[status]} - {reason or 'n/a'}")
        lines.append(f"  - Impact: {finding.impact}")
    return lines + [""]


def _tests_section(run: Run) -> list[str]:
    """Section 6: every test execution with counts."""
    lines = ["## 6. Test execution", ""]
    if not run.state.tests:
        return lines + ["No tests were executed.", ""]
    lines += ["| Run | Command | Executed | Passed | Failed | Errors | Exit code |", "|---|---|---|---|---|---|---|"]
    for label, data in run.state.tests.items():
        result = TestResult.from_dict(data)
        if result.command is None:
            lines.append(f"| {label} | - | - | - | - | - | {result.note} |")
            continue
        values = [result.total, result.passed, result.failed, result.errors]
        shown = ["?" if v is None else str(v) for v in values]
        exit_code = result.exit_code if result.exit_code is not None else result.note
        lines.append(f"| {label} | `{_cell(result.command)}` | {' | '.join(shown)} | {exit_code} |")
    return lines + [""]


def _concerns_section(run: Run, reported: list[tuple[Finding, str, str]], final_regression: str) -> list[str]:
    """Section 7: unresolved issues, regressions, warnings and findings worth investigating."""
    lines = ["## 7. Remaining concerns", ""]
    unresolved = [f"- {f.id} ({STATUS_LABELS[s]}): {f.title} - {r}" for f, s, r in reported if s != Status.FIXED_VERIFIED]
    lines += unresolved
    if final_regression:
        lines.append(f"- Test regression after fixes: {final_regression}")
    lines += [f"- Warning: {w}" for w in run.state.warnings]
    unconfirmed = [f for f in run.state.findings if f.status == Status.UNCONFIRMED]
    if unconfirmed:
        lines += ["", "Unconfirmed findings (not treated as defects, not auto-fixed; investigate if relevant):", ""]
        lines += [f"- {f.id} [{f.severity}/{f.category}] `{f.location}` {f.title} - {f.reason}" for f in unconfirmed]
    if len(lines) == 2:
        lines.append("None.")
    return lines + [""]


def build_report(run: Run) -> str:
    """Render the complete Markdown report."""
    tests = list(run.state.tests.values())
    final = TestResult.from_dict(tests[-1]) if run.state.fixes_done and tests else None
    final_regression = regression(run.baseline(), final) if final else ""
    reported = []
    for finding in sorted((f for f in run.state.findings if f.status in Status.REPORTED), key=Finding.priority):
        status, reason = final_status(finding, final_regression)
        reported.append((finding, status, reason))
    lines = [f"# ReviewGuard report - run {run.state.run_id}", ""]
    lines += _scope_section(run) + _reviewer_section(run) + _findings_section(reported)
    lines += ["## 5. Files modified", ""]
    lines += [f"- `{path}`" for path in run.state.modified_files] or ["No files were modified."]
    lines += [""] + _tests_section(run) + _concerns_section(run, reported, final_regression)
    lines.append(f"_Intermediate data: `{run.dir}`_")
    return "\n".join(lines) + "\n"


def write_report(run: Run) -> str:
    """Write report.md into the run directory, mark the run done and return the path."""
    path = run.dir / "report.md"
    path.write_text(build_report(run), encoding="utf-8")
    run.state.phase = "done"
    run.save()
    return str(path)
