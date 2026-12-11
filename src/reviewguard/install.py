"""Install or update the /reviewguard skill and its agents into a Claude Code config directory."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

from . import __version__
from .config import REVIEWERS

MARKER = "<!-- managed by reviewguard install -->"
REVIEWER_TOOLS = "Read, Grep, Glob, Write"
FIXER_TOOLS = "Read, Grep, Glob, Edit, Write, Bash"


def _asset(name: str) -> str:
    """Read a packaged asset file."""
    return files("reviewguard").joinpath("assets", *name.split("/")).read_text(encoding="utf-8")


def _agent(name: str, description: str, tools: str, body: str) -> str:
    """Assemble a subagent definition with frontmatter and the managed marker."""
    header = f"---\nname: {name}\ndescription: {description}\ntools: {tools}\nmodel: inherit\n---\n"
    return f"{header}{MARKER} (v{__version__})\n\n{body.strip()}\n"


def rendered_files() -> dict[str, str]:
    """All files to install, keyed by path relative to the Claude config directory."""
    protocol = _asset("protocol.md")
    rendered = {}
    for reviewer in REVIEWERS:
        description = (f"ReviewGuard {reviewer} reviewer. Only used by the /reviewguard workflow, "
                       "never for other tasks.")
        body = _asset(f"reviewers/{reviewer}.md") + "\n\n" + protocol
        rendered[f"agents/reviewguard-{reviewer}.md"] = _agent(f"reviewguard-{reviewer}", description, REVIEWER_TOOLS, body)
    rendered["agents/reviewguard-fixer.md"] = _agent(
        "reviewguard-fixer", "ReviewGuard fixer. Only used by the /reviewguard workflow, never for other tasks.",
        FIXER_TOOLS, _asset("fixer.md"))
    skill = _asset("skill/SKILL.md")
    head, _, body = skill.partition("\n---\n")
    rendered["skills/reviewguard/SKILL.md"] = f"{head}\n---\n{MARKER} (v{__version__})\n{body}"
    return rendered


def install(target: Path, force: bool = False) -> list[str]:
    """Write the skill and agents under `target`; refuses to overwrite unmanaged files unless forced."""
    plan = rendered_files()
    conflicts = []
    for rel in plan:
        path = target / rel
        if path.is_file() and MARKER not in path.read_text(encoding="utf-8", errors="replace"):
            conflicts.append(str(path))
    if conflicts and not force:
        raise FileExistsError("Refusing to overwrite files not created by ReviewGuard (use --force): " + ", ".join(conflicts))
    written = []
    for rel, content in plan.items():
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(str(path))
    return written


def uninstall(target: Path) -> list[str]:
    """Remove ReviewGuard-managed files from `target`."""
    removed = []
    for rel in rendered_files():
        path = target / rel
        if path.is_file() and MARKER in path.read_text(encoding="utf-8", errors="replace"):
            path.unlink()
            removed.append(str(path))
    skill_dir = target / "skills" / "reviewguard"
    if skill_dir.is_dir() and not any(skill_dir.iterdir()):
        skill_dir.rmdir()
    return removed
