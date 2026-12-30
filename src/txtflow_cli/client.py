"""HTTP client for the TxtFlow send-and-status public API.

Only three endpoints are ever used:

* ``POST /v1/messages`` (single sends; bounded retries reuse the same key)
* ``GET /v1/messages/{id}`` (status reads; single attempt)
* ``GET /api/health`` (public, no-auth doctor check)
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .config import TxtFlowConfig, load_config
from .errors import (
    ApiError,
    ConfigError,
    NetworkError,
    RequestTimeoutError,
    ResponseError,
    RetryExhaustedError,
)
from .models import TERMINAL_STATUSES, Message, SendResult, WaitResult
from .validation import (
    build_send_request,
    validate_message_id,
    validate_positive_seconds,
)

PROBE_MESSAGE_ID = "00000000-0000-0000-0000-000000000000"
SEND_MAX_ATTEMPTS = 3
BASE_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0
MAX_RETRY_AFTER_SECONDS = 30.0
MAX_ERROR_MESSAGE_CHARS = 300

_STATUS_FALLBACK_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "validation_error",
    429: "too_many_requests",
}
_STATUS_FALLBACK_MESSAGES = {
    400: "TxtFlow rejected the request (HTTP 400).",
    401: "TxtFlow rejected the API key (HTTP 401). Check TXTFLOW_API_KEY.",
    403: "The API key lacks the required scope (HTTP 403).",
    404: "Message not found in this workspace (HTTP 404).",
    409: "The request conflicts with the message state (HTTP 409).",
    422: "TxtFlow could not validate the request (HTTP 422).",
    429: "TxtFlow rate limit exceeded (HTTP 429).",
}


def _sanitize_text(
    text: str,
    *,
    redact: Sequence[str] = (),
    limit: int = MAX_ERROR_MESSAGE_CHARS,
) -> str:
    """Flatten, bound and redact untrusted server text before showing it."""

    cleaned = text
    for secret in redact:
        if secret:
            cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = "".join(" " if (ord(ch) < 0x20 or ord(ch) == 0x7F) else ch for ch in cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    for secret in redact:
        if secret:
            collapsed = re.sub(r"\s+", " ", secret).strip()
            if collapsed:
                cleaned = cleaned.replace(collapsed, "[redacted]")
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 3].rstrip() + "..."
    return cleaned


def _fallback_message(status_code: int) -> str:
    known = _STATUS_FALLBACK_MESSAGES.get(status_code)
    if known is not None:
        return known
    if 500 <= status_code <= 599:
        return f"TxtFlow server error (HTTP {status_code})."
    return f"TxtFlow returned HTTP {status_code}."


def _extract_api_error(
    response: httpx.Response,
    *,
    redact: Sequence[str] = (),
) -> tuple[str, str]:
    """Extract only the documented error code/message, never raw response text."""

    status_code = response.status_code
    fallback_code = _STATUS_FALLBACK_CODES.get(
        status_code, "server_error" if status_code >= 500 else "http_error"
    )
    code: str | None = None
    message: str | None = None

    try:
        data: Any = response.json()
    except ValueError:
        data = None

    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            raw_code = error.get("code")
            raw_message = error.get("message")
            if isinstance(raw_code, str):
                cleaned_code = re.sub(r"[^A-Za-z0-9_.-]", "", raw_code)[:64]
                if cleaned_code:
                    code = cleaned_code
            if isinstance(raw_message, str):
                message = _sanitize_text(raw_message, redact=redact) or None
        elif isinstance(data.get("detail"), list):
            parts: list[str] = []
            for item in data["detail"][:3]:
                if not isinstance(item, dict):
                    continue
                raw_msg = item.get("msg")
                if not isinstance(raw_msg, str):
                    continue
                loc = item.get("loc")
                where = ""
                if isinstance(loc, (list, tuple)):
                    where = ".".join(
                        str(part) for part in loc if isinstance(part, (str, int)) and part != "body"
                    )
                safe_msg = _sanitize_text(raw_msg, redact=redact, limit=120)
                if safe_msg:
                    parts.append(f"{where}: {safe_msg}" if where else safe_msg)
            if parts:
                message = _sanitize_text(
                    "Request validation failed: " + "; ".join(parts),
                    redact=redact,
                )

    if not message:
        message = _fallback_message(status_code)
    if not code:
        code = fallback_code
    return code, message


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Return a bounded Retry-After delay in seconds, or None when unusable."""

    raw_header = response.headers.get("Retry-After")
    if raw_header is None:
        return None
    raw = raw_header.strip()
    if not raw:
        return None

    try:
        seconds = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()

    if not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def _backoff_delay(failed_attempt: int) -> float:
    """Exponential backoff after ``failed_attempt`` (1-based): 1s, 2s, 4s..."""

    delay = BASE_BACKOFF_SECONDS * (2 ** max(failed_attempt - 1, 0))
    return min(MAX_BACKOFF_SECONDS, delay)


class TxtFlowClient:
    """Synchronous TxtFlow client with injectable transport, sleep and clock."""

    def __init__(
        self,
        config: TxtFlowConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        max_attempts: int = SEND_MAX_ATTEMPTS,
    ) -> None:
        if isinstance(max_attempts, bool) or max_attempts < 1:
            raise ValueError("max_attempts must be at least 1.")
        self._config = config
        self._timeout = config.timeout_seconds
        self._sleep = sleep
        self._clock = clock
        self._max_attempts = max_attempts
        self._http = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(self._timeout),
            follow_redirects=False,
        )

    @property
    def base_url(self) -> str:
        return self._config.base_url

    @property
    def timeout_seconds(self) -> float:
        return self._timeout

    def __enter__(self) -> TxtFlowClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _headers(
        self,
        *,
        auth: bool,
        json_body: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self._config.api_key}"
        if json_body:
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _parse_message(self, response: httpx.Response) -> Message:
        try:
            data: Any = response.json()
        except ValueError as exc:
            raise ResponseError(
                f"TxtFlow returned a response that was not valid JSON "
                f"(HTTP {response.status_code})."
            ) from exc
        return Message.from_api(data)

    def send_message(
        self,
        to: str,
        body: str,
        idempotency_key: str,
        device_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendResult:
        """Send one SMS. Bounded retries reuse the same idempotency key."""

        request = build_send_request(
            to,
            body,
            idempotency_key,
            device_id=device_id,
            metadata=metadata,
        )
        redact = [self._config.api_key, request.body]
        url = f"{self._config.base_url}/v1/messages"
        headers = self._headers(
            auth=True,
            json_body=True,
            idempotency_key=request.idempotency_key,
        )
        payload = request.payload()

        for attempt in range(1, self._max_attempts + 1):
            try:
                response = self._http.post(url, headers=headers, json=payload)
            except httpx.TimeoutException as exc:
                if attempt < self._max_attempts:
                    self._sleep(_backoff_delay(attempt))
                    continue
                raise RequestTimeoutError(
                    f"TxtFlow request timed out after {attempt} attempt(s) of "
                    f"{self._timeout:g}s. No response was received, so the message may or "
                    "may not have been accepted. Retry with the same idempotency key to "
                    "check safely; do not switch to a new key.",
                    attempts=attempt,
                ) from exc
            except httpx.TransportError as exc:
                raise NetworkError(
                    "Could not connect to TxtFlow. Check TXTFLOW_BASE_URL and network access."
                ) from exc

            status_code = response.status_code
            if status_code in (200, 201):
                return SendResult(
                    message=self._parse_message(response),
                    replayed=status_code == 200,
                )

            if status_code == 429 or 500 <= status_code <= 599:
                code, message = _extract_api_error(response, redact=redact)
                retry_after = _parse_retry_after(response)
                if attempt < self._max_attempts:
                    delay = retry_after if retry_after is not None else _backoff_delay(attempt)
                    self._sleep(delay)
                    continue
                raise RetryExhaustedError(
                    f"{message} Gave up after {attempt} attempts (HTTP {status_code}).",
                    status_code=status_code,
                    code=code,
                    attempts=attempt,
                    retry_after=retry_after,
                )

            code, message = _extract_api_error(response, redact=redact)
            raise ApiError(
                message,
                status_code=status_code,
                code=code,
                retry_after=_parse_retry_after(response),
            )

        raise AssertionError("unreachable")  # pragma: no cover

    def get_message(self, message_id: str) -> Message:
        """Read one message's current status. Read-only, single attempt."""

        canonical_id = validate_message_id(message_id)
        url = f"{self._config.base_url}/v1/messages/{canonical_id}"
        try:
            response = self._http.get(url, headers=self._headers(auth=True))
        except httpx.TimeoutException as exc:
            raise RequestTimeoutError(
                f"TxtFlow status request timed out after {self._timeout:g}s.",
                attempts=1,
            ) from exc
        except httpx.TransportError as exc:
            raise NetworkError(
                "Could not connect to TxtFlow. Check TXTFLOW_BASE_URL and network access."
            ) from exc

        if response.status_code == 200:
            return self._parse_message(response)
        code, message = _extract_api_error(response, redact=[self._config.api_key])
        raise ApiError(
            message,
            status_code=response.status_code,
            code=code,
            retry_after=_parse_retry_after(response),
        )

    def wait_for_message(
        self,
        message_id: str,
        timeout_seconds: float = 120.0,
        interval_seconds: float = 5.0,
        *,
        sleep: Callable[[float], None] | None = None,
    ) -> WaitResult:
        """Poll until delivered or failed, or until the timeout expires.

        ``sent`` is not terminal: it only means Android handed the SMS to the
        radio. On timeout the last known message is returned with
        ``timed_out=True``.
        """

        canonical_id = validate_message_id(message_id)
        timeout = validate_positive_seconds(timeout_seconds, name="timeout_seconds")
        interval = validate_positive_seconds(interval_seconds, name="interval_seconds")
        sleeper = self._sleep if sleep is None else sleep

        deadline = self._clock() + timeout
        message = self.get_message(canonical_id)
        while True:
            if message.status in TERMINAL_STATUSES:
                return WaitResult(message=message, timed_out=False)
            remaining = deadline - self._clock()
            if remaining <= 0:
                return WaitResult(message=message, timed_out=True)
            sleeper(min(interval, remaining))
            message = self.get_message(canonical_id)

    def doctor(self) -> dict[str, Any]:
        """Run config-independent checks: public health plus a read-only auth probe."""

        report: dict[str, Any] = {
            "ok": False,
            "baseUrl": self._config.base_url,
            "config": {
                "ok": True,
                "status": None,
                "skipped": False,
                "message": "Configuration loaded.",
            },
            "health": self._check_health(),
            "auth": self._check_auth(),
        }
        report["ok"] = bool(
            report["config"]["ok"] and report["health"]["ok"] and report["auth"]["ok"]
        )
        return report

    def _check_health(self) -> dict[str, Any]:
        url = f"{self._config.base_url}/api/health"
        try:
            response = self._http.get(url, headers={"Accept": "application/json"})
        except httpx.TimeoutException:
            return {
                "ok": False,
                "status": None,
                "skipped": False,
                "message": f"Health check timed out after {self._timeout:g}s.",
            }
        except httpx.TransportError:
            return {
                "ok": False,
                "status": None,
                "skipped": False,
                "message": "Could not reach TxtFlow. Check TXTFLOW_BASE_URL and network access.",
            }

        if response.status_code == 200:
            try:
                data: Any = response.json()
            except ValueError:
                data = None
            if isinstance(data, dict) and data.get("status") == "ok":
                return {
                    "ok": True,
                    "status": 200,
                    "skipped": False,
                    "message": "TxtFlow is healthy.",
                }
            return {
                "ok": False,
                "status": 200,
                "skipped": False,
                "message": "TxtFlow health endpoint returned an unexpected response.",
            }
        return {
            "ok": False,
            "status": response.status_code,
            "skipped": False,
            "message": f"TxtFlow health check failed (HTTP {response.status_code}).",
        }

    def _check_auth(self) -> dict[str, Any]:
        url = f"{self._config.base_url}/v1/messages/{PROBE_MESSAGE_ID}"
        try:
            response = self._http.get(url, headers=self._headers(auth=True))
        except httpx.TimeoutException:
            return {
                "ok": False,
                "status": None,
                "skipped": False,
                "message": f"Auth probe timed out after {self._timeout:g}s.",
            }
        except httpx.TransportError:
            return {
                "ok": False,
                "status": None,
                "skipped": False,
                "message": (
                    "Could not reach TxtFlow for the auth probe. "
                    "Check TXTFLOW_BASE_URL and network access."
                ),
            }

        status_code = response.status_code
        if status_code == 404:
            return {
                "ok": True,
                "status": 404,
                "skipped": False,
                "message": "API key accepted (probe message not found).",
            }
        if status_code == 200:
            return {
                "ok": True,
                "status": 200,
                "skipped": False,
                "message": "API key accepted.",
            }
        _code, message = _extract_api_error(response, redact=[self._config.api_key])
        return {
            "ok": False,
            "status": status_code,
            "skipped": False,
            "message": message,
        }


def _config_error_report(error: ConfigError) -> dict[str, Any]:
    skipped = {
        "ok": False,
        "status": None,
        "skipped": True,
        "message": "Skipped: configuration is incomplete.",
    }
    return {
        "ok": False,
        "baseUrl": None,
        "config": {
            "ok": False,
            "status": None,
            "skipped": False,
            "message": str(error),
        },
        "health": dict(skipped),
        "auth": dict(skipped),
    }


def doctor_from_env(
    env: Mapping[str, str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Run ``doctor`` from environment configuration, reporting missing config safely."""

    try:
        config = load_config(env)
    except ConfigError as exc:
        return _config_error_report(exc)
    with TxtFlowClient(config, transport=transport) as client:
        return client.doctor()
