"""Tests for evidence validation, deduplication and consensus rules."""

import pytest
from helpers import raw_finding

from reviewguard import consensus
from reviewguard.config import Config
from reviewguard.models import Finding, Status, coerce_finding

ALL = ("logic", "testing", "security", "architecture", "maintainability", "reliability")


def make(reviewer: str = "logic", **overrides) -> Finding:
    """Build a pending Finding from a raw dict, as reviewer `reviewer` reported it."""
    finding, error = coerce_finding(raw_finding(**overrides), reviewer)
    assert finding, error
    finding.id = overrides.get("id", "R0-F1")
    return finding


@pytest.fixture
def config():
    """Default configuration."""
    return Config()


def test_validate_evidence_relocates_line(repo):
    """Goal: a snippet found at a different line moves the finding to the real line.
    Expected: no rejection; line becomes 11 (where the snippet is).
    On failure: investigate validate_evidence snippet search and nearest-match logic."""
    finding = make(line=3, end_line=3)
    assert consensus.validate_evidence(finding, repo) == ""
    assert finding.line == 11


@pytest.mark.parametrize("overrides, reason", [
    ({"file": "src/missing.py"}, "file not found"),
    ({"snippet": "this code does not exist"}, "snippet not found"),
    ({"file": "../outside.py"}, "outside the project"),
])
def test_validate_evidence_rejects_unsupported_findings(repo, overrides, reason):
    """Goal: findings whose evidence cannot be verified are rejected (false-positive filter).
    Expected: a rejection reason mentioning the problem.
    On failure: investigate validate_evidence path and snippet checks."""
    assert reason in consensus.validate_evidence(make(**overrides), repo)


def test_deduplicate_merges_same_issue_from_two_reviewers():
    """Goal: two reviewers describing the same issue produce one finding.
    Expected: one finding, supporters from both, worst severity kept.
    On failure: investigate is_duplicate thresholds and merge."""
    a = make("logic", severity="medium")
    b = make("testing", line=12, end_line=12, title="Division by zero in average for empty list", severity="high")
    merged = consensus.deduplicate([a, b], tolerance=3)
    assert len(merged) == 1
    assert merged[0].supporters == ["logic", "testing"]
    assert merged[0].severity == "high"


def test_deduplicate_keeps_distinct_issues_apart():
    """Goal: different problems at nearby lines, or different categories, stay separate.
    Expected: three findings remain.
    On failure: investigate the similarity threshold and category/file checks in is_duplicate."""
    a = make("logic")
    b = make("logic", title="Loop variable shadows builtin sum semantics", description="total accumulates wrong type")
    c = make("reliability", category="reliability")
    assert len(consensus.deduplicate([a, b, c], tolerance=3)) == 3


def test_deduplicate_ignores_far_apart_lines():
    """Goal: identical wording far apart in a file are separate occurrences.
    Expected: two findings.
    On failure: investigate the line tolerance check in is_duplicate."""
    assert len(consensus.deduplicate([make(line=1, end_line=1), make(line=50, end_line=50)], tolerance=3)) == 2


def test_same_reviewer_duplicate_does_not_add_support(config):
    """Goal: one reviewer reporting the same issue twice is still a single supporter.
    Expected: merged finding with one supporter stays unconfirmed for a 2-reviewer category.
    On failure: investigate merge supporter union."""
    merged = consensus.deduplicate([make("logic"), make("logic")], tolerance=3)
    assert merged[0].supporters == ["logic"]
    consensus.decide(merged[0], config)
    assert merged[0].status == Status.UNCONFIRMED


@pytest.mark.parametrize("category, supporters, expected", [
    ("logic", ["logic"], Status.UNCONFIRMED),
    ("logic", ["logic", "testing"], Status.CONFIRMED),
    ("testing", ["testing", "logic"], Status.CONFIRMED),
    ("maintainability", ["maintainability", "doccheck"], Status.CONFIRMED),
    ("maintainability", ["maintainability"], Status.UNCONFIRMED),
    ("security", ["security"], Status.CONFIRMED),
    ("security", ["logic", "reliability"], Status.UNCONFIRMED),
    ("reliability", ["reliability"], Status.CONFIRMED),
    ("reliability", ["logic"], Status.UNCONFIRMED),
    ("architecture", ["architecture"], Status.UNCONFIRMED),
    ("architecture", ["architecture", "logic"], Status.UNCONFIRMED),
    ("architecture", ["architecture", "maintainability"], Status.CONFIRMED),
])
def test_consensus_table(config, category, supporters, expected):
    """Goal: each category follows the required-confirmation table of the specification.
    Expected: the given status for each supporter set.
    On failure: investigate DEFAULT_RULES in config.py and rule_satisfied."""
    finding = make(supporters[0], category=category, severity="medium")
    finding.supporters = list(supporters)
    consensus.decide(finding, config)
    assert finding.status == expected


def test_critical_security_is_escalated_even_when_security_rejects(config):
    """Goal: critical security findings are never silently dropped.
    Expected: reported by logic, rejected by security -> ESCALATED.
    On failure: investigate the escalation branch in decide."""
    finding = make("logic", category="security", severity="critical", confidence="low")
    consensus.apply_verdict(finding, "security", False, "not exploitable")
    consensus.decide(finding, config)
    assert finding.status == Status.ESCALATED


def test_critical_security_from_security_reviewer_confirmed_despite_rejections(config):
    """Goal: other reviewers' disagreement cannot block a security-confirmed critical finding.
    Expected: CONFIRMED.
    On failure: investigate rule_satisfied for required_reviewers."""
    finding = make("security", category="security", severity="critical")
    consensus.apply_verdict(finding, "logic", False, "disagree")
    consensus.decide(finding, config)
    assert finding.status == Status.CONFIRMED


def test_low_confidence_is_never_confirmed(config):
    """Goal: low-confidence findings stay unconfirmed even with enough supporters.
    Expected: UNCONFIRMED with a confidence reason.
    On failure: investigate meets_confidence and min_confidence."""
    finding = make("security", category="security", confidence="low", severity="high")
    consensus.decide(finding, config)
    assert finding.status == Status.UNCONFIRMED
    assert "confidence" in finding.reason


def test_plan_confirmations_routes_to_configured_confirmers(config):
    """Goal: confirmation requests go to the right independent reviewers.
    Expected: logic->testing (first confirmer); architecture->maintainability; security by logic->security;
    already confirmed and low-confidence findings are not sent.
    On failure: investigate needed_confirmers ordering and plan_confirmations filters."""
    logic = make("logic", id="R0-F1")
    arch = make("architecture", id="R0-F2", category="architecture", severity="medium")
    sec = make("logic", id="R0-F3", category="security")
    done = make("security", id="R0-F4", category="security")
    weak = make("logic", id="R0-F5", confidence="low")
    requests = consensus.plan_confirmations([logic, arch, sec, done, weak], config, ALL)
    assert requests == {"testing": ["R0-F1"], "maintainability": ["R0-F2"], "security": ["R0-F3"]}


def test_plan_confirmations_skips_failed_and_involved_reviewers(config):
    """Goal: failed reviewers are not asked; a fallback reviewer is chosen instead.
    Expected: with testing unavailable, a logic finding goes to reliability; a finding needing an
    unavailable required reviewer gets no request.
    On failure: investigate needed_confirmers eligibility rules."""
    active = tuple(r for r in ALL if r not in ("testing", "security"))
    logic = make("logic", id="R0-F1")
    sec = make("logic", id="R0-F2", category="security")
    assert consensus.plan_confirmations([logic, sec], config, active) == {"reliability": ["R0-F1"]}
