"""MCP stdio server exposing TxtFlow single-send and status tools.

Built with the official MCP Python SDK (``mcp`` 2.x). In SDK v2 the FastMCP
server class is named ``MCPServer`` and lives at ``mcp.server.mcpserver``.
stdout is reserved for MCP JSON-RPC; this module never prints to stdout.
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import __version__
from .client import TxtFlowClient, doctor_from_env
from .config import load_config
from .errors import TxtFlowError
from .validation import (
    DEFAULT_WAIT_INTERVAL_SECONDS,
    DEFAULT_WAIT_TIMEOUT_SECONDS,
    build_send_request,
    validate_message_id,
    validate_wait_interval,
    validate_wait_timeout,
)

mcp = MCPServer(
    name="txtflow",
    version=__version__,
    instructions=(
        "TxtFlow sends real SMS through the user's paired Android phone. Use only for single "
        "sends after explicit per-call owner approval of the exact previewed recipient, body, "
        "idempotency key, device and metadata, and for read-only status checks. Preview first "
        "and re-preview if anything changes. Never bulk, schedule, or resend automatically. "
        "TxtFlow itself can receive inbound SMS and dashboard replies, but this CLI/MCP and "
        "TxtFlow's public API v1 cannot read replies, contacts, or threads. Check the "
        "operator's STOP/opt-out suppression list and the recipient's local quiet hours "
        "outside this tool first; this server cannot enforce consent or quiet hours. "
        "Status 'sent' is not delivered. Never reveal the API key. Tool annotations are hints "
        "only; the host/agent must enforce the approval rule. Metadata key 'source' is reserved "
        "by TxtFlow and rejected; the API adds source=api internally. "
        "TXTFLOW_READ_ONLY=1 disables sends. Runtime connection settings use "
        "TXTFLOW_BASE_URL and TXTFLOW_API_KEY when both are set non-empty (environment "
        "overrides any saved profile). If only one of the two is present, even empty, "
        "commands fail with a configuration error instead of using the saved profile; when "
        "neither is present, the saved profile from `txtflow connect` is used. "
        "connect and disconnect are CLI-only, not MCP tools."
    ),
)


def _annotations(
    title: str,
    *,
    read_only: bool,
    destructive: bool,
    idempotent: bool = True,
    open_world: bool = True,
) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        readOnlyHint=read_only,
        destructiveHint=destructive,
        idempotentHint=idempotent,
        openWorldHint=open_world,
    )


def _build_client() -> TxtFlowClient:
    return TxtFlowClient(load_config())


def _doctor_report() -> dict[str, Any]:
    return doctor_from_env()


@mcp.tool(
    name="txtflow_doctor",
    title="TxtFlow Doctor",
    annotations=_annotations(
        "TxtFlow Doctor",
        read_only=True,
        destructive=False,
        open_world=True,
    ),
    description=(
        "Check TxtFlow configuration, public /api/health connectivity, and API key read access "
        "using a read-only GET of a zero-UUID message. Only HTTP 404 with a valid TxtFlow "
        "error envelope (error.code 'not_found' and a string message) is accepted for the auth "
        "probe; HTTP 200 and unparsed 404s fail. Sends no SMS. Verifies read access only: it "
        "does not test messages:write, so a read-only key can pass doctor and still fail send "
        "with HTTP 403. Returns structured config, health and auth checks plus source "
        "(environment, profile, or null) and readOnly (true when TXTFLOW_READ_ONLY is truthy or "
        "the saved profile key is read-only), and never returns the API key. Read-only tools are "
        "not blocked by TXTFLOW_READ_ONLY."
    ),
)
def txtflow_doctor() -> dict[str, Any]:
    try:
        return _doctor_report()
    except TxtFlowError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="txtflow_preview_message",
    title="Preview TxtFlow Message",
    annotations=_annotations(
        "Preview TxtFlow Message",
        read_only=True,
        destructive=False,
        open_world=False,
    ),
    description=(
        "Validate and preview ONE SMS recipient, exact body, character count, idempotency key, "
        "device and metadata. Makes no network call: sends no SMS and reads no API key. "
        "Use preview first, then show the normalized recipient, exact body, key, device and "
        "metadata to the approving owner and obtain explicit approval of those exact values "
        "before calling txtflow_send_message. If anything changes, preview and re-approve. "
        "Rejects server-side brace/bracket template placeholders and the reserved metadata "
        "key 'source' (the API adds source=api internally). Output includes the body "
        "for owner approval; treat it as sensitive and show it only to the approving owner."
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
    title="Send TxtFlow SMS",
    annotations=_annotations(
        "Send TxtFlow SMS",
        read_only=False,
        destructive=True,
        idempotent=True,
        open_world=True,
    ),
    description=(
        "Send ONE real SMS through the user's paired Android phone. Use preview first. Call "
        "only after explicit per-call owner approval of the exact previewed recipient, exact "
        "body, idempotency key, device and metadata; otherwise use txtflow_preview_message "
        "only. Metadata key 'source' is reserved by TxtFlow and rejected; the API adds "
        "source=api internally. The host/agent must obtain that approval: tool annotations are "
        "hints only and this server cannot prove approval happened. One recipient only: never "
        "bulk, scheduled, or automatic resends. Reuse the exact same idempotency_key and "
        "payload on retries; a replay that does not match the request is rejected. Status "
        "'sent' is not delivered (it only means handed to the phone radio); confirm with "
        "txtflow_get_message or txtflow_wait_for_message. Blocked when TXTFLOW_READ_ONLY is "
        "truthy. Returns replayed, idempotencyKey and a minimal message status without body, "
        "metadata, phone number or device fields."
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
    return result.to_status_dict()


@mcp.tool(
    name="txtflow_get_message",
    title="Get TxtFlow Message Status",
    annotations=_annotations(
        "Get TxtFlow Message Status",
        read_only=True,
        destructive=False,
        open_world=True,
    ),
    description=(
        "Read the current status of ONE TxtFlow message by UUID. Read-only: sends no SMS. "
        "Status values are queued, fetched, sent, delivered and failed. Status 'sent' is not "
        "delivered; only 'delivered' confirms carrier delivery. For failed messages inspect "
        "failureCode and errorMessage. Returns timedOut=false and a minimal status message "
        "without body, metadata, phone number or device fields."
    ),
)
def txtflow_get_message(message_id: str) -> dict[str, Any]:
    try:
        canonical_id = validate_message_id(message_id)
        with _build_client() as client:
            message = client.get_message(canonical_id)
    except TxtFlowError as exc:
        raise ToolError(str(exc)) from exc
    return {"message": message.to_status_dict(), "timedOut": False}


@mcp.tool(
    name="txtflow_wait_for_message",
    title="Wait for TxtFlow Message",
    annotations=_annotations(
        "Wait for TxtFlow Message",
        read_only=True,
        destructive=False,
        open_world=True,
    ),
    description=(
        "Poll ONE TxtFlow message (read-only, sends no SMS) until status is delivered or "
        "failed, or until timeout_seconds runs out. timeout_seconds must be between 5 and 300 "
        "(default 120); interval_seconds between 2 and 300 (default 5). timeout_seconds is a "
        "polling budget, not a hard process deadline: the deadline gates sleeps and new poll "
        "starts, and each status GET timeout is capped to the remaining budget, but httpx "
        "applies that timeout per connect, read, write and pool phase, so wall-clock time can "
        "exceed the polling budget. MCP hosts may cancel a tool call at their own timeout; "
        "configure the host tool timeout above the chosen wait budget (max 300s) with margin. "
        "Status 'sent' is not delivered, so waiting continues through 'sent'. Returns timedOut "
        "and the last known message as a minimal status without body, metadata, phone number "
        "or device fields. Never sends or retries an SMS; do not resend automatically after a "
        "timeout."
    ),
)
def txtflow_wait_for_message(
    message_id: str,
    timeout_seconds: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
    interval_seconds: float = DEFAULT_WAIT_INTERVAL_SECONDS,
) -> dict[str, Any]:
    try:
        canonical_id = validate_message_id(message_id)
        timeout = validate_wait_timeout(timeout_seconds)
        interval = validate_wait_interval(interval_seconds)
        with _build_client() as client:
            result = client.wait_for_message(
                canonical_id,
                timeout_seconds=timeout,
                interval_seconds=interval,
            )
    except TxtFlowError as exc:
        raise ToolError(str(exc)) from exc
    return result.to_status_dict()


def main() -> None:
    """Run the MCP server over stdio (stdout is JSON-RPC only)."""

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
