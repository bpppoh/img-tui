from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_xdg_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep all unit and PTY tests isolated from the user's real ~/.config/img-tui/config.json."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".xdg_config"))
