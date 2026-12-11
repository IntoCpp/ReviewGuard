"""Review scope: which files and lines to review, from Git or explicit paths, plus snapshots."""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config

Range = tuple[int, int]
HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class Scope:
    """Files to review; `ranges[path]` is None when the whole file is in scope."""

    mode: str
    base_description: str
    ranges: dict[str, list[Range] | None] = field(default_factory=dict)
    diff: str = ""

    @property
    def files(self) -> list[str]:
        """Sorted list of in-scope file paths."""
        return sorted(self.ranges)


class ScopeError(RuntimeError):
    """Raised when the requested scope cannot be determined."""


def git(root: Path, *args: str, check: bool = True) -> str:
    """Run a git command in `root` and return its stdout."""
    result = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args], cwd=root, capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )
    if check and result.returncode != 0:
        raise ScopeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout if result.returncode == 0 else ""


def find_project_root(start: Path) -> Path:
    """Return the Git top-level directory containing `start`, or `start` itself."""
    try:
        top = git(start, "rev-parse", "--show-toplevel").strip()
    except (ScopeError, FileNotFoundError):
        return start.resolve()
    return Path(top).resolve() if top else start.resolve()


def is_git_repo(root: Path) -> bool:
    """True when `root` is inside a Git work tree."""
    try:
        return git(root, "rev-parse", "--is-inside-work-tree", check=False).strip() == "true"
    except FileNotFoundError:
        return False


def is_reviewable(root: Path, path: str, config: Config) -> bool:
    """Exclude configured globs, missing, oversized and binary files."""
    if any(fnmatch.fnmatch(path, pattern) for pattern in config.exclude):
        return False
    full = root / path
    if not full.is_file() or full.stat().st_size > config.max_file_bytes:
        return False
    with full.open("rb") as handle:
        return b"\0" not in handle.read(8192)


def project_files(root: Path, config: Config) -> list[str]:
    """All reviewable project files (tracked and untracked-but-not-ignored when in Git)."""
    if is_git_repo(root):
        listed = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    else:
        listed = []
        for directory, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            rel = Path(directory).relative_to(root)
            listed.extend((rel / name).as_posix() for name in names)
    unique = {p.removeprefix("./") for p in listed if p}
    return sorted(p for p in unique if is_reviewable(root, p, config))


def resolve_base(root: Path) -> tuple[str | None, str]:
    """Pick the diff base: merge-base with the upstream (last push), else HEAD, else none."""
    upstream = git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False).strip()
    if upstream:
        base = git(root, "merge-base", "HEAD", upstream).strip()
        return base, f"changes since last push ({upstream} @ {base[:10]})"
    if git(root, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip():
        return "HEAD", "no upstream branch: uncommitted changes vs HEAD"
    return None, "repository has no commits: all files"


def _to_ranges(lines: set[int]) -> list[Range]:
    """Collapse a set of line numbers into sorted contiguous ranges."""
    ranges: list[Range] = []
    for number in sorted(lines):
        if ranges and number == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], number)
        else:
            ranges.append((number, number))
    return ranges


def parse_hunk_ranges(diff: str) -> dict[str, list[Range]]:
    """Map each file in a unified diff to its changed lines (new-file numbering, context excluded).

    Added lines count as changed; a deletion marks the line where the removed code used to be.
    """
    touched: dict[str, set[int]] = {}
    current: str | None = None
    new_line = old_left = new_left = 0
    for line in diff.splitlines():
        if old_left > 0 or new_left > 0:
            tag = line[:1]
            if tag == "+":
                touched[current].add(new_line)
                new_line, new_left = new_line + 1, new_left - 1
            elif tag == "-":
                touched[current].add(max(new_line, 1))
                old_left -= 1
            elif tag != "\\":
                new_line, old_left, new_left = new_line + 1, old_left - 1, new_left - 1
        elif line.startswith("+++ "):
            target = line[4:].strip()
            current = None if target == "/dev/null" else target.removeprefix("b/")
            if current:
                touched.setdefault(current, set())
        elif current and (match := HUNK_RE.match(line)):
            old_left = int(match.group(1) or 1)
            new_line, new_left = int(match.group(2)), int(match.group(3) or 1)
    return {path: _to_ranges(lines) for path, lines in touched.items()}


def changed_scope(root: Path, config: Config) -> Scope:
    """Files modified since the last push, including uncommitted and untracked files."""
    if not is_git_repo(root):
        raise ScopeError("Not a Git repository: use --all or give explicit paths.")
    base, description = resolve_base(root)
    if base is None:
        files = project_files(root, config)
        return Scope("changed", description, {f: None for f in files})
    changed = git(root, "diff", "--name-only", "-z", "--diff-filter=ACMR", base).split("\0")
    untracked = git(root, "ls-files", "-z", "--others", "--exclude-standard").split("\0")
    tracked = sorted(p for p in set(changed) if p and is_reviewable(root, p, config))
    new = sorted(p for p in set(untracked) if p and is_reviewable(root, p, config))
    diff = git(root, "diff", "--no-color", "--no-ext-diff", "-U3", base, "--", *tracked) if tracked else ""
    hunks = parse_hunk_ranges(diff)
    scope = Scope("changed", description, {p: hunks.get(p) or None for p in tracked}, diff)
    for path in new:
        scope.ranges[path] = None
        scope.diff += unified_diff(path, "", read_text(root / path))
    return scope


def explicit_scope(root: Path, config: Config, paths: list[str]) -> Scope:
    """Whole-file scope for the entire project or for the given files/directories."""
    files = project_files(root, config)
    if not paths:
        return Scope("all", "entire project", {f: None for f in files})
    prefixes = [_relative(root, p) for p in paths]
    selected = [f for f in files if any(f == p or f.startswith(p.rstrip("/") + "/") or p == "" for p in prefixes)]
    if not selected:
        raise ScopeError(f"No reviewable files found under: {', '.join(paths)}")
    return Scope("paths", f"explicit paths: {', '.join(prefixes)}", {f: None for f in selected})


def _relative(root: Path, path: str) -> str:
    """Convert a user-supplied path to a project-relative POSIX path."""
    resolved = (Path.cwd() / path).resolve()
    try:
        rel = resolved.relative_to(root).as_posix()
    except ValueError as exc:
        raise ScopeError(f"Path is outside the project: {path}") from exc
    return "" if rel == "." else rel


def read_text(path: Path) -> str:
    """Read a text file leniently (UTF-8, undecodable bytes replaced)."""
    return path.read_text(encoding="utf-8", errors="replace")


def unified_diff(path: str, before: str, after: str) -> str:
    """Unified diff of two versions of `path` in Git-like a/ b/ notation."""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{path}" if before else "/dev/null", tofile=f"b/{path}", n=3,
    )
    text = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    return f"diff --reviewguard a/{path} b/{path}\n{text}" if text else ""


def hash_files(root: Path, paths: list[str]) -> dict[str, str]:
    """SHA-256 of each existing file, keyed by relative path."""
    hashes = {}
    for path in paths:
        full = root / path
        if full.is_file():
            hashes[path] = hashlib.sha256(full.read_bytes()).hexdigest()
    return hashes


def take_snapshot(root: Path, paths: list[str], dest: Path) -> None:
    """Copy the current content of `paths` under `dest` for later diffing and traceability."""
    for path in paths:
        source = root / path
        if source.is_file():
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())


def diff_since_snapshot(root: Path, snapshot: Path, changed: list[str]) -> Scope:
    """Scope of files changed since `snapshot`: diff vs snapshot copy, whole file if no copy."""
    scope = Scope("rereview", "files modified by the previous fix round")
    for path in changed:
        current = root / path
        if not current.is_file():
            continue
        before_file = snapshot / path
        after = read_text(current)
        if before_file.is_file():
            patch = unified_diff(path, read_text(before_file), after)
            scope.diff += patch
            scope.ranges[path] = parse_hunk_ranges(patch).get(path) or None
        else:
            scope.diff += unified_diff(path, "", after)
            scope.ranges[path] = None
    return scope


def overlaps(ranges: list[Range] | None, start: int, end: int, tolerance: int = 0) -> bool:
    """True when [start, end] touches any range (None means the whole file)."""
    if ranges is None:
        return True
    return any(start <= hi + tolerance and lo <= end + tolerance for lo, hi in ranges)
