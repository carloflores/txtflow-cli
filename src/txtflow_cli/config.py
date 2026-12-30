"""Environment configuration for the TxtFlow client."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .errors import ConfigError

ENV_BASE_URL = "TXTFLOW_BASE_URL"
ENV_API_KEY = "TXTFLOW_API_KEY"
DEFAULT_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class TxtFlowConfig:
    """Validated client configuration.

    ``api_key`` is excluded from ``repr`` so it cannot leak through debug output
    or exception inspection.
    """

    base_url: str
    api_key: str = field(repr=False)
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        base_url = self.base_url.strip() if isinstance(self.base_url, str) else ""
        if not base_url:
            raise ConfigError(
                "TXTFLOW_BASE_URL is empty. Set it to your TxtFlow http:// or https:// URL."
            )
        if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in base_url):
            raise ConfigError("TXTFLOW_BASE_URL must not contain whitespace or control characters.")

        parts = urlsplit(base_url)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ConfigError("TXTFLOW_BASE_URL must be an http:// or https:// URL.")
        if parts.username is not None or parts.password is not None:
            raise ConfigError("TXTFLOW_BASE_URL must not include credentials.")
        if parts.query or parts.fragment:
            raise ConfigError("TXTFLOW_BASE_URL must not include a query string or fragment.")
        base_url = base_url.rstrip("/")

        api_key = self.api_key.strip() if isinstance(self.api_key, str) else ""
        if not api_key:
            raise ConfigError(
                "TXTFLOW_API_KEY is empty. Set it to the API key from your TxtFlow dashboard."
            )
        if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in api_key):
            raise ConfigError(
                "TXTFLOW_API_KEY must contain only printable ASCII characters without spaces."
            )

        timeout = self.timeout_seconds
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ConfigError("timeout_seconds must be greater than zero.")

        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "api_key", api_key)
        object.__setattr__(self, "timeout_seconds", float(timeout))


def load_config(env: Mapping[str, str] | None = None) -> TxtFlowConfig:
    """Load and validate ``TXTFLOW_BASE_URL`` and ``TXTFLOW_API_KEY``."""

    source = os.environ if env is None else env
    base_url = (source.get(ENV_BASE_URL) or "").strip()
    api_key = (source.get(ENV_API_KEY) or "").strip()

    missing = [
        name for name, value in ((ENV_BASE_URL, base_url), (ENV_API_KEY, api_key)) if not value
    ]
    if missing:
        names = " and ".join(missing)
        raise ConfigError(
            f"Missing required configuration: {names}. Set {names} in the environment "
            "(see .env.example)."
        )

    return TxtFlowConfig(base_url=base_url, api_key=api_key)
