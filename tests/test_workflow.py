"""End-to-end workflow tests with mocked reviewer, confirmer and fixer agents."""

import json

import pytest
from helpers import (
    FIXED_CALC, doc_finding, git, raw_finding, make_config, write_all_reviews, write_confirmation,
    write_fix_log, write_review,
)

from reviewguard import workflow
from reviewguard.models import Status
from reviewguard.workflow import Run, WorkflowError


def start(repo, **config_overrides) -> tuple[Run, dict]:
    """Start a run on the fixture repo with the fake test runner."""
    return workflow.start(repo, make_config(**config_overrides))


def apply_fix(repo) -> None:
    """Simulate the fixer correcting calc.py (guard + docstring)."""
    (repo / "src" / "calc.py").write_text(FIXED_CALC, encoding="utf-8")


def ids_by_category(run: Run) -> dict[str, str]:
    """Map category -> finding id for the current findings."""
    return {f.category: f.id for f in run.state.findings}


def test_start_writes_brief_diff_and_doccheck(repo):
    """Goal: start prepares everything reviewers need without touching project files.
    Expected: brief lists calc.py with changed lines; diff saved; doccheck flags `average`; .reviewguard is self-ignored.
    On failure: investigate workflow.start and prepare_round."""
    run, summary = start(repo)
    assert summary["status"] == "review" and summary["files"] == 1
    brief = (run.round_dir() / "brief.md").read_text(encoding="utf-8")
    assert "`src/calc.py` - lines 4-12" in brief
    assert "def average" in (run.round_dir() / "scope.diff").read_text(encoding="utf-8")
    doc = json.loads((run.round_dir() / "reviews" / "doccheck.json").read_text(encoding="utf-8"))
    assert [f["key"] for f in doc["findings"]] == ["doccheck:src/calc.py:average"]
    assert (repo / ".reviewguard" / ".gitignore").read_text(encoding="utf-8") == "*\n"


def test_empty_scope_goes_straight_to_report(repo):
    """Goal: with nothing changed, ReviewGuard says so instead of launching reviewers.
    Expected: status 'empty' and phase 'done'.
    On failure: investigate the empty-scope branch of workflow.start."""
    git(repo, "checkout", "--", "src/calc.py")
    run, summary = start(repo)
    assert summary["status"] == "empty" and run.state.phase == "done"


def test_no_findings_means_report_and_baseline_tests(repo):
    """Goal: a clean review ends immediately with a baseline test run for the report.
    Expected: consensus returns 'report'; baseline recorded with 3 passed; no fix plan.
    On failure: investigate _finalize and record_tests."""
    run, _ = start(repo, doccheck=False)
    write_all_reviews(run)
    result = workflow.consensus_step(run)
    assert result["status"] == "report"
    assert run.state.tests["baseline"]["passed"] == 3
    assert not (run.round_dir() / "fix_plan.md").exists()


def test_full_cycle_fix_and_verify(repo):
    """Goal: confirmed findings are fixed in bulk, re-reviewed and verified.
    Expected: logic (logic+testing) and maintainability (maintainability+doccheck) confirmed without
    confirmation requests; fix plan lists both by priority; after the fix, round 1 verifies both
    -> FIXED_VERIFIED and the run ends.
    On failure: investigate consensus_step, _prepare_fix, next_round and _apply_resolutions."""
    run, _ = start(repo)
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding(title="Empty list crashes average")],
                            "maintainability": [doc_finding()]})
    result = workflow.consensus_step(run)
    assert result["status"] == "fix" and result["items"] == 2
    plan = (run.round_dir() / "fix_plan.md").read_text(encoding="utf-8")
    assert plan.index("[HIGH]") < plan.index("[LOW]")
    ids = ids_by_category(run)

    apply_fix(repo)
    write_fix_log(run, {ids["logic"]: "fixed", ids["maintainability"]: "fixed"})
    summary = workflow.next_round(run)
    assert summary["status"] == "review" and summary["round"] == 1
    assert summary["tests"]["passed"] == 3
    verify = run.record["verify"]
    assert verify == {"logic": [ids["logic"]], "testing": [ids["logic"]], "maintainability": [ids["maintainability"]]}
    assert run.finding(ids["maintainability"]).verdicts == {"doccheck": True}

    write_all_reviews(run, resolutions={"logic": {ids["logic"]: True}, "testing": {ids["logic"]: True},
                                        "maintainability": {ids["maintainability"]: True}})
    result = workflow.consensus_step(run)
    assert result["status"] == "report"
    assert {f.status for f in run.state.findings} == {Status.FIXED_VERIFIED}
    assert run.state.modified_files == ["src/calc.py"]


def test_single_reviewer_finding_goes_through_confirmation(repo):
    """Goal: findings lacking consensus are sent to an independent confirmer, and the verdict decides.
    Expected: logic-only finding -> request to testing; confirm -> CONFIRMED; a second, rejected
    finding -> UNCONFIRMED with the objection recorded.
    On failure: investigate plan_confirmations, _apply_confirmations and decide."""
    run, _ = start(repo, doccheck=False)
    second = raw_finding(title="total starts as int so mean of floats loses type", line=7, snippet="total = 0",
                         description="integer accumulator", severity="medium")
    write_all_reviews(run, {"logic": [raw_finding(), second]})
    result = workflow.consensus_step(run)
    assert result["status"] == "needs_confirmation"
    assert set(result["requests"]) == {"testing"}
    request = json.loads((run.round_dir() / "confirm" / "testing.json").read_text(encoding="utf-8"))
    assert "supporters" not in request["findings"][0]
    first_id, second_id = (f["id"] for f in request["findings"])
    write_confirmation(run, "testing", {first_id: "confirm", second_id: "reject"})
    result = workflow.consensus_step(run)
    assert result["status"] == "fix"
    assert run.finding(first_id).status == Status.CONFIRMED
    assert run.finding(second_id).status == Status.UNCONFIRMED
    assert run.finding(second_id).objections == ["testing: checked"]


def test_reviewer_failures_and_malformed_output_are_recorded(repo):
    """Goal: missing or malformed reviewer output never crashes the run, and failed reviewers are not asked to confirm.
    Expected: testing (missing) and security (malformed) recorded as failed; the logic finding's
    confirmation goes to reliability instead of testing.
    On failure: investigate _collect failure handling and active_reviewers."""
    run, _ = start(repo, doccheck=False)
    for name in ("logic", "architecture", "maintainability", "reliability"):
        write_review(run, name, [raw_finding()] if name == "logic" else [])
    (run.round_dir() / "reviews" / "security.json").write_text("I could not finish {", encoding="utf-8")
    result = workflow.consensus_step(run)
    assert set(run.record["failed"]) == {"testing", "security"}
    assert set(result["requests"]) == {"reliability"}


def test_missing_confirmation_file_leaves_finding_unconfirmed(repo):
    """Goal: a confirmer that produced nothing counts as no support.
    Expected: finding UNCONFIRMED; failure recorded; nothing to fix.
    On failure: investigate _apply_confirmations."""
    run, _ = start(repo, doccheck=False)
    write_all_reviews(run, {"logic": [raw_finding()]})
    workflow.consensus_step(run)
    result = workflow.consensus_step(run)
    assert result["status"] == "report"
    assert run.state.findings[0].status == Status.UNCONFIRMED
    assert "testing (confirmation)" in run.record["failed"]


def test_invalid_evidence_is_rejected_before_consensus(repo):
    """Goal: findings quoting code that does not exist are discarded as unsupported.
    Expected: no findings stored; one rejection recorded with the reason.
    On failure: investigate validate_evidence usage in _collect."""
    run, _ = start(repo, doccheck=False)
    write_all_reviews(run, {"security": [raw_finding(category="security", snippet="eval(user_input)")]})
    workflow.consensus_step(run)
    assert run.state.findings == []
    assert "snippet not found" in run.record["rejected"][0]["reason"]


def test_fixer_skip_and_no_change_mark_not_fixed(repo):
    """Goal: findings the fixer skipped or did not touch are reported as not fixed, with the reason.
    Expected: skipped -> NOT_FIXED with the fixer's note; no code change at all -> run ends with 'report'.
    On failure: investigate _mark_attempts and the no-change branch of next_round."""
    run, _ = start(repo)
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding()], "maintainability": [doc_finding()]})
    workflow.consensus_step(run)
    ids = ids_by_category(run)
    write_fix_log(run, {ids["logic"]: "skipped"})
    result = workflow.next_round(run)
    assert result["status"] == "report"
    assert run.finding(ids["logic"]).status == Status.NOT_FIXED
    assert "skipped by test" in run.finding(ids["logic"]).reason
    assert run.finding(ids["maintainability"]).reason == "no code change was made for this finding"


def test_rereview_scope_excludes_unchanged_files(repo):
    """Goal: re-review covers only files changed by the fix, not files that already passed.
    Expected: initial scope has calc.py and utils.py; round 1 scope only calc.py.
    On failure: investigate _changed_since_fix and diff_since_snapshot."""
    (repo / "src" / "utils.py").write_text("def clamp(v):\n    return v\n", encoding="utf-8")
    run, _ = start(repo, doccheck=False)
    assert run.state.files == ["src/calc.py", "src/utils.py"]
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding()]})
    workflow.consensus_step(run)
    apply_fix(repo)
    workflow.next_round(run)
    assert list(run.record["files"]) == ["src/calc.py"]


def test_rereview_rejects_old_code_findings_and_settles_style_churn(repo):
    """Goal: re-review rounds do not reopen untouched code or start style ping-pong on fixed code.
    Expected: medium finding on unchanged line -> rejected as out of scope; low maintainability
    finding on fixed lines -> UNCONFIRMED (settled); a high finding on unchanged code is still considered.
    On failure: investigate _scope_rejection and _loop_guard."""
    run, _ = start(repo, doccheck=False)
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding()]})
    workflow.consensus_step(run)
    apply_fix(repo)
    workflow.next_round(run)
    old_code = raw_finding(title="divide has no zero guard", description="divide(a, 0) raises",
                           line=3, snippet="return a / b", severity="medium")
    style = doc_finding(title="Guard clause could use explicit len check", description="prefer len(values) == 0",
                        line=8, snippet="if not values:")
    severe = raw_finding(title="divide crashes on zero divisor", description="divide(a, 0) raises", line=3,
                         snippet="return a / b", severity="high", category="reliability")
    write_all_reviews(run, {"logic": [old_code], "maintainability": [style], "reliability": [severe]})
    workflow.consensus_step(run)
    assert "outside re-review scope" in run.record["rejected"][0]["reason"]
    by_title = {f.title: f for f in run.state.findings}
    assert by_title[style["title"]].status == Status.UNCONFIRMED
    assert "avoid review/fix loops" in by_title[style["title"]].reason
    assert by_title[severe["title"]].status == Status.CONFIRMED


def test_finding_that_reverses_an_accepted_fix_needs_the_user(repo):
    """Goal: a finding that re-raises an already-fixed issue is not auto-fixed again (prevents A->B->A loops).
    Expected: the new similar finding is UNCONFIRMED with a 'reverses the accepted fix' reason.
    On failure: investigate _similar and the first branch of _loop_guard."""
    run, _ = start(repo, doccheck=False)
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding()]})
    workflow.consensus_step(run)
    fixed_id = run.state.findings[0].id
    apply_fix(repo)
    workflow.next_round(run)
    again = raw_finding(line=14, snippet="result = total / count", severity="high")
    write_all_reviews(run, {"logic": [again]}, resolutions={"logic": {fixed_id: True}, "testing": {fixed_id: True}})
    workflow.consensus_step(run)
    new = [f for f in run.state.findings if f.round == 1][0]
    assert new.status == Status.UNCONFIRMED and fixed_id in new.reason


def test_unresolved_fix_stops_after_two_rounds(repo):
    """Goal: no endless loop: at most two fix rounds, then remaining issues are reported as not fixed.
    Expected: round 1 unresolved -> second fix plan with the previous-attempt note; round 2 unresolved
    -> 'report', NOT_FIXED mentioning the limit; `next` is then refused.
    On failure: investigate _apply_resolutions (unresolved branch), _finalize limits and next_round's phase check."""
    run, _ = start(repo, doccheck=False)
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding()]})
    workflow.consensus_step(run)
    finding_id = run.state.findings[0].id
    calc = repo / "src" / "calc.py"
    for attempt in (1, 2):
        calc.write_text(calc.read_text(encoding="utf-8") + f"\n# attempt {attempt}\n", encoding="utf-8")
        write_fix_log(run, {finding_id: "fixed"})
        workflow.next_round(run)
        write_all_reviews(run, resolutions={"logic": {finding_id: False}, "testing": {finding_id: False}})
        result = workflow.consensus_step(run)
        if attempt == 1:
            assert result["status"] == "fix"
            assert "Previous attempt did not resolve" in (run.round_dir() / "fix_plan.md").read_text(encoding="utf-8")
    assert result["status"] == "report"
    finding = run.finding(finding_id)
    assert finding.status == Status.NOT_FIXED and "limit reached" in finding.reason and finding.attempts == 2
    with pytest.raises(WorkflowError):
        workflow.next_round(run)


def test_max_fix_rounds_zero_reports_without_fixing(repo):
    """Goal: automatic fixing can be disabled through configuration.
    Expected: confirmed finding goes straight to NOT_FIXED and the run reports.
    On failure: investigate the max_fix_rounds check in _finalize."""
    run, _ = start(repo, doccheck=False, max_fix_rounds=0)
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding()]})
    assert workflow.consensus_step(run)["status"] == "report"
    assert run.state.findings[0].status == Status.NOT_FIXED


def test_test_regression_blocks_verification_and_triggers_fix(repo):
    """Goal: a fix that breaks tests is not reported as verified, and the regression goes into the next fix plan.
    Expected: after-fix tests fail -> finding FIXED_UNVERIFIED and status 'fix' with a regression section.
    On failure: investigate regression() use in _apply_resolutions and _finalize."""
    run, _ = start(repo, doccheck=False)
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding()]})
    workflow.consensus_step(run)
    finding_id = run.state.findings[0].id
    apply_fix(repo)
    (repo / "BROKEN").write_text("x", encoding="utf-8")
    workflow.next_round(run)
    write_all_reviews(run, resolutions={"logic": {finding_id: True}, "testing": {finding_id: True}})
    result = workflow.consensus_step(run)
    assert run.finding(finding_id).status == Status.FIXED_UNVERIFIED
    assert result["status"] == "fix" and "test_average" in result["regression"]
    assert "Test regression to fix first" in (run.round_dir() / "fix_plan.md").read_text(encoding="utf-8")


def test_code_modified_during_review_is_flagged(repo):
    """Goal: the review phase must not modify code; any change is surfaced as a warning.
    Expected: a warning naming src/calc.py.
    On failure: investigate _check_untouched."""
    run, _ = start(repo, doccheck=False)
    write_all_reviews(run)
    (repo / "src" / "calc.py").write_text("changed = True\n", encoding="utf-8")
    workflow.consensus_step(run)
    assert any("src/calc.py" in w for w in run.state.warnings)


def test_commands_in_wrong_phase_are_refused(repo):
    """Goal: the state machine rejects out-of-order commands instead of corrupting state.
    Expected: `next` before a fix plan and `consensus` after completion raise WorkflowError.
    On failure: investigate the phase checks in next_round and consensus_step."""
    run, _ = start(repo, doccheck=False)
    with pytest.raises(WorkflowError):
        workflow.next_round(run)
    write_all_reviews(run)
    workflow.consensus_step(run)
    with pytest.raises(WorkflowError):
        workflow.consensus_step(run)


def test_state_round_trips_through_disk(repo):
    """Goal: every command reloads state from disk, so persistence must be lossless.
    Expected: reloaded run has the same findings and phase.
    On failure: investigate Run.save / Run.load and Finding.from_dict."""
    run, _ = start(repo, doccheck=False)
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding()]})
    workflow.consensus_step(run)
    loaded = Run.load(repo, make_config())
    assert loaded.state.phase == "fixing"
    assert [f.to_dict() for f in loaded.state.findings] == [f.to_dict() for f in run.state.findings]
