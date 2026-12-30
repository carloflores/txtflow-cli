"""HTTP client for the TxtFlow send-and-status public API.

Only three endpoints are ever used:

* ``POST /v1/messages`` (single sends; bounded retries reuse the same key)
* ``GET /v1/messages/{id}`` (status reads; single attempt)
* ``GET /api/health`` (public, no-auth doctor check)
"""

from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .config import ENV_READ_ONLY, TxtFlowConfig, load_config, parse_read_only
from .errors import (
    ApiError,
    ConfigError,
    IdempotencyConflictError,
    NetworkError,
    RequestTimeoutError,
    ResponseError,
    RetryExhaustedError,
)
from .models import KNOWN_STATUSES, TERMINAL_STATUSES, Message, SendResult, WaitResult
from .validation import (
    DEFAULT_WAIT_INTERVAL_SECONDS,
    DEFAULT_WAIT_TIMEOUT_SECONDS,
    RESERVED_METADATA_KEYS,
    SendRequest,
    build_send_request,
    validate_message_id,
    validate_wait_interval,
    validate_wait_timeout,
)

PROBE_MESSAGE_ID = "00000000-0000-0000-0000-000000000000"
SEND_MAX_ATTEMPTS = 3
BASE_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0
MAX_RETRY_AFTER_SECONDS = 30.0
MAX_ERROR_MESSAGE_CHARS = 300
MAX_ERROR_FIELDS = 5

OUTCOME_UNKNOWN_GUIDANCE = (
    "Do not switch keys. Check the message status if you have a message ID, or rerun send "
    "with the exact same recipient, body, and idempotency key."
)
RATE_LIMIT_EXHAUSTED_GUIDANCE = (
    "TxtFlow rate-limited this attempt. Wait before retrying with the exact same "
    "idempotency key and payload. Do not switch keys."
)

CONNECT_FAILURE_MESSAGE = (
    "Could not connect to TxtFlow. No usable response was received. "
    "Check TXTFLOW_BASE_URL and network access."
)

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

    secrets = sorted({secret for secret in redact if secret}, key=len, reverse=True)
    cleaned = text
    for secret in secrets:
        cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = "".join(" " if (ord(ch) < 0x20 or ord(ch) == 0x7F) else ch for ch in cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    for secret in secrets:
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


def _safe_json(response: httpx.Response) -> Any:
    """Decode a response body, returning None for malformed or unreadable content."""

    try:
        return response.json()
    except (ValueError, httpx.DecodingError, httpx.RequestError):
        return None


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
    data = _safe_json(response)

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

            fields = error.get("fields")
            if isinstance(fields, dict) and fields:
                parts: list[str] = []
                for field_name, raw_field_message in list(fields.items())[:MAX_ERROR_FIELDS]:
                    if not isinstance(field_name, str) or not isinstance(raw_field_message, str):
                        continue
                    safe_field = re.sub(r"[^A-Za-z0-9_.-]", "", field_name)[:64] or "field"
                    safe_field_message = _sanitize_text(raw_field_message, redact=redact, limit=120)
                    if safe_field_message:
                        parts.append(f"{safe_field}: {safe_field_message}")
                if parts:
                    details = "; ".join(parts)
                    if message and "validation failed" in message.lower():
                        message = _sanitize_text(f"{message} {details}", redact=redact)
                    elif message:
                        message = _sanitize_text(
                            f"{message} Request validation failed: {details}", redact=redact
                        )
                    else:
                        message = _sanitize_text(
                            f"Request validation failed: {details}", redact=redact
                        )
        elif isinstance(data.get("detail"), list):
            parts = []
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
    except (ValueError, OverflowError):
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        try:
            seconds = (when - datetime.now(UTC)).total_seconds()
        except (OverflowError, ValueError):
            return None

    if not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def _backoff_delay(failed_attempt: int) -> float:
    """Exponential backoff after ``failed_attempt`` (1-based): 1s, 2s, 4s..."""

    delay = BASE_BACKOFF_SECONDS * (2 ** max(failed_attempt - 1, 0))
    return min(MAX_BACKOFF_SECONDS, delay)


def _sent_message_matches(request: SendRequest, message: Message) -> bool:
    """Check that a 200/201 message actually describes the request we sent."""

    if message.direction != "outbound":
        return False
    if message.status not in KNOWN_STATUSES:
        return False
    if message.phone_number != request.to:
        return False
    if message.body != request.body:
        return False
    if request.device_id is not None and message.device_id != request.device_id:
        return False
    if request.metadata:
        if not isinstance(message.metadata, Mapping):
            return False
        for key, value in request.metadata.items():
            if key in RESERVED_METADATA_KEYS:
                # Defensive only: validation rejects reserved keys, and the API
                # owns their returned values (for example source=api).
                continue
            if key not in message.metadata or message.metadata[key] != value:
                return False
    return True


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
        except (ValueError, httpx.DecodingError, httpx.RequestError) as exc:
            raise ResponseError(
                f"TxtFlow returned a response (HTTP {response.status_code}) that was not "
                "valid JSON or could not be decoded."
            ) from exc
        return Message.from_api(data)

    def _parse_send_message(self, response: httpx.Response) -> Message:
        try:
            data: Any = response.json()
        except (ValueError, httpx.DecodingError, httpx.RequestError) as exc:
            raise ResponseError(
                f"TxtFlow returned a response (HTTP {response.status_code}) that was not "
                f"valid JSON or could not be decoded. The outcome is unknown. "
                f"{OUTCOME_UNKNOWN_GUIDANCE}"
            ) from exc
        try:
            return Message.from_api(data)
        except ResponseError as exc:
            raise ResponseError(
                f"{exc} The outcome is unknown. {OUTCOME_UNKNOWN_GUIDANCE}"
            ) from exc

    def _send_redaction_values(self, request: SendRequest, raw_to: str) -> list[str]:
        values = [self._config.api_key, request.body, request.to]
        if isinstance(raw_to, str) and raw_to != request.to:
            values.append(raw_to)
        if request.metadata:
            values.extend(str(value) for value in request.metadata.values())
        return [value for value in values if value]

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
        if self._config.read_only:
            raise ConfigError(
                "TXTFLOW_READ_ONLY is enabled: real SMS sends are disabled. Unset it or "
                "set it to 0 only after explicit owner approval."
            )
        if self._config.read_only_scope:
            raise ConfigError(
                "The saved profile uses a read-only API key (messages:read only), so sends "
                "are disabled locally. Reconnect with `txtflow connect --scope read-write` "
                "after `txtflow disconnect`, or use a read+write key in TXTFLOW_API_KEY."
            )

        redact = self._send_redaction_values(request, to)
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
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise NetworkError(CONNECT_FAILURE_MESSAGE) from exc
            except httpx.TimeoutException as exc:
                if attempt < self._max_attempts:
                    self._sleep(_backoff_delay(attempt))
                    continue
                raise RequestTimeoutError(
                    f"TxtFlow request timed out after {attempt} attempt(s) of "
                    f"{self._timeout:g}s. No usable response was received, so the message may or "
                    f"may not have been accepted and the outcome is unknown. "
                    f"{OUTCOME_UNKNOWN_GUIDANCE}",
                    attempts=attempt,
                ) from exc
            except httpx.DecodingError as exc:
                raise ResponseError(
                    "TxtFlow returned a response that could not be decoded. The outcome is "
                    f"unknown. {OUTCOME_UNKNOWN_GUIDANCE}"
                ) from exc
            except httpx.RequestError as exc:
                raise NetworkError(
                    "The connection to TxtFlow was interrupted after the request was sent, "
                    f"so the outcome is unknown. {OUTCOME_UNKNOWN_GUIDANCE}"
                ) from exc

            status_code = response.status_code
            if status_code in (200, 201):
                message = self._parse_send_message(response)
                if not _sent_message_matches(request, message):
                    if status_code == 200:
                        raise IdempotencyConflictError()
                    raise ResponseError(
                        "TxtFlow accepted the request (HTTP 201) but returned a message that "
                        "does not match the request. Check TxtFlow before retrying with the "
                        "same idempotency key."
                    )
                return SendResult(
                    message=message,
                    replayed=status_code == 200,
                    idempotency_key=request.idempotency_key,
                )

            if status_code == 429 or 500 <= status_code <= 599:
                code, message = _extract_api_error(response, redact=redact)
                retry_after = _parse_retry_after(response)
                if attempt < self._max_attempts:
                    delay = retry_after if retry_after is not None else _backoff_delay(attempt)
                    self._sleep(delay)
                    continue
                guidance = (
                    RATE_LIMIT_EXHAUSTED_GUIDANCE
                    if status_code == 429
                    else f"The outcome is unknown. {OUTCOME_UNKNOWN_GUIDANCE}"
                )
                raise RetryExhaustedError(
                    f"{message} Gave up after {attempt} attempts (HTTP {status_code}). {guidance}",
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

    def get_message(self, message_id: str, *, timeout: float | None = None) -> Message:
        """Read one message's current status. Read-only, single attempt."""

        canonical_id = validate_message_id(message_id)
        request_timeout = self._timeout if timeout is None else timeout
        if (
            isinstance(request_timeout, bool)
            or not isinstance(request_timeout, (int, float))
            or not math.isfinite(float(request_timeout))
            or float(request_timeout) <= 0
        ):
            raise ValueError("timeout must be a finite positive number.")
        request_timeout = float(request_timeout)

        url = f"{self._config.base_url}/v1/messages/{canonical_id}"
        try:
            response = self._http.get(
                url,
                headers=self._headers(auth=True),
                timeout=request_timeout,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise NetworkError(CONNECT_FAILURE_MESSAGE) from exc
        except httpx.TimeoutException as exc:
            raise RequestTimeoutError(
                f"TxtFlow status request timed out after {request_timeout:g}s.",
                attempts=1,
            ) from exc
        except httpx.DecodingError as exc:
            raise ResponseError("TxtFlow returned a response that could not be decoded.") from exc
        except httpx.RequestError as exc:
            raise NetworkError(
                "The connection to TxtFlow was interrupted before a usable response was "
                "received. Check the message status again before retrying."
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
        timeout_seconds: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
        interval_seconds: float = DEFAULT_WAIT_INTERVAL_SECONDS,
        *,
        sleep: Callable[[float], None] | None = None,
    ) -> WaitResult:
        """Poll until delivered or failed, or until the wait budget expires.

        ``sent`` is not terminal: it only means Android handed the SMS to the
        radio. On timeout the last known message is returned with
        ``timed_out=True``. ``timeout_seconds`` is a polling budget, not a hard
        process deadline: the deadline gates sleeps and new poll starts, and
        each GET's timeout is capped to the remaining budget. httpx applies
        that timeout per connect/read/write/pool phase, so wall-clock time can
        exceed the polling budget.
        """

        canonical_id = validate_message_id(message_id)
        timeout = validate_wait_timeout(timeout_seconds)
        interval = validate_wait_interval(interval_seconds)
        sleeper = self._sleep if sleep is None else sleep

        deadline = self._clock() + timeout
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise RequestTimeoutError(
                "TxtFlow status request timed out before any status was known.",
                attempts=1,
            )
        first_timeout = min(self._timeout, remaining)
        try:
            message = self.get_message(canonical_id, timeout=first_timeout)
        except RequestTimeoutError as exc:
            raise RequestTimeoutError(
                f"TxtFlow status request timed out after {first_timeout:g}s before any "
                "status was known.",
                attempts=1,
            ) from exc

        while True:
            if message.status in TERMINAL_STATUSES:
                return WaitResult(message=message, timed_out=False)
            remaining = deadline - self._clock()
            if remaining <= 0:
                return WaitResult(message=message, timed_out=True)
            sleeper(min(interval, remaining))
            remaining = deadline - self._clock()
            if remaining <= 0:
                return WaitResult(message=message, timed_out=True)
            poll_timeout = min(self._timeout, remaining)
            try:
                message = self.get_message(canonical_id, timeout=poll_timeout)
            except RequestTimeoutError:
                return WaitResult(message=message, timed_out=True)

    def doctor(self) -> dict[str, Any]:
        """Run config-independent checks: public health plus a read-only auth probe."""

        report: dict[str, Any] = {
            "ok": False,
            "baseUrl": self._config.base_url,
            "source": self._config.source,
            "readOnly": bool(self._config.read_only or self._config.read_only_scope),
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
        except httpx.RequestError:
            return {
                "ok": False,
                "status": None,
                "skipped": False,
                "message": (
                    "Could not reach TxtFlow. No usable response was received. "
                    "Check TXTFLOW_BASE_URL and network access."
                ),
            }

        if response.status_code == 200:
            data = _safe_json(response)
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
        except httpx.RequestError:
            return {
                "ok": False,
                "status": None,
                "skipped": False,
                "message": (
                    "Could not reach TxtFlow for the auth probe. No usable response was "
                    "received. Check TXTFLOW_BASE_URL and network access."
                ),
            }

        status_code = response.status_code
        if status_code == 404:
            data = _safe_json(response)
            error = data.get("error") if isinstance(data, dict) else None
            if (
                isinstance(error, dict)
                and error.get("code") == "not_found"
                and isinstance(error.get("message"), str)
            ):
                return {
                    "ok": True,
                    "status": 404,
                    "skipped": False,
                    "message": (
                        "API key accepted for read access (probe message not found). "
                        "Doctor does not test messages:write."
                    ),
                }
            return {
                "ok": False,
                "status": 404,
                "skipped": False,
                "message": (
                    "Auth probe returned HTTP 404 without a TxtFlow not_found error envelope. "
                    "Check that TXTFLOW_BASE_URL points to TxtFlow."
                ),
            }
        if status_code == 200:
            return {
                "ok": False,
                "status": 200,
                "skipped": False,
                "message": (
                    "Auth probe returned HTTP 200 for the zero-UUID message; expected a TxtFlow "
                    "not_found 404 envelope. Check that TXTFLOW_BASE_URL points to TxtFlow."
                ),
            }
        _code, message = _extract_api_error(response, redact=[self._config.api_key])
        return {
            "ok": False,
            "status": status_code,
            "skipped": False,
            "message": message,
        }


def _config_error_report(error: ConfigError, *, read_only: bool = False) -> dict[str, Any]:
    skipped = {
        "ok": False,
        "status": None,
        "skipped": True,
        "message": "Skipped: configuration is incomplete.",
    }
    return {
        "ok": False,
        "baseUrl": None,
        "source": None,
        "readOnly": read_only,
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

    source = os.environ if env is None else env
    try:
        read_only = parse_read_only(source.get(ENV_READ_ONLY))
    except ConfigError:
        read_only = False
    try:
        config = load_config(env)
    except ConfigError as exc:
        return _config_error_report(exc, read_only=read_only)
    with TxtFlowClient(config, transport=transport) as client:
        return client.doctor()
