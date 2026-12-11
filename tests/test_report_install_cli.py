"""Tests for the Markdown report, the installer and the CLI entry point."""

import json

import pytest
from helpers import FIXED_CALC, raw_finding, make_config, write_all_reviews, write_fix_log

from reviewguard import cli, install, report, workflow
from reviewguard.models import Finding, Status


def fixed_run(repo):
    """Run a full cycle where one logic finding is fixed and verified."""
    run, _ = workflow.start(repo, make_config(doccheck=False))
    write_all_reviews(run, {"logic": [raw_finding()], "testing": [raw_finding()]})
    workflow.consensus_step(run)
    finding_id = run.state.findings[0].id
    (repo / "src" / "calc.py").write_text(FIXED_CALC, encoding="utf-8")
    write_fix_log(run, {finding_id: "fixed"})
    workflow.next_round(run)
    write_all_reviews(run, resolutions={"logic": {finding_id: True}, "testing": {finding_id: True}})
    workflow.consensus_step(run)
    return run


def test_report_contains_all_required_sections(repo):
    """Goal: the final report covers scope, reviewers, findings by severity, fix status, files, tests, concerns.
    Expected: all seven section headings, the finding with 'Fixed and verified', test counts, modified file.
    On failure: investigate build_report and its section helpers."""
    run = fixed_run(repo)
    text = (repo / ".reviewguard" / "runs" / run.state.run_id / "report.md")
    path = report.write_report(run)
    content = text.read_text(encoding="utf-8")
    assert path == str(text)
    for heading in ("## 1. Review scope", "## 2. Reviewers executed", "## 3. Confirmed findings", "### High",
                    "## 4. Fix status details", "## 5. Files modified", "## 6. Test execution", "## 7. Remaining concerns"):
        assert heading in content
    assert "Fixed and verified" in content
    assert "| baseline |" in content and "| after-fix-1 |" in content and "| 3 | 3 | 0 | 0 | 0 |" in content
    assert "`src/calc.py`" in content


def test_report_states_clearly_when_nothing_was_found(repo):
    """Goal: a clean run says so explicitly.
    Expected: 'No confirmed problems were found.' and 'No files were modified.'.
    On failure: investigate _findings_section empty branch."""
    run, _ = workflow.start(repo, make_config(doccheck=False))
    write_all_reviews(run)
    workflow.consensus_step(run)
    content = report.build_report(run)
    assert "No confirmed problems were found." in content
    assert "No files were modified." in content


def test_final_status_downgrades_on_final_regression():
    """Goal: a fix is not reported as verified if the final test run regressed, and is upgraded when tests recover.
    Expected: FIXED_VERIFIED + regression -> FIXED_UNVERIFIED; FIXED_UNVERIFIED with resolved verdicts and clean tests -> FIXED_VERIFIED.
    On failure: investigate report.final_status."""
    def make_finding(status, verdicts):
        """Minimal finding with a given status and resolution verdicts."""
        return Finding(id="R0-F1", round=0, category="logic", title="t", description="d", file="f.py", line=1,
                       end_line=1, snippet="x", evidence="e", impact="i", recommendation="r", severity="high",
                       confidence="high", status=status, verdicts=verdicts)

    verified = make_finding(Status.FIXED_VERIFIED, {"logic": True})
    assert report.final_status(verified, "new failing tests: x")[0] == Status.FIXED_UNVERIFIED
    pending = make_finding(Status.FIXED_UNVERIFIED, {"logic": True})
    assert report.final_status(pending, "")[0] == Status.FIXED_VERIFIED
    no_votes = make_finding(Status.FIXED_UNVERIFIED, {})
    assert report.final_status(no_votes, "")[0] == Status.FIXED_UNVERIFIED


def test_install_update_and_uninstall(tmp_path):
    """Goal: install writes the skill and 7 agents, re-install updates managed files, and uninstall removes them.
    Expected: 8 files with frontmatter; reinstall succeeds; uninstall removes all and the skill dir.
    On failure: investigate install.rendered_files, install and uninstall."""
    written = install.install(tmp_path)
    assert len(written) == 8
    skill = (tmp_path / "skills" / "reviewguard" / "SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith("---\nname: reviewguard") and "disable-model-invocation: true" in skill
    agent = (tmp_path / "agents" / "reviewguard-security.md").read_text(encoding="utf-8")
    assert "name: reviewguard-security" in agent and "Mode: confirm" in agent and "attack path" in agent
    assert install.install(tmp_path) == written
    install.uninstall(tmp_path)
    assert not (tmp_path / "agents" / "reviewguard-logic.md").exists()
    assert not (tmp_path / "skills" / "reviewguard").exists()


def test_install_refuses_to_overwrite_foreign_files(tmp_path):
    """Goal: never clobber a user's own agent that happens to share a name.
    Expected: FileExistsError without --force; overwritten with force=True.
    On failure: investigate the MARKER conflict check in install."""
    foreign = tmp_path / "agents" / "reviewguard-logic.md"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("my own agent", encoding="utf-8")
    with pytest.raises(FileExistsError):
        install.install(tmp_path)
    assert foreign.read_text(encoding="utf-8") == "my own agent"
    install.install(tmp_path, force=True)
    assert install.MARKER in foreign.read_text(encoding="utf-8")


def test_cli_start_status_and_errors(repo, capsys):
    """Goal: the CLI prints JSON for the coordinator and reports errors with exit code 2.
    Expected: start -> status 'review'; status -> phase 'reviewing'; bad reviewer name -> exit 2 with error JSON.
    On failure: investigate cli.dispatch and cli.main."""
    assert cli.main(["start", "--reviewers", "logic,security"]) == 0
    started = json.loads(capsys.readouterr().out)
    assert started["status"] == "review" and started["reviewers"] == ["logic", "security"]
    assert cli.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["phase"] == "reviewing"
    assert cli.main(["start", "--reviewers", "style"]) == 2
    assert "Unknown reviewer" in json.loads(capsys.readouterr().err)["error"]


def test_cli_without_run_reports_error(tmp_path, monkeypatch, capsys):
    """Goal: commands that need a run fail cleanly when none exists.
    Expected: exit code 2 and an error mentioning `reviewguard start`.
    On failure: investigate Run.load error handling."""
    monkeypatch.chdir(tmp_path)
    assert cli.main(["consensus"]) == 2
    assert "reviewguard start" in capsys.readouterr().err


def make_config_file_is_loaded(repo):
    """Goal: .reviewguard.toml settings (reviewers, rounds, tests, consensus overrides) take effect and are validated.
    Expected: values parsed; invalid max_fix_rounds raises ValueError.
    On failure: investigate config.load_config and validate_config."""
    from reviewguard.config import load_config
    (repo / ".reviewguard.toml").write_text(
        'reviewers = ["logic", "security"]\nmax_fix_rounds = 1\n[tests]\ncommand = "pytest -x"\n'
        '[consensus.logic]\nmin_reviewers = 1\n', encoding="utf-8")
    config = load_config(repo)
    assert config.reviewers == ("logic", "security") and config.max_fix_rounds == 1
    assert config.test_command == "pytest -x" and config.rules["logic"].min_reviewers == 1
    (repo / ".reviewguard.toml").write_text("max_fix_rounds = 5\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(repo)


def test_example_config_is_valid(tmp_path):
    """Goal: the shipped reviewguard.example.toml must load without errors and match the defaults.
    Expected: all six reviewers, max_fix_rounds 2, default consensus rules.
    On failure: investigate reviewguard.example.toml against config.load_config."""
    from pathlib import Path

    from reviewguard.config import DEFAULT_RULES, load_config
    example = Path(__file__).resolve().parents[1] / "reviewguard.example.toml"
    (tmp_path / ".reviewguard.toml").write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    config = load_config(tmp_path)
    assert len(config.reviewers) == 6 and config.max_fix_rounds == 2
    assert config.rules == DEFAULT_RULES
