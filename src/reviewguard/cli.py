"""Command-line interface used by the /reviewguard skill (prints JSON for the coordinator)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, install, report, workflow
from .config import load_config, with_reviewers
from .scope import ScopeError, find_project_root


def build_parser() -> argparse.ArgumentParser:
    """Define the sub-commands and their options."""
    parser = argparse.ArgumentParser(prog="reviewguard", description="Multi-agent code review harness for Claude Code.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--root", default=".", help="project directory (default: current directory)")
    parser.add_argument("--run", help="run id (default: most recent run)")
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start", help="create a run and compute the review scope")
    start.add_argument("--all", action="store_true", help="review the entire project")
    start.add_argument("--reviewers", help="comma-separated subset of reviewers")
    start.add_argument("paths", nargs="*", help="files or directories to review (whole files)")
    sub.add_parser("consensus", help="consolidate reviews / confirmations and decide the next step")
    sub.add_parser("next", help="after a fix round: detect changes, run tests, prepare re-review")
    sub.add_parser("tests", help="run the test suite now (baseline if none recorded yet)")
    sub.add_parser("report", help="write the final Markdown report")
    sub.add_parser("status", help="show the run's phase and finding counts")
    for name in ("install", "uninstall"):
        cmd = sub.add_parser(name, help=f"{name} the skill and agents (user level by default)")
        cmd.add_argument("--project", action="store_true", help="use <root>/.claude instead of ~/.claude")
        if name == "install":
            cmd.add_argument("--force", action="store_true", help="overwrite files not created by ReviewGuard")
    return parser


def _claude_dir(args: argparse.Namespace, root: Path) -> Path:
    """Target configuration directory for install/uninstall."""
    return root / ".claude" if args.project else Path.home() / ".claude"


def _status(run: workflow.Run) -> dict:
    """Summary of the run for humans and the coordinator."""
    counts: dict[str, int] = {}
    for finding in run.state.findings:
        counts[finding.status] = counts.get(finding.status, 0) + 1
    return {"run": run.state.run_id, "phase": run.state.phase, "round": run.state.round,
            "fixes_done": run.state.fixes_done, "findings": counts, "dir": str(run.dir)}


def _tests(run: workflow.Run) -> dict:
    """Run tests, labelled as baseline when no fix has happened yet."""
    has_baseline = "baseline" in run.state.tests
    label = "baseline" if not has_baseline and run.state.fixes_done == 0 else f"manual-{len(run.state.tests)}"
    result = workflow.record_tests(run, label)
    run.save()
    return {"label": label, **result.to_dict(), "total": result.total}


def dispatch(args: argparse.Namespace) -> dict:
    """Execute one sub-command and return its JSON-serialisable result."""
    root = find_project_root(Path(args.root))
    if args.command in ("install", "uninstall"):
        target = _claude_dir(args, root)
        if args.command == "install":
            return {"installed": install.install(target, force=args.force)}
        return {"removed": install.uninstall(target)}
    config = load_config(root)
    if args.command == "start":
        config = with_reviewers(config, args.reviewers)
        _, result = workflow.start(root, config, all_files=args.all, paths=args.paths)
        return result
    run = workflow.Run.load(root, config, args.run)
    actions = {
        "consensus": lambda: workflow.consensus_step(run),
        "next": lambda: workflow.next_round(run),
        "tests": lambda: _tests(run),
        "report": lambda: {"report": report.write_report(run)},
        "status": lambda: _status(run),
    }
    return actions[args.command]()


def main(argv: list[str] | None = None) -> int:
    """Entry point: print the command result as JSON; errors go to stderr with exit code 2."""
    args = build_parser().parse_args(argv)
    try:
        result = dispatch(args)
    except (ScopeError, workflow.WorkflowError, FileExistsError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
