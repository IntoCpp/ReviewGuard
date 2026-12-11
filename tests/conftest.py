"""Pytest fixtures shared by the ReviewGuard test suite."""

from __future__ import annotations

import pytest
from helpers import CHANGED_CALC, make_repo


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Pushed project whose working tree adds an undocumented, buggy `average` to src/calc.py."""
    root = make_repo(tmp_path)
    (root / "src" / "calc.py").write_text(CHANGED_CALC, encoding="utf-8")
    monkeypatch.chdir(root)
    return root
