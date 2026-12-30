"""Local connection profile, secret storage, and pending-journal helpers.

Only non-secret profile metadata lives in ``config.json``. The raw API key is
stored in the OS keychain when available, otherwise in a ``0600`` credentials
file. All writes are atomic and refuse to follow symbolic links.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import secrets
import stat
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import platformdirs

from .errors import ConfigError

PROFILE_VERSION = 1
DEFAULT_PROFILE_NAME = "default"
KEYRING_SERVICE = "txtflow-cli"
KEYRING_ACCOUNT = "default"
SECRET_BACKEND_KEYCHAIN = "keychain"
SECRET_BACKEND_FILE = "file"
SECRET_BACKENDS = frozenset({SECRET_BACKEND_KEYCHAIN, SECRET_BACKEND_FILE})
KNOWN_SCOPES = ("messages:read", "messages:write")
ENV_CONFIG_DIR = "TXTFLOW_CONFIG_DIR"
MAX_JSON_FILE_BYTES = 65536

CONFIG_FILENAME = "config.json"
CREDENTIALS_FILENAME = "credentials.json"
PENDING_FILENAME = "pending.json"
LOCK_FILENAME = "connect.lock"
_LOCK_BUSY_MESSAGE = (
    "Another TxtFlow connect or disconnect is already running "
    "(lock file: {path}). Wait for it to finish."
)


@dataclass(frozen=True)
class ProfileWorkspace:
    id: str
    name: str
    role: str


@dataclass(frozen=True)
class ProfileApiKey:
    id: str
    name: str
    prefix: str
    last_four: str
    scopes: tuple[str, ...]
    secret_backend: str

    @property
    def read_only(self) -> bool:
        return "messages:write" not in self.scopes


@dataclass(frozen=True)
class ProfileDevice:
    id: str
    name: str
    paired_at: str


@dataclass(frozen=True)
class SavedProfile:
    version: int
    profile: str
    server_url: str
    workspace: ProfileWorkspace
    api_key: ProfileApiKey
    device: ProfileDevice | None
    created_at: str
    secret: str = field(repr=False)

    @property
    def read_only(self) -> bool:
        return self.api_key.read_only

    def metadata(self) -> dict[str, Any]:
        """Return the non-secret JSON metadata written to config.json."""

        return {
            "version": self.version,
            "profile": self.profile,
            "serverUrl": self.server_url,
            "workspace": {
                "id": self.workspace.id,
                "name": self.workspace.name,
                "role": self.workspace.role,
            },
            "apiKey": {
                "id": self.api_key.id,
                "name": self.api_key.name,
                "prefix": self.api_key.prefix,
                "lastFour": self.api_key.last_four,
                "scopes": list(self.api_key.scopes),
                "secretBackend": self.api_key.secret_backend,
            },
            "device": (
                {
                    "id": self.device.id,
                    "name": self.device.name,
                    "pairedAt": self.device.paired_at,
                }
                if self.device is not None
                else None
            ),
            "createdAt": self.created_at,
        }


# ---------------------------------------------------------------------------
# OS keychain adapter (module-level so tests can replace it cleanly)


def keychain_available() -> bool:
    try:
        import keyring
        from keyring.backends import fail, null

        backend = keyring.get_keyring()
        unusable = (fail.Keyring, null.Keyring)
        if isinstance(backend, unusable):
            return False
        children = getattr(backend, "backends", None)
        if isinstance(children, (list, tuple)):
            return any(not isinstance(item, unusable) for item in children)
        return True
    except Exception:
        return False


def keychain_get() -> str | None:
    try:
        import keyring

        value = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except Exception as exc:
        raise ConfigError("The OS keychain could not be read.") from exc
    if not isinstance(value, str) or not value.strip():
        return None
    return value


def keychain_set(value: str) -> None:
    try:
        import keyring

        keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, value)
    except Exception as exc:
        raise ConfigError("The OS keychain could not store the API key.") from exc


def keychain_delete() -> None:
    try:
        import keyring
    except Exception as exc:
        raise ConfigError(
            "The OS keychain could not be accessed to remove the saved API key."
        ) from exc
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        return
    except Exception as exc:
        try:
            from keyring.errors import PasswordDeleteError
        except Exception:
            PasswordDeleteError = ()  # type: ignore[assignment,misc]
        if not isinstance(exc, PasswordDeleteError):
            raise ConfigError(
                "The OS keychain could not remove the saved API key. Unlock or repair the "
                "keychain and retry."
            ) from exc
    # The macOS backend wraps every Security API delete failure as
    # PasswordDeleteError, including locked/failed deletes. Confirm the entry is
    # actually gone before treating a missing-entry error as success.
    try:
        remaining = keychain_get()
    except ConfigError as exc:
        raise ConfigError(
            "The OS keychain could not confirm the saved API key was removed. Unlock or "
            "repair the keychain and retry."
        ) from exc
    if remaining is not None:
        raise ConfigError(
            "The OS keychain still contains the saved API key after a delete attempt. "
            "Unlock or repair the keychain and retry."
        )


# ---------------------------------------------------------------------------
# Paths and secure file helpers


def config_dir(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    override = (source.get(ENV_CONFIG_DIR) or "").strip()
    if override:
        return Path(override).expanduser()
    return Path(platformdirs.user_config_dir("txtflow-cli", appauthor=False))


def config_path(env: Mapping[str, str] | None = None) -> Path:
    return config_dir(env) / CONFIG_FILENAME


def credentials_path(env: Mapping[str, str] | None = None) -> Path:
    return config_dir(env) / CREDENTIALS_FILENAME


def pending_path(env: Mapping[str, str] | None = None) -> Path:
    return config_dir(env) / PENDING_FILENAME


def lock_path(env: Mapping[str, str] | None = None) -> Path:
    return config_dir(env) / LOCK_FILENAME


def _path_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _assert_config_dir_safe(directory: Path) -> None:
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ConfigError("Could not inspect the TxtFlow config directory.") from exc
    if stat.S_ISLNK(info.st_mode):
        raise ConfigError("TXTFLOW_CONFIG_DIR must not be a symbolic link.")
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigError("TXTFLOW_CONFIG_DIR is not a directory.")


def profile_exists(env: Mapping[str, str] | None = None) -> bool:
    directory = config_dir(env)
    _assert_config_dir_safe(directory)
    return _path_present(directory / CONFIG_FILENAME) or _path_present(
        directory / CREDENTIALS_FILENAME
    )


def pending_exists(env: Mapping[str, str] | None = None) -> bool:
    directory = config_dir(env)
    _assert_config_dir_safe(directory)
    return _path_present(directory / PENDING_FILENAME)


def _ensure_dir(directory: Path) -> None:
    _assert_config_dir_safe(directory)
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except ConfigError:
        raise
    except OSError as exc:
        raise ConfigError("Could not create the TxtFlow config directory.") from exc
    _assert_config_dir_safe(directory)
    if os.name == "posix":
        try:
            os.chmod(directory, 0o700)
        except OSError as exc:
            raise ConfigError("Could not secure the TxtFlow config directory.") from exc


def _fsync_directory(directory: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, data: dict[str, Any], *, secret: bool) -> None:
    directory = path.parent
    _ensure_dir(directory)
    if path.is_symlink():
        raise ConfigError(f"Refusing to write through a symbolic link: {path.name}.")
    try:
        payload = (
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError("Could not encode TxtFlow configuration.") from exc

    tmp_path = directory / f".{path.name}.{secrets.token_hex(6)}.tmp"
    fd: int | None = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(tmp_path, flags, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        _fsync_directory(directory)
    except OSError as exc:
        hint = "secret " if secret else ""
        raise ConfigError(f"Could not write TxtFlow {hint}file {path.name}.") from exc
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        try:
            if tmp_path.exists() or tmp_path.is_symlink():
                tmp_path.unlink()
        except OSError:
            pass


def _read_json_file(path: Path, *, secret: bool, required: bool) -> dict[str, Any] | None:
    _assert_config_dir_safe(path.parent)
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if required:
            raise ConfigError("Saved TxtFlow credentials file is missing.") from None
        return None
    except OSError as exc:
        if path.is_symlink():
            raise ConfigError(f"Refusing to read symbolic link: {path.name}.") from exc
        raise ConfigError(f"Could not read TxtFlow file {path.name}.") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"TxtFlow file {path.name} is not a regular file.")
        if secret and os.name == "posix" and (st.st_mode & 0o077):
            raise ConfigError(
                f"TxtFlow credentials file {path.name} is accessible by other users. "
                "Fix permissions with chmod 600 and try again."
            )
        if st.st_size > MAX_JSON_FILE_BYTES:
            raise ConfigError(f"TxtFlow file {path.name} is too large.")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            raw = handle.read(MAX_JSON_FILE_BYTES + 1)
    except UnicodeDecodeError as exc:
        raise ConfigError(f"TxtFlow file {path.name} is not valid UTF-8.") from exc
    except OSError as exc:
        raise ConfigError(f"Could not read TxtFlow file {path.name}.") from exc
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)

    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ConfigError(f"TxtFlow file {path.name} is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"TxtFlow file {path.name} has an unexpected format.")
    return data


def _unlink_if_exists(path: Path) -> None:
    _assert_config_dir_safe(path.parent)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ConfigError(f"Could not remove TxtFlow file {path.name}.") from exc


def _remaining_local_artifacts(directory: Path, *, include_pending: bool) -> list[str]:
    names = [CONFIG_FILENAME, CREDENTIALS_FILENAME]
    if include_pending:
        names.append(PENDING_FILENAME)
    remaining: list[str] = []
    for name in names:
        try:
            directory.joinpath(name).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            remaining.append(name)
        else:
            remaining.append(name)
    return remaining


def _removal_error(message: str, directory: Path, *, include_pending: bool) -> ConfigError:
    remaining = _remaining_local_artifacts(directory, include_pending=include_pending)
    if remaining:
        tail = (
            " Remaining local state: "
            + ", ".join(remaining)
            + ". Fix the issue and rerun `txtflow disconnect` to retry cleanup."
        )
    else:
        tail = " No local files remain."
    return ConfigError(f"{message}{tail}")


# ---------------------------------------------------------------------------
# Validation


def _require_string(
    obj: Mapping[str, Any],
    key: str,
    *,
    label: str,
    max_length: int = 2048,
) -> str:
    value = obj.get(key)
    if not isinstance(value, str):
        raise ConfigError(f"Saved TxtFlow {label} is invalid: {key}.")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_length:
        raise ConfigError(f"Saved TxtFlow {label} is invalid: {key}.")
    return cleaned


def _parse_workspace(value: Any) -> ProfileWorkspace:
    if not isinstance(value, Mapping):
        raise ConfigError("Saved TxtFlow profile workspace is invalid.")
    return ProfileWorkspace(
        id=_require_string(value, "id", label="profile workspace", max_length=64),
        name=_require_string(value, "name", label="profile workspace", max_length=120),
        role=_require_string(value, "role", label="profile workspace", max_length=32),
    )


def _parse_device(value: Any) -> ProfileDevice | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ConfigError("Saved TxtFlow profile device is invalid.")
    return ProfileDevice(
        id=_require_string(value, "id", label="profile device", max_length=64),
        name=_require_string(value, "name", label="profile device", max_length=120),
        paired_at=_require_string(value, "pairedAt", label="profile device", max_length=64),
    )


def _parse_api_key_metadata(value: Any) -> ProfileApiKey:
    if not isinstance(value, Mapping):
        raise ConfigError("Saved TxtFlow profile API key metadata is invalid.")
    scopes_raw = value.get("scopes")
    if (
        not isinstance(scopes_raw, list)
        or not scopes_raw
        or any(not isinstance(scope, str) or scope not in KNOWN_SCOPES for scope in scopes_raw)
        or len(set(scopes_raw)) != len(scopes_raw)
    ):
        raise ConfigError("Saved TxtFlow profile API key scopes are invalid.")
    backend = value.get("secretBackend")
    if backend not in SECRET_BACKENDS:
        raise ConfigError("Saved TxtFlow profile secret backend is invalid.")
    return ProfileApiKey(
        id=_require_string(value, "id", label="profile API key", max_length=64),
        name=_require_string(value, "name", label="profile API key", max_length=120),
        prefix=_require_string(value, "prefix", label="profile API key", max_length=32),
        last_four=_require_string(value, "lastFour", label="profile API key", max_length=8),
        scopes=tuple(scope for scope in KNOWN_SCOPES if scope in scopes_raw),
        secret_backend=backend,
    )


def _parse_metadata(data: Mapping[str, Any]) -> dict[str, Any]:
    if data.get("version") != PROFILE_VERSION:
        raise ConfigError("Saved TxtFlow profile uses an unsupported format version.")
    if data.get("profile") != DEFAULT_PROFILE_NAME:
        raise ConfigError("Saved TxtFlow profile name is unsupported.")
    workspace = _parse_workspace(data.get("workspace"))
    api_key = _parse_api_key_metadata(data.get("apiKey"))
    device = _parse_device(data.get("device"))
    return {
        "version": PROFILE_VERSION,
        "profile": DEFAULT_PROFILE_NAME,
        "server_url": _require_string(data, "serverUrl", label="profile", max_length=2048),
        "workspace": workspace,
        "api_key": api_key,
        "device": device,
        "created_at": _require_string(data, "createdAt", label="profile", max_length=64),
    }


def _validate_secret(value: Any) -> str:
    if not isinstance(value, str):
        raise ConfigError("Saved TxtFlow credentials are invalid.")
    secret = value.strip()
    if not secret or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in secret):
        raise ConfigError("Saved TxtFlow credentials are invalid.")
    return secret


# ---------------------------------------------------------------------------
# Public profile operations


def load_profile_metadata(env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """Read non-secret profile metadata without touching the keychain."""

    data = _read_json_file(config_path(env), secret=False, required=False)
    if data is None:
        return None
    return _parse_metadata(data)


def load_profile(env: Mapping[str, str] | None = None) -> SavedProfile | None:
    metadata = load_profile_metadata(env)
    if metadata is None:
        return None
    api_key: ProfileApiKey = metadata["api_key"]
    if api_key.secret_backend == SECRET_BACKEND_KEYCHAIN:
        if not keychain_available():
            raise ConfigError(
                "Saved TxtFlow profile stores its API key in the OS keychain, but the keychain "
                "backend is unavailable. Use TXTFLOW_API_KEY or reconnect after fixing the "
                "keychain."
            )
        secret = keychain_get()
        if secret is None:
            raise ConfigError(
                "Saved TxtFlow profile API key was not found in the OS keychain. "
                "Use TXTFLOW_API_KEY or reconnect."
            )
        secret = _validate_secret(secret)
    else:
        credentials = _read_json_file(credentials_path(env), secret=True, required=True)
        assert credentials is not None
        if credentials.get("version") != PROFILE_VERSION:
            raise ConfigError("Saved TxtFlow credentials use an unsupported format version.")
        secret = _validate_secret(credentials.get("apiKey"))
    return SavedProfile(secret=secret, **metadata)


def save_profile(
    *,
    server_url: str,
    workspace: Mapping[str, Any],
    api_key: Mapping[str, Any],
    device: Mapping[str, Any] | None,
    created_at: str,
    secret: str,
    env: Mapping[str, str] | None = None,
) -> SavedProfile:
    """Store a profile atomically, preferring the OS keychain over a 0600 file."""

    cleaned_secret = _validate_secret(secret)
    ws = ProfileWorkspace(
        id=_require_string(workspace, "id", label="workspace", max_length=64),
        name=_require_string(workspace, "name", label="workspace", max_length=120),
        role=_require_string(workspace, "role", label="workspace", max_length=32),
    )
    key_meta = _parse_api_key_metadata({**api_key, "secretBackend": SECRET_BACKEND_FILE})
    dev = _parse_device(device)
    backend = SECRET_BACKEND_FILE
    wrote_file = False
    wrote_keychain = False
    if keychain_available():
        try:
            keychain_set(cleaned_secret)
            if keychain_get() != cleaned_secret:
                raise ConfigError("The OS keychain did not store the API key.")
            backend = SECRET_BACKEND_KEYCHAIN
            wrote_keychain = True
        except Exception:
            if keychain_available():
                with contextlib.suppress(ConfigError):
                    keychain_delete()
            backend = SECRET_BACKEND_FILE
    try:
        if backend == SECRET_BACKEND_FILE:
            _atomic_write_json(
                credentials_path(env),
                {"version": PROFILE_VERSION, "apiKey": cleaned_secret},
                secret=True,
            )
            wrote_file = True
        profile = SavedProfile(
            version=PROFILE_VERSION,
            profile=DEFAULT_PROFILE_NAME,
            server_url=server_url,
            workspace=ws,
            api_key=ProfileApiKey(
                id=key_meta.id,
                name=key_meta.name,
                prefix=key_meta.prefix,
                last_four=key_meta.last_four,
                scopes=key_meta.scopes,
                secret_backend=backend,
            ),
            device=dev,
            created_at=created_at,
            secret=cleaned_secret,
        )
        _atomic_write_json(config_path(env), profile.metadata(), secret=False)
    except Exception:
        if wrote_file:
            with contextlib.suppress(ConfigError):
                _unlink_if_exists(credentials_path(env))
        if wrote_keychain:
            with contextlib.suppress(ConfigError):
                keychain_delete()
        raise

    if backend == SECRET_BACKEND_KEYCHAIN:
        with contextlib.suppress(ConfigError):
            _unlink_if_exists(credentials_path(env))
    elif keychain_available():
        # No profile existed before connect; remove a stale entry from an
        # earlier local-only deletion or a failed keychain write.
        with contextlib.suppress(ConfigError):
            keychain_delete()
    return profile


def remove_local_profile(
    env: Mapping[str, str] | None = None,
    *,
    include_pending: bool = True,
) -> list[str]:
    """Delete local secret, pending journal, then metadata last (retry-safe).

    Returns safe warnings when a keychain entry could not be checked because no
    usable keychain backend exists and metadata was unreadable.
    """

    directory = config_dir(env)
    _assert_config_dir_safe(directory)
    config_file = directory / CONFIG_FILENAME
    credentials = directory / CREDENTIALS_FILENAME
    pending = directory / PENDING_FILENAME
    config_present = _path_present(config_file)
    credentials_present = _path_present(credentials)
    warnings: list[str] = []

    metadata: dict[str, Any] | None = None
    try:
        metadata = load_profile_metadata(env)
    except ConfigError:
        metadata = None

    keychain_used = (
        metadata is not None and metadata["api_key"].secret_backend == SECRET_BACKEND_KEYCHAIN
    )
    unreadable_config = config_present and metadata is None
    try_keychain = False
    if keychain_used:
        if not keychain_available():
            raise _removal_error(
                "Saved TxtFlow profile stores its API key in the OS keychain, but the "
                "keychain backend is unavailable. Unlock or repair the keychain and retry.",
                directory,
                include_pending=include_pending,
            )
        try_keychain = True
    elif unreadable_config:
        if keychain_available():
            try_keychain = True
        else:
            warnings.append(
                "The OS keychain is unavailable, so any saved keychain entry could not be "
                "checked or removed. Delete the 'txtflow-cli' / 'default' entry manually in "
                "your system keychain (Keychain Access on macOS) if one exists."
            )
    if try_keychain:
        try:
            keychain_delete()
        except ConfigError as exc:
            raise _removal_error(str(exc), directory, include_pending=include_pending) from exc

    # Remove secret material first, then pending state, then config.json last.
    if credentials_present:
        try:
            _unlink_if_exists(credentials)
        except ConfigError as exc:
            raise _removal_error(str(exc), directory, include_pending=include_pending) from exc
    if include_pending and _path_present(pending):
        try:
            _unlink_if_exists(pending)
        except ConfigError as exc:
            raise _removal_error(str(exc), directory, include_pending=include_pending) from exc
    if config_present and not _path_present(pending):
        try:
            _unlink_if_exists(config_file)
        except ConfigError as exc:
            raise _removal_error(str(exc), directory, include_pending=include_pending) from exc
    return warnings


# ---------------------------------------------------------------------------
# Pending journal (non-secret)


def write_pending(data: Mapping[str, Any], env: Mapping[str, str] | None = None) -> None:
    _atomic_write_json(pending_path(env), dict(data), secret=False)


def read_pending(env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    data = _read_json_file(pending_path(env), secret=False, required=False)
    if data is None:
        return None
    if data.get("version") != PROFILE_VERSION:
        raise ConfigError("Saved pending TxtFlow connection uses an unsupported format version.")
    _require_string(data, "serverUrl", label="pending connection", max_length=2048)
    _parse_workspace(data.get("workspace"))
    return data


def clear_pending(env: Mapping[str, str] | None = None) -> None:
    _unlink_if_exists(pending_path(env))


# ---------------------------------------------------------------------------
# Exclusive connect/disconnect lock (OS advisory locking)


def _acquire_os_lock(fd: int, lock: Path) -> None:
    if os.name == "posix":
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConfigError(_LOCK_BUSY_MESSAGE.format(path=lock)) from None
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise ConfigError(_LOCK_BUSY_MESSAGE.format(path=lock)) from None
            raise ConfigError("Could not lock the TxtFlow connection lock.") from exc
        return

    import msvcrt

    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        raise ConfigError(_LOCK_BUSY_MESSAGE.format(path=lock)) from exc


def _release_os_lock(fd: int) -> None:
    if os.name == "posix":
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def connection_lock(env: Mapping[str, str] | None = None) -> Iterator[None]:
    """Serialize connect/disconnect with a kernel-held OS file lock.

    POSIX uses ``fcntl.flock`` and Windows uses ``msvcrt.locking``. The kernel
    releases the lock automatically when the process exits or crashes, and the
    lock file's age/content is never used to steal an active lock.
    """

    directory = config_dir(env)
    _ensure_dir(directory)
    _assert_config_dir_safe(directory)
    lock = directory / LOCK_FILENAME
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lock, flags, 0o600)
    except OSError as exc:
        if lock.is_symlink():
            raise ConfigError("The TxtFlow connection lock must not be a symbolic link.") from exc
        raise ConfigError("Could not open the TxtFlow connection lock.") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError("The TxtFlow connection lock is not a regular file.")
        if os.name == "posix":
            try:
                os.fchmod(fd, 0o600)
            except OSError as exc:
                raise ConfigError("Could not secure the TxtFlow connection lock.") from exc
        try:
            _acquire_os_lock(fd, lock)
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        if os.name == "posix":
            # Diagnostic content only; locking is enforced by the kernel, never by this text.
            with contextlib.suppress(OSError):
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(
                    fd,
                    json.dumps(
                        {"pid": os.getpid(), "acquiredAt": time.time()},
                        sort_keys=True,
                    ).encode("utf-8")
                    + b"\n",
                )
        try:
            yield
        finally:
            _release_os_lock(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
