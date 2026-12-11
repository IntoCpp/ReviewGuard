"""Finding model and tolerant parsing of reviewer JSON output."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, fields

from .config import CONFIDENCE_LEVELS, REVIEWERS

SEVERITIES = ("critical", "high", "medium", "low")
CATEGORY_PRIORITY = ("security", "logic", "reliability", "testing", "architecture", "maintainability")
REQUIRED_FIELDS = (
    "category", "title", "description", "file", "line", "snippet",
    "evidence", "impact", "recommendation", "severity", "confidence",
)


class Status:
    """Lifecycle states of a finding."""

    PENDING = "pending"
    REJECTED = "rejected"
    UNCONFIRMED = "unconfirmed"
    ESCALATED = "escalated"
    CONFIRMED = "confirmed"
    FIXED_VERIFIED = "fixed_verified"
    FIXED_UNVERIFIED = "fixed_unverified"
    NOT_FIXED = "not_fixed"

    REPORTED = (ESCALATED, CONFIRMED, FIXED_VERIFIED, FIXED_UNVERIFIED, NOT_FIXED)


@dataclass
class Finding:
    """One problem reported by reviewers, with its consensus and fix history."""

    id: str
    round: int
    category: str
    title: str
    description: str
    file: str
    line: int
    end_line: int
    snippet: str
    evidence: str
    impact: str
    recommendation: str
    severity: str
    confidence: str
    supporters: list[str] = field(default_factory=list)
    rejecters: list[str] = field(default_factory=list)
    objections: list[str] = field(default_factory=list)
    status: str = Status.PENDING
    reason: str = ""
    key: str = ""
    attempted: bool = False
    attempts: int = 0
    verdicts: dict[str, bool] = field(default_factory=dict)
    fix_note: str = ""

    def to_dict(self) -> dict:
        """Serialise to a JSON-compatible dict."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> Finding:
        """Build from a dict, ignoring unknown keys."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    @property
    def location(self) -> str:
        """Human-readable `file:line` reference."""
        return f"{self.file}:{self.line}"

    def priority(self) -> tuple:
        """Sort key: severity first, then category priority, then location."""
        return (SEVERITIES.index(self.severity), CATEGORY_PRIORITY.index(self.category), self.file, self.line)


@dataclass
class ReviewOutput:
    """Parsed content of one reviewer's output file."""

    reviewer: str
    findings: list[Finding] = field(default_factory=list)
    resolutions: dict[str, bool] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    failed: str = ""


def load_json_document(text: str) -> object:
    """Parse JSON, tolerating a BOM, Markdown fences or prose around the object."""
    text = text.lstrip("﻿").strip()
    candidates = [text]
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fenced:
        candidates.append(fenced.group(1))
    if "{" in text and "}" in text:
        candidates.append(text[text.index("{"): text.rindex("}") + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    raise ValueError("not valid JSON")


def coerce_finding(raw: object, reviewer: str) -> tuple[Finding | None, str]:
    """Validate one raw finding's schema; return (finding, '') or (None, error)."""
    if not isinstance(raw, dict):
        return None, "finding is not an object"
    missing = [name for name in REQUIRED_FIELDS if raw.get(name) in (None, "")]
    if missing:
        return None, f"missing field(s): {', '.join(missing)}"
    category = str(raw["category"]).strip().lower()
    severity = str(raw["severity"]).strip().lower()
    confidence = str(raw["confidence"]).strip().lower()
    if category not in REVIEWERS:
        return None, f"unknown category '{category}'"
    if severity not in SEVERITIES:
        return None, f"unknown severity '{severity}'"
    if confidence not in CONFIDENCE_LEVELS:
        return None, f"unknown confidence '{confidence}'"
    try:
        line = int(raw["line"])
        end_line = int(raw.get("end_line") or line)
    except (TypeError, ValueError):
        return None, "line/end_line is not an integer"
    if line < 1 or end_line < line:
        return None, "invalid line range"
    text = {name: str(raw[name]).strip() for name in ("title", "description", "evidence", "impact", "recommendation")}
    finding = Finding(
        id="", round=0, category=category, file=str(raw["file"]).strip().replace("\\", "/").removeprefix("./"),
        line=line, end_line=end_line, snippet=str(raw["snippet"]), severity=severity,
        confidence=confidence, supporters=[reviewer], key=str(raw.get("key", "")), **text,
    )
    return finding, ""


def _parse_resolutions(raw: object, errors: list[str]) -> dict[str, bool]:
    """Extract `{id: resolved}` verdicts from the `resolutions` array."""
    resolutions: dict[str, bool] = {}
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("resolved"), bool):
            resolutions[item["id"]] = item["resolved"]
        else:
            errors.append(f"malformed resolution entry: {item!r:.80}")
    return resolutions


def parse_review(text: str, reviewer: str) -> ReviewOutput:
    """Parse a reviewer output file; invalid findings are dropped and recorded."""
    output = ReviewOutput(reviewer=reviewer)
    try:
        data = load_json_document(text)
    except ValueError as exc:
        output.failed = f"malformed output ({exc})"
        return output
    if not isinstance(data, dict) or not isinstance(data.get("findings", []), list):
        output.failed = "malformed output (expected an object with a 'findings' array)"
        return output
    for index, raw in enumerate(data.get("findings", [])):
        finding, error = coerce_finding(raw, reviewer)
        if finding:
            output.findings.append(finding)
        else:
            output.errors.append(f"finding #{index + 1} rejected: {error}")
    output.resolutions = _parse_resolutions(data.get("resolutions", []), output.errors)
    return output


def parse_verdicts(text: str, allowed_ids: set[str]) -> tuple[dict[str, tuple[bool, str]], str]:
    """Parse a confirmation file into `{id: (confirmed, reason)}`; second value is an error."""
    try:
        data = load_json_document(text)
    except ValueError as exc:
        return {}, f"malformed confirmation output ({exc})"
    items = data.get("verdicts") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}, "malformed confirmation output (expected a 'verdicts' array)"
    verdicts: dict[str, tuple[bool, str]] = {}
    for item in items:
        if not isinstance(item, dict) or item.get("id") not in allowed_ids:
            continue
        verdict = str(item.get("verdict", "")).strip().lower()
        if verdict in ("confirm", "reject"):
            verdicts[item["id"]] = (verdict == "confirm", str(item.get("reason", "")).strip())
    return verdicts, ""
