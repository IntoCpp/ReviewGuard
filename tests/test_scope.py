"""Tests for review-scope computation from Git and explicit paths."""

import pytest
from helpers import git, make_repo

from reviewguard.config import Config
from reviewguard.scope import (
    ScopeError, changed_scope, diff_since_snapshot, explicit_scope, overlaps, parse_hunk_ranges, take_snapshot,
)


def test_changed_scope_since_last_push(repo):
    """Goal: by default only files changed since the last push are reviewed, with their changed lines.
    Expected: only src/calc.py, with a range covering the new `average` function (lines 4-12).
    On failure: investigate resolve_base (upstream merge-base) and parse_hunk_ranges."""
    scope = changed_scope(repo, Config())
    assert scope.files == ["src/calc.py"]
    assert scope.ranges["src/calc.py"] == [(4, 12)]
    assert "def average" in scope.diff
    assert "last push" in scope.base_description


def test_changed_scope_includes_committed_unpushed_and_untracked(repo):
    """Goal: local commits not yet pushed and new untracked files are part of the scope.
    Expected: committed-but-unpushed utils.py change and untracked new.py are included; new.py as whole file.
    On failure: investigate changed_scope's diff base and untracked listing."""
    (repo / "src" / "utils.py").write_text("X = 1\n", encoding="utf-8")
    git(repo, "commit", "-q", "-am", "local change")
    (repo / "src" / "new.py").write_text("print('hi')\n", encoding="utf-8")
    scope = changed_scope(repo, Config())
    assert scope.files == ["src/calc.py", "src/new.py", "src/utils.py"]
    assert scope.ranges["src/new.py"] is None


def test_changed_scope_without_upstream_uses_head(tmp_path):
    """Goal: without an upstream, uncommitted changes versus HEAD are reviewed.
    Expected: the modified file only, and the base description says so.
    On failure: investigate resolve_base fallbacks."""
    root = make_repo(tmp_path, push=False)
    (root / "src" / "utils.py").write_text("Y = 2\n", encoding="utf-8")
    scope = changed_scope(root, Config())
    assert scope.files == ["src/utils.py"]
    assert "HEAD" in scope.base_description


def test_changed_scope_respects_excludes_and_binary(repo):
    """Goal: lock files, configured globs and binary files are ignored.
    Expected: only src/calc.py remains in scope.
    On failure: investigate is_reviewable."""
    (repo / "uv.lock").write_text("lock", encoding="utf-8")
    (repo / "data.bin").write_bytes(b"\x00\x01binary")
    (repo / "generated").mkdir()
    (repo / "generated" / "x.py").write_text("x = 1\n", encoding="utf-8")
    config = Config(exclude=Config().exclude + ("generated/*",))
    assert changed_scope(repo, config).files == ["src/calc.py"]


def test_changed_scope_requires_git(tmp_path):
    """Goal: default mode needs Git; a clear error is raised otherwise.
    Expected: ScopeError.
    On failure: investigate the is_git_repo check in changed_scope."""
    with pytest.raises(ScopeError):
        changed_scope(tmp_path, Config())


def test_explicit_scope_all_and_paths(repo):
    """Goal: --all reviews every project file; explicit paths restrict to those files/directories.
    Expected: --all lists all reviewable files; 'src' lists the src files; a bad path raises.
    On failure: investigate explicit_scope and project_files."""
    assert explicit_scope(repo, Config(), []).files == ["run_tests.py", "src/calc.py", "src/utils.py"]
    scope = explicit_scope(repo, Config(), ["src"])
    assert scope.files == ["src/calc.py", "src/utils.py"]
    assert all(r is None for r in scope.ranges.values())
    with pytest.raises(ScopeError):
        explicit_scope(repo, Config(), ["does-not-exist"])


def test_parse_hunk_ranges_excludes_context_and_marks_deletions():
    """Goal: only changed lines (not diff context) are in range; deletions mark their position.
    Expected: (3, 5) for a 3-line addition, (10, 10) for a one-line replacement surrounded by
    context, (21, 21) for a pure deletion; a removed line that looks like a header is not misparsed.
    On failure: investigate HUNK_RE and the hunk-body walk in parse_hunk_ranges."""
    diff = (
        "--- a/a.py\n+++ b/a.py\n"
        "@@ -2,0 +3,3 @@\n+x\n+y\n+z\n"
        "@@ -8,3 +9,3 @@\n ctx\n-old\n+new\n ctx\n"
        "@@ -20,2 +21,0 @@\n--- looks like a header\n-b\n"
    )
    assert parse_hunk_ranges(diff) == {"a.py": [(3, 5), (10, 10), (21, 21)]}


def test_diff_since_snapshot_limits_rereview_to_changes(repo, tmp_path):
    """Goal: re-review scope covers only lines modified after the snapshot.
    Expected: one range around the inserted line; new files are whole-file.
    On failure: investigate take_snapshot and diff_since_snapshot."""
    snapshot = tmp_path / "snap"
    take_snapshot(repo, ["src/calc.py"], snapshot)
    text = (repo / "src" / "calc.py").read_text(encoding="utf-8").replace("    total = 0\n", "    total = 0.0\n")
    (repo / "src" / "calc.py").write_text(text, encoding="utf-8")
    (repo / "src" / "extra.py").write_text("Z = 3\n", encoding="utf-8")
    scope = diff_since_snapshot(repo, snapshot, ["src/calc.py", "src/extra.py"])
    assert scope.ranges["src/calc.py"] == [(7, 7)]
    assert scope.ranges["src/extra.py"] is None


def test_overlaps_with_tolerance():
    """Goal: range overlap is used to keep re-review findings on changed code.
    Expected: inside/near ranges match, distant lines do not, None means whole file.
    On failure: investigate overlaps."""
    assert overlaps([(10, 12)], 11, 11)
    assert overlaps([(10, 12)], 14, 14, tolerance=2)
    assert not overlaps([(10, 12)], 20, 20, tolerance=2)
    assert overlaps(None, 500, 500)
