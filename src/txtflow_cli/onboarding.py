"""First-party TxtFlow CLI onboarding client (/api/cli/v1).

Used only by ``txtflow connect`` and ``txtflow disconnect``. Runtime sends,
status checks, and MCP tools still use the public API key client.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import httpx

from .client import _extract_api_error, _safe_json, _sanitize_text
from .config import DEFAULT_TIMEOUT_SECONDS, TxtFlowConfig
from .errors import (
    ApiError,
    ConfigError,
    NetworkError,
    RequestTimeoutError,
    ResponseError,
)

CLI_API_PREFIX = "/api/cli/v1"
UNSUPPORTED_SERVER_MESSAGE = (
    "This TxtFlow server does not support CLI onboarding (/api/cli/v1). "
    "Upgrade the server or set TXTFLOW_BASE_URL and TXTFLOW_API_KEY manually."
)
CONNECT_FAILURE_MESSAGE = (
    "Could not connect to TxtFlow. No usable response was received. "
    "Check the server URL and network access."
)

_ONBOARDING_FALLBACK_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "validation_error",
    429: "too_many_requests",
}
_ONBOARDING_FALLBACK_MESSAGES = {
    400: "TxtFlow rejected the CLI onboarding request (HTTP 400).",
    401: "TxtFlow CLI login or authentication failed (HTTP 401). Check your email and password.",
    403: "This TxtFlow account is not allowed to perform that onboarding action (HTTP 403).",
    404: "TxtFlow onboarding endpoint or resource was not found (HTTP 404).",
    409: "The onboarding request conflicts with the current TxtFlow state (HTTP 409).",
    422: "TxtFlow could not validate the onboarding request (HTTP 422).",
    429: "TxtFlow rate-limited this onboarding request (HTTP 429).",
}
_GENERIC_ONBOARDING_MESSAGES = frozenset(
    {
        "bad request",
        "unauthorized",
        "forbidden",
        "not found",
        "conflict",
        "too many requests",
        "error",
        "server error",
        "internal server error",
    }
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_onboarding_retry_after(response: httpx.Response) -> float | None:
    """Parse Retry-After for onboarding calls without the send-delay clamp."""

    raw_header = response.headers.get("Retry-After")
    if raw_header is None:
        return None
    raw = raw_header.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except (ValueError, OverflowError):
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        try:
            seconds = (when - _utc_now()).total_seconds()
        except (OverflowError, ValueError):
            return None
    if not math.isfinite(seconds):
        return None
    return max(seconds, 0.0)


def _extract_onboarding_error(
    response: httpx.Response,
    *,
    redact: Sequence[str] = (),
) -> tuple[str, str]:
    data = _safe_json(response)
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        sanitized = _sanitize_text(error["message"], redact=redact)
        normalized = sanitized.rstrip(".!? ").casefold()
        if sanitized and normalized not in _GENERIC_ONBOARDING_MESSAGES:
            return _extract_api_error(response, redact=redact)
    status_code = response.status_code
    code = _ONBOARDING_FALLBACK_CODES.get(
        status_code, "server_error" if status_code >= 500 else "http_error"
    )
    message = _ONBOARDING_FALLBACK_MESSAGES.get(status_code)
    if message is None:
        if 500 <= status_code <= 599:
            message = f"TxtFlow onboarding server error (HTTP {status_code})."
        else:
            message = f"TxtFlow CLI onboarding returned HTTP {status_code}."
    return code, message


def validate_onboarding_server_url(value: str) -> str:
    """Validate a server URL for connect/disconnect (HTTPS except loopback)."""

    if not isinstance(value, str) or not value.strip():
        raise ConfigError("A TxtFlow server URL is required, for example https://sms.example.com.")
    # Reuse the runtime URL validation with the insecure-HTTP override disabled:
    # onboarding ignores TXTFLOW_ALLOW_INSECURE_HTTP.
    config = TxtFlowConfig(
        base_url=value.strip(),
        api_key="placeholder-validation-only",
        allow_insecure_http=False,
    )
    return config.base_url


def _require_response_dict(data: Any, *, action: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ResponseError(f"TxtFlow returned an unexpected {action} response.")
    return data


def _require_response_list(data: Any, *, action: str) -> list[dict[str, Any]]:
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ResponseError(f"TxtFlow returned an unexpected {action} response.")
    return data


def _require_str(data: dict[str, Any], key: str, *, action: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ResponseError(f"TxtFlow returned an unexpected {action} response.")
    return value


class OnboardingClient:
    """Single-attempt HTTP client for the CLI onboarding API."""

    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._base_url = validate_onboarding_server_url(base_url)
        self._timeout = timeout
        self._http = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    def __enter__(self) -> OnboardingClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _headers(
        self,
        token: str | None = None,
        workspace_id: str | None = None,
        *,
        json_body: bool = False,
    ) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if workspace_id is not None:
            headers["X-Workspace-Id"] = workspace_id
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        action: str,
        token: str | None = None,
        workspace_id: str | None = None,
        json_body: dict[str, Any] | None = None,
        redact: Sequence[str] = (),
    ) -> httpx.Response:
        url = f"{self._base_url}{CLI_API_PREFIX}{path}"
        headers = self._headers(token, workspace_id, json_body=json_body is not None)
        try:
            return self._http.request(method, url, headers=headers, json=json_body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise NetworkError(CONNECT_FAILURE_MESSAGE) from exc
        except httpx.TimeoutException as exc:
            raise RequestTimeoutError(
                f"TxtFlow {action} timed out. No usable response was received.",
                attempts=1,
            ) from exc
        except httpx.DecodingError as exc:
            raise ResponseError(f"TxtFlow returned an unreadable {action} response.") from exc
        except httpx.RequestError as exc:
            raise NetworkError(
                f"The connection to TxtFlow was interrupted during {action}. "
                "No usable response was received."
            ) from exc

    @staticmethod
    def _decode_json(response: httpx.Response, *, action: str) -> Any:
        try:
            return response.json()
        except (ValueError, httpx.DecodingError, httpx.RequestError) as exc:
            raise ResponseError(
                f"TxtFlow returned an unreadable {action} response (HTTP {response.status_code})."
            ) from exc

    @staticmethod
    def _raise_for_error(
        response: httpx.Response,
        *,
        action: str,
        redact: Sequence[str] = (),
    ) -> None:
        code, message = _extract_onboarding_error(response, redact=redact)
        retry_after = _parse_onboarding_retry_after(response)
        if retry_after is not None and response.status_code == 429:
            wait_seconds = max(1, int(math.ceil(retry_after)))
            message = f"{message} Try again after {wait_seconds} seconds."
        raise ApiError(
            message,
            status_code=response.status_code,
            code=code,
            retry_after=retry_after,
        )

    def login(self, email: str, password: str, client_name: str) -> dict[str, Any]:
        response = self._request(
            "POST",
            "/login",
            action="login",
            json_body={
                "email": email,
                "password": password,
                "clientName": client_name,
            },
            redact=(password,),
        )
        if response.status_code == 404:
            raise ConfigError(UNSUPPORTED_SERVER_MESSAGE)
        if response.status_code != 200:
            self._raise_for_error(response, action="login", redact=(password,))
        data = _require_response_dict(self._decode_json(response, action="login"), action="login")
        token = _require_str(data, "token", action="login")
        user = data.get("user")
        if (
            not token.startswith("tf_cli_")
            or data.get("tokenType") != "Bearer"
            or not isinstance(data.get("expiresAt"), str)
            or not isinstance(data.get("expiresInSeconds"), int)
            or isinstance(data.get("expiresInSeconds"), bool)
            or not isinstance(user, dict)
        ):
            raise ResponseError("TxtFlow returned an unexpected login response.")
        return data

    def logout(self, token: str) -> None:
        response = self._request(
            "POST",
            "/logout",
            action="logout",
            token=token,
            redact=(token,),
        )
        if response.status_code == 204:
            return
        self._raise_for_error(response, action="logout", redact=(token,))

    def list_workspaces(self, token: str) -> list[dict[str, Any]]:
        response = self._request(
            "GET",
            "/workspaces",
            action="list workspaces",
            token=token,
            redact=(token,),
        )
        if response.status_code != 200:
            self._raise_for_error(response, action="list workspaces", redact=(token,))
        items = _require_response_list(
            self._decode_json(response, action="list workspaces"),
            action="workspaces",
        )
        for item in items:
            for key in ("id", "name", "role", "isPersonal"):
                if key not in item:
                    raise ResponseError("TxtFlow returned an unexpected workspaces response.")
        return items

    def list_api_keys(self, token: str, workspace_id: str) -> list[dict[str, Any]]:
        response = self._request(
            "GET",
            "/api-keys",
            action="list API keys",
            token=token,
            workspace_id=workspace_id,
            redact=(token,),
        )
        if response.status_code != 200:
            self._raise_for_error(response, action="list API keys", redact=(token,))
        items = _require_response_list(
            self._decode_json(response, action="list API keys"),
            action="API keys",
        )
        return items

    def create_api_key(
        self,
        token: str,
        workspace_id: str,
        name: str,
        scopes: Sequence[str],
    ) -> dict[str, Any]:
        response = self._request(
            "POST",
            "/api-keys",
            action="API key creation",
            token=token,
            workspace_id=workspace_id,
            json_body={"name": name, "scopes": list(scopes)},
            redact=(token,),
        )
        if response.status_code != 201:
            self._raise_for_error(response, action="API key creation", redact=(token,))
        data = _require_response_dict(
            self._decode_json(response, action="API key creation"),
            action="API key creation",
        )
        if (
            not isinstance(data.get("id"), str)
            or not data["id"]
            or not isinstance(data.get("key"), str)
            or not data["key"]
            or not isinstance(data.get("scopes"), list)
            or not isinstance(data.get("createdAt"), str)
        ):
            raise ResponseError(
                "TxtFlow returned an unexpected API key response. The key may have been "
                "created; check TxtFlow before retrying."
            )
        return data

    def delete_api_key(self, token: str, workspace_id: str, key_id: str) -> None:
        response = self._request(
            "DELETE",
            f"/api-keys/{quote(key_id, safe='')}",
            action="API key revocation",
            token=token,
            workspace_id=workspace_id,
            redact=(token,),
        )
        if response.status_code == 204:
            return
        self._raise_for_error(response, action="API key revocation", redact=(token,))

    def list_devices(self, token: str, workspace_id: str) -> list[dict[str, Any]]:
        response = self._request(
            "GET",
            "/devices",
            action="list devices",
            token=token,
            workspace_id=workspace_id,
            redact=(token,),
        )
        if response.status_code != 200:
            self._raise_for_error(response, action="list devices", redact=(token,))
        return _require_response_list(
            self._decode_json(response, action="list devices"),
            action="devices",
        )

    def create_pairing_code(
        self,
        token: str,
        workspace_id: str,
        device_name: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if device_name is not None:
            payload["deviceName"] = device_name
        response = self._request(
            "POST",
            "/pairing-codes",
            action="pairing code creation",
            token=token,
            workspace_id=workspace_id,
            json_body=payload,
            redact=(token,),
        )
        if response.status_code != 201:
            self._raise_for_error(response, action="pairing code creation", redact=(token,))
        data = _require_response_dict(
            self._decode_json(response, action="pairing code creation"),
            action="pairing code creation",
        )
        if (
            not isinstance(data.get("id"), str)
            or not isinstance(data.get("code"), str)
            or not isinstance(data.get("qrPayload"), str)
            or not isinstance(data.get("expiresAt"), str)
            or not isinstance(data.get("expiresInSeconds"), int)
            or isinstance(data.get("expiresInSeconds"), bool)
        ):
            raise ResponseError("TxtFlow returned an unexpected pairing code response.")
        return data

    def get_pairing_status(self, token: str, workspace_id: str, pairing_id: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/pairing-codes/{quote(pairing_id, safe='')}",
            action="pairing status check",
            token=token,
            workspace_id=workspace_id,
            redact=(token,),
        )
        if response.status_code != 200:
            self._raise_for_error(response, action="pairing status check", redact=(token,))
        data = _require_response_dict(
            self._decode_json(response, action="pairing status check"),
            action="pairing status",
        )
        self._validate_pairing_status(data, action="pairing status")
        return data

    def cancel_pairing_code(self, token: str, workspace_id: str, pairing_id: str) -> dict[str, Any]:
        response = self._request(
            "DELETE",
            f"/pairing-codes/{quote(pairing_id, safe='')}",
            action="pairing code cancellation",
            token=token,
            workspace_id=workspace_id,
            redact=(token,),
        )
        if response.status_code != 200:
            self._raise_for_error(response, action="pairing code cancellation", redact=(token,))
        data = _require_response_dict(
            self._decode_json(response, action="pairing code cancellation"),
            action="pairing code cancellation",
        )
        self._validate_pairing_status(data, action="pairing code cancellation")
        return data

    @staticmethod
    def _validate_pairing_status(data: dict[str, Any], *, action: str) -> None:
        if (
            not isinstance(data.get("id"), str)
            or data.get("status") not in {"pending", "paired", "expired"}
            or not isinstance(data.get("expiresAt"), str)
        ):
            raise ResponseError(f"TxtFlow returned an unexpected {action} response.")
        device = data.get("device")
        if device is not None and not isinstance(device, dict):
            raise ResponseError(f"TxtFlow returned an unexpected {action} response.")

    def delete_device(self, token: str, workspace_id: str, device_id: str) -> None:
        response = self._request(
            "DELETE",
            f"/devices/{quote(device_id, safe='')}",
            action="device removal",
            token=token,
            workspace_id=workspace_id,
            redact=(token,),
        )
        if response.status_code == 204:
            return
        self._raise_for_error(response, action="device removal", redact=(token,))
