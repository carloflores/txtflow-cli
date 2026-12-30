"""Local validation that mirrors the documented TxtFlow API rules.

Validating locally gives fast, safe feedback and guarantees that previews match
what would be sent. None of these helpers make network calls.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .errors import ValidationError

PHONE_ALLOWED = re.compile(r"[^\d+]")
MIN_PHONE_DIGITS = 7
MAX_PHONE_DIGITS = 15
MAX_BODY_CHARS = 4096
MAX_IDEMPOTENCY_KEY_CHARS = 64
MAX_METADATA_KEYS = 50
MAX_METADATA_BYTES = 4096
# TxtFlow's public send endpoint always overwrites payload["source"] = "api",
# so a client-supplied "source" key could never match on replay.
RESERVED_METADATA_KEYS = frozenset({"source"})
MIN_WAIT_TIMEOUT_SECONDS = 5.0
MAX_WAIT_TIMEOUT_SECONDS = 300.0
DEFAULT_WAIT_TIMEOUT_SECONDS = 120.0
MIN_WAIT_INTERVAL_SECONDS = 2.0
MAX_WAIT_INTERVAL_SECONDS = 300.0
DEFAULT_WAIT_INTERVAL_SECONDS = 5.0

# Same pattern as TxtFlow's apps/api/app/modules/messages/templates.py. The
# public send endpoint substitutes any matching placeholder on the server, so
# an exact client-side preview is impossible for bodies containing one.
TEMPLATE_PATTERN = re.compile(
    r"\{\{\s*[A-Za-z0-9_.]+\s*\}\}|\{\s*[A-Za-z0-9_.]+\s*\}|\[\s*[A-Za-z0-9_.]+\s*\]"
)


def normalize_phone_number(value: str) -> str:
    """Normalize a phone number the same way the TxtFlow API does.

    All non-digit characters, including letters and extra ``+`` signs, are
    discarded; only a single leading ``+`` is preserved. 7 to 15 digits are
    required. A country code is never guessed or added.
    """

    if not isinstance(value, str):
        raise ValidationError("Phone number must be text.")
    candidate = PHONE_ALLOWED.sub("", value.strip())
    if candidate.count("+") > 1:
        candidate = candidate.replace("+", "")
    digits = re.sub(r"\D", "", candidate)
    if not (MIN_PHONE_DIGITS <= len(digits) <= MAX_PHONE_DIGITS):
        raise ValidationError(
            "Enter a valid phone number with 7 to 15 digits (optional leading +)."
        )
    prefix = "+" if candidate.startswith("+") else ""
    return f"{prefix}{digits}"


def validate_body(body: str) -> str:
    """Trim and validate a message body (1 to 4096 characters)."""

    if not isinstance(body, str):
        raise ValidationError("Message body must be text.")
    cleaned = body.strip()
    if not cleaned:
        raise ValidationError("Message body is required.")
    if len(cleaned) > MAX_BODY_CHARS:
        raise ValidationError(f"Message body must be {MAX_BODY_CHARS} characters or fewer.")
    if TEMPLATE_PATTERN.search(cleaned):
        raise ValidationError(
            "Message body contains a brace or bracket placeholder that TxtFlow would "
            "substitute on the server, so an exact preview is impossible. Rewrite the "
            "message without placeholders such as {name}, {{name}}, or [name]."
        )
    return cleaned


def validate_idempotency_key(value: str) -> str:
    """Validate a stable idempotency key (1 to 64 printable ASCII characters)."""

    if not isinstance(value, str):
        raise ValidationError("Idempotency key must be text.")
    key = value.strip()
    if not key:
        raise ValidationError("Idempotency key is required.")
    if len(key) > MAX_IDEMPOTENCY_KEY_CHARS:
        raise ValidationError(
            f"Idempotency key must be {MAX_IDEMPOTENCY_KEY_CHARS} characters or fewer."
        )
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in key):
        raise ValidationError("Idempotency key must contain only printable ASCII characters.")
    return key


def validate_message_id(value: str) -> str:
    """Validate a message UUID and return its canonical lowercase form."""

    if not isinstance(value, str) or not value.strip():
        raise ValidationError("Message ID is required.")
    try:
        parsed = uuid.UUID(value.strip())
    except (ValueError, AttributeError) as exc:
        raise ValidationError("Message ID must be a valid UUID.") from exc
    return str(parsed)


def validate_device_id(value: str | None) -> str | None:
    """Validate an optional gateway device UUID."""

    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError("Device ID must be a valid UUID.")
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return str(uuid.UUID(stripped))
    except (ValueError, AttributeError) as exc:
        raise ValidationError("Device ID must be a valid UUID.") from exc


def validate_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Validate optional metadata (at most 50 string keys and 4 KB of JSON).

    TxtFlow reserves the ``source`` key on public sends and sets it to ``api``
    internally, so client-supplied ``source`` is rejected without echoing its
    value.
    """

    if metadata is None:
        return None
    if not isinstance(metadata, Mapping):
        raise ValidationError("Metadata must be an object of key/value pairs.")
    result: dict[str, Any] = {}
    for key, value in metadata.items():
        if not isinstance(key, str) or not key.strip():
            raise ValidationError("Metadata keys must be non-empty strings.")
        if key in RESERVED_METADATA_KEYS:
            raise ValidationError(
                f"Metadata key '{key}' is reserved by TxtFlow and cannot be supplied."
            )
        if not isinstance(value, str):
            raise ValidationError("Metadata values must be strings.")
        result[key] = value
    if len(result) > MAX_METADATA_KEYS:
        raise ValidationError(f"Metadata may contain at most {MAX_METADATA_KEYS} keys.")
    encoded = json.dumps(result, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_METADATA_BYTES:
        raise ValidationError(
            f"Metadata must be {MAX_METADATA_BYTES} bytes or smaller when encoded as JSON."
        )
    return result


def parse_metadata_options(items: list[str] | None) -> dict[str, str] | None:
    """Parse repeatable CLI ``KEY=VALUE`` metadata options."""

    if not items:
        return None
    metadata: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValidationError("Each --metadata value must use KEY=VALUE.")
        key, _, value = item.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            raise ValidationError("Metadata key must not be empty.")
        if key in metadata:
            raise ValidationError(f"Duplicate metadata key: {key}")
        metadata[key] = value
    return validate_metadata(metadata)


def validate_positive_seconds(value: float, *, name: str) -> float:
    """Validate a finite positive number of seconds."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} must be a number.")
    seconds = float(value)
    if not math.isfinite(seconds):
        raise ValidationError(f"{name} must be a finite number greater than 0.")
    if seconds <= 0:
        raise ValidationError(f"{name} must be greater than 0.")
    return seconds


def validate_wait_timeout(value: float, *, name: str = "timeout_seconds") -> float:
    """Validate a wait budget shared by the CLI and MCP tools (5 to 300 seconds)."""

    timeout = validate_positive_seconds(value, name=name)
    if not (MIN_WAIT_TIMEOUT_SECONDS <= timeout <= MAX_WAIT_TIMEOUT_SECONDS):
        raise ValidationError(
            f"{name} must be between {MIN_WAIT_TIMEOUT_SECONDS:g} and {MAX_WAIT_TIMEOUT_SECONDS:g}."
        )
    return timeout


def validate_wait_interval(value: float, *, name: str = "interval_seconds") -> float:
    """Validate a poll interval shared by the CLI and MCP tools (2 to 300 seconds)."""

    interval = validate_positive_seconds(value, name=name)
    if not (MIN_WAIT_INTERVAL_SECONDS <= interval <= MAX_WAIT_INTERVAL_SECONDS):
        raise ValidationError(
            f"{name} must be between {MIN_WAIT_INTERVAL_SECONDS:g} and "
            f"{MAX_WAIT_INTERVAL_SECONDS:g}."
        )
    return interval


@dataclass(frozen=True)
class SendRequest:
    """A validated send request, ready for preview or transport."""

    to: str
    body: str
    idempotency_key: str
    device_id: str | None = None
    metadata: dict[str, Any] | None = None

    def payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"to": self.to, "body": self.body}
        if self.device_id is not None:
            payload["deviceId"] = self.device_id
        if self.metadata is not None:
            payload["metadata"] = dict(self.metadata)
        return payload

    def preview(self) -> dict[str, Any]:
        return {
            "to": self.to,
            "body": self.body,
            "characters": len(self.body),
            "idempotencyKey": self.idempotency_key,
            "deviceId": self.device_id,
            "metadata": dict(self.metadata) if self.metadata is not None else None,
        }


def build_send_request(
    to: str,
    body: str,
    idempotency_key: str,
    device_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> SendRequest:
    """Validate and normalize every field of a send request."""

    return SendRequest(
        to=normalize_phone_number(to),
        body=validate_body(body),
        idempotency_key=validate_idempotency_key(idempotency_key),
        device_id=validate_device_id(device_id),
        metadata=validate_metadata(metadata),
    )
