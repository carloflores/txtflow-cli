"""Environment configuration for the TxtFlow client."""

from __future__ import annotations

import ipaddress
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from .errors import ConfigError
from .profiles import load_profile

ENV_BASE_URL = "TXTFLOW_BASE_URL"
ENV_API_KEY = "TXTFLOW_API_KEY"
ENV_READ_ONLY = "TXTFLOW_READ_ONLY"
ENV_ALLOW_INSECURE_HTTP = "TXTFLOW_ALLOW_INSECURE_HTTP"
DEFAULT_TIMEOUT_SECONDS = 15.0
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"", "0", "false", "no", "off"})
_HOSTNAME_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def parse_read_only(value: object) -> bool:
    """Parse ``TXTFLOW_READ_ONLY``: truthy values disable real sends."""

    if value is None:
        return False
    if not isinstance(value, str):
        raise ConfigError(
            "TXTFLOW_READ_ONLY must be one of 1, true, yes, on, 0, false, no, off, or empty."
        )
    flag = value.strip().lower()
    if flag in _TRUTHY:
        return True
    if flag in _FALSY:
        return False
    raise ConfigError(
        "TXTFLOW_READ_ONLY must be one of 1, true, yes, on, 0, false, no, off, or empty."
    )


def _validate_hostname(host: str) -> None:
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ConfigError(
                "TXTFLOW_BASE_URL must include a valid hostname or IP address."
            ) from exc
        return
    candidate = host[:-1] if host.endswith(".") else host
    if not candidate or len(candidate) > 253:
        raise ConfigError("TXTFLOW_BASE_URL must include a valid hostname or IP address.")
    if any(not _HOSTNAME_LABEL.match(label) for label in candidate.split(".")):
        raise ConfigError("TXTFLOW_BASE_URL must include a valid hostname or IP address.")


@dataclass(frozen=True)
class TxtFlowConfig:
    """Validated client configuration.

    ``api_key`` is excluded from ``repr`` so it cannot leak through debug output
    or exception inspection.
    """

    base_url: str
    api_key: str = field(repr=False)
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    read_only: bool = False
    allow_insecure_http: bool = False
    read_only_scope: bool = False
    source: str = "environment"

    def __post_init__(self) -> None:
        base_url = self.base_url.strip() if isinstance(self.base_url, str) else ""
        if not base_url:
            raise ConfigError(
                "TXTFLOW_BASE_URL is empty. Set it to your TxtFlow http:// or https:// URL."
            )
        if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in base_url):
            raise ConfigError("TXTFLOW_BASE_URL must not contain whitespace or control characters.")

        try:
            parts = urlsplit(base_url)
        except ValueError as exc:
            raise ConfigError(
                "TXTFLOW_BASE_URL is not a valid URL. Check the scheme, host, IPv6 brackets, "
                "and port."
            ) from exc
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ConfigError("TXTFLOW_BASE_URL must be an http:// or https:// URL.")
        if parts.username is not None or parts.password is not None:
            raise ConfigError("TXTFLOW_BASE_URL must not include credentials.")
        if "?" in base_url or "#" in base_url:
            raise ConfigError("TXTFLOW_BASE_URL must not include a query string or fragment.")
        try:
            host = parts.hostname
            port = parts.port
        except ValueError as exc:
            raise ConfigError(
                "TXTFLOW_BASE_URL has an invalid port or host. Check that the port is a "
                "number from 1 to 65535 and IPv6 addresses use brackets."
            ) from exc
        if not host:
            raise ConfigError("TXTFLOW_BASE_URL must include a valid hostname or IP address.")
        _validate_hostname(host)
        if port is not None and not (1 <= port <= 65535):
            raise ConfigError("TXTFLOW_BASE_URL port must be between 1 and 65535.")
        base_url = base_url.rstrip("/")
        try:
            httpx.URL(base_url)
        except (httpx.InvalidURL, ValueError, TypeError) as exc:
            raise ConfigError("TXTFLOW_BASE_URL is not a valid URL.") from exc

        if not isinstance(self.allow_insecure_http, bool):
            raise ConfigError("allow_insecure_http must be true or false.")
        if (
            parts.scheme == "http"
            and host.lower() not in LOOPBACK_HOSTS
            and not self.allow_insecure_http
        ):
            raise ConfigError(
                "TXTFLOW_BASE_URL uses plain http:// for a non-loopback host. Use https://, "
                "or set TXTFLOW_ALLOW_INSECURE_HTTP=1 only for trusted local development."
            )

        api_key = self.api_key.strip() if isinstance(self.api_key, str) else ""
        if not api_key:
            raise ConfigError(
                "TXTFLOW_API_KEY is empty. Set it to the API key from `txtflow connect` or "
                "your TxtFlow dashboard."
            )
        if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in api_key):
            raise ConfigError(
                "TXTFLOW_API_KEY must contain only printable ASCII characters without spaces."
            )

        timeout = self.timeout_seconds
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ConfigError("timeout_seconds must be a finite number greater than zero.")
        try:
            timeout_value = float(timeout)
        except (OverflowError, ValueError, TypeError) as exc:
            raise ConfigError("timeout_seconds must be a finite number greater than zero.") from exc
        if not math.isfinite(timeout_value) or timeout_value <= 0:
            raise ConfigError("timeout_seconds must be a finite number greater than zero.")

        if not isinstance(self.read_only, bool):
            raise ConfigError("read_only must be true or false.")
        if not isinstance(self.read_only_scope, bool):
            raise ConfigError("read_only_scope must be true or false.")
        if self.source not in {"environment", "profile"}:
            raise ConfigError("source must be 'environment' or 'profile'.")

        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "api_key", api_key)
        object.__setattr__(self, "timeout_seconds", timeout_value)


def load_config(env: Mapping[str, str] | None = None) -> TxtFlowConfig:
    """Load runtime configuration from the environment or the saved profile.

    If either ``TXTFLOW_BASE_URL`` or ``TXTFLOW_API_KEY`` is present in the
    environment (even if set to an empty string), both must be non-empty and
    the environment is used exclusively. When neither variable is present in
    the real process environment, the saved profile is loaded instead. Passing
    an explicit ``env`` mapping keeps the original env-only behavior for tests
    and callers that do not want disk/keychain access.
    """

    runtime = env is None
    source = os.environ if runtime else env
    raw_base_url = source.get(ENV_BASE_URL)
    raw_api_key = source.get(ENV_API_KEY)
    base_url = raw_base_url.strip() if isinstance(raw_base_url, str) else ""
    api_key = raw_api_key.strip() if isinstance(raw_api_key, str) else ""
    read_only = parse_read_only(source.get(ENV_READ_ONLY))
    allow_insecure_http = (source.get(ENV_ALLOW_INSECURE_HTTP) or "").strip() == "1"

    env_present = ENV_BASE_URL in source or ENV_API_KEY in source
    if (not runtime) or env_present:
        missing = [
            name for name, value in ((ENV_BASE_URL, base_url), (ENV_API_KEY, api_key)) if not value
        ]
        if missing:
            names = " and ".join(missing)
            noun = "values" if len(missing) > 1 else "a non-empty value"
            raise ConfigError(
                f"Missing required configuration: {names}. Set {names} to {noun} in the "
                "environment (see .env.example)."
            )
        return TxtFlowConfig(
            base_url=base_url,
            api_key=api_key,
            read_only=read_only,
            allow_insecure_http=allow_insecure_http,
            source="environment",
        )

    profile = load_profile(source)
    if profile is None:
        raise ConfigError(
            "Missing required configuration: TXTFLOW_BASE_URL and TXTFLOW_API_KEY. "
            "Set both in the environment (see .env.example) or run `txtflow connect`."
        )
    return TxtFlowConfig(
        base_url=profile.server_url,
        api_key=profile.secret,
        read_only=read_only,
        allow_insecure_http=allow_insecure_http,
        read_only_scope=profile.read_only,
        source="profile",
    )
