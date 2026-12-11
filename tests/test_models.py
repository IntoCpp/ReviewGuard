"""Tests for reviewer-output parsing, including malformed responses."""

import json

from helpers import raw_finding

from reviewguard.models import load_json_document, parse_review, parse_verdicts


def test_parse_valid_review():
    """Goal: a well-formed reviewer file yields findings and resolutions.
    Expected: one normalised finding supported by the reviewer, one resolution, no errors.
    On failure: investigate coerce_finding field validation and _parse_resolutions."""
    text = json.dumps({"findings": [raw_finding(severity="HIGH")], "resolutions": [{"id": "R0-F1", "resolved": True}]})
    output = parse_review(text, "logic")
    assert not output.failed and not output.errors
    assert output.findings[0].severity == "high"
    assert output.findings[0].supporters == ["logic"]
    assert output.resolutions == {"R0-F1": True}


def test_parse_tolerates_markdown_fences_and_prose():
    """Goal: agents sometimes wrap JSON in prose or ```json fences; parsing must still succeed.
    Expected: the object is extracted from both formats.
    On failure: investigate load_json_document candidate extraction."""
    payload = json.dumps({"findings": []})
    assert load_json_document(f"Here you go:\n```json\n{payload}\n```") == {"findings": []}
    assert load_json_document(f"Result: {payload} done") == {"findings": []}


def test_malformed_json_marks_reviewer_failed():
    """Goal: unparsable output must not crash the run.
    Expected: ReviewOutput.failed is set and no findings are returned.
    On failure: investigate parse_review error handling."""
    output = parse_review("not json at all {", "security")
    assert output.failed.startswith("malformed output")
    assert output.findings == []


def test_wrong_top_level_shape_marks_reviewer_failed():
    """Goal: a JSON value that is not an object with a findings array is a failure.
    Expected: failed message mentions the expected shape.
    On failure: investigate the shape check in parse_review."""
    assert "expected an object" in parse_review("[1, 2]", "logic").failed
    assert "expected an object" in parse_review('{"findings": "none"}', "logic").failed


def test_invalid_findings_are_dropped_individually():
    """Goal: one bad finding must not discard the reviewer's valid findings.
    Expected: the valid finding is kept; each invalid one produces an error message.
    On failure: investigate coerce_finding validation rules (required fields, enums, line range)."""
    bad = [
        raw_finding(severity="urgent"), raw_finding(category="style"), raw_finding(confidence="sure"),
        raw_finding(line="abc"), raw_finding(line=10, end_line=5), {k: v for k, v in raw_finding().items() if k != "evidence"},
        "not an object",
    ]
    output = parse_review(json.dumps({"findings": [raw_finding(), *bad]}), "logic")
    assert len(output.findings) == 1
    assert len(output.errors) == len(bad)
    assert any("missing field(s): evidence" in e for e in output.errors)


def test_malformed_resolution_entries_are_reported():
    """Goal: invalid resolution entries are ignored but recorded.
    Expected: valid entry kept, invalid entry produces an error.
    On failure: investigate _parse_resolutions."""
    text = json.dumps({"findings": [], "resolutions": [{"id": "R0-F1", "resolved": "yes"}, {"id": "R0-F2", "resolved": False}]})
    output = parse_review(text, "logic")
    assert output.resolutions == {"R0-F2": False}
    assert len(output.errors) == 1


def test_parse_verdicts_filters_unrequested_ids_and_bad_verdicts():
    """Goal: confirmers may only vote on findings they were asked about, with valid verdicts.
    Expected: only the requested id with a valid verdict is kept; malformed files return an error.
    On failure: investigate parse_verdicts."""
    text = json.dumps({"verdicts": [
        {"id": "R0-F1", "verdict": "confirm", "reason": "real"},
        {"id": "R0-F2", "verdict": "reject"},
        {"id": "R0-F3", "verdict": "maybe"},
    ]})
    verdicts, error = parse_verdicts(text, {"R0-F1", "R0-F3"})
    assert error == ""
    assert verdicts == {"R0-F1": (True, "real")}
    assert parse_verdicts("garbage", {"R0-F1"})[1].startswith("malformed")
