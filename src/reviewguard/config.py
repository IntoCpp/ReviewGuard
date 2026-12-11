"""Configuration: defaults, consensus rules and loading of `.reviewguard.toml`."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

CONFIG_FILENAME = ".reviewguard.toml"
REVIEWERS = ("logic", "testing", "security", "architecture", "maintainability", "reliability")
CONFIDENCE_LEVELS = ("low", "medium", "high")
MAX_ALLOWED_FIX_ROUNDS = 2

DEFAULT_EXCLUDES = (
    ".reviewguard/*", ".git/*", ".venv/*", "venv/*", "node_modules/*", "dist/*", "build/*",
    "__pycache__/*", "*/__pycache__/*", "*.lock", "package-lock.json", "*.min.js", "*.map",
    "*.png", "*.jpg", "*.jpeg", "*.gif", "*.ico", "*.pdf", "*.zip", "*.whl",
)


@dataclass(frozen=True)
class ConsensusRule:
    """How many reviewers, and which ones, must support a finding of one category."""

    min_reviewers: int = 1
    required_reviewers: tuple[str, ...] = ()
    confirmers: tuple[str, ...] = ()


DEFAULT_RULES = {
    "logic": ConsensusRule(2, (), ("testing", "reliability")),
    "testing": ConsensusRule(2, (), ("logic", "maintainability")),
    "security": ConsensusRule(1, ("security",)),
    "architecture": ConsensusRule(2, ("architecture", "maintainability")),
    "maintainability": ConsensusRule(2, (), ("architecture", "logic")),
    "reliability": ConsensusRule(1, ("reliability",)),
}


@dataclass(frozen=True)
class Config:
    """Effective ReviewGuard settings for one project."""

    reviewers: tuple[str, ...] = REVIEWERS
    max_fix_rounds: int = MAX_ALLOWED_FIX_ROUNDS
    min_confidence: str = "medium"
    line_tolerance: int = 3
    exclude: tuple[str, ...] = DEFAULT_EXCLUDES
    max_file_bytes: int = 200_000
    doccheck: bool = True
    test_doc_markers: tuple[str, ...] = ("goal", "expect", "fail")
    tradeoff_categories: tuple[str, ...] = ("architecture", "maintainability")
    test_command: str | None = None
    test_timeout: int = 900
    rules: dict[str, ConsensusRule] = field(default_factory=lambda: dict(DEFAULT_RULES))


def parse_reviewer_list(value: str | list[str]) -> tuple[str, ...]:
    """Normalise a reviewer list (comma string or list) and reject unknown names."""
    names = value.split(",") if isinstance(value, str) else value
    cleaned = tuple(dict.fromkeys(n.strip().lower() for n in names if n.strip()))
    unknown = [n for n in cleaned if n not in REVIEWERS]
    if unknown:
        raise ValueError(f"Unknown reviewer(s): {', '.join(unknown)}. Known: {', '.join(REVIEWERS)}")
    if not cleaned:
        raise ValueError("At least one reviewer must be enabled.")
    return cleaned


def _parse_rules(raw: dict) -> dict[str, ConsensusRule]:
    """Merge `[consensus.<category>]` tables over the default rules."""
    rules = dict(DEFAULT_RULES)
    for category, table in raw.items():
        if category not in REVIEWERS:
            raise ValueError(f"Unknown consensus category: {category}")
        base = rules[category]
        rules[category] = ConsensusRule(
            min_reviewers=int(table.get("min_reviewers", base.min_reviewers)),
            required_reviewers=tuple(table.get("required_reviewers", base.required_reviewers)),
            confirmers=tuple(table.get("confirmers", base.confirmers)),
        )
    return rules


def load_config(root: Path) -> Config:
    """Load `.reviewguard.toml` from the project root, falling back to defaults."""
    path = root / CONFIG_FILENAME
    if not path.is_file():
        return Config()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    tests = data.get("tests", {})
    config = Config(
        reviewers=parse_reviewer_list(data.get("reviewers", list(REVIEWERS))),
        max_fix_rounds=int(data.get("max_fix_rounds", MAX_ALLOWED_FIX_ROUNDS)),
        min_confidence=str(data.get("min_confidence", "medium")).lower(),
        line_tolerance=int(data.get("line_tolerance", 3)),
        exclude=DEFAULT_EXCLUDES + tuple(data.get("exclude", [])),
        max_file_bytes=int(data.get("max_file_bytes", 200_000)),
        doccheck=bool(data.get("doccheck", True)),
        test_doc_markers=tuple(data.get("test_doc_markers", ("goal", "expect", "fail"))),
        tradeoff_categories=tuple(data.get("tradeoff_categories", ("architecture", "maintainability"))),
        test_command=tests.get("command"),
        test_timeout=int(tests.get("timeout", 900)),
        rules=_parse_rules(data.get("consensus", {})),
    )
    validate_config(config)
    return config


def validate_config(config: Config) -> None:
    """Raise ValueError when settings are out of their allowed range."""
    if not 0 <= config.max_fix_rounds <= MAX_ALLOWED_FIX_ROUNDS:
        raise ValueError(f"max_fix_rounds must be between 0 and {MAX_ALLOWED_FIX_ROUNDS}.")
    if config.min_confidence not in CONFIDENCE_LEVELS:
        raise ValueError(f"min_confidence must be one of {CONFIDENCE_LEVELS}.")


def with_reviewers(config: Config, reviewers: str | None) -> Config:
    """Return a copy of the config with the reviewer selection overridden."""
    if not reviewers:
        return config
    return replace(config, reviewers=parse_reviewer_list(reviewers))
