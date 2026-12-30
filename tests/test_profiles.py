from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

import txtflow_cli.profiles as profiles
from tests.conftest import (
    ORIGINAL_KEYCHAIN_AVAILABLE,
    ORIGINAL_KEYCHAIN_DELETE,
    ORIGINAL_KEYCHAIN_GET,
    ORIGINAL_KEYCHAIN_SET,
)
from tests.support import API_KEY, BASE_URL, BODY, DEVICE_ID, MESSAGE_ID, PHONE, make_message
from txtflow_cli.client import TxtFlowClient, doctor_from_env
from txtflow_cli.config import TxtFlowConfig, load_config
from txtflow_cli.errors import ConfigError
from txtflow_cli.profiles import connection_lock

OTHER_BASE_URL = "https://other.txtflow.test"
OTHER_API_KEY = "tf_live_other_secret_key_1234567890"


def save_test_profile(
    *,
    scopes: tuple[str, ...] = ("messages:read",),
    secret: str = API_KEY,
    env: dict[str, str] | None = None,
    device: dict[str, str] | None = None,
) -> profiles.SavedProfile:
    if device is None:
        device = {"id": DEVICE_ID, "name": "Pixel 8", "pairedAt": "2026-12-30T00:00:00Z"}
    return profiles.save_profile(
        server_url=BASE_URL,
        workspace={
            "id": "11111111-1111-4111-8111-111111111111",
            "name": "Personal",
            "role": "owner",
        },
        api_key={
            "id": "22222222-2222-4222-8222-222222222222",
            "name": "txtflow-cli/test/20261230T000000Z/abcdef",
            "prefix": secret[:12],
            "lastFour": secret[-4:],
            "scopes": list(scopes),
        },
        device=device,
        created_at="2026-12-30T00:00:00Z",
        secret=secret,
        env=env,
    )


def install_fake_keychain(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    store: dict[str, str] = {}
    monkeypatch.setattr(profiles, "keychain_available", lambda: True)
    monkeypatch.setattr(profiles, "keychain_get", lambda: store.get(profiles.KEYRING_ACCOUNT))
    monkeypatch.setattr(
        profiles,
        "keychain_set",
        lambda value: store.__setitem__(profiles.KEYRING_ACCOUNT, value),
    )
    monkeypatch.setattr(
        profiles, "keychain_delete", lambda: store.pop(profiles.KEYRING_ACCOUNT, None)
    )
    return store


class TestProfileStorage:
    def test_keychain_success_stores_secret_only_in_keychain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = install_fake_keychain(monkeypatch)
        saved = save_test_profile(scopes=("messages:read", "messages:write"))

        assert saved.api_key.secret_backend == "keychain"
        assert store == {profiles.KEYRING_ACCOUNT: API_KEY}
        config_file = profiles.config_path()
        assert config_file.exists()
        assert not profiles.credentials_path().exists()
        text = config_file.read_text(encoding="utf-8")
        assert API_KEY not in text
        data = json.loads(text)
        assert data["version"] == 1
        assert data["profile"] == "default"
        assert data["serverUrl"] == BASE_URL
        assert data["workspace"]["role"] == "owner"
        assert data["apiKey"]["secretBackend"] == "keychain"
        assert data["apiKey"]["lastFour"] == API_KEY[-4:]
        assert data["device"]["id"] == DEVICE_ID
        assert "key" not in data["apiKey"]

        loaded = profiles.load_profile()
        assert loaded is not None
        assert loaded.secret == API_KEY
        assert loaded.server_url == BASE_URL
        assert loaded.read_only is False
        assert loaded.workspace.name == "Personal"
        assert loaded.device is not None and loaded.device.id == DEVICE_ID
        assert API_KEY not in repr(loaded)
        if os.name == "posix":
            assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
            assert stat.S_IMODE(profiles.config_dir().stat().st_mode) == 0o700

    def test_missing_backend_falls_back_to_0600_credentials_file(self) -> None:
        saved = save_test_profile(scopes=("messages:read",))
        assert saved.api_key.secret_backend == "file"
        config_text = profiles.config_path().read_text(encoding="utf-8")
        credentials_text = profiles.credentials_path().read_text(encoding="utf-8")
        assert API_KEY not in config_text
        assert json.loads(config_text)["apiKey"]["secretBackend"] == "file"
        assert json.loads(credentials_text) == {"version": 1, "apiKey": API_KEY}
        if os.name == "posix":
            assert stat.S_IMODE(profiles.credentials_path().stat().st_mode) == 0o600
            assert stat.S_IMODE(profiles.config_path().stat().st_mode) == 0o600
        loaded = profiles.load_profile()
        assert loaded is not None and loaded.secret == API_KEY and loaded.read_only is True

    def test_keychain_metadata_with_unavailable_backend_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = install_fake_keychain(monkeypatch)
        save_test_profile()
        monkeypatch.setattr(profiles, "keychain_available", lambda: False)
        with pytest.raises(ConfigError, match="keychain backend is unavailable"):
            profiles.load_profile()
        assert profiles.load_profile_metadata() is not None
        assert store[profiles.KEYRING_ACCOUNT] == API_KEY

        monkeypatch.setattr(profiles, "keychain_available", lambda: True)
        monkeypatch.setattr(profiles, "keychain_get", lambda: None)
        with pytest.raises(ConfigError, match="not found in the OS keychain"):
            profiles.load_profile()

    def test_group_or_world_readable_credentials_are_refused(self) -> None:
        save_test_profile()
        credentials = profiles.credentials_path()
        os.chmod(credentials, 0o644)
        with pytest.raises(ConfigError, match="accessible by other users"):
            profiles.load_profile()
        os.chmod(credentials, 0o600)
        assert profiles.load_profile() is not None

    def test_symlinks_are_refused_for_config_secret_and_directory(self, tmp_path: Path) -> None:
        target = tmp_path / "target.json"
        target.write_text('{"version":1}', encoding="utf-8")
        env = {"TXTFLOW_CONFIG_DIR": str(tmp_path / "cfg")}
        profiles.config_path(env).parent.mkdir(mode=0o700)
        profiles.config_path(env).symlink_to(target)
        with pytest.raises(ConfigError, match="symbolic link"):
            profiles.load_profile_metadata(env)

        profiles.config_path(env).unlink()
        profiles.credentials_path(env).symlink_to(target)
        with pytest.raises(ConfigError, match="symbolic link"):
            profiles._read_json_file(profiles.credentials_path(env), secret=True, required=True)

        linked_dir = tmp_path / "linked-config"
        real_dir = tmp_path / "real-config"
        real_dir.mkdir(mode=0o700)
        linked_dir.symlink_to(real_dir, target_is_directory=True)
        with pytest.raises(ConfigError, match="symbolic link"):
            save_test_profile(env={"TXTFLOW_CONFIG_DIR": str(linked_dir)})
        with pytest.raises(ConfigError, match="symbolic link"):
            profiles.load_profile_metadata({"TXTFLOW_CONFIG_DIR": str(linked_dir)})

    def test_atomic_write_leaves_no_temp_files_and_rolls_back_on_config_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = {"count": 0}
        real_replace = os.replace

        def fail_second_replace(src: str, dst: str) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("simulated failure")
            real_replace(src, dst)

        monkeypatch.setattr(profiles.os, "replace", fail_second_replace)
        with pytest.raises(ConfigError, match="Could not write"):
            save_test_profile(scopes=("messages:read", "messages:write"))
        monkeypatch.setattr(profiles.os, "replace", real_replace)
        directory = profiles.config_dir()
        assert not profiles.config_path().exists()
        assert not profiles.credentials_path().exists()
        assert profiles.load_profile() is None
        assert not any(item.name.endswith(".tmp") for item in directory.iterdir())

        save_test_profile(scopes=("messages:read", "messages:write"))
        names = sorted(item.name for item in directory.iterdir())
        assert names == ["config.json", "credentials.json"]
        assert not any(name.endswith(".tmp") for name in names)
        loaded = profiles.load_profile()
        assert loaded is not None
        assert loaded.api_key.scopes == ("messages:read", "messages:write")

    def test_pending_journal_round_trip_and_clear(self) -> None:
        pending = {
            "version": 1,
            "serverUrl": BASE_URL,
            "workspace": {"id": "ws-1", "name": "Personal", "role": "owner"},
            "scopes": ["messages:read"],
            "createdAt": "2026-12-30T00:00:00Z",
            "device": None,
        }
        assert profiles.read_pending() is None
        assert profiles.pending_exists() is False
        profiles.write_pending(pending)
        assert profiles.pending_exists() is True
        assert profiles.read_pending() == pending
        if os.name == "posix":
            assert stat.S_IMODE(profiles.pending_path().stat().st_mode) == 0o600
        profiles.clear_pending()
        assert profiles.read_pending() is None
        assert profiles.pending_exists() is False

        profiles.pending_path().write_text("not json", encoding="utf-8")
        with pytest.raises(ConfigError, match="not valid JSON"):
            profiles.read_pending()

    def test_remove_local_profile_deletes_metadata_secret_pending_and_keychain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = install_fake_keychain(monkeypatch)
        save_test_profile()
        profiles.write_pending(
            {
                "version": 1,
                "serverUrl": BASE_URL,
                "workspace": {"id": "ws-1", "name": "Personal", "role": "owner"},
            }
        )
        profiles.remove_local_profile()
        assert not profiles.config_path().exists()
        assert not profiles.credentials_path().exists()
        assert not profiles.pending_path().exists()
        assert store == {}


class TestKeychainAndRemovalSafety:
    def test_null_keyring_backend_falls_back_to_credentials_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import keyring.core

        monkeypatch.setattr(profiles, "keychain_available", ORIGINAL_KEYCHAIN_AVAILABLE)
        monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
        monkeypatch.setattr(keyring.core, "_keyring_backend", None)
        assert profiles.keychain_available() is False
        saved = save_test_profile()
        assert saved.api_key.secret_backend == "file"
        assert profiles.credentials_path().exists()
        loaded = profiles.load_profile()
        assert loaded is not None and loaded.secret == API_KEY

    def test_keychain_roundtrip_mismatch_falls_back_to_credentials_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = {"value": None}
        monkeypatch.setattr(profiles, "keychain_available", lambda: True)
        monkeypatch.setattr(
            profiles, "keychain_set", lambda value: store.__setitem__("value", "wrong")
        )
        monkeypatch.setattr(profiles, "keychain_get", lambda: store["value"])
        monkeypatch.setattr(profiles, "keychain_delete", lambda: store.__setitem__("value", None))
        saved = save_test_profile()
        assert saved.api_key.secret_backend == "file"
        assert profiles.credentials_path().exists()
        assert store["value"] is None

    def test_keychain_delete_swallows_only_confirmed_password_delete_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import keyring
        from keyring.errors import PasswordDeleteError

        monkeypatch.setattr(profiles, "keychain_delete", ORIGINAL_KEYCHAIN_DELETE)
        monkeypatch.setattr(profiles, "keychain_get", ORIGINAL_KEYCHAIN_GET)
        calls: list[tuple[str, str]] = []

        def missing(service: str, account: str) -> None:
            calls.append((service, account))
            raise PasswordDeleteError("not found")

        monkeypatch.setattr(keyring, "delete_password", missing)
        monkeypatch.setattr(keyring, "get_password", lambda service, account: None)
        profiles.keychain_delete()
        assert calls == [(profiles.KEYRING_SERVICE, profiles.KEYRING_ACCOUNT)]

        monkeypatch.setattr(keyring, "get_password", lambda service, account: "still-there-secret")
        with pytest.raises(ConfigError, match="still contains"):
            profiles.keychain_delete()

        def locked(service: str, account: str) -> None:
            raise RuntimeError("keychain is locked")

        monkeypatch.setattr(keyring, "delete_password", locked)
        with pytest.raises(ConfigError, match="could not remove the saved API key"):
            profiles.keychain_delete()

    def test_keychain_delete_password_delete_error_with_locked_read_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import keyring
        from keyring.errors import PasswordDeleteError

        monkeypatch.setattr(profiles, "keychain_delete", ORIGINAL_KEYCHAIN_DELETE)
        monkeypatch.setattr(profiles, "keychain_get", ORIGINAL_KEYCHAIN_GET)

        def failing_delete(service: str, account: str) -> None:
            raise PasswordDeleteError("wrapped security failure")

        def locked_read(service: str, account: str) -> str:
            raise RuntimeError("keychain locked")

        monkeypatch.setattr(keyring, "delete_password", failing_delete)
        monkeypatch.setattr(keyring, "get_password", locked_read)
        with pytest.raises(ConfigError, match="could not confirm"):
            profiles.keychain_delete()

    def test_remove_local_profile_fails_closed_when_delete_leaves_keychain_secret(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import keyring
        from keyring.errors import PasswordDeleteError

        store: dict[tuple[str, str], str] = {}
        monkeypatch.setattr(profiles, "keychain_available", lambda: True)
        monkeypatch.setattr(profiles, "keychain_get", ORIGINAL_KEYCHAIN_GET)
        monkeypatch.setattr(profiles, "keychain_set", ORIGINAL_KEYCHAIN_SET)
        monkeypatch.setattr(profiles, "keychain_delete", ORIGINAL_KEYCHAIN_DELETE)
        monkeypatch.setattr(
            keyring,
            "set_password",
            lambda service, account, value: store.__setitem__((service, account), value),
        )
        monkeypatch.setattr(
            keyring,
            "get_password",
            lambda service, account: store.get((service, account)),
        )

        def failing_delete(service: str, account: str) -> None:
            raise PasswordDeleteError("Security API failure")

        monkeypatch.setattr(keyring, "delete_password", failing_delete)
        save_test_profile()
        profiles.write_pending(
            {
                "version": 1,
                "serverUrl": BASE_URL,
                "workspace": {"id": "ws-1", "name": "Personal", "role": "owner"},
            }
        )
        assert store[(profiles.KEYRING_SERVICE, profiles.KEYRING_ACCOUNT)] == API_KEY

        with pytest.raises(ConfigError, match="still contains"):
            profiles.remove_local_profile()
        assert profiles.profile_exists() is True
        assert profiles.pending_exists() is True
        assert profiles.config_path().exists()
        assert store[(profiles.KEYRING_SERVICE, profiles.KEYRING_ACCOUNT)] == API_KEY

        # Real not-found case: delete raises the same error, read confirms gone.
        monkeypatch.setattr(keyring, "get_password", lambda service, account: None)
        profiles.remove_local_profile()
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()

    def test_remove_local_profile_keychain_delete_failure_keeps_state_and_retries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = install_fake_keychain(monkeypatch)
        save_test_profile()
        profiles.write_pending(
            {
                "version": 1,
                "serverUrl": BASE_URL,
                "workspace": {"id": "ws-1", "name": "Personal", "role": "owner"},
            }
        )

        def locked_delete() -> None:
            raise ConfigError("The OS keychain could not remove the saved API key.")

        monkeypatch.setattr(profiles, "keychain_delete", locked_delete)
        with pytest.raises(ConfigError) as excinfo:
            profiles.remove_local_profile()
        message = str(excinfo.value)
        assert "Remaining local state" in message
        assert "config.json" in message
        assert "pending.json" in message
        assert "txtflow disconnect" in message
        assert profiles.profile_exists() is True
        assert profiles.pending_exists() is True
        assert profiles.config_path().exists()
        assert profiles.pending_path().exists()
        assert store[profiles.KEYRING_ACCOUNT] == API_KEY

        monkeypatch.setattr(
            profiles, "keychain_delete", lambda: store.pop(profiles.KEYRING_ACCOUNT, None)
        )
        profiles.remove_local_profile()
        assert not profiles.config_path().exists()
        assert not profiles.credentials_path().exists()
        assert not profiles.pending_path().exists()
        assert profiles.profile_exists() is False
        assert profiles.pending_exists() is False
        assert store == {}

    def test_remove_local_profile_unlink_failure_keeps_config_last_and_retries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        save_test_profile()
        profiles.write_pending(
            {
                "version": 1,
                "serverUrl": BASE_URL,
                "workspace": {"id": "ws-1", "name": "Personal", "role": "owner"},
            }
        )
        real_unlink = Path.unlink
        failed = {"done": False}

        def flaky_unlink(self: Path, *args: object, **kwargs: object) -> None:
            if self.name == "credentials.json" and not failed["done"]:
                failed["done"] = True
                raise OSError("simulated unlink failure")
            real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", flaky_unlink)
        with pytest.raises(ConfigError) as excinfo:
            profiles.remove_local_profile()
        message = str(excinfo.value)
        assert "credentials.json" in message
        assert "config.json" in message
        assert "txtflow disconnect" in message
        assert profiles.config_path().exists()
        assert profiles.credentials_path().exists()
        assert profiles.pending_path().exists()
        assert profiles.profile_exists() is True
        assert profiles.pending_exists() is True

        profiles.remove_local_profile()
        assert not profiles.config_path().exists()
        assert not profiles.credentials_path().exists()
        assert not profiles.pending_path().exists()

    def test_leftover_credentials_only_is_treated_as_profile_and_removed(self) -> None:
        profiles.config_dir().mkdir(mode=0o700, parents=True)
        profiles.credentials_path().write_text(
            json.dumps({"version": 1, "apiKey": API_KEY}), encoding="utf-8"
        )
        assert profiles.profile_exists() is True
        assert profiles.load_profile_metadata() is None
        profiles.remove_local_profile()
        assert not profiles.credentials_path().exists()
        assert profiles.profile_exists() is False

    def test_leftover_pending_only_is_recognized(self) -> None:
        profiles.config_dir().mkdir(mode=0o700, parents=True)
        profiles.pending_path().write_text("{}", encoding="utf-8")
        assert profiles.profile_exists() is False
        assert profiles.pending_exists() is True
        profiles.clear_pending()
        assert profiles.pending_exists() is False

    def test_remove_local_profile_does_not_follow_symlinked_config_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        target = tmp_path / "target"
        target.mkdir(mode=0o700)
        for name in ("config.json", "credentials.json", "pending.json"):
            (target / name).write_text('{"version":1}', encoding="utf-8")
        linked = tmp_path / "linked"
        linked.symlink_to(target, target_is_directory=True)
        env = {"TXTFLOW_CONFIG_DIR": str(linked)}
        called = {"delete": False}

        def fail_delete() -> None:
            called["delete"] = True
            raise AssertionError("keychain delete must not be called")

        monkeypatch.setattr(profiles, "keychain_delete", fail_delete)
        with pytest.raises(ConfigError, match="symbolic link"):
            profiles.remove_local_profile(env)
        with pytest.raises(ConfigError, match="symbolic link"):
            profiles.profile_exists(env)
        with pytest.raises(ConfigError, match="symbolic link"):
            profiles.pending_exists(env)
        assert called["delete"] is False
        for name in ("config.json", "credentials.json", "pending.json"):
            assert (target / name).exists()

    def test_connection_lock_is_exclusive_and_releases(self) -> None:
        with connection_lock():
            assert profiles.lock_path().exists()
            if os.name == "posix":
                assert stat.S_IMODE(profiles.lock_path().stat().st_mode) == 0o600
            with pytest.raises(ConfigError, match="already running"):
                with connection_lock():
                    pass
        # The CLI never deletes the lock file; release is kernel flock unlock only.
        assert profiles.lock_path().exists()
        with connection_lock():
            pass

    def test_connection_lock_ignores_old_content_and_never_preempts_live_holder(self) -> None:
        profiles.config_dir().mkdir(mode=0o700, parents=True)
        lock = profiles.lock_path()
        lock.write_text('{"pid":1,"token":"old stale content"}', encoding="utf-8")
        old = time.time() - 365 * 24 * 60 * 60
        os.utime(lock, (old, old))
        with connection_lock():
            # An hours-old mtime does not make a live holder preemptible.
            os.utime(lock, (old, old))
            with pytest.raises(ConfigError, match="already running"):
                with connection_lock():
                    pass
        with connection_lock():
            pass

    def test_connection_lock_race_on_old_file_admits_exactly_one(self) -> None:
        profiles.config_dir().mkdir(mode=0o700, parents=True)
        lock = profiles.lock_path()
        lock.write_text("old content", encoding="utf-8")
        old = time.time() - 24 * 60 * 60
        os.utime(lock, (old, old))
        barrier = threading.Barrier(2)
        acquired: list[str] = []
        errors: list[str] = []

        def worker() -> None:
            barrier.wait()
            try:
                with connection_lock():
                    acquired.append("holder")
                    time.sleep(0.2)
            except ConfigError as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(acquired) == 1
        assert len(errors) == 1
        assert "already running" in errors[0]

    def test_connection_lock_released_on_process_crash(self, tmp_path: Path) -> None:
        cfg = tmp_path / "crash-config"
        env = {**os.environ, "TXTFLOW_CONFIG_DIR": str(cfg)}
        script = (
            "import os\n"
            "from txtflow_cli.profiles import connection_lock\n"
            "cm = connection_lock()\n"
            "cm.__enter__()\n"
            "print('locked', flush=True)\n"
            "os._exit(9)\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 9
        assert "locked" in completed.stdout
        with connection_lock(env={"TXTFLOW_CONFIG_DIR": str(cfg)}):
            pass

    def test_connection_lock_refuses_symlinked_lock_file(self, tmp_path: Path) -> None:
        target = tmp_path / "target"
        target.write_text("sentinel", encoding="utf-8")
        env = {"TXTFLOW_CONFIG_DIR": str(tmp_path / "cfg")}
        profiles.config_dir(env).mkdir(mode=0o700)
        profiles.lock_path(env).symlink_to(target)
        with pytest.raises(ConfigError, match="symbolic link"):
            with connection_lock(env):
                pass
        assert target.read_text(encoding="utf-8") == "sentinel"

    @pytest.mark.parametrize(
        "backend",
        ["keyring.backends.fail.Keyring", "keyring.backends.null.Keyring"],
    )
    def test_unreadable_config_and_unavailable_keychain_removes_files_with_warning(
        self, monkeypatch: pytest.MonkeyPatch, backend: str
    ) -> None:
        import keyring.core

        monkeypatch.setattr(profiles, "keychain_available", ORIGINAL_KEYCHAIN_AVAILABLE)
        monkeypatch.setenv("PYTHON_KEYRING_BACKEND", backend)
        monkeypatch.setattr(keyring.core, "_keyring_backend", None)
        assert profiles.keychain_available() is False
        profiles.config_dir().mkdir(mode=0o700, parents=True)
        profiles.config_path().write_text("{not valid json", encoding="utf-8")
        profiles.credentials_path().write_text("{}", encoding="utf-8")
        profiles.pending_path().write_text("{}", encoding="utf-8")

        warnings = profiles.remove_local_profile()
        assert len(warnings) == 1
        assert "keychain" in warnings[0].lower()
        assert "manually" in warnings[0].lower()
        assert not profiles.config_path().exists()
        assert not profiles.credentials_path().exists()
        assert not profiles.pending_path().exists()

    @pytest.mark.parametrize(
        "backend",
        ["keyring.backends.fail.Keyring", "keyring.backends.null.Keyring"],
    )
    def test_keychain_metadata_with_unusable_backend_fails_closed_keeping_files(
        self, monkeypatch: pytest.MonkeyPatch, backend: str
    ) -> None:
        import keyring.core

        install_fake_keychain(monkeypatch)
        save_test_profile()
        profiles.write_pending(
            {
                "version": 1,
                "serverUrl": BASE_URL,
                "workspace": {"id": "ws-1", "name": "Personal", "role": "owner"},
            }
        )
        monkeypatch.setattr(profiles, "keychain_available", ORIGINAL_KEYCHAIN_AVAILABLE)
        monkeypatch.setenv("PYTHON_KEYRING_BACKEND", backend)
        monkeypatch.setattr(keyring.core, "_keyring_backend", None)
        assert profiles.keychain_available() is False

        with pytest.raises(ConfigError, match="keychain backend is unavailable") as excinfo:
            profiles.remove_local_profile()
        message = str(excinfo.value)
        assert "Remaining local state" in message
        assert "config.json" in message
        assert "pending.json" in message
        assert profiles.config_path().exists()
        assert profiles.pending_path().exists()

    def test_unreadable_config_with_locked_usable_keychain_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(profiles, "keychain_available", lambda: True)

        def locked() -> None:
            raise ConfigError("The OS keychain could not remove the saved API key.")

        monkeypatch.setattr(profiles, "keychain_delete", locked)
        profiles.config_dir().mkdir(mode=0o700, parents=True)
        profiles.config_path().write_text("{not valid json", encoding="utf-8")
        profiles.pending_path().write_text("{}", encoding="utf-8")

        with pytest.raises(ConfigError) as excinfo:
            profiles.remove_local_profile()
        message = str(excinfo.value)
        assert "Remaining local state" in message
        assert "config.json" in message
        assert profiles.config_path().exists()
        assert profiles.pending_path().exists()


class TestConfigResolution:
    def test_profile_used_only_when_both_env_variables_are_absent(self) -> None:
        save_test_profile(scopes=("messages:read",))
        config = load_config()
        assert config.source == "profile"
        assert config.base_url == BASE_URL
        assert config.api_key == API_KEY
        assert config.read_only is False
        assert config.read_only_scope is True

    def test_either_env_variable_requires_both_and_never_mixes_with_profile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        save_test_profile()

        monkeypatch.setenv("TXTFLOW_BASE_URL", OTHER_BASE_URL)
        with pytest.raises(ConfigError) as excinfo:
            load_config()
        assert "TXTFLOW_API_KEY" in str(excinfo.value)
        assert "TXTFLOW_BASE_URL" not in str(excinfo.value).split("Set ")[0]
        assert OTHER_API_KEY not in str(excinfo.value)

        monkeypatch.delenv("TXTFLOW_BASE_URL")
        monkeypatch.setenv("TXTFLOW_API_KEY", OTHER_API_KEY)
        with pytest.raises(ConfigError) as excinfo:
            load_config()
        assert "TXTFLOW_BASE_URL" in str(excinfo.value)
        assert API_KEY not in str(excinfo.value)

        monkeypatch.setenv("TXTFLOW_BASE_URL", OTHER_BASE_URL)
        config = load_config()
        assert config.source == "environment"
        assert config.base_url == OTHER_BASE_URL
        assert config.api_key == OTHER_API_KEY
        assert config.read_only_scope is False

    def test_present_but_empty_env_variables_are_rejected_not_profile_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        save_test_profile()
        monkeypatch.setenv("TXTFLOW_BASE_URL", "")
        monkeypatch.setenv("TXTFLOW_API_KEY", "")
        with pytest.raises(ConfigError) as excinfo:
            load_config()
        message = str(excinfo.value)
        assert "Missing required configuration" in message
        assert "TXTFLOW_BASE_URL" in message
        assert "TXTFLOW_API_KEY" in message

        monkeypatch.setenv("TXTFLOW_BASE_URL", OTHER_BASE_URL)
        monkeypatch.setenv("TXTFLOW_API_KEY", "   ")
        with pytest.raises(ConfigError) as excinfo:
            load_config()
        message = str(excinfo.value)
        assert "TXTFLOW_API_KEY" in message
        assert "TXTFLOW_BASE_URL" not in message

        monkeypatch.setenv("TXTFLOW_BASE_URL", "")
        monkeypatch.setenv("TXTFLOW_API_KEY", OTHER_API_KEY)
        with pytest.raises(ConfigError) as excinfo:
            load_config()
        message = str(excinfo.value)
        assert "TXTFLOW_BASE_URL" in message
        assert "TXTFLOW_API_KEY" not in message

    def test_explicit_env_mapping_never_reads_saved_profile(self) -> None:
        save_test_profile()
        with pytest.raises(ConfigError, match="Missing required configuration"):
            load_config({})

    def test_no_profile_and_no_env_mentions_connect(self) -> None:
        with pytest.raises(ConfigError) as excinfo:
            load_config()
        message = str(excinfo.value)
        assert "TXTFLOW_BASE_URL" in message
        assert "TXTFLOW_API_KEY" in message
        assert "txtflow connect" in message

    def test_read_only_scope_blocks_send_locally_before_http(self) -> None:
        save_test_profile(scopes=("messages:read",))
        config = load_config()
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            raise AssertionError("read-only profile must not make an HTTP request")

        with TxtFlowClient(config, transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ConfigError) as excinfo:
                client.send_message(PHONE, BODY, "idem-read-only-1")
        assert "read-only API key" in str(excinfo.value)
        assert "read-write" in str(excinfo.value)
        assert requests == []
        assert API_KEY not in str(excinfo.value)

    def test_read_write_profile_can_send_and_env_read_only_still_blocks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        save_test_profile(scopes=("messages:read", "messages:write"))
        config = load_config()
        assert config.source == "profile"
        assert config.read_only is False
        assert config.read_only_scope is False

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(201, json=make_message())

        with TxtFlowClient(config, transport=httpx.MockTransport(handler)) as client:
            result = client.send_message(PHONE, BODY, "idem-rw-1")
        assert result.message.id == MESSAGE_ID

        monkeypatch.setenv("TXTFLOW_READ_ONLY", "1")
        config_read_only = load_config()
        assert config_read_only.read_only is True
        with TxtFlowClient(config_read_only, transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ConfigError, match="TXTFLOW_READ_ONLY"):
                client.send_message(PHONE, BODY, "idem-rw-2")

    def test_doctor_reports_source_and_read_only_for_environment_and_profile(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/health":
                return httpx.Response(200, json={"status": "ok"})
            return httpx.Response(
                404, json={"error": {"code": "not_found", "message": "Message not found."}}
            )

        save_test_profile(scopes=("messages:read",))
        profile_report = doctor_from_env(transport=httpx.MockTransport(handler))
        assert profile_report["ok"] is True
        assert profile_report["source"] == "profile"
        assert profile_report["readOnly"] is True
        assert API_KEY not in json.dumps(profile_report)

        env_report = doctor_from_env(
            env={"TXTFLOW_BASE_URL": BASE_URL, "TXTFLOW_API_KEY": API_KEY},
            transport=httpx.MockTransport(handler),
        )
        assert env_report["source"] == "environment"
        assert env_report["readOnly"] is False

        missing = doctor_from_env(env={})
        assert missing["source"] is None
        assert missing["readOnly"] is False

        config_error = doctor_from_env(
            env={
                "TXTFLOW_BASE_URL": BASE_URL,
                "TXTFLOW_API_KEY": "",
                "TXTFLOW_READ_ONLY": "1",
            }
        )
        assert config_error["ok"] is False
        assert config_error["source"] is None
        assert config_error["readOnly"] is True
        assert config_error["config"]["ok"] is False

    def test_direct_config_defaults_source_and_validates_new_flags(self) -> None:
        config = TxtFlowConfig(base_url=BASE_URL, api_key=API_KEY)
        assert config.source == "environment"
        assert config.read_only_scope is False
        with pytest.raises(ConfigError, match="source"):
            TxtFlowConfig(base_url=BASE_URL, api_key=API_KEY, source="somewhere")
        with pytest.raises(ConfigError, match="read_only_scope"):
            TxtFlowConfig(base_url=BASE_URL, api_key=API_KEY, read_only_scope="yes")  # type: ignore[arg-type]
