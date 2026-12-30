"""Typer command-line interface for TxtFlow single sends and status checks."""

import contextlib
import getpass
import json
import os
import re
import secrets
import socket
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn
from urllib.parse import parse_qs, urlsplit

import click
import typer

from . import __version__
from .client import TxtFlowClient, doctor_from_env
from .config import ENV_API_KEY, ENV_BASE_URL, load_config
from .errors import (
    ApiError,
    NetworkError,
    OnboardingError,
    RequestTimeoutError,
    ResponseError,
    TxtFlowError,
    ValidationError,
)
from .models import SendResult, WaitResult
from .onboarding import OnboardingClient, validate_onboarding_server_url
from .profiles import (
    PROFILE_VERSION,
    clear_pending,
    connection_lock,
    load_profile_metadata,
    pending_exists,
    profile_exists,
    read_pending,
    remove_local_profile,
    save_profile,
    write_pending,
)
from .qr import render_qr
from .validation import (
    DEFAULT_WAIT_INTERVAL_SECONDS,
    DEFAULT_WAIT_TIMEOUT_SECONDS,
    build_send_request,
    parse_metadata_options,
    validate_message_id,
    validate_wait_interval,
    validate_wait_timeout,
)

app = typer.Typer(
    name="txtflow",
    help=(
        "Send single, approved SMS messages through TxtFlow and check delivery status. "
        "Never bulk, scheduled, or automatic resends."
    ),
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)

JsonOption = Annotated[
    bool,
    typer.Option("--json", help="Emit machine-readable JSON on stdout."),
]


@dataclass
class _GlobalOptions:
    json_output: bool = False


@app.callback()
def _root(
    ctx: typer.Context,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON on stdout."),
    ] = False,
) -> None:
    """Global options. ``--json`` may be placed before or after the command name."""

    ctx.obj = _GlobalOptions(json_output=json_output)


def _use_json(ctx: typer.Context, command_flag: bool) -> bool:
    global_flag = ctx.obj.json_output if isinstance(ctx.obj, _GlobalOptions) else False
    return bool(command_flag or global_flag)


def _print_json(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(error: TxtFlowError) -> NoReturn:
    typer.echo(f"Error: {error}", err=True)
    raise typer.Exit(code=1)


def _build_client() -> TxtFlowClient:
    return TxtFlowClient(load_config())


def _read_body(body: str | None, body_file: Path | None) -> str:
    if (body is None) == (body_file is None):
        raise ValidationError("Provide exactly one of --body or --body-file.")
    if body is not None:
        return body
    assert body_file is not None
    try:
        return body_file.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError("Body file must be valid UTF-8 text.") from exc
    except OSError as exc:
        raise ValidationError("Could not read the body file.") from exc


def _print_send_human(result: SendResult) -> None:
    message = result.message
    if result.replayed:
        typer.echo("Replayed existing message (no new SMS was sent).")
    else:
        typer.echo("Message accepted by TxtFlow.")
    typer.echo(f"  ID: {message.id}")
    typer.echo(f"  To: {message.phone_number}")
    typer.echo(f"  Status: {message.status}")
    typer.echo(f"  Replayed: {'yes' if result.replayed else 'no'}")
    if result.idempotency_key is not None:
        typer.echo(f"  Idempotency-Key: {result.idempotency_key}")
    typer.echo(f"  Check status: txtflow status {message.id}")


def _print_status_human(result: WaitResult) -> None:
    message = result.message
    typer.echo(f"ID: {message.id}")
    typer.echo(f"Status: {message.status}")
    if message.phone_number:
        typer.echo(f"To: {message.phone_number}")
    typer.echo(f"Attempts: {message.attempts}")
    if message.failure_code:
        typer.echo(f"Failure code: {message.failure_code}")
    if message.error_message:
        typer.echo(f"Failure message: {message.error_message}")
    timestamps = (
        ("Queued at", message.queued_at),
        ("Sent at", message.sent_at),
        ("Delivered at", message.delivered_at),
        ("Failed at", message.failed_at),
        ("Created at", message.created_at),
        ("Updated at", message.updated_at),
    )
    for label, value in timestamps:
        if value:
            typer.echo(f"{label}: {value}")
    if message.status == "sent":
        typer.echo(
            'Note: "sent" means Android handed the SMS to the radio; '
            "it is not a delivery confirmation."
        )
    elif message.status in ("queued", "fetched"):
        typer.echo(
            'Note: The message has not reached "delivered" yet. '
            "Poll again with --wait (statuses: queued, fetched, sent, delivered, failed)."
        )
    if result.timed_out:
        typer.echo(f"Timed out waiting for a final status; last known status: {message.status}.")


@app.command()
def version(
    ctx: typer.Context,
    json_output: JsonOption = False,
) -> None:
    """Print the txtflow-cli version."""

    if _use_json(ctx, json_output):
        _print_json({"name": "txtflow-cli", "version": __version__})
    else:
        typer.echo(f"txtflow-cli {__version__}")


@app.command()
def doctor(
    ctx: typer.Context,
    json_output: JsonOption = False,
) -> None:
    """Check config, TxtFlow health, and read-only API key acceptance without sending an SMS.

    Doctor does not test messages:write; report failures go to stdout and exit 1.
    """

    as_json = _use_json(ctx, json_output)
    report = doctor_from_env()
    if as_json:
        _print_json(report)
    else:
        base_url = report["baseUrl"] or "(base URL not configured)"
        typer.echo(f"TxtFlow doctor for {base_url}")
        source = report.get("source")
        if source:
            typer.echo(
                f"  Source: {source}"
                + (" (read-only; sends blocked locally)" if report.get("readOnly") else "")
            )
        for label, key in (("Config", "config"), ("Health", "health"), ("Auth", "auth")):
            check = report[key]
            if check.get("skipped"):
                state = "SKIPPED"
            elif check.get("ok"):
                state = "OK"
            else:
                state = "FAIL"
            typer.echo(f"  {label}: {state} - {check.get('message', '')}")
        typer.echo(f"Result: {'OK' if report['ok'] else 'FAILED'}")
    if not report["ok"]:
        raise typer.Exit(code=1)


@app.command()
def preview(
    ctx: typer.Context,
    to: Annotated[
        str,
        typer.Option("--to", help="Recipient phone number (7-15 digits, optional leading +)."),
    ],
    idempotency_key: Annotated[
        str,
        typer.Option("--idempotency-key", help="Stable idempotency key (maximum 64 characters)."),
    ],
    body: Annotated[
        str | None,
        typer.Option("--body", help="Message body (1-4096 characters)."),
    ] = None,
    body_file: Annotated[
        Path | None,
        typer.Option(
            "--body-file",
            exists=True,
            dir_okay=False,
            readable=True,
            help="Read the message body from a UTF-8 text file. Use instead of --body.",
        ),
    ] = None,
    device_id: Annotated[
        str | None,
        typer.Option("--device-id", help="Optional gateway device UUID."),
    ] = None,
    metadata: Annotated[
        list[str] | None,
        typer.Option(
            "--metadata",
            metavar="KEY=VALUE",
            help=(
                "Repeatable string metadata pair. Example: --metadata orderId=1042. "
                "Key 'source' is reserved by TxtFlow and rejected."
            ),
        ),
    ] = None,
    json_output: JsonOption = False,
) -> None:
    """Validate and preview a message offline. Makes no network call and sends nothing."""

    as_json = _use_json(ctx, json_output)
    try:
        request = build_send_request(
            to,
            _read_body(body, body_file),
            idempotency_key,
            device_id=device_id,
            metadata=parse_metadata_options(metadata),
        )
    except TxtFlowError as exc:
        _fail(exc)

    if as_json:
        _print_json(request.preview())
        return

    typer.echo("Preview only: no message was sent.")
    typer.echo(f"  To: {request.to}")
    typer.echo(f"  Characters: {len(request.body)}")
    typer.echo(f"  Idempotency-Key: {request.idempotency_key}")
    typer.echo(f"  Device: {request.device_id or '(any available gateway)'}")
    if request.metadata:
        rendered_metadata = ", ".join(f"{key}={value}" for key, value in request.metadata.items())
    else:
        rendered_metadata = "(none)"
    typer.echo(f"  Metadata: {rendered_metadata}")
    typer.echo("  Body:")
    for line in request.body.splitlines() or [""]:
        typer.echo(f"    {line}")


@app.command()
def send(
    ctx: typer.Context,
    to: Annotated[
        str,
        typer.Option("--to", help="Recipient phone number (7-15 digits, optional leading +)."),
    ],
    idempotency_key: Annotated[
        str,
        typer.Option("--idempotency-key", help="Stable idempotency key (maximum 64 characters)."),
    ],
    body: Annotated[
        str | None,
        typer.Option("--body", help="Message body (1-4096 characters)."),
    ] = None,
    body_file: Annotated[
        Path | None,
        typer.Option(
            "--body-file",
            exists=True,
            dir_okay=False,
            readable=True,
            help="Read the message body from a UTF-8 text file. Use instead of --body.",
        ),
    ] = None,
    device_id: Annotated[
        str | None,
        typer.Option("--device-id", help="Optional gateway device UUID."),
    ] = None,
    metadata: Annotated[
        list[str] | None,
        typer.Option(
            "--metadata",
            metavar="KEY=VALUE",
            help=(
                "Repeatable string metadata pair. Example: --metadata orderId=1042. "
                "Key 'source' is reserved by TxtFlow and rejected."
            ),
        ),
    ] = None,
    json_output: JsonOption = False,
) -> None:
    """Send ONE real SMS through TxtFlow. Only after explicit approval of recipient and body."""

    as_json = _use_json(ctx, json_output)
    try:
        request = build_send_request(
            to,
            _read_body(body, body_file),
            idempotency_key,
            device_id=device_id,
            metadata=parse_metadata_options(metadata),
        )
        with _build_client() as client:
            result = client.send_message(
                request.to,
                request.body,
                request.idempotency_key,
                device_id=request.device_id,
                metadata=request.metadata,
            )
    except TxtFlowError as exc:
        _fail(exc)

    if as_json:
        _print_json(result.to_dict())
        return
    _print_send_human(result)


@app.command()
def status(
    ctx: typer.Context,
    message_id: Annotated[str, typer.Argument(help="Message UUID returned by send.")],
    wait: Annotated[
        bool,
        typer.Option(
            "--wait",
            help=(
                "Poll until delivered or failed, or until the polling budget (--timeout) runs out."
            ),
        ),
    ] = False,
    timeout: Annotated[
        float,
        typer.Option(
            "--timeout",
            help=(
                "Polling budget in seconds with --wait (5 to 300, default 120). Not a hard "
                "wall-clock deadline. Ignored without --wait."
            ),
        ),
    ] = DEFAULT_WAIT_TIMEOUT_SECONDS,
    interval: Annotated[
        float,
        typer.Option(
            "--interval",
            help="Seconds between polls with --wait (2 to 300, default 5). Ignored without --wait.",
        ),
    ] = DEFAULT_WAIT_INTERVAL_SECONDS,
    json_output: JsonOption = False,
) -> None:
    """Fetch one message's delivery status. Read-only; never sends an SMS."""

    as_json = _use_json(ctx, json_output)
    try:
        canonical_id = validate_message_id(message_id)
        with _build_client() as client:
            if wait:
                timeout_seconds = validate_wait_timeout(timeout, name="timeout")
                interval_seconds = validate_wait_interval(interval, name="interval")
                result = client.wait_for_message(
                    canonical_id,
                    timeout_seconds=timeout_seconds,
                    interval_seconds=interval_seconds,
                )
            else:
                result = WaitResult(message=client.get_message(canonical_id), timed_out=False)
    except TxtFlowError as exc:
        _fail(exc)

    if as_json:
        _print_json(result.to_dict())
        return
    _print_status_human(result)


# ---------------------------------------------------------------------------
# Connect / disconnect (first-party CLI onboarding)

_monotonic = time.monotonic
_sleep = time.sleep
PAIRING_POLL_SECONDS = 2.0


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        return False


def _stdout_is_tty() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


def _read_password() -> str:
    if not _stdin_is_tty():
        raise ValidationError(
            "Password must be entered at an interactive terminal; no password flag, "
            "environment variable, or piped input is supported."
        )
    try:
        password = getpass.getpass("TxtFlow password: ")
    except (EOFError, KeyboardInterrupt) as exc:
        raise ValidationError("Password prompt cancelled.") from exc
    if not password:
        raise ValidationError("Password is required.")
    return password


def _prompt_text(label: str, *, err: bool = False) -> str:
    if not _stdin_is_tty():
        raise ValidationError(f"Cannot prompt for {label} without a terminal.")
    try:
        value = click.prompt(label, err=err)
    except (click.Abort, EOFError, KeyboardInterrupt) as exc:
        raise ValidationError("Prompt cancelled.") from exc
    cleaned = value.strip()
    if not cleaned:
        raise ValidationError(f"{label} is required.")
    return cleaned


def _confirm(question: str, *, default: bool = False, err: bool = False) -> bool:
    if not _stdin_is_tty():
        raise ValidationError("Interactive confirmation requires a terminal; pass --yes.")
    try:
        return click.confirm(question, default=default, err=err)
    except (click.Abort, EOFError, KeyboardInterrupt) as exc:
        raise ValidationError("Confirmation cancelled.") from exc


def _client_name() -> str:
    host = (socket.gethostname() or "unknown").strip() or "unknown"
    return f"txtflow-cli {__version__} ({host})"[:120]


def _key_label() -> str:
    raw_host = socket.gethostname() or "host"
    host = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_host).strip("-")[:40] or "host"
    timestamp = _utc_now().strftime("%Y%m%dT%H%M%SZ")
    return f"txtflow-cli/{host}/{timestamp}/{secrets.token_hex(3)}"[:120]


def _parse_scope(value: str) -> tuple[str, ...]:
    normalized = (value or "").strip().lower()
    if normalized == "read":
        return ("messages:read",)
    if normalized == "read-write":
        return ("messages:read", "messages:write")
    raise ValidationError("--scope must be 'read' or 'read-write'.")


def _workspace_choices(workspaces: list[dict[str, Any]]) -> str:
    return ", ".join(f"{item['name']} ({item['id']}, {item['role']})" for item in workspaces)


def _select_workspace(
    workspaces: list[dict[str, Any]],
    selector: str | None,
    *,
    err: bool = False,
) -> dict[str, Any]:
    eligible = [
        item
        for item in workspaces
        if isinstance(item, dict)
        and item.get("role") in {"owner", "admin"}
        and isinstance(item.get("id"), str)
        and isinstance(item.get("name"), str)
    ]
    if not eligible:
        raise OnboardingError("This account has no workspace where you have owner or admin role.")
    if selector:
        needle = selector.strip()
        matches = [
            item
            for item in workspaces
            if isinstance(item, dict)
            and (
                str(item.get("id")) == needle
                or str(item.get("name", "")).casefold() == needle.casefold()
            )
        ]
        eligible_matches = [item for item in matches if item in eligible]
        if len(eligible_matches) == 1:
            return eligible_matches[0]
        if len(eligible_matches) > 1:
            raise ValidationError("Workspace name is ambiguous; pass the workspace UUID instead.")
        if matches:
            raise ValidationError(
                f"Workspace '{needle}' is not eligible; owner or admin role is required."
            )
        raise ValidationError(
            "Workspace not found or not eligible. Eligible workspaces: "
            + _workspace_choices(eligible)
        )
    personal = next((item for item in eligible if item.get("isPersonal") is True), None)
    if personal is not None:
        return personal
    if not _stdin_is_tty():
        raise ValidationError(
            "--workspace is required when the personal workspace is not eligible. "
            "Eligible workspaces: " + _workspace_choices(eligible)
        )
    typer.echo("Choose an owner/admin workspace:", err=err)
    for index, item in enumerate(eligible, start=1):
        typer.echo(f"  {index}. {item['name']} ({item['id']}) - {item['role']}", err=err)
    choice = _prompt_text("Workspace number, name, or UUID", err=err)
    if choice.isdigit():
        index = int(choice)
        if 1 <= index <= len(eligible):
            return eligible[index - 1]
        raise ValidationError("Invalid workspace selection.")
    return _select_workspace(workspaces, choice, err=err)


def _parse_pairing_payload(qr_payload: str) -> tuple[str, str]:
    try:
        parts = urlsplit(qr_payload)
        query = parse_qs(parts.query)
    except ValueError as exc:
        raise ResponseError("TxtFlow returned an unexpected pairing QR payload.") from exc
    server = query.get("server", [""])[0]
    code = query.get("code", [""])[0]
    if parts.scheme != "txtflow" or parts.netloc != "pair" or not server or not code:
        raise ResponseError("TxtFlow returned an unexpected pairing QR payload.")
    return server, code


def _show_pairing(pairing: dict[str, Any], *, as_json: bool, no_qr: bool) -> None:
    server_from_payload, code = _parse_pairing_payload(pairing["qrPayload"])
    expires_in = pairing.get("expiresInSeconds", 0)
    lines = [
        "Pair the Android gateway using the QR or enter this code manually:",
        f"  Server: {server_from_payload}",
        f"  Code: {code}",
        f"  Expires: {pairing.get('expiresAt', '')} ({expires_in}s)",
    ]
    for line in lines:
        typer.echo(line, err=as_json)
    if not no_qr and _stdout_is_tty():
        typer.echo(render_qr(pairing["qrPayload"]), err=as_json)


def _wait_for_pairing(
    client: OnboardingClient,
    token: str,
    workspace_id: str,
    pairing: dict[str, Any],
) -> dict[str, Any] | None:
    """Return the terminal pairing status, or None if polling ended unconfirmed."""

    expires_in = pairing.get("expiresInSeconds")
    duration = (
        float(expires_in)
        if isinstance(expires_in, int) and not isinstance(expires_in, bool) and expires_in > 0
        else 600.0
    )
    deadline = _monotonic() + duration
    while True:
        retry_after: float | None = None
        try:
            status = client.get_pairing_status(token, workspace_id, pairing["id"])
        except (NetworkError, RequestTimeoutError):
            status = None
        except ApiError as exc:
            if exc.status_code == 429 or 500 <= exc.status_code <= 599:
                status = None
                retry_after = exc.retry_after
            else:
                raise
        if status is not None and status.get("status") in {"paired", "expired"}:
            return status
        remaining = deadline - _monotonic()
        if remaining <= 0:
            return None
        delay = retry_after if retry_after is not None and retry_after > 0 else PAIRING_POLL_SECONDS
        _sleep(min(delay, remaining))
        if deadline - _monotonic() <= 0:
            return None


@dataclass
class _CleanupResult:
    failures: list[str] = field(default_factory=list)
    revoked_api_keys: list[str] = field(default_factory=list)
    unpaired_devices: list[str] = field(default_factory=list)
    key_matches: int | None = None


def _find_matching_pending_keys(
    client: OnboardingClient,
    token: str,
    workspace_id: str,
    pending: dict[str, Any],
) -> list[dict[str, Any]]:
    key_info = pending.get("apiKey")
    if not isinstance(key_info, dict):
        return []
    label = key_info.get("name")
    if not isinstance(label, str) or not label:
        return []
    pending_scopes = pending.get("scopes")
    expected_scopes = set(pending_scopes) if isinstance(pending_scopes, list) else None
    creator = pending.get("createdByUserId")
    keys = client.list_api_keys(token, workspace_id)
    matches: list[dict[str, Any]] = []
    for key in keys:
        if not isinstance(key, dict) or key.get("name") != label:
            continue
        if isinstance(creator, str) and creator and key.get("createdByUserId") != creator:
            continue
        key_scopes = key.get("scopes")
        if expected_scopes is not None and (
            not isinstance(key_scopes, list) or set(key_scopes) != expected_scopes
        ):
            continue
        matches.append(key)
    return matches


def _cleanup_pending(
    client: OnboardingClient,
    token: str,
    pending: dict[str, Any],
    *,
    key_id: str | None = None,
    include_key: bool = True,
) -> _CleanupResult:
    result = _CleanupResult()
    workspace = pending.get("workspace")
    workspace_id = workspace.get("id") if isinstance(workspace, dict) else None
    if not isinstance(workspace_id, str) or not workspace_id:
        result.failures.append("pending workspace is missing")
        return result

    if include_key:
        if isinstance(key_id, str) and key_id:
            try:
                client.delete_api_key(token, workspace_id, key_id)
            except TxtFlowError as exc:
                result.failures.append(f"revoke API key {key_id}: {exc}")
            else:
                result.revoked_api_keys.append(key_id)
        elif isinstance(pending.get("apiKey"), dict):
            try:
                matches = _find_matching_pending_keys(client, token, workspace_id, pending)
            except TxtFlowError as exc:
                result.failures.append(f"check pending API key: {exc}")
            else:
                result.key_matches = len(matches)
                if len(matches) == 1:
                    match_id = matches[0].get("id")
                    if isinstance(match_id, str) and match_id:
                        try:
                            client.delete_api_key(token, workspace_id, match_id)
                        except TxtFlowError as exc:
                            result.failures.append(f"revoke pending API key: {exc}")
                        else:
                            result.revoked_api_keys.append(match_id)
                    else:
                        result.failures.append("pending API key has no ID")
                elif len(matches) > 1:
                    result.failures.append(
                        "multiple API keys matched the pending label; revoke it manually in TxtFlow"
                    )

    device = pending.get("device")
    device_id = (
        device.get("id")
        if isinstance(device, dict) and isinstance(device.get("id"), str) and device["id"]
        else None
    )
    if device_id is not None:
        try:
            client.delete_device(token, workspace_id, device_id)
        except TxtFlowError as exc:
            result.failures.append(f"unpair device {device_id}: {exc}")
        else:
            result.unpaired_devices.append(device_id)
    else:
        pairing_id = pending.get("pairingId")
        if isinstance(pairing_id, str) and pairing_id:
            try:
                pairing_status = client.get_pairing_status(token, workspace_id, pairing_id)
            except TxtFlowError as exc:
                result.failures.append(f"check pending pairing {pairing_id}: {exc}")
            else:
                status = pairing_status.get("status")
                if status == "paired":
                    discovered = _device_metadata(pairing_status.get("device"))
                    if discovered is None:
                        result.failures.append(
                            f"pending pairing {pairing_id} reported paired without a device ID; "
                            "check the TxtFlow dashboard (Devices) and retry `txtflow disconnect` "
                            "to resolve and unpair it; if the server keeps reporting paired "
                            "without a device, run `txtflow disconnect --local-only --yes` to "
                            "clear local state"
                        )
                    else:
                        try:
                            client.delete_device(token, workspace_id, discovered["id"])
                        except TxtFlowError as exc:
                            result.failures.append(f"unpair device {discovered['id']}: {exc}")
                        else:
                            result.unpaired_devices.append(discovered["id"])
                elif status == "pending":
                    try:
                        cancelled = client.cancel_pairing_code(token, workspace_id, pairing_id)
                    except TxtFlowError as exc:
                        result.failures.append(
                            f"cancel pending pairing {pairing_id} (the code may still be active): "
                            f"{exc}"
                        )
                    else:
                        cancel_status = cancelled.get("status")
                        if cancel_status == "paired":
                            discovered = _device_metadata(cancelled.get("device"))
                            if discovered is None:
                                result.failures.append(
                                    f"pending pairing {pairing_id} reported paired without a "
                                    "device ID; check the TxtFlow dashboard (Devices) and retry "
                                    "`txtflow disconnect` to resolve and unpair it; if the server "
                                    "keeps reporting paired without a device, run `txtflow "
                                    "disconnect --local-only --yes` to clear local state"
                                )
                            else:
                                try:
                                    client.delete_device(token, workspace_id, discovered["id"])
                                except TxtFlowError as exc:
                                    result.failures.append(
                                        f"unpair device {discovered['id']}: {exc}"
                                    )
                                else:
                                    result.unpaired_devices.append(discovered["id"])
                        elif cancel_status != "expired":
                            result.failures.append(
                                f"pending pairing {pairing_id} was not cancelled "
                                f"(status {cancel_status}); the code may still be active"
                            )
    return result


def _connect_summary(saved: Any) -> dict[str, Any]:
    return {
        "connected": True,
        "profile": saved.profile,
        "serverUrl": saved.server_url,
        "workspace": {
            "id": saved.workspace.id,
            "name": saved.workspace.name,
            "role": saved.workspace.role,
        },
        "apiKey": {
            "id": saved.api_key.id,
            "name": saved.api_key.name,
            "prefix": saved.api_key.prefix,
            "lastFour": saved.api_key.last_four,
            "scopes": list(saved.api_key.scopes),
            "secretBackend": saved.api_key.secret_backend,
        },
        "device": (
            {
                "id": saved.device.id,
                "name": saved.device.name,
                "pairedAt": saved.device.paired_at,
            }
            if saved.device is not None
            else None
        ),
        "createdAt": saved.created_at,
    }


def _print_connect_human(summary: dict[str, Any]) -> None:
    api_key = summary["apiKey"]
    device = summary["device"]
    storage = "OS keychain" if api_key["secretBackend"] == "keychain" else "0600 file"
    typer.echo("Connected TxtFlow and saved the local profile.")
    typer.echo(f"  Server: {summary['serverUrl']}")
    typer.echo(f"  Workspace: {summary['workspace']['name']} ({summary['workspace']['id']})")
    typer.echo(f"  API key: {api_key['name']} ({api_key['prefix']}…{api_key['lastFour']})")
    typer.echo(f"  Scopes: {', '.join(api_key['scopes'])}")
    typer.echo(f"  Secret storage: {storage}")
    if device is None:
        typer.echo("  Device: not paired (--no-pair used)")
    else:
        typer.echo(f"  Device: {device['name']} ({device['id']})")
    if "messages:write" not in api_key["scopes"]:
        typer.echo("  Note: this profile is read-only; sends are blocked locally.")
    typer.echo("  Run `txtflow disconnect` to revoke the key and unpair the device.")


def _existing_profile_detail() -> str:
    try:
        metadata = load_profile_metadata()
    except TxtFlowError:
        return ""
    if metadata is None:
        return ""
    key = metadata["api_key"]
    device = metadata["device"]
    device_text = (
        f"device {device.name} ({device.id})" if device is not None else "no paired device"
    )
    return (
        f" Existing profile: server {metadata['server_url']}; workspace "
        f"{metadata['workspace'].name} ({metadata['workspace'].id}); API key {key.name} "
        f"[{', '.join(key.scopes)}] id {key.id}; {device_text}."
    )


def _device_metadata(candidate: Any) -> dict[str, Any] | None:
    if not isinstance(candidate, dict):
        return None
    device_id = candidate.get("id")
    if not isinstance(device_id, str) or not device_id:
        return None
    return {
        "id": device_id,
        "name": str(candidate.get("name") or "Android gateway"),
        "pairedAt": _iso(_utc_now()),
    }


def _try_unpair_device(
    client: OnboardingClient,
    token: str,
    workspace_id: str,
    device: dict[str, Any],
) -> str | None:
    try:
        client.delete_device(token, workspace_id, device["id"])
    except TxtFlowError as exc:
        return f"could not unpair device {device['name']} ({device['id']}): {exc}"
    return None


def _recover_interrupted_pairing(
    client: OnboardingClient,
    token: str,
    workspace_id: str,
    pending: dict[str, Any],
    pairing_id: str,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    status: dict[str, Any] | None = None
    status_error: str | None = None
    try:
        status = client.get_pairing_status(token, workspace_id, pairing_id)
    except TxtFlowError as exc:
        status_error = str(exc)
    device: dict[str, Any] | None = None
    if isinstance(status, dict) and status.get("status") == "paired":
        device = _device_metadata(status.get("device"))
    if device is None:
        return None, None, status_error
    pending["device"] = device
    with contextlib.suppress(TxtFlowError):
        write_pending(pending)
    unpair_error = _try_unpair_device(client, token, workspace_id, device)
    return device, unpair_error, None


_DEFINITIVE_KEY_REJECTION_STATUSES = frozenset({400, 401, 403, 404, 409, 422, 429})


def _run_connect(
    *,
    server: str | None,
    email: str | None,
    workspace_selector: str | None,
    scope: str,
    device_name: str | None,
    no_pair: bool,
    no_qr: bool,
    as_json: bool,
) -> dict[str, Any]:
    if profile_exists():
        raise OnboardingError(
            "A saved TxtFlow profile already exists."
            + _existing_profile_detail()
            + " Run `txtflow disconnect` before connecting again."
        )
    if pending_exists():
        raise OnboardingError(
            "An unfinished TxtFlow connection was found. Run `txtflow disconnect` to clean it "
            "up before connecting again."
        )
    scopes = _parse_scope(scope)
    if ENV_BASE_URL in os.environ or ENV_API_KEY in os.environ:
        typer.echo(
            "Warning: TXTFLOW_BASE_URL or TXTFLOW_API_KEY is set in this environment and "
            "will override the saved profile for CLI and MCP commands.",
            err=True,
        )

    server_input = (server or "").strip()
    if not server_input:
        if not _stdin_is_tty():
            raise ValidationError("--server is required when no terminal is available.")
        server_input = _prompt_text("TxtFlow server URL", err=as_json)
    server_url = validate_onboarding_server_url(server_input)

    email_value = (email or "").strip()
    if not email_value:
        if not _stdin_is_tty():
            raise ValidationError("--email is required when no terminal is available.")
        email_value = _prompt_text("TxtFlow account email", err=as_json)
    password = _read_password()

    client: OnboardingClient | None = None
    token: str | None = None
    try:
        client = OnboardingClient(server_url)
        login = client.login(email_value, password, _client_name())
        token = login["token"]
        user = login.get("user")
        user_id = user.get("id") if isinstance(user, dict) else None
        if not isinstance(user_id, str) or not user_id:
            raise ResponseError("TxtFlow returned an unexpected login response.")

        workspaces = client.list_workspaces(token)
        selected = _select_workspace(workspaces, workspace_selector, err=as_json)
        workspace_id = selected["id"]
        workspace_meta = {
            "id": workspace_id,
            "name": selected["name"],
            "role": selected["role"],
        }
        created_at = _iso(_utc_now())
        pending: dict[str, Any] = {
            "version": PROFILE_VERSION,
            "serverUrl": server_url,
            "workspace": workspace_meta,
            "scopes": list(scopes),
            "createdByUserId": user_id,
            "createdAt": created_at,
            "device": None,
        }
        write_pending(pending)

        device: dict[str, Any] | None = None
        if not no_pair:
            pairing: dict[str, Any] | None = None
            pairing_recorded = False
            try:
                pairing = client.create_pairing_code(token, workspace_id, device_name)
                pending["pairingId"] = pairing["id"]
                write_pending(pending)
                pairing_recorded = True
                _show_pairing(pairing, as_json=as_json, no_qr=no_qr)
                status = _wait_for_pairing(client, token, workspace_id, pairing)
            except TxtFlowError as exc:
                if pairing_recorded:
                    raise OnboardingError(
                        f"{exc} Pending state with the pairing ID was kept because the pairing "
                        "code may still be active. No API key was created. Run "
                        "`txtflow disconnect` to cancel the code or unpair any phone that "
                        "connected before connecting again."
                    ) from exc
                if (
                    isinstance(pairing, dict)
                    and isinstance(pairing.get("id"), str)
                    and pairing["id"]
                ):
                    with contextlib.suppress(TxtFlowError):
                        client.cancel_pairing_code(token, workspace_id, pairing["id"])
                clear_pending()
                raise
            except KeyboardInterrupt as exc:
                pairing_id = pairing["id"] if isinstance(pairing, dict) else None
                if isinstance(pairing_id, str) and pairing_id:
                    with contextlib.suppress(TxtFlowError):
                        write_pending(pending)
                    recovered, unpair_error, status_error = _recover_interrupted_pairing(
                        client, token, workspace_id, pending, pairing_id
                    )
                    if recovered is not None and unpair_error is not None:
                        raise OnboardingError(
                            "Connect was interrupted while waiting for the phone to pair. "
                            f"The device {recovered['name']} ({recovered['id']}) could not be "
                            f"unpaired ({unpair_error}). Unpair it manually in the TxtFlow "
                            "dashboard (Devices), then run `txtflow disconnect` to clear pending "
                            "state before connecting again."
                        ) from exc
                    if recovered is not None:
                        raise OnboardingError(
                            "Connect was interrupted while waiting for the phone to pair. "
                            f"The device {recovered['name']} ({recovered['id']}) was unpaired; "
                            "pending state with the pairing ID was kept. Run `txtflow disconnect` "
                            "to clear it before connecting again."
                        ) from exc
                    if status_error:
                        raise OnboardingError(
                            "Connect was interrupted while waiting for the phone to pair. "
                            "Pending state with the pairing ID was kept, but pairing status could "
                            f"not be checked ({status_error}). Run `txtflow disconnect` and "
                            "verify in the TxtFlow dashboard (Devices) that no new phone stayed "
                            "paired."
                        ) from exc
                raise OnboardingError(
                    "Connect was interrupted while waiting for the phone to pair. "
                    "Pending state was kept; run `txtflow disconnect` to clean it up before "
                    "connecting again."
                ) from exc
            if status is None:
                raise OnboardingError(
                    "Pairing was not confirmed before the polling deadline. Pending state with "
                    "the pairing ID was kept because the pairing code may still be active. No "
                    "API key was created. Run `txtflow disconnect` to cancel the code or unpair "
                    "any phone that connected before connecting again."
                )
            pairing_status = status.get("status")
            if pairing_status == "expired":
                clear_pending()
                raise OnboardingError(
                    "The pairing code expired before a phone connected. No API key was created."
                )
            if pairing_status != "paired":
                raise OnboardingError(
                    "Pairing status could not be confirmed. Pending state with the pairing ID "
                    "was kept because the pairing code may still be active. No API key was "
                    "created. Run `txtflow disconnect` to cancel the code or unpair any phone "
                    "that connected before connecting again."
                )
            device = _device_metadata(status.get("device"))
            if device is None:
                raise OnboardingError(
                    "TxtFlow reported the phone as paired but returned an unexpected "
                    "paired-device response. Pending state with the pairing ID was kept. No API "
                    "key was created. Run `txtflow disconnect` to resolve and unpair the device "
                    "before connecting again."
                )
            pending["device"] = device
            try:
                write_pending(pending)
            except KeyboardInterrupt as exc:
                unpair_error = _try_unpair_device(client, token, workspace_id, device)
                if unpair_error is not None:
                    raise OnboardingError(
                        "Connect was interrupted after the phone paired. "
                        f"The device {device['name']} ({device['id']}) could not be unpaired "
                        f"({unpair_error}). Unpair it manually in the TxtFlow dashboard "
                        "(Devices), then run `txtflow disconnect` to clear pending state before "
                        "connecting again."
                    ) from exc
                raise OnboardingError(
                    "Connect was interrupted after the phone paired. "
                    f"The device {device['name']} ({device['id']}) was unpaired; pending state "
                    "was kept. Run `txtflow disconnect` to clear it before connecting again."
                ) from exc
            except (TxtFlowError, OSError) as exc:
                safe_error = (
                    str(exc)
                    if isinstance(exc, TxtFlowError)
                    else "Could not save the pending connection state."
                )
                unpair_error = _try_unpair_device(client, token, workspace_id, device)
                if unpair_error is not None:
                    raise OnboardingError(
                        f"{safe_error} The paired device {device['name']} ({device['id']}) "
                        f"could not be unpaired ({unpair_error}). Pending state with the pairing "
                        "ID was kept, but do not rely on `txtflow disconnect` alone: unpair the "
                        "device manually in the TxtFlow dashboard (Devices)."
                    ) from exc
                with contextlib.suppress(TxtFlowError):
                    clear_pending()
                raise OnboardingError(
                    f"{safe_error} The paired device was unpaired ({device['name']}, "
                    f"{device['id']}); no API key was created and no profile was saved."
                ) from exc
            typer.echo(f"Phone paired: {device['name']} ({device['id']})", err=as_json)

        label = _key_label()
        pending["apiKey"] = {"name": label}
        write_pending(pending)

        created: dict[str, Any]
        try:
            created = client.create_api_key(token, workspace_id, label, scopes)
        except ApiError as exc:
            cleanup = _cleanup_pending(client, token, pending)
            if not cleanup.failures:
                clear_pending()
                if (
                    exc.status_code in _DEFINITIVE_KEY_REJECTION_STATUSES
                    and not cleanup.revoked_api_keys
                ):
                    raise OnboardingError(
                        f"{exc} No API key was created; cleanup completed."
                    ) from exc
                raise OnboardingError(
                    f"{exc} API key creation did not return a usable response; matching "
                    "cleanup completed and no profile was saved. Verify in TxtFlow if needed."
                ) from exc
            raise OnboardingError(
                f"{exc} API key creation did not return a usable response and cleanup could not "
                f"be confirmed ({'; '.join(cleanup.failures)}). Pending state was kept; run "
                "`txtflow disconnect` to finish cleanup."
            ) from exc
        except (RequestTimeoutError, NetworkError, ResponseError) as exc:
            cleanup = _cleanup_pending(client, token, pending)
            if not cleanup.failures:
                clear_pending()
                raise OnboardingError(
                    f"{exc} API key creation did not return a usable response; matching cleanup "
                    "completed and no profile was saved. Verify in TxtFlow if needed."
                ) from exc
            raise OnboardingError(
                f"{exc} API key creation did not return a usable response and cleanup could not "
                f"be confirmed ({'; '.join(cleanup.failures)}). Pending state was kept; run "
                "`txtflow disconnect` to finish cleanup."
            ) from exc

        raw_key = created.get("key")
        key_id = created.get("id")
        if not isinstance(raw_key, str) or not raw_key or not isinstance(key_id, str):
            raise ResponseError(
                "TxtFlow returned an unexpected API key response. The key may have been "
                "created; check TxtFlow before retrying."
            )
        api_key_meta = {
            "id": key_id,
            "name": str(created.get("name") or label),
            "prefix": str(created.get("prefix") or raw_key[:12]),
            "lastFour": str(created.get("lastFour") or raw_key[-4:]),
            "scopes": list(created.get("scopes") or scopes),
        }
        try:
            saved = save_profile(
                server_url=server_url,
                workspace=workspace_meta,
                api_key=api_key_meta,
                device=device,
                created_at=created_at,
                secret=raw_key,
            )
        except (TxtFlowError, OSError) as exc:
            safe_error = (
                str(exc) if isinstance(exc, TxtFlowError) else "Could not save the TxtFlow profile."
            )
            cleanup = _cleanup_pending(client, token, pending, key_id=key_id)
            if not cleanup.failures:
                clear_pending()
                raise OnboardingError(
                    f"{safe_error} The new API key was revoked and the paired device was "
                    "removed; no profile was saved."
                ) from exc
            raise OnboardingError(
                f"{safe_error} Local save failed and remote cleanup could not be confirmed "
                f"({'; '.join(cleanup.failures)}). Pending state was kept; run "
                "`txtflow disconnect` to finish cleanup."
            ) from exc

        clear_pending()
        return _connect_summary(saved)
    finally:
        if client is not None:
            if token is not None:
                with contextlib.suppress(TxtFlowError):
                    client.logout(token)
            client.close()


def _disconnect_plan_text(metadata: dict[str, Any] | None, pending: dict[str, Any] | None) -> str:
    parts: list[str] = []
    if metadata is not None:
        key = metadata["api_key"]
        parts.append(f"revoke API key {key.name} ({key.id})")
        if metadata["device"] is not None:
            parts.append(f"unpair device {metadata['device'].name} ({metadata['device'].id})")
    if pending is not None:
        key_info = pending.get("apiKey")
        if isinstance(key_info, dict) and isinstance(key_info.get("name"), str):
            parts.append(f"revoke pending API key {key_info['name']} if present")
        device = pending.get("device")
        if isinstance(device, dict) and isinstance(device.get("id"), str):
            parts.append(f"unpair pending device {device.get('name', 'device')} ({device['id']})")
        elif isinstance(pending.get("pairingId"), str) and pending["pairingId"]:
            parts.append(f"resolve pending pairing {pending['pairingId']}")
    return "; ".join(parts) if parts else "nothing remote was recorded"


def _run_disconnect(
    *,
    email: str | None,
    yes: bool,
    local_only: bool,
    as_json: bool,
) -> dict[str, Any]:
    had_profile = profile_exists()
    had_pending = pending_exists()
    if local_only:
        if not had_profile and not had_pending:
            raise OnboardingError("No saved TxtFlow profile or pending connection found.")
        if not yes and not _confirm(
            "Delete local TxtFlow profile and pending state without revoking the remote API "
            "key or unpairing the device?",
            default=False,
            err=as_json,
        ):
            return {"disconnected": False, "cancelled": True}
        cleanup_warnings = remove_local_profile(include_pending=True)
        return {
            "disconnected": True,
            "localOnly": True,
            "removedProfile": had_profile,
            "removedPending": had_pending,
            "warnings": [
                "The remote API key was not revoked and the paired device was not unpaired.",
                "TXTFLOW_BASE_URL and TXTFLOW_API_KEY environment variables are unaffected.",
                *cleanup_warnings,
            ],
        }

    if not had_profile and not had_pending:
        raise OnboardingError("No saved TxtFlow profile or pending connection found.")
    metadata = load_profile_metadata()
    pending = read_pending()
    if metadata is None and pending is None:
        cleanup_warnings = remove_local_profile(include_pending=True)
        return {
            "disconnected": True,
            "localOnly": True,
            "removedProfile": had_profile,
            "removedPending": had_pending,
            "warnings": [
                "Only leftover local files were found; they were removed without contacting "
                "TxtFlow.",
                "The remote API key was not revoked and any paired device was not unpaired.",
                "TXTFLOW_BASE_URL and TXTFLOW_API_KEY environment variables are unaffected.",
                *cleanup_warnings,
            ],
        }
    servers = {
        value
        for value in (
            metadata["server_url"] if metadata is not None else None,
            pending["serverUrl"] if pending is not None else None,
        )
        if value
    }
    if len(servers) != 1:
        raise OnboardingError(
            "Saved profile and pending connection point to different servers. Review them "
            "before using `txtflow disconnect --local-only`."
        )
    server_url = validate_onboarding_server_url(next(iter(servers)))
    plan = _disconnect_plan_text(metadata, pending)
    if not yes and not _confirm(
        f"Disconnect TxtFlow will {plan}. Continue?",
        default=False,
        err=as_json,
    ):
        return {"disconnected": False, "cancelled": True}

    email_value = (email or "").strip()
    if not email_value:
        if not _stdin_is_tty():
            raise ValidationError("--email is required when no terminal is available.")
        email_value = _prompt_text("TxtFlow account email", err=as_json)
    password = _read_password()

    client = OnboardingClient(server_url)
    token: str | None = None
    revoked_keys: list[str] = []
    unpaired_devices: list[str] = []
    pending_cleaned = False
    try:
        login = client.login(email_value, password, _client_name())
        token = login["token"]

        failures: list[str] = []
        if metadata is not None:
            workspace_id = metadata["workspace"].id
            key = metadata["api_key"]
            try:
                client.delete_api_key(token, workspace_id, key.id)
                revoked_keys.append(key.id)
            except TxtFlowError as exc:
                failures.append(f"revoke API key {key.id}: {exc}")
            if metadata["device"] is not None:
                device = metadata["device"]
                try:
                    client.delete_device(token, workspace_id, device.id)
                    unpaired_devices.append(device.id)
                except TxtFlowError as exc:
                    failures.append(f"unpair device {device.id}: {exc}")
        if pending is not None:
            cleanup = _cleanup_pending(client, token, pending)
            failures.extend(cleanup.failures)
            revoked_keys.extend(cleanup.revoked_api_keys)
            unpaired_devices.extend(cleanup.unpaired_devices)
            pending_cleaned = not cleanup.failures
        if failures:
            raise OnboardingError(
                "Disconnect incomplete: "
                + "; ".join(failures)
                + ". Local profile/pending state was kept; fix the issue and rerun "
                "`txtflow disconnect`."
            )
    finally:
        if token is not None:
            with contextlib.suppress(TxtFlowError):
                client.logout(token)
        client.close()

    cleanup_warnings = remove_local_profile(include_pending=True)
    result: dict[str, Any] = {
        "disconnected": True,
        "localOnly": False,
        "serverUrl": server_url,
        "revokedApiKeys": revoked_keys,
        "unpairedDevices": unpaired_devices,
        "pendingCleaned": pending_cleaned,
        "removedProfile": had_profile,
        "removedPending": had_pending,
    }
    if cleanup_warnings:
        result["warnings"] = cleanup_warnings
    return result


def _print_disconnect_human(result: dict[str, Any]) -> None:
    if result.get("cancelled"):
        typer.echo("Disconnect cancelled.")
        return
    if result.get("localOnly"):
        typer.echo("Local TxtFlow profile and pending state removed.")
        for warning in result.get("warnings", []):
            typer.echo(f"Warning: {warning}")
        return
    typer.echo("Disconnected TxtFlow.")
    for key_id in result.get("revokedApiKeys", []):
        typer.echo(f"  Revoked API key: {key_id}")
    for device_id in result.get("unpairedDevices", []):
        typer.echo(f"  Unpaired device: {device_id}")
    if result.get("pendingCleaned"):
        typer.echo("  Cleaned pending connection state.")
    for warning in result.get("warnings", []):
        typer.echo(f"Warning: {warning}")
    typer.echo("  Removed the local profile and pending state.")


@app.command()
def connect(
    ctx: typer.Context,
    server: Annotated[
        str | None,
        typer.Option("--server", help="TxtFlow server URL (HTTPS; HTTP only for loopback)."),
    ] = None,
    email: Annotated[
        str | None,
        typer.Option("--email", help="TxtFlow account email."),
    ] = None,
    workspace: Annotated[
        str | None,
        typer.Option("--workspace", help="Workspace UUID or name (owner/admin role)."),
    ] = None,
    scope: Annotated[
        str,
        typer.Option("--scope", help="API key scope: read (default) or read-write."),
    ] = "read",
    device_name: Annotated[
        str | None,
        typer.Option("--device-name", help="Optional device name for the paired phone."),
    ] = None,
    no_pair: Annotated[
        bool,
        typer.Option("--no-pair", help="Save the API key without pairing a phone."),
    ] = False,
    no_qr: Annotated[
        bool,
        typer.Option("--no-qr", help="Show the pairing code and server URL without a QR."),
    ] = False,
    json_output: JsonOption = False,
) -> None:
    """Log in, create a scoped API key, pair a phone, and save a local profile."""

    as_json = _use_json(ctx, json_output)
    try:
        with connection_lock():
            result = _run_connect(
                server=server,
                email=email,
                workspace_selector=workspace,
                scope=scope,
                device_name=device_name,
                no_pair=no_pair,
                no_qr=no_qr,
                as_json=as_json,
            )
    except TxtFlowError as exc:
        _fail(exc)
    if as_json:
        _print_json(result)
    else:
        _print_connect_human(result)


@app.command()
def disconnect(
    ctx: typer.Context,
    email: Annotated[
        str | None,
        typer.Option("--email", help="TxtFlow account email for remote cleanup."),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Skip the interactive confirmation."),
    ] = False,
    local_only: Annotated[
        bool,
        typer.Option(
            "--local-only",
            help="Delete local profile/pending state without remote revocation.",
        ),
    ] = False,
    json_output: JsonOption = False,
) -> None:
    """Revoke the saved API key, unpair its device, and delete local state."""

    as_json = _use_json(ctx, json_output)
    try:
        with connection_lock():
            result = _run_disconnect(
                email=email,
                yes=yes,
                local_only=local_only,
                as_json=as_json,
            )
    except TxtFlowError as exc:
        _fail(exc)
    if as_json:
        _print_json(result)
    else:
        _print_disconnect_human(result)


def main() -> None:
    app()
