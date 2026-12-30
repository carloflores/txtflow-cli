"""Typer command-line interface for TxtFlow single sends and status checks."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from . import __version__
from .client import TxtFlowClient, doctor_from_env
from .config import load_config
from .errors import TxtFlowError, ValidationError
from .models import SendResult, WaitResult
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


def main() -> None:
    app()
