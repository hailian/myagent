"""Shared test fixtures: fully offline settings rooted in a temp dir."""

from __future__ import annotations

from pathlib import Path

import pytest

from myagent.config import Settings


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Offline settings (demo model, hash embeddings) with a temp database."""
    for var in ("MYAGENT_LLM__API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ZHIPUAI_API_KEY", "GLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    cfg = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        _env_file=None,
    )
    cfg.ensure_dirs()
    return cfg
