from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clean_txtflow_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep real TXTFLOW_* variables from the host out of every test."""

    monkeypatch.delenv("TXTFLOW_BASE_URL", raising=False)
    monkeypatch.delenv("TXTFLOW_API_KEY", raising=False)
