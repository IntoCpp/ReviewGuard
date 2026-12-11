"""Evidence validation, deduplication and consensus rules for findings."""

from __future__ import annotations

import re
from pathlib import Path

from .config import CONFIDENCE_LEVELS, Config, ConsensusRule
from .models import SEVERITIES, Finding, Status

STOPWORDS = frozenset("a an the of in on to for is are be not no and or with when if this that it its by as at".split())
SIMILARITY_WITH_SNIPPET = 0.15
SIMILARITY_WITHOUT_SNIPPET = 0.35


def _normalise(text: str) -> str:
    """Collapse whitespace so snippet matching ignores formatting."""
    return " ".join(text.split())


def _tokens(text: str) -> set[str]:
    """Lower-case word tokens without stopwords."""
    return {t for t in re.findall(r"[a-z0-9_]+", text.lower()) if t not in STOPWORDS}


def similarity(a: Finding, b: Finding) -> float:
    """Jaccard similarity of the findings' titles and descriptions."""
    left, right = _tokens(a.title + " " + a.description), _tokens(b.title + " " + b.description)
    return len(left & right) / len(left | right) if left | right else 0.0


def validate_evidence(finding: Finding, root: Path) -> str:
    """Check the file exists and the snippet is really there; relocate the line. Returns a rejection reason."""
    try:
        path = (root / finding.file).resolve()
        path.relative_to(root.resolve())
    except ValueError:
        return "file is outside the project"
    if not path.is_file():
        return f"file not found: {finding.file}"
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    snippet_lines = [_normalise(s) for s in finding.snippet.splitlines() if s.strip()]
    if not snippet_lines:
        return "empty code snippet"
    first = snippet_lines[0]
    matches = [i + 1 for i, text in enumerate(lines) if first in _normalise(text)]
    if not matches:
        return "quoted snippet not found in file (evidence could not be verified)"
    nearest = min(matches, key=lambda n: abs(n - finding.line))
    span = finding.end_line - finding.line
    finding.line, finding.end_line = nearest, min(nearest + max(span, len(snippet_lines) - 1), len(lines))
    return ""


def is_duplicate(a: Finding, b: Finding, tolerance: int) -> bool:
    """Same file and category, nearby lines, and similar wording (looser when the snippets match)."""
    if a.file != b.file or a.category != b.category:
        return False
    if not (a.line <= b.end_line + tolerance and b.line <= a.end_line + tolerance):
        return False
    snip_a, snip_b = _normalise(a.snippet), _normalise(b.snippet)
    snippet_match = bool(snip_a and snip_b and (snip_a in snip_b or snip_b in snip_a))
    threshold = SIMILARITY_WITH_SNIPPET if snippet_match else SIMILARITY_WITHOUT_SNIPPET
    return similarity(a, b) >= threshold or (bool(a.key) and a.key == b.key)


def merge(target: Finding, other: Finding) -> None:
    """Fold a duplicate into `target`: union supporters, keep worst severity and best confidence."""
    for reviewer in other.supporters:
        if reviewer not in target.supporters:
            target.supporters.append(reviewer)
    if SEVERITIES.index(other.severity) < SEVERITIES.index(target.severity):
        target.severity = other.severity
    if CONFIDENCE_LEVELS.index(other.confidence) > CONFIDENCE_LEVELS.index(target.confidence):
        target.confidence = other.confidence
        target.description, target.evidence, target.recommendation = other.description, other.evidence, other.recommendation
    target.key = target.key or other.key


def deduplicate(findings: list[Finding], tolerance: int) -> list[Finding]:
    """Merge duplicate findings, preserving first-seen order."""
    unique: list[Finding] = []
    for finding in findings:
        match = next((u for u in unique if is_duplicate(u, finding, tolerance)), None)
        if match:
            merge(match, finding)
        else:
            unique.append(finding)
    return unique


def rule_satisfied(finding: Finding, rule: ConsensusRule) -> bool:
    """True when the supporters meet the category's count and required-reviewer rules."""
    supporters = set(finding.supporters)
    return len(supporters) >= rule.min_reviewers and set(rule.required_reviewers) <= supporters


def needed_confirmers(finding: Finding, rule: ConsensusRule, active: tuple[str, ...]) -> list[str]:
    """Reviewers to ask for confirmation; empty if confirmed already or impossible to confirm."""
    if rule_satisfied(finding, rule):
        return []
    involved = set(finding.supporters) | set(finding.rejecters)
    missing_required = [r for r in rule.required_reviewers if r not in finding.supporters]
    if any(r not in active or r in involved for r in missing_required):
        return []
    chosen = list(missing_required)
    shortfall = rule.min_reviewers - len(set(finding.supporters)) - len(chosen)
    for candidate in (finding.category, *rule.confirmers, *active):
        if shortfall <= 0:
            break
        if candidate in active and candidate not in involved and candidate not in chosen:
            chosen.append(candidate)
            shortfall -= 1
    return chosen if shortfall <= 0 else []


def meets_confidence(finding: Finding, config: Config) -> bool:
    """True when the finding's confidence reaches the configured minimum."""
    return CONFIDENCE_LEVELS.index(finding.confidence) >= CONFIDENCE_LEVELS.index(config.min_confidence)


def plan_confirmations(findings: list[Finding], config: Config, active: tuple[str, ...]) -> dict[str, list[str]]:
    """Group pending findings that need extra support by the reviewer to ask."""
    requests: dict[str, list[str]] = {}
    for finding in findings:
        if finding.status != Status.PENDING or not meets_confidence(finding, config):
            continue
        for reviewer in needed_confirmers(finding, config.rules[finding.category], active):
            requests.setdefault(reviewer, []).append(finding.id)
    return requests


def apply_verdict(finding: Finding, reviewer: str, confirmed: bool, reason: str) -> None:
    """Record one confirmer's verdict on a finding."""
    target = finding.supporters if confirmed else finding.rejecters
    if reviewer not in target:
        target.append(reviewer)
    if not confirmed and reason:
        finding.objections.append(f"{reviewer}: {reason}")


def decide(finding: Finding, config: Config) -> None:
    """Set the final consensus status of a pending finding."""
    rule = config.rules[finding.category]
    if rule_satisfied(finding, rule) and meets_confidence(finding, config):
        finding.status, finding.reason = Status.CONFIRMED, f"supported by {', '.join(finding.supporters)}"
    elif finding.category == "security" and finding.severity == "critical":
        finding.status = Status.ESCALATED
        finding.reason = "critical security finding escalated despite incomplete confirmation"
    elif not meets_confidence(finding, config):
        finding.status, finding.reason = Status.UNCONFIRMED, f"confidence '{finding.confidence}' below threshold"
    else:
        needs = []
        if rule.required_reviewers:
            needs.append("confirmation by " + " + ".join(rule.required_reviewers))
        if rule.min_reviewers > 1:
            needs.append(f"{rule.min_reviewers} independent reviewers")
        rejected = f"; rejected by {', '.join(finding.rejecters)}" if finding.rejecters else ""
        finding.status = Status.UNCONFIRMED
        finding.reason = f"needs {' and '.join(needs)}; supported by {', '.join(finding.supporters)}{rejected}"
