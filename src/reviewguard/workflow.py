"""Run state machine: review -> consensus -> fix -> re-review, with loop prevention."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from . import consensus, doccheck
from .config import Config
from .models import Finding, Status, load_json_document, parse_review, parse_verdicts
from .scope import (
    Scope, changed_scope, diff_since_snapshot, explicit_scope, hash_files,
    is_reviewable, overlaps, project_files, read_text, take_snapshot,
)
from .testrunner import TestResult, detect_command, regression, run_tests, save_result

RG_DIR = ".reviewguard"
HIGH_SEVERITIES = ("critical", "high")


class WorkflowError(RuntimeError):
    """Raised when a command is called in the wrong phase or with missing data."""


@dataclass
class RunState:
    """Persistent state of one ReviewGuard run (stored as state.json)."""

    run_id: str
    root: str
    mode: str
    base_description: str
    reviewers: list[str]
    max_fix_rounds: int
    files: list[str]
    round: int = 0
    phase: str = "reviewing"
    fixes_done: int = 0
    findings: list[Finding] = field(default_factory=list)
    rounds: list[dict] = field(default_factory=list)
    tests: dict[str, dict] = field(default_factory=dict)
    modified_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class Run:
    """A run directory plus its state; every CLI command loads, mutates and saves one."""

    def __init__(self, root: Path, run_dir: Path, state: RunState, config: Config):
        self.root, self.dir, self.state, self.config = root, run_dir, state, config

    @classmethod
    def load(cls, root: Path, config: Config, run_id: str | None = None) -> Run:
        """Load the given run, or the most recent one."""
        base = root / RG_DIR
        if run_id is None:
            pointer = base / "current"
            if not pointer.is_file():
                raise WorkflowError("No ReviewGuard run found. Start one with `reviewguard start`.")
            run_id = pointer.read_text(encoding="utf-8").strip()
        run_dir = base / "runs" / run_id
        data = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        data["findings"] = [Finding.from_dict(f) for f in data.get("findings", [])]
        return cls(root, run_dir, RunState(**data), config)

    def save(self) -> None:
        """Persist state.json."""
        data = asdict(self.state)
        write_json(self.dir / "state.json", data)

    def round_dir(self, number: int | None = None) -> Path:
        """Directory holding one round's artefacts."""
        return self.dir / f"round-{self.state.round if number is None else number}"

    @property
    def record(self) -> dict:
        """Bookkeeping dict of the current round."""
        return self.state.rounds[self.state.round]

    @property
    def active_reviewers(self) -> tuple[str, ...]:
        """Enabled reviewers that did not fail in the current round."""
        failed = self.record.get("failed", {})
        return tuple(r for r in self.state.reviewers if r not in failed)

    def finding(self, finding_id: str) -> Finding:
        """Look up a finding by id."""
        return next(f for f in self.state.findings if f.id == finding_id)

    def latest_tests(self) -> TestResult | None:
        """Most recent test result (insertion order), if any."""
        if not self.state.tests:
            return None
        return TestResult.from_dict(list(self.state.tests.values())[-1])

    def baseline(self) -> TestResult | None:
        """Test result recorded before any fix."""
        data = self.state.tests.get("baseline")
        return TestResult.from_dict(data) if data else None


def write_json(path: Path, data: object) -> None:
    """Write pretty-printed JSON, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


# --------------------------------------------------------------------------- start


def start(root: Path, config: Config, all_files: bool = False, paths: list[str] | None = None) -> tuple[Run, dict]:
    """Create a run, compute the review scope and write the round-0 brief."""
    scope = explicit_scope(root, config, paths or []) if all_files or paths else changed_scope(root, config)
    base = root / RG_DIR
    base.mkdir(exist_ok=True)
    (base / ".gitignore").write_text("*\n", encoding="utf-8")
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = base / "runs" / run_id
    suffix = 1
    while run_dir.exists():
        suffix += 1
        run_dir = base / "runs" / f"{run_id}-{suffix}"
    run_dir.mkdir(parents=True)
    (base / "current").write_text(run_dir.name, encoding="utf-8")
    state = RunState(
        run_id=run_dir.name, root=str(root), mode=scope.mode, base_description=scope.base_description,
        reviewers=list(config.reviewers), max_fix_rounds=config.max_fix_rounds, files=scope.files,
    )
    run = Run(root, run_dir, state, config)
    if not scope.files:
        state.phase = "done"
        state.rounds.append({"round": 0, "files": {}})
        run.save()
        return run, {"status": "empty", "message": "No files in scope: nothing to review.", "next": "report"}
    prepare_round(run, 0, scope, verify={})
    run.save()
    return run, round_summary(run)


def prepare_round(run: Run, number: int, scope: Scope, verify: dict[str, list[str]]) -> None:
    """Write the round's diff, brief and deterministic doccheck output; reset per-round bookkeeping."""
    run.state.round, run.state.phase = number, "reviewing"
    rdir = run.round_dir(number)
    (rdir / "reviews").mkdir(parents=True, exist_ok=True)
    (rdir / "scope.diff").write_text(scope.diff, encoding="utf-8")
    run.state.rounds.append({
        "round": number, "files": scope.ranges, "hashes": hash_files(run.root, scope.files),
        "verify": verify, "failed": {}, "errors": {}, "rejected": [],
    })
    if run.config.doccheck:
        raw = []
        for path in scope.files:
            if path.endswith(".py"):
                raw += doccheck.check_source(path, read_text(run.root / path), scope.ranges[path], run.config.test_doc_markers)
        write_json(rdir / "reviews" / f"{doccheck.REVIEWER_NAME}.json", {"findings": raw})
    (rdir / "brief.md").write_text(render_brief(run, scope, verify), encoding="utf-8")


def _describe_ranges(ranges: list | None) -> str:
    """Render changed line ranges for the brief."""
    if ranges is None:
        return "whole file"
    return "lines " + ", ".join(f"{lo}-{hi}" if lo != hi else str(lo) for lo, hi in ranges)


def render_brief(run: Run, scope: Scope, verify: dict[str, list[str]]) -> str:
    """Markdown brief that every reviewer reads first."""
    number, rdir = run.state.round, run.round_dir()
    kind = "initial review" if number == 0 else f"re-review after fix round {number}"
    lines = [
        f"# ReviewGuard brief - run {run.state.run_id}, round {number} ({kind})", "",
        f"- Project root: `{run.root}`",
        f"- Scope: {scope.base_description}",
        f"- Diff of the code under review: `{rdir / 'scope.diff'}`" + (" (empty: review whole files)" if not scope.diff else ""),
        f"- Write your output to: `{rdir / 'reviews'}/<your-reviewer-name>.json`",
        "- Do not read other reviewers' output files. Do not modify any project file.", "",
        "## Files in scope", "",
    ]
    lines += [f"- `{path}` - {_describe_ranges(scope.ranges[path])}" for path in scope.files]
    if number > 0:
        lines += ["", "## Re-review rules", "",
                  "- Report only problems in the changed lines above or directly caused by them (e.g. broken callers).",
                  "- Do not re-raise settled items below unless you have new objective evidence of a real defect."]
        lines += _verify_section(run, verify) + _settled_section(run, scope)
    return "\n".join(lines) + "\n"


def _verify_section(run: Run, verify: dict[str, list[str]]) -> list[str]:
    """Brief section listing, per reviewer, the previous findings whose fix must be checked."""
    lines = ["", "## Verify previous findings (answer in `resolutions`)", ""]
    for reviewer, ids in sorted(verify.items()):
        lines.append(f"### {reviewer}")
        for finding in (run.finding(i) for i in ids):
            lines.append(f"- `{finding.id}` {finding.location} - {finding.title}. Expected fix: {finding.recommendation}")
    return lines


def _settled_section(run: Run, scope: Scope) -> list[str]:
    """Brief section listing evaluated findings that must not be re-litigated."""
    settled = [f for f in run.state.findings if f.file in scope.ranges and f.status != Status.PENDING]
    if not settled:
        return []
    lines = ["", "## Settled (already evaluated)", ""]
    lines += [f"- {f.location} [{f.category}] {f.title} -> {f.status}" for f in settled]
    return lines


def round_summary(run: Run) -> dict:
    """Machine-readable instructions for the coordinator to launch the reviewers."""
    rdir = run.round_dir()
    return {
        "status": "review", "run": run.state.run_id, "round": run.state.round,
        "brief": str(rdir / "brief.md"), "reviews_dir": str(rdir / "reviews"),
        "reviewers": run.state.reviewers, "files": len(run.record["files"]),
    }


# --------------------------------------------------------------------------- consensus


def _collect(run: Run) -> tuple[list[Finding], dict[str, dict[str, bool]]]:
    """Load every reviewer output of the round; record failures, schema and evidence rejections."""
    rdir, record = run.round_dir(), run.record
    names = list(run.state.reviewers)
    if (rdir / "reviews" / f"{doccheck.REVIEWER_NAME}.json").is_file():
        names.append(doccheck.REVIEWER_NAME)
    findings, resolutions = [], {}
    for name in names:
        path = rdir / "reviews" / f"{name}.json"
        if not path.is_file():
            record["failed"][name] = "no output file"
            continue
        output = parse_review(read_text(path), name)
        if output.failed:
            record["failed"][name] = output.failed
            continue
        if output.errors:
            record["errors"][name] = output.errors
        resolutions[name] = output.resolutions
        for finding in output.findings:
            reason = consensus.validate_evidence(finding, run.root) or _scope_rejection(run, finding)
            if reason:
                record["rejected"].append({"reviewer": name, "title": finding.title, "location": finding.location, "reason": reason})
            else:
                findings.append(finding)
    return findings, resolutions


def _scope_rejection(run: Run, finding: Finding) -> str:
    """In re-review rounds, reject non-severe findings that do not touch fix-changed code."""
    if run.state.round == 0 or finding.severity in HIGH_SEVERITIES:
        return ""
    ranges = run.record["files"].get(finding.file, [])
    if finding.file in run.record["files"] and overlaps(ranges, finding.line, finding.end_line, run.config.line_tolerance):
        return ""
    return "outside re-review scope (code unchanged since it was last reviewed)"


def _check_untouched(run: Run) -> None:
    """Warn when in-scope files changed while reviewers were running (reviews must not modify code)."""
    now = hash_files(run.root, list(run.record["hashes"]))
    changed = sorted(p for p, digest in run.record["hashes"].items() if now.get(p) != digest)
    if changed:
        run.state.warnings.append(f"round {run.state.round}: files changed during the review phase: {', '.join(changed)}")


def _apply_resolutions(run: Run, resolutions: dict[str, dict[str, bool]]) -> None:
    """Turn re-review verdicts into fix statuses for findings attempted in the last fix round."""
    regressed = regression(run.baseline(), run.latest_tests())
    for reviewer, ids in run.record.get("verify", {}).items():
        for finding_id in ids:
            if finding_id in resolutions.get(reviewer, {}):
                run.finding(finding_id).verdicts[reviewer] = resolutions[reviewer][finding_id]
    for finding in run.state.findings:
        if not (finding.attempted and finding.status == Status.CONFIRMED):
            continue
        votes = list(finding.verdicts.values())
        if not votes:
            finding.status, finding.reason = Status.FIXED_UNVERIFIED, "code changed but no reviewer verdict was obtained"
        elif sum(votes) * 2 > len(votes):
            finding.status = Status.FIXED_UNVERIFIED if regressed else Status.FIXED_VERIFIED
            finding.reason = f"re-review confirmed resolution; tests: {regressed or 'no regression'}"
        else:
            finding.attempted, finding.verdicts = False, {}
            finding.reason = f"fix attempt {finding.attempts} did not resolve the issue"


def _similar(a: Finding, b: Finding) -> bool:
    """Same issue regardless of line drift (used against earlier rounds)."""
    return a.file == b.file and a.category == b.category and (
        (bool(a.key) and a.key == b.key) or consensus.similarity(a, b) >= consensus.SIMILARITY_WITHOUT_SNIPPET)


def _loop_guard(run: Run, finding: Finding) -> None:
    """Settle findings that would restart a review/fix loop instead of sending them to consensus."""
    earlier = next((f for f in run.state.findings if f.round < finding.round and _similar(f, finding)), None)
    if earlier and earlier.status in (Status.FIXED_VERIFIED, Status.FIXED_UNVERIFIED):
        finding.status = Status.UNCONFIRMED
        finding.reason = f"reverses the accepted fix of {earlier.id}: possible trade-off loop, needs a user decision"
    elif earlier and earlier.status in (Status.CONFIRMED, Status.NOT_FIXED, Status.ESCALATED):
        finding.status, finding.reason = Status.REJECTED, f"duplicate of {earlier.id} (already tracked)"
    elif earlier and finding.severity not in HIGH_SEVERITIES:
        finding.status, finding.reason = Status.REJECTED, f"settled: {earlier.id} was already evaluated ({earlier.status})"
    elif (finding.category in run.config.tradeoff_categories and finding.severity == "low"
          and doccheck.REVIEWER_NAME not in finding.supporters):
        finding.status = Status.UNCONFIRMED
        finding.reason = "low-severity style finding on freshly fixed code: not auto-fixed to avoid review/fix loops"


def consensus_step(run: Run) -> dict:
    """Consolidate reviews (phase A) or apply confirmations (phase B), then decide the next action."""
    if run.state.phase == "reviewing":
        return _consolidate(run)
    if run.state.phase == "confirming":
        _apply_confirmations(run)
        return _finalize(run)
    raise WorkflowError(f"`consensus` is not valid in phase '{run.state.phase}'.")


def _consolidate(run: Run) -> dict:
    """Phase A: collect, validate, deduplicate, guard loops and request confirmations."""
    _check_untouched(run)
    raw, resolutions = _collect(run)
    _apply_resolutions(run, resolutions)
    number = run.state.round
    for index, finding in enumerate(consensus.deduplicate(raw, run.config.line_tolerance), start=1):
        finding.id, finding.round = f"R{number}-F{index}", number
        if number > 0:
            _loop_guard(run, finding)
        run.state.findings.append(finding)
    pending = [f for f in run.state.findings if f.round == number]
    requests = consensus.plan_confirmations(pending, run.config, run.active_reviewers)
    if not requests:
        return _finalize(run)
    run.record["confirm_requests"] = requests
    for reviewer, ids in requests.items():
        write_json(run.round_dir() / "confirm" / f"{reviewer}.json",
                   {"reviewer": reviewer, "findings": [_confirm_view(run.finding(i)) for i in ids]})
    run.state.phase = "confirming"
    run.save()
    return {
        "status": "needs_confirmation", "round": number,
        "requests": {r: str(run.round_dir() / "confirm" / f"{r}.json") for r in requests},
        "output_dir": str(run.round_dir() / "confirmations"),
    }


def _confirm_view(finding: Finding) -> dict:
    """The fields a confirming reviewer needs (no supporter identities, to limit anchoring)."""
    keys = ("id", "category", "title", "description", "file", "line", "end_line", "snippet",
            "evidence", "impact", "recommendation", "severity")
    return {k: getattr(finding, k) for k in keys}


def _apply_confirmations(run: Run) -> None:
    """Phase B: read each confirmer's verdicts; a missing or malformed file counts as no support."""
    for reviewer, ids in run.record.get("confirm_requests", {}).items():
        path = run.round_dir() / "confirmations" / f"{reviewer}.json"
        if not path.is_file():
            run.record["failed"][f"{reviewer} (confirmation)"] = "no output file"
            continue
        verdicts, error = parse_verdicts(read_text(path), set(ids))
        if error:
            run.record["failed"][f"{reviewer} (confirmation)"] = error
        for finding_id, (confirmed, reason) in verdicts.items():
            consensus.apply_verdict(run.finding(finding_id), reviewer, confirmed, reason)


def _finalize(run: Run) -> dict:
    """Decide statuses, then either prepare the next fix round or stop for the report."""
    number = run.state.round
    for finding in run.state.findings:
        if finding.round == number and finding.status == Status.PENDING:
            consensus.decide(finding, run.config)
    if "baseline" not in run.state.tests:
        record_tests(run, "baseline")
    open_items = [f for f in run.state.findings if f.status == Status.CONFIRMED and not f.attempted]
    regressed = regression(run.baseline(), run.latest_tests()) if run.state.fixes_done else ""
    write_json(run.round_dir() / "findings.json", [f.to_dict() for f in run.state.findings if f.round == number])
    if (open_items or regressed) and run.state.fixes_done < run.state.max_fix_rounds:
        plan_path = _prepare_fix(run, open_items, regressed)
        result = {"status": "fix", "fix_plan": str(plan_path), "fix_log": str(run.round_dir() / "fix_log.json"),
                  "items": len(open_items), "regression": regressed}
    else:
        limit = "automatic fix rounds disabled" if run.state.max_fix_rounds == 0 else "automatic fix round limit reached"
        for finding in open_items:
            previous = f"; {finding.reason}" if finding.attempts else ""
            finding.status, finding.reason = Status.NOT_FIXED, limit + previous
        run.state.phase = "done"
        result = {"status": "report"}
    run.save()
    counts = {s: sum(f.status == s for f in run.state.findings) for s in (Status.CONFIRMED, Status.ESCALATED, Status.UNCONFIRMED)}
    return {**result, "round": number, "failed_reviewers": run.record["failed"], "counts": counts}


def _prepare_fix(run: Run, items: list[Finding], regressed: str) -> Path:
    """Snapshot the project and write the prioritized fix plan for the fixer agent."""
    rdir = run.round_dir()
    files = project_files(run.root, run.config)
    write_json(rdir / "prefix_hashes.json", hash_files(run.root, files))
    take_snapshot(run.root, sorted(set(run.state.files) | {f.file for f in items}), rdir / "before")
    run.record["fix_plan"] = [f.id for f in sorted(items, key=Finding.priority)]
    path = rdir / "fix_plan.md"
    path.write_text(render_fix_plan(run, items, regressed), encoding="utf-8")
    run.state.phase = "fixing"
    return path


def render_fix_plan(run: Run, items: list[Finding], regressed: str) -> str:
    """Markdown list of confirmed corrections, highest priority first."""
    number = run.state.fixes_done + 1
    lines = [
        f"# ReviewGuard fix plan - run {run.state.run_id}, fix round {number} of {run.state.max_fix_rounds}", "",
        f"- Project root: `{run.root}`",
        f"- Write your fix log to: `{run.round_dir() / 'fix_log.json'}`",
        f"- Original review scope: {len(run.state.files)} file(s). Change other files only when a fix requires it.", "",
    ]
    if regressed:
        latest = run.latest_tests()
        lines += ["## Test regression to fix first", "", f"- {regressed}",
                  f"- Command: `{latest.command if latest else '?'}`", ""]
    for position, finding in enumerate(sorted(items, key=Finding.priority), start=1):
        span = f"{finding.line}-{finding.end_line}" if finding.end_line != finding.line else str(finding.line)
        lines += [
            f"## {position}. [{finding.severity.upper()}] `{finding.id}` {finding.category} - `{finding.file}:{span}`", "",
            f"**Problem:** {finding.title}. {finding.description}", "",
            f"**Evidence:** {finding.evidence}", "",
            f"**Impact:** {finding.impact}", "",
            f"**Recommended correction:** {finding.recommendation}", "",
        ]
        if finding.attempts:
            lines += [f"_Previous attempt did not resolve it: {finding.reason}_", ""]
    return "\n".join(lines)


def record_tests(run: Run, label: str) -> TestResult:
    """Run the test suite and store the result under `label`."""
    command = run.config.test_command or detect_command(run.root)
    result = run_tests(run.root, command, run.config.test_timeout, label, run.dir / "tests" / f"{label}.log")
    save_result(result, run.dir / "tests" / f"{label}.json")
    run.state.tests[label] = result.to_dict()
    return result


# --------------------------------------------------------------------------- after a fix round


def _read_fix_log(path: Path) -> dict[str, dict]:
    """Parse the fixer's log into `{id: entry}`; tolerate absence or malformed content."""
    if not path.is_file():
        return {}
    try:
        data = load_json_document(read_text(path))
    except ValueError:
        return {}
    entries = data.get("fixes", []) if isinstance(data, dict) else []
    return {e["id"]: e for e in entries if isinstance(e, dict) and isinstance(e.get("id"), str)}


def _changed_since_fix(run: Run) -> list[str]:
    """Files created or modified since the pre-fix snapshot."""
    before = json.loads(read_text(run.round_dir() / "prefix_hashes.json"))
    now = hash_files(run.root, project_files(run.root, run.config))
    return sorted(p for p, digest in now.items() if before.get(p) != digest)


def _mark_attempts(run: Run, changed: list[str]) -> None:
    """Record, per planned finding, whether the fixer attempted it or skipped it."""
    log = _read_fix_log(run.round_dir() / "fix_log.json")
    for finding_id in run.record.get("fix_plan", []):
        finding, entry = run.finding(finding_id), log.get(finding_id)
        if entry and str(entry.get("status", "")).lower() == "skipped":
            finding.status, finding.reason = Status.NOT_FIXED, f"fixer skipped it: {entry.get('note', 'no reason given')}"
            continue
        touched = entry is not None or finding.file in changed
        if touched and changed:
            finding.attempted, finding.attempts = True, finding.attempts + 1
            finding.fix_note = str(entry.get("note", "")) if entry else ""
        else:
            finding.status, finding.reason = Status.NOT_FIXED, "no code change was made for this finding"


def _verifiers(run: Run, finding: Finding) -> list[str]:
    """Reviewers who will verify a fix: its supporters, else the category owner, else any reviewer."""
    active = run.state.reviewers
    chosen = [s for s in finding.supporters if s in active]
    if not chosen:
        chosen = [finding.category] if finding.category in active else active[:1]
    return chosen


def next_round(run: Run) -> dict:
    """After the fixer ran: detect changes, run tests, and prepare the re-review round."""
    if run.state.phase != "fixing":
        raise WorkflowError(f"`next` is only valid after a fix plan was produced (phase is '{run.state.phase}').")
    changed = _changed_since_fix(run)
    _mark_attempts(run, changed)
    run.state.fixes_done += 1
    run.state.modified_files = sorted(set(run.state.modified_files) | set(changed))
    outside = [p for p in changed if p not in run.state.files]
    if outside:
        run.state.warnings.append(f"fix round {run.state.fixes_done} modified files outside the original scope: {', '.join(outside)}")
    tests = record_tests(run, f"after-fix-{run.state.fixes_done}")
    if not changed:
        run.state.phase = "done"
        run.save()
        return {"status": "report", "message": "The fixer made no changes."}
    snapshot = run.round_dir() / "before"
    scope = diff_since_snapshot(run.root, snapshot, [p for p in changed if is_reviewable(run.root, p, run.config)])
    verify: dict[str, list[str]] = {}
    for finding in run.state.findings:
        if finding.attempted and finding.status == Status.CONFIRMED:
            _doccheck_verdict(run, finding)
            for reviewer in _verifiers(run, finding):
                verify.setdefault(reviewer, []).append(finding.id)
    prepare_round(run, run.state.round + 1, scope, verify)
    run.save()
    return {**round_summary(run), "tests": {"label": tests.label, "exit_code": tests.exit_code,
                                            "passed": tests.passed, "failed": tests.failed}}


def _doccheck_verdict(run: Run, finding: Finding) -> None:
    """Deterministically verify documentation findings by re-running the check on the whole file."""
    if not finding.key.startswith("doccheck:"):
        return
    path = run.root / finding.file
    if not path.is_file():
        return
    keys = {f["key"] for f in doccheck.check_source(finding.file, read_text(path), None, run.config.test_doc_markers)}
    finding.verdicts[doccheck.REVIEWER_NAME] = finding.key not in keys

