# ReviewGuard

A multi-agent code review-and-fix harness for [Claude Code](https://claude.com/claude-code).

Type `/reviewguard` in a project and ReviewGuard:

1. reviews your changes since the last `git push`, using six independent reviewer subagents;
2. keeps only findings that pass evidence checks and consensus rules;
3. fixes the confirmed findings in one batch and runs your test suite;
4. re-reviews only what the fixes changed, for at most two fix rounds;
5. writes a Markdown report that gives a verified status for every finding.

It never commits or pushes, and it never runs on its own: only `/reviewguard` starts it.

## Installation

Requirements: [uv](https://docs.astral.sh/uv/), Git, Claude Code. Install once per machine:

```bash
# 1. Install the CLI as a uv tool (from a local clone or a Git URL)
uv tool install /path/to/ReviewGuard

# 2. Install the /reviewguard skill and the 7 subagents into ~/.claude (user level)
reviewguard install
```

`reviewguard install` writes:

| File | Purpose |
| --- | --- |
| `~/.claude/skills/reviewguard/SKILL.md` | The `/reviewguard` coordinator (`disable-model-invocation: true`, so it only runs when you type it) |
| `~/.claude/agents/reviewguard-{logic,testing,security,architecture,maintainability,reliability}.md` | Reviewer subagents (read-only tools plus Write for their own output file) |
| `~/.claude/agents/reviewguard-fixer.md` | Fixer subagent |

Nothing is copied into your projects. The skill always works on the directory Claude Code is open in. Its run data goes to `<project>/.reviewguard/`, which ignores itself through its own `.gitignore`.

- **Update:** `uv tool install --reinstall /path/to/ReviewGuard && reviewguard install`. Files that ReviewGuard installed are overwritten. Files you wrote yourself are never overwritten unless you pass `--force`.
- **Project-level install** (shared through the repository instead): `reviewguard install --project`.
- **Uninstall:** `reviewguard uninstall && uv tool uninstall reviewguard`.

### Restart Claude Code after installing or updating

Sessions that were already running when you installed or updated ReviewGuard may not see the change. Close them and start a new Claude Code session before you use `/reviewguard`. There are three reasons:

- **Subagents** (the reviewers and the fixer) are loaded when a session starts. Agent files added or changed later are not picked up by a running session.
- **The skill** may be picked up live by recent Claude Code versions, but it is useless without the subagents.
- **The `reviewguard` command** may not be found. `uv tool install` puts it in uv's tool directory (`~/.local/bin` by default). If that directory was not on your `PATH` before, run `uv tool update-shell` once, then open a new terminal.

Check that everything is loaded: `/agents` should list the `reviewguard-*` agents, and `reviewguard --version` should work in the session's shell.

## Usage

In Claude Code, inside the project you want to review:

```text
/reviewguard                                 # changes since the last push (default)
/reviewguard --all                           # the entire project
/reviewguard src/api tests/test_api.py       # specific files or directories
/reviewguard --reviewers logic,security      # a subset of reviewers
```

The default scope covers committed-but-unpushed, staged, unstaged and untracked changes, measured against the merge-base with the upstream branch. With no upstream, it uses uncommitted changes against `HEAD`. In a repository with no commits, it uses all files.

At the end, Claude summarises the report. The full report is `.reviewguard/runs/<run-id>/report.md`.

## How it works

```text
/reviewguard (skill = coordinator, main session)
  │ reviewguard start        → scope, diff, brief, deterministic doccheck
  │ 6 reviewer subagents     → reviews/<name>.json        (parallel, blind to each other)
  │ reviewguard consensus    → validate evidence, deduplicate, consensus
  │   └ confirmer subagents  → confirmations/<name>.json  (only where support is missing)
  │ reviewguard consensus    → final statuses, baseline tests, prioritized fix_plan.md
  │ fixer subagent           → edits code, fix_log.json
  │ reviewguard next         → detect changes, run tests, re-review brief (changed lines only)
  │ ... re-review → consensus → (fix → next) at most twice more ...
  └ reviewguard report       → report.md
```

Responsibilities are split deliberately:

- **LLM agents** do the judgement work: finding problems, confirming them and fixing them.
- **The Python CLI** does everything that must be deterministic and cheap: scope, evidence checks, deduplication, consensus, round limits, test execution and the report.
- **The coordinator** only reads small JSON results. It never reads the source or the reviewer outputs, which keeps its context small.

### Reviewers

| Reviewer | Focus |
| --- | --- |
| logic | correctness, algorithms, edge cases, wrong assumptions, side effects |
| testing | missing or weak tests, untested edge cases, fragile tests, missing regression tests |
| security | input validation, injection, authentication, secret exposure, unsafe operations |
| architecture | separation of concerns, coupling, abstractions, consistency, unnecessary complexity |
| maintainability | readability, naming, duplication, complexity, plus the mandatory documentation rules |
| reliability | error handling, propagation, resource cleanup, external-service failures, recovery |
| *doccheck* (deterministic) | Python only: functions with more than 5 lines of code need a docstring, and tests must document goal, expected results and what to investigate on failure |

### Findings and consensus

Every finding has these fields: category, title, description, file and line, an exact code `snippet`, evidence, impact, recommendation, severity (critical, high, medium or low) and confidence.

Before consensus, each finding is checked:

- **Evidence:** the file must exist inside the project, and the snippet must really be in the file. Otherwise the finding is rejected. If the snippet is found at a different line, the line number is corrected.
- **Duplicates:** findings with the same file and category, nearby lines and similar wording are merged. Their supporters are combined, and the worst severity is kept.

Default consensus rules:

| Category | Required confirmation | Asked for confirmation when support is missing |
| --- | --- | --- |
| Logic | 2 independent reviewers | testing, then reliability |
| Testing | 2 independent reviewers | logic, then maintainability |
| Security | security reviewer | security |
| Architecture | architecture + maintainability | whichever is missing |
| Maintainability | 2 independent reviewers (doccheck counts as one) | architecture, then logic |
| Reliability | reliability reviewer | reliability |

- A confirmer sees the finding but not who reported it. Confirmation is a single pass, so there is no back-and-forth.
- A **critical security** finding is always reported. If the security reviewer did not confirm it, it is **escalated** to you instead of being dropped.
- Findings with confidence below `min_confidence` (default `medium`) and findings without enough support are listed separately as *unconfirmed*. They are never auto-fixed.
- A missing, malformed or partly invalid reviewer output is recorded as a reviewer failure, and the run continues. Failed reviewers are not asked to confirm anything.

### Fixing and loop prevention

- The fixer receives a single list of confirmed findings, sorted by severity and then category. It edits files in place, preserves uncommitted user changes, never uses `git checkout`, `git restore`, `git reset`, `git stash`, `git commit` or `git push`, and skips anything unsafe or ambiguous, giving a reason.
- **Baseline tests** run before any fix, in the background while the reviewers work. The full test suite runs again after each fix round. A failure is a regression only if it did not already fail in the baseline.
- **Re-review** covers only the files and lines the fix changed. Each fix is checked by the reviewers who supported the finding. Documentation findings are also re-checked deterministically.
- These rules prevent endless review/fix cycles:
  - At most **2** fix rounds after the initial review. After that, remaining issues are reported as *not fixed*.
  - In re-review rounds, findings outside the changed lines are rejected unless they are critical or high, for example a caller broken by a fix.
  - A new finding that matches an issue already fixed is not auto-fixed. It is flagged as a possible trade-off loop that needs your decision.
  - A finding that matches something already evaluated is settled unless it is high or critical.
  - Low-severity architecture or maintainability findings on freshly fixed code are not auto-fixed. Documentation-rule violations are the exception.

### Fix status in the report

| Status | Meaning |
| --- | --- |
| Fixed and verified | Re-review reviewers confirmed the issue is resolved (majority vote), and the final tests show no regression against the baseline. If no test suite exists, the re-review alone counts. |
| Fixed, verification incomplete | Code changed, but there was no reviewer verdict or the tests regressed |
| Not fixed | Skipped by the fixer, no change made, still unresolved after the round limit, or auto-fix disabled |
| Not fixed (escalated) | Critical security finding without security-reviewer confirmation |

## Configuration

Optional. Copy [reviewguard.example.toml](reviewguard.example.toml) to `.reviewguard.toml` in the project root. You can set:

- which reviewers run;
- the number of fix rounds (0 to 2);
- the minimum confidence;
- exclude globs;
- the test command and timeout;
- doccheck;
- consensus rules for each category.

## Traceability

Each run keeps everything under `.reviewguard/runs/<run-id>/`:

```text
state.json                 full state: findings, supporters, verdicts, statuses, rounds
round-N/brief.md           what reviewers were asked to review
round-N/scope.diff         exact code under review
round-N/reviews/*.json     raw reviewer outputs (+ doccheck.json)
round-N/confirm/*.json     confirmation requests; confirmations/*.json verdicts
round-N/findings.json      findings of that round after consensus
round-N/fix_plan.md        corrections handed to the fixer; fix_log.json its log
round-N/before/            pre-fix copies of the files; prefix_hashes.json
tests/<label>.json|.log    every test run (baseline, after-fix-1, ...)
report.md                  final report
```

## CLI reference

The skill drives the CLI. You can also run it by hand:

| Command | Purpose |
| --- | --- |
| `reviewguard start [--all] [--reviewers a,b] [paths...]` | Create a run and compute the scope |
| `reviewguard consensus` | Consolidate reviews, or apply confirmations, and decide the next step (`needs_confirmation`, `fix` or `report`) |
| `reviewguard next` | After the fixer: detect changes, run tests, prepare the re-review |
| `reviewguard tests` | Run the test suite (the baseline if none is recorded yet) |
| `reviewguard report` | Write the final report |
| `reviewguard status` | Show the phase and counts |
| `reviewguard install` / `uninstall [--project] [--force]` | Manage the skill and agents |

Global options: `--root <dir>` (default: the current directory, resolved to the Git top level) and `--run <id>` (default: the latest run).

## Development

```bash
uv sync
uv run pytest
```

The tests use real temporary Git repositories, with mocked reviewer, confirmer and fixer outputs and a fake test runner. They cover:

- scope and re-review scope;
- evidence checks, deduplication and consensus;
- malformed responses;
- the full fix-and-verify cycle;
- loop prevention;
- tests, the report, install and the CLI.

## Known limitations

- **Deduplication** is lexical (file, category, line proximity and word overlap). Two reviewers who describe one issue in very different words can produce two findings. A wrong merge can only happen within the same file, category and nearby lines.
- **Test counts** are parsed from pytest- and Jest-style summaries. For other runners only the exit code is used, and the report shows `?` for counts.
- **The fixer's edits are not sandboxed.** ReviewGuard detects all changes by hashing the project files and reports any file modified outside the original scope, but it cannot prevent a misbehaving agent from editing a file. Files changed outside the scope have no pre-fix copy, so they are re-reviewed in full.
- **Reviewers have a Write tool** so they can save their own output. Code changes made during a review round are detected and reported as a warning; they are not blocked.
- **doccheck covers Python only.** For other languages, the documentation rules are enforced by the maintainability reviewer alone.
- **A plain-text project with no test command** is verified by re-review only. The report states this.
