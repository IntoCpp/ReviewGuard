---
name: reviewguard
description: Multi-agent review-and-fix of the current project's changes (since the last push by default), with consensus rules, automatic fixes, re-review and a verified report. Run only when the user types /reviewguard.
argument-hint: "[--all | <files or dirs...>] [--reviewers logic,testing,security,architecture,maintainability,reliability]"
disable-model-invocation: true
allowed-tools: Bash(reviewguard *), Read
---

# ReviewGuard coordinator

You coordinate. Specialized subagents review and fix, and the `reviewguard` CLI does scope, consensus, loop control, tests and reporting. Arguments given by the user: `$ARGUMENTS`

Ground rules:
- Work in the current project directory. Run every `reviewguard` command from there, never from the ReviewGuard installation directory.
- Keep your context small. Do not read source files, reviewer outputs or the diff yourself: rely on the JSON each CLI command prints.
- Do not fix code yourself, do not implement unconfirmed findings, never commit or push.
- The CLI enforces the round limit. Follow its `status` field exactly.
- If a CLI command fails with "command not found", tell the user to install ReviewGuard (`uv tool install <reviewguard-source>` then `reviewguard install`) and stop. On any other CLI error, show the error and stop.
- If a subagent fails or returns garbage, continue: the CLI records missing or malformed output as a reviewer failure.

## 1. Start

Run `reviewguard start $ARGUMENTS` and read its JSON.
- `status: "empty"`: run `reviewguard report`, tell the user there is nothing to review, and stop.
- `status: "review"`: go to step 2.

## 2. Review round

- Round 0 only: run `reviewguard tests` in the background (Bash `run_in_background`) to record the baseline while the reviewers work.
- In a single message, launch one Agent call per name in `reviewers`, all in parallel, with `subagent_type: "reviewguard-<name>"` and the prompt:
  `Mode: review. Brief: <brief>. Write your output to <reviews_dir>/<name>.json.`
- Wait for all reviewers, and for the background test run if one was started. Then go to step 3.

## 3. Consensus

Run `reviewguard consensus` and act on `status`:
- `needs_confirmation`: for each `reviewer -> request file` in `requests`, launch `reviewguard-<reviewer>` (all in parallel in one message) with the prompt
  `Mode: confirm. Request: <request file>. Write your verdicts to <output_dir>/<reviewer>.json.`
  Then run `reviewguard consensus` again.
- `fix`: launch one `reviewguard-fixer` agent with the prompt `Fix plan: <fix_plan>. Write your fix log to <fix_log>.` When it finishes, run `reviewguard next`:
  - `status: "review"` (re-review round): go to step 2 (no baseline this time).
  - `status: "report"`: go to step 4.
- `report`: go to step 4.

## 4. Report

Run `reviewguard report`, then Read the report file it names. Give the user a concise summary:
- confirmed findings with their fix status (fixed and verified / fixed, verification incomplete / not fixed)
- test results (executed, passed, failed)
- files modified
- remaining concerns
- the report path

If no problems were found, say so plainly. Ask the user for help only for escalated or unfixed items that need their decision.
