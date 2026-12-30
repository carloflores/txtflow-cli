"""Typed message models matching the TxtFlow public API camelCase shape."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .errors import ResponseError

KNOWN_STATUSES = frozenset({"queued", "fetched", "sent", "delivered", "failed"})
TERMINAL_STATUSES = frozenset({"delivered", "failed"})


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def _str_or_default(value: Any, default: str) -> str:
    if value is None:
        return default
    return value if isinstance(value, str) else str(value)


def _int_or_default(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


@dataclass(frozen=True)
class Message:
    """A TxtFlow outbound message returned by send or status endpoints."""

    id: str
    direction: str
    status: str
    phone_number: str
    body: str
    device_id: str | None = None
    device_name: str | None = None
    failure_code: str | None = None
    error_message: str | None = None
    attempts: int = 0
    occurred_at: str | None = None
    queued_at: str | None = None
    sent_at: str | None = None
    delivered_at: str | None = None
    failed_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    retry_of_id: str | None = None
    metadata: dict[str, Any] | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @classmethod
    def from_api(cls, payload: Any) -> Message:
        if not isinstance(payload, Mapping):
            raise ResponseError("TxtFlow returned an unexpected message response.")
        message_id = payload.get("id")
        status = payload.get("status")
        if not isinstance(message_id, str) or not message_id:
            raise ResponseError("TxtFlow returned a message without an id.")
        if not isinstance(status, str) or not status:
            raise ResponseError("TxtFlow returned a message without a status.")

        metadata = payload.get("metadata")
        return cls(
            id=message_id,
            direction=_str_or_default(payload.get("direction"), ""),
            status=status,
            phone_number=_str_or_default(payload.get("phoneNumber"), ""),
            body=_str_or_default(payload.get("body"), ""),
            device_id=_optional_str(payload.get("deviceId")),
            device_name=_optional_str(payload.get("deviceName")),
            failure_code=_optional_str(payload.get("failureCode")),
            error_message=_optional_str(payload.get("errorMessage")),
            attempts=_int_or_default(payload.get("attempts"), 0),
            occurred_at=_optional_str(payload.get("occurredAt")),
            queued_at=_optional_str(payload.get("queuedAt")),
            sent_at=_optional_str(payload.get("sentAt")),
            delivered_at=_optional_str(payload.get("deliveredAt")),
            failed_at=_optional_str(payload.get("failedAt")),
            created_at=_optional_str(payload.get("createdAt")),
            updated_at=_optional_str(payload.get("updatedAt")),
            retry_of_id=_optional_str(payload.get("retryOfId")),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else None,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the API-shaped camelCase dictionary."""

        return {
            "id": self.id,
            "direction": self.direction,
            "status": self.status,
            "phoneNumber": self.phone_number,
            "body": self.body,
            "deviceId": self.device_id,
            "deviceName": self.device_name,
            "failureCode": self.failure_code,
            "errorMessage": self.error_message,
            "attempts": self.attempts,
            "occurredAt": self.occurred_at,
            "queuedAt": self.queued_at,
            "sentAt": self.sent_at,
            "deliveredAt": self.delivered_at,
            "failedAt": self.failed_at,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "retryOfId": self.retry_of_id,
            "metadata": dict(self.metadata) if self.metadata is not None else None,
        }

    def to_status_dict(self) -> dict[str, Any]:
        """Return a minimal status DTO without body, metadata, phone or device fields."""

        return {
            "id": self.id,
            "direction": self.direction,
            "status": self.status,
            "failureCode": self.failure_code,
            "errorMessage": self.error_message,
            "attempts": self.attempts,
            "queuedAt": self.queued_at,
            "sentAt": self.sent_at,
            "deliveredAt": self.delivered_at,
            "failedAt": self.failed_at,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }


@dataclass(frozen=True)
class SendResult:
    """Result of a send: the message plus whether it was an idempotent replay."""

    message: Message
    replayed: bool
    idempotency_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "message": self.message.to_dict(),
            "replayed": self.replayed,
        }
        if self.idempotency_key is not None:
            data["idempotencyKey"] = self.idempotency_key
        return data

    def to_status_dict(self) -> dict[str, Any]:
        """Return the minimal status DTO used by MCP tools."""

        data: dict[str, Any] = {
            "message": self.message.to_status_dict(),
            "replayed": self.replayed,
        }
        if self.idempotency_key is not None:
            data["idempotencyKey"] = self.idempotency_key
        return data


@dataclass(frozen=True)
class WaitResult:
    """Result of a status wait: the last known message plus timeout state."""

    message: Message
    timed_out: bool

    def to_dict(self) -> dict[str, Any]:
        return {"message": self.message.to_dict(), "timedOut": self.timed_out}

    def to_status_dict(self) -> dict[str, Any]:
        """Return the minimal status DTO used by MCP tools."""

        return {"message": self.message.to_status_dict(), "timedOut": self.timed_out}
