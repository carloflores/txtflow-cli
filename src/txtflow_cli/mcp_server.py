"""MCP stdio server exposing TxtFlow single-send and status tools.

Built with the official MCP Python SDK (``mcp`` 2.x). In SDK v2 the FastMCP
server class is named ``MCPServer`` and lives at ``mcp.server.mcpserver``.
stdout is reserved for MCP JSON-RPC; this module never prints to stdout.
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .client import TxtFlowClient, doctor_from_env
from .config import load_config
from .errors import TxtFlowError, ValidationError
from .validation import (
    build_send_request,
    validate_message_id,
    validate_positive_seconds,
)

MIN_WAIT_TIMEOUT_SECONDS = 5.0
MAX_WAIT_TIMEOUT_SECONDS = 300.0
MIN_WAIT_INTERVAL_SECONDS = 0.5
MAX_WAIT_INTERVAL_SECONDS = 300.0

mcp = MCPServer(
    name="txtflow",
    version=__version__,
    instructions=(
        "TxtFlow sends real SMS through the user's paired Android phone. Use only for single "
        "sends after explicit owner approval of the exact recipient and exact body, and for "
        "read-only status checks. Preview first. Never bulk, schedule, or resend automatically. "
        "Status 'sent' is not delivered. Never reveal the API key."
    ),
)


def _build_client() -> TxtFlowClient:
    return TxtFlowClient(load_config())


def _doctor_report() -> dict[str, Any]:
    return doctor_from_env()


def _wait_timeout(value: float) -> float:
    timeout = validate_positive_seconds(value, name="timeout_seconds")
    if not (MIN_WAIT_TIMEOUT_SECONDS <= timeout <= MAX_WAIT_TIMEOUT_SECONDS):
        raise ValidationError(
            f"timeout_seconds must be between {MIN_WAIT_TIMEOUT_SECONDS:g} and "
            f"{MAX_WAIT_TIMEOUT_SECONDS:g}."
        )
    return timeout


def _wait_interval(value: float) -> float:
    interval = validate_positive_seconds(value, name="interval_seconds")
    if not (MIN_WAIT_INTERVAL_SECONDS <= interval <= MAX_WAIT_INTERVAL_SECONDS):
        raise ValidationError(
            f"interval_seconds must be between {MIN_WAIT_INTERVAL_SECONDS:g} and "
            f"{MAX_WAIT_INTERVAL_SECONDS:g}."
        )
    return interval


@mcp.tool(
    name="txtflow_doctor",
    description=(
        "Check TxtFlow configuration, public /api/health connectivity, and API key acceptance "
        "using a read-only GET of a zero UUID message (HTTP 404 means the key is accepted). "
        "Sends no SMS. Returns structured config, health and auth checks and never returns the "
        "API key."
    ),
)
def txtflow_doctor() -> dict[str, Any]:
    try:
        return _doctor_report()
    except TxtFlowError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="txtflow_preview_message",
    description=(
        "Validate and preview ONE SMS recipient, body, character count, idempotency key, "
        "device and metadata. Makes no network call: sends no SMS and reads no API key. "
        "Use preview first before requesting approval or sending."
    ),
)
def txtflow_preview_message(
    to: str,
    body: str,
    idempotency_key: str,
    device_id: str | None = None,
    metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    try:
        request = build_send_request(
            to,
            body,
            idempotency_key,
            device_id=device_id,
            metadata=metadata,
        )
    except TxtFlowError as exc:
        raise ToolError(str(exc)) from exc
    return request.preview()


@mcp.tool(
    name="txtflow_send_message",
    description=(
        "Send ONE real SMS through the user's paired Android phone. Call only after explicit "
        "owner approval of the exact recipient and exact body; otherwise use "
        "txtflow_preview_message only. One recipient only: never bulk, scheduled, or automatic "
        "resends. Use preview first. Reuse the same idempotency_key on retries. Status 'sent' "
        "is not delivered (it only means handed to the phone radio); confirm with "
        "txtflow_get_message or txtflow_wait_for_message. Returns message and replayed."
    ),
)
def txtflow_send_message(
    to: str,
    body: str,
    idempotency_key: str,
    device_id: str | None = None,
    metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    try:
        request = build_send_request(
            to,
            body,
            idempotency_key,
            device_id=device_id,
            metadata=metadata,
        )
    except TxtFlowError as exc:
        raise ToolError(str(exc)) from exc

    try:
        with _build_client() as client:
            result = client.send_message(
                request.to,
                request.body,
                request.idempotency_key,
                device_id=request.device_id,
                metadata=request.metadata,
            )
    except TxtFlowError as exc:
        raise ToolError(str(exc)) from exc
    return result.to_dict()


@mcp.tool(
    name="txtflow_get_message",
    description=(
        "Read the current status of ONE TxtFlow message by UUID. Read-only: sends no SMS. "
        "Status values are queued, fetched, sent, delivered and failed. Status 'sent' is not "
        "delivered; only 'delivered' confirms carrier delivery. For failed messages inspect "
        "failureCode and errorMessage. Returns the message and timedOut=false."
    ),
)
def txtflow_get_message(message_id: str) -> dict[str, Any]:
    try:
        canonical_id = validate_message_id(message_id)
        with _build_client() as client:
            message = client.get_message(canonical_id)
    except TxtFlowError as exc:
        raise ToolError(str(exc)) from exc
    return {"message": message.to_dict(), "timedOut": False}


@mcp.tool(
    name="txtflow_wait_for_message",
    description=(
        "Poll ONE TxtFlow message (read-only, sends no SMS) until status is delivered or "
        "failed, or until timeout_seconds expires. timeout_seconds must be between 5 and 300 "
        "(default 120); interval_seconds between 0.5 and 300 (default 5). Status 'sent' is "
        "not delivered, so waiting continues through 'sent'. Returns the last message and "
        "timedOut. Never sends or retries an SMS; do not resend automatically after a timeout."
    ),
)
def txtflow_wait_for_message(
    message_id: str,
    timeout_seconds: float = 120.0,
    interval_seconds: float = 5.0,
) -> dict[str, Any]:
    try:
        canonical_id = validate_message_id(message_id)
        timeout = _wait_timeout(timeout_seconds)
        interval = _wait_interval(interval_seconds)
        with _build_client() as client:
            result = client.wait_for_message(
                canonical_id,
                timeout_seconds=timeout,
                interval_seconds=interval,
            )
    except TxtFlowError as exc:
        raise ToolError(str(exc)) from exc
    return result.to_dict()


def main() -> None:
    """Run the MCP server over stdio (stdout is JSON-RPC only)."""

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
