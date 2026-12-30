from __future__ import annotations

import pytest

import txtflow_cli.profiles as _profiles_module

ORIGINAL_KEYCHAIN_AVAILABLE = _profiles_module.keychain_available
ORIGINAL_KEYCHAIN_GET = _profiles_module.keychain_get
ORIGINAL_KEYCHAIN_SET = _profiles_module.keychain_set
ORIGINAL_KEYCHAIN_DELETE = _profiles_module.keychain_delete


@pytest.fixture(autouse=True)
def _clean_txtflow_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep real TXTFLOW_* variables from the host out of every test."""

    monkeypatch.delenv("TXTFLOW_BASE_URL", raising=False)
    monkeypatch.delenv("TXTFLOW_API_KEY", raising=False)
    monkeypatch.delenv("TXTFLOW_READ_ONLY", raising=False)
    monkeypatch.delenv("TXTFLOW_ALLOW_INSECURE_HTTP", raising=False)


@pytest.fixture(autouse=True)
def _isolate_txtflow_config(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Never read or write the real user profile, config dir, or OS keychain in tests."""

    import txtflow_cli.profiles as profiles

    monkeypatch.setenv("TXTFLOW_CONFIG_DIR", str(tmp_path / "txtflow-config"))
    monkeypatch.setattr(profiles, "keychain_available", lambda: False)
    monkeypatch.setattr(profiles, "keychain_get", lambda: None)

    def forbid_set(_value: str) -> None:
        raise AssertionError("keychain_set called while keychain is disabled in tests")

    monkeypatch.setattr(profiles, "keychain_set", forbid_set)
    monkeypatch.setattr(profiles, "keychain_delete", lambda: None)
