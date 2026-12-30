from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.main import get_command
from typer.testing import CliRunner

import txtflow_cli.cli as cli_module
from tests.support import (
    API_KEY,
    BASE_URL,
    BODY,
    DEVICE_ID,
    MESSAGE_ID,
    PHONE,
    FakeClock,
    error_response,
    json_response,
    make_client,
    make_message,
)
from txtflow_cli import __version__
from txtflow_cli.cli import app
from txtflow_cli.client import doctor_from_env

runner = CliRunner()
VALID_ENV = {"TXTFLOW_BASE_URL": BASE_URL, "TXTFLOW_API_KEY": API_KEY}


def install_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler,
    *,
    sleep=None,
    clock=None,
    max_attempts: int = 3,
) -> None:
    monkeypatch.setattr(
        cli_module,
        "_build_client",
        lambda: make_client(
            handler,
            sleep=sleep,
            clock=clock,
            max_attempts=max_attempts,
        ),
    )


def valid_send_args(*extra: str) -> list[str]:
    return [
        "send",
        "--to",
        "+1 (555) 010-0001",
        "--body",
        BODY,
        "--idempotency-key",
        "order-1042",
        *extra,
    ]


class TestCommandSurface:
    def test_only_approved_commands_are_registered(self) -> None:
        command = get_command(app)
        assert command.name == "txtflow"
        assert set(command.commands) == {"version", "doctor", "preview", "send", "status"}

    def test_version_human_and_json_in_both_flag_positions(self) -> None:
        plain = runner.invoke(app, ["version"])
        assert plain.exit_code == 0
        assert plain.stdout.strip() == f"txtflow-cli {__version__}"

        for args in (["--json", "version"], ["version", "--json"]):
            result = runner.invoke(app, args)
            assert result.exit_code == 0
            assert json.loads(result.stdout) == {
                "name": "txtflow-cli",
                "version": __version__,
            }


class TestPreview:
    def test_preview_is_offline_and_shows_normalized_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_client() -> None:
            raise AssertionError("preview must not build an HTTP client")

        def forbid_send(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("preview must not make an HTTP request")

        monkeypatch.setattr(cli_module, "_build_client", forbid_client)
        monkeypatch.setattr(httpx.Client, "send", forbid_send)

        result = runner.invoke(
            app,
            [
                "preview",
                "--to",
                "+1 (555) 010-0001",
                "--body",
                f"  {BODY}  ",
                "--idempotency-key",
                "order-1042",
                "--device-id",
                DEVICE_ID,
                "--metadata",
                "orderId=1042",
                "--metadata",
                "source=cli",
            ],
            env={},
        )
        assert result.exit_code == 0, result.output
        assert "Preview only: no message was sent." in result.stdout
        assert f"To: {PHONE}" in result.stdout
        assert f"Characters: {len(BODY)}" in result.stdout
        assert "Idempotency-Key: order-1042" in result.stdout
        assert f"Device: {DEVICE_ID}" in result.stdout
        assert "Metadata: orderId=1042, source=cli" in result.stdout
        assert f"    {BODY}" in result.stdout

    def test_preview_json_matches_documented_shape(self) -> None:
        result = runner.invoke(
            app,
            [
                "--json",
                "preview",
                "--to",
                "+1 (555) 010-0001",
                "--body",
                BODY,
                "--idempotency-key",
                "order-1042",
                "--metadata",
                "orderId=1042",
            ],
            env={},
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "to": PHONE,
            "body": BODY,
            "characters": len(BODY),
            "idempotencyKey": "order-1042",
            "deviceId": None,
            "metadata": {"orderId": "1042"},
        }

    def test_preview_reads_body_file(self, tmp_path: Path) -> None:
        body_file = tmp_path / "message.txt"
        body_file.write_text("  File body text\n", encoding="utf-8")
        result = runner.invoke(
            app,
            [
                "preview",
                "--to",
                PHONE,
                "--body-file",
                str(body_file),
                "--idempotency-key",
                "file-1",
                "--json",
            ],
            env={},
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["body"] == "File body text"
        assert payload["characters"] == 14

    def test_preview_rejects_both_or_neither_body_source(self, tmp_path: Path) -> None:
        body_file = tmp_path / "message.txt"
        body_file.write_text("hello", encoding="utf-8")
        both = runner.invoke(
            app,
            [
                "preview",
                "--to",
                PHONE,
                "--body",
                "hello",
                "--body-file",
                str(body_file),
                "--idempotency-key",
                "k1",
            ],
            env={},
        )
        assert both.exit_code == 1
        assert "exactly one of --body or --body-file" in both.stderr

        neither = runner.invoke(
            app,
            ["preview", "--to", PHONE, "--idempotency-key", "k1"],
            env={},
        )
        assert neither.exit_code == 1
        assert "exactly one of --body or --body-file" in neither.stderr

    def test_preview_rejects_non_utf8_body_file(self, tmp_path: Path) -> None:
        body_file = tmp_path / "bad.txt"
        body_file.write_bytes(b"\xff\xfe\xfa")
        result = runner.invoke(
            app,
            [
                "preview",
                "--to",
                PHONE,
                "--body-file",
                str(body_file),
                "--idempotency-key",
                "k1",
            ],
            env={},
        )
        assert result.exit_code == 1
        assert "valid UTF-8" in result.stderr

    @pytest.mark.parametrize(
        ("args", "expected_error"),
        [
            (["--to", "123", "--body", BODY, "--idempotency-key", "k1"], "7 to 15 digits"),
            (["--to", PHONE, "--body", "   ", "--idempotency-key", "k1"], "body is required"),
            (["--to", PHONE, "--body", "a" * 4097, "--idempotency-key", "k1"], "4096"),
            (["--to", PHONE, "--body", BODY, "--idempotency-key", "k" * 65], "64"),
            (["--to", PHONE, "--body", BODY, "--idempotency-key", ""], "required"),
            (
                ["--to", PHONE, "--body", BODY, "--idempotency-key", "k1", "--device-id", "x"],
                "Device ID",
            ),
            (
                ["--to", PHONE, "--body", BODY, "--idempotency-key", "k1", "--metadata", "bad"],
                "KEY=VALUE",
            ),
            (
                [
                    "--to",
                    PHONE,
                    "--body",
                    BODY,
                    "--idempotency-key",
                    "k1",
                    "--metadata",
                    "a=1",
                    "--metadata",
                    "a=2",
                ],
                "Duplicate metadata key",
            ),
        ],
    )
    def test_preview_invalid_input_exits_nonzero(
        self, args: list[str], expected_error: str
    ) -> None:
        result = runner.invoke(app, ["preview", *args], env={})
        assert result.exit_code == 1
        assert expected_error in result.stderr

    def test_preview_invalid_input_never_echoes_secret_body(self) -> None:
        secret_body = "Your OTP is 998877"
        result = runner.invoke(
            app,
            ["preview", "--to", "123", "--body", secret_body, "--idempotency-key", "k1"],
            env={},
        )
        assert result.exit_code == 1
        assert secret_body not in result.output


class TestSend:
    def test_send_human_output_with_mocked_transport(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return json_response(201, make_message())

        install_transport(monkeypatch, handler)
        result = runner.invoke(
            app,
            [
                "send",
                "--to",
                "+1 (555) 010-0001",
                "--body",
                f"  {BODY}  ",
                "--idempotency-key",
                "order-1042",
                "--metadata",
                "orderId=1042",
            ],
            env=VALID_ENV,
        )
        assert result.exit_code == 0, result.output
        assert "Message accepted by TxtFlow." in result.stdout
        assert f"ID: {MESSAGE_ID}" in result.stdout
        assert f"To: {PHONE}" in result.stdout
        assert "Status: queued" in result.stdout
        assert "Replayed: no" in result.stdout
        assert f"Check status: txtflow status {MESSAGE_ID}" in result.stdout
        assert BODY not in result.stdout
        assert API_KEY not in result.output

        assert len(captured) == 1
        request = captured[0]
        assert request.method == "POST"
        assert str(request.url) == f"{BASE_URL}/v1/messages"
        assert request.headers["Authorization"] == f"Bearer {API_KEY}"
        assert request.headers["Idempotency-Key"] == "order-1042"
        assert json.loads(request.content) == {
            "to": PHONE,
            "body": BODY,
            "metadata": {"orderId": "1042"},
        }

    def test_send_human_replay_output(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, make_message(status="delivered"))

        install_transport(monkeypatch, handler)
        result = runner.invoke(app, valid_send_args(), env=VALID_ENV)
        assert result.exit_code == 0, result.output
        assert "Replayed existing message (no new SMS was sent)." in result.stdout
        assert "Replayed: yes" in result.stdout
        assert "Status: delivered" in result.stdout

    @pytest.mark.parametrize(
        "prefix",
        [["send", "--json"], ["--json", "send"]],
    )
    def test_send_json_output_in_both_flag_positions(
        self, monkeypatch: pytest.MonkeyPatch, prefix: list[str]
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(201, make_message())

        install_transport(monkeypatch, handler)
        args = [
            *prefix,
            "--to",
            "+1 (555) 010-0001",
            "--body",
            BODY,
            "--idempotency-key",
            "order-1042",
        ]
        result = runner.invoke(app, args, env=VALID_ENV)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "message": make_message(),
            "replayed": False,
        }

    def test_send_missing_env_is_clear_and_safe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        secret_body = "Sensitive OTP 554433"

        def forbid_send(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("no HTTP call should happen without config")

        monkeypatch.setattr(httpx.Client, "send", forbid_send)
        result = runner.invoke(
            app,
            [
                "send",
                "--to",
                PHONE,
                "--body",
                secret_body,
                "--idempotency-key",
                "k1",
            ],
            env={},
        )
        assert result.exit_code == 1
        assert "Missing required configuration" in result.stderr
        assert "TXTFLOW_BASE_URL" in result.stderr
        assert "TXTFLOW_API_KEY" in result.stderr
        assert secret_body not in result.output

    def test_send_missing_only_api_key_mentions_that_variable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_send(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("no HTTP call should happen without config")

        monkeypatch.setattr(httpx.Client, "send", forbid_send)
        result = runner.invoke(
            app,
            valid_send_args(),
            env={"TXTFLOW_BASE_URL": BASE_URL},
        )
        assert result.exit_code == 1
        assert "TXTFLOW_API_KEY" in result.stderr
        assert "TXTFLOW_BASE_URL" not in result.stderr

    def test_send_http_error_exit_1_safe_and_not_retried(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return error_response(400, "bad_request", "Enter a valid phone number.")

        install_transport(monkeypatch, handler, sleep=sleeps.append)
        result = runner.invoke(app, valid_send_args(), env=VALID_ENV)
        assert result.exit_code == 1
        assert "Error: Enter a valid phone number." in result.stderr
        assert API_KEY not in result.output
        assert BODY not in result.output
        assert calls == 1
        assert sleeps == []

    def test_send_5xx_exhausted_exit_1_no_secret_or_body_leak(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(503, text=f"raw server text {API_KEY} {BODY}")

        install_transport(monkeypatch, handler, sleep=sleeps.append)
        result = runner.invoke(app, valid_send_args(), env=VALID_ENV)
        assert result.exit_code == 1
        assert "Gave up after 3 attempts" in result.stderr
        assert API_KEY not in result.output
        assert BODY not in result.output
        assert "raw server text" not in result.output
        assert calls == 3
        assert sleeps == [1.0, 2.0]

    def test_send_missing_required_option_is_usage_error(self) -> None:
        result = runner.invoke(app, ["send", "--to", PHONE], env=VALID_ENV)
        assert result.exit_code == 2


class TestStatus:
    def test_status_human_sent_reminds_not_delivered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            assert request.url.path == f"/v1/messages/{MESSAGE_ID}"
            return json_response(
                200,
                make_message(
                    status="sent",
                    sentAt="2026-12-11T05:05:05+00:00",
                    attempts=1,
                ),
            )

        install_transport(monkeypatch, handler)
        result = runner.invoke(app, ["status", MESSAGE_ID], env=VALID_ENV)
        assert result.exit_code == 0, result.output
        assert f"ID: {MESSAGE_ID}" in result.stdout
        assert "Status: sent" in result.stdout
        assert f"To: {PHONE}" in result.stdout
        assert "Attempts: 1" in result.stdout
        assert "Sent at: 2026-12-11T05:05:05+00:00" in result.stdout
        assert "not a delivery confirmation" in result.stdout
        assert BODY not in result.stdout
        assert API_KEY not in result.output

    def test_status_human_failed_shows_failure_details(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(
                200,
                make_message(
                    status="failed",
                    failureCode="lease_expired",
                    errorMessage="The phone did not report a result in time.",
                    failedAt="2026-12-11T05:35:00+00:00",
                    attempts=3,
                ),
            )

        install_transport(monkeypatch, handler)
        result = runner.invoke(app, ["status", MESSAGE_ID], env=VALID_ENV)
        assert result.exit_code == 0, result.output
        assert "Status: failed" in result.stdout
        assert "Failure code: lease_expired" in result.stdout
        assert "Failure message: The phone did not report a result in time." in result.stdout
        assert "Failed at: 2026-12-11T05:35:00+00:00" in result.stdout
        assert "not a delivery confirmation" not in result.stdout

    def test_status_queued_mentions_not_delivered_yet(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, make_message(status="queued"))

        install_transport(monkeypatch, handler)
        result = runner.invoke(app, ["status", MESSAGE_ID], env=VALID_ENV)
        assert result.exit_code == 0, result.output
        assert 'has not reached "delivered" yet' in result.stdout

    def test_status_invalid_uuid_exits_1_without_http(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("HTTP should not be called")

        install_transport(monkeypatch, handler)
        result = runner.invoke(app, ["status", "not-a-uuid"], env=VALID_ENV)
        assert result.exit_code == 1
        assert "Message ID must be a valid UUID" in result.stderr

    @pytest.mark.parametrize(
        "prefix",
        [["status", "--json"], ["--json", "status"]],
    )
    def test_status_json_shape(self, monkeypatch: pytest.MonkeyPatch, prefix: list[str]) -> None:
        message = make_message(status="delivered")

        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, message)

        install_transport(monkeypatch, handler)
        result = runner.invoke(
            app,
            [*prefix, MESSAGE_ID],
            env=VALID_ENV,
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"message": message, "timedOut": False}

    def test_status_wait_json_timeout_returns_timed_out_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return json_response(200, make_message(status="sent"))

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.advance(seconds)

        install_transport(monkeypatch, handler, sleep=sleep, clock=clock)
        result = runner.invoke(
            app,
            [
                "status",
                MESSAGE_ID,
                "--wait",
                "--timeout",
                "12",
                "--interval",
                "5",
                "--json",
            ],
            env=VALID_ENV,
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["timedOut"] is True
        assert payload["message"]["status"] == "sent"
        assert len(calls) == 4
        assert sleeps == [5.0, 5.0, 2.0]

    def test_status_wait_stops_on_delivered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = FakeClock()
        statuses = ["queued", "sent", "delivered"]
        calls = 0
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            status = statuses[min(calls, len(statuses) - 1)]
            calls += 1
            return json_response(200, make_message(status=status))

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.advance(seconds)

        install_transport(monkeypatch, handler, sleep=sleep, clock=clock)
        result = runner.invoke(
            app,
            ["status", MESSAGE_ID, "--wait", "--timeout", "60", "--interval", "5"],
            env=VALID_ENV,
        )
        assert result.exit_code == 0, result.output
        assert "Status: delivered" in result.stdout
        assert "Timed out" not in result.stdout
        assert calls == 3
        assert sleeps == [5.0, 5.0]

    def test_status_wait_human_timeout_on_sent_prints_both_notes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = FakeClock()
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, make_message(status="sent"))

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.advance(seconds)

        install_transport(monkeypatch, handler, sleep=sleep, clock=clock)
        result = runner.invoke(
            app,
            ["status", MESSAGE_ID, "--wait", "--timeout", "6", "--interval", "5"],
            env=VALID_ENV,
        )
        assert result.exit_code == 0, result.output
        assert "Timed out waiting for a final status; last known status: sent." in result.stdout
        assert "not a delivery confirmation" in result.stdout
        assert sleeps == [5.0, 1.0]

    @pytest.mark.parametrize(
        ("option", "value"),
        [("--timeout", "0"), ("--timeout", "-1"), ("--interval", "0"), ("--interval", "-2")],
    )
    def test_status_wait_invalid_timing_exits_1_without_http(
        self, monkeypatch: pytest.MonkeyPatch, option: str, value: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("HTTP should not be called")

        install_transport(monkeypatch, handler)
        result = runner.invoke(
            app,
            ["status", MESSAGE_ID, "--wait", option, value],
            env=VALID_ENV,
        )
        assert result.exit_code == 1
        assert "greater than 0" in result.stderr

    def test_status_http_error_exits_1_safely(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return error_response(404, "not_found", "Message not found.")

        install_transport(monkeypatch, handler)
        result = runner.invoke(app, ["status", MESSAGE_ID], env=VALID_ENV)
        assert result.exit_code == 1
        assert "Error: Message not found." in result.stderr
        assert API_KEY not in result.output


class TestDoctorCommand:
    def test_doctor_human_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/health":
                return json_response(200, {"status": "ok"})
            return error_response(404, "not_found", "Message not found.")

        monkeypatch.setattr(
            cli_module,
            "doctor_from_env",
            lambda: doctor_from_env(
                env=VALID_ENV,
                transport=httpx.MockTransport(handler),
            ),
        )
        result = runner.invoke(app, ["doctor"], env={})
        assert result.exit_code == 0, result.output
        assert "Config: OK" in result.stdout
        assert "Health: OK" in result.stdout
        assert "Auth: OK - API key accepted (probe message not found)." in result.stdout
        assert "Result: OK" in result.stdout
        assert API_KEY not in result.output

    def test_doctor_human_failure_exit_1(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/health":
                return json_response(200, {"status": "ok"})
            return error_response(401, "unauthorized", "API key authentication failed.")

        monkeypatch.setattr(
            cli_module,
            "doctor_from_env",
            lambda: doctor_from_env(
                env=VALID_ENV,
                transport=httpx.MockTransport(handler),
            ),
        )
        result = runner.invoke(app, ["doctor"], env={})
        assert result.exit_code == 1
        assert "Auth: FAIL - API key authentication failed." in result.stdout
        assert "Result: FAILED" in result.stdout
        assert API_KEY not in result.output

    def test_doctor_json_success_and_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def ok_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/health":
                return json_response(200, {"status": "ok"})
            return error_response(404, "not_found", "Message not found.")

        monkeypatch.setattr(
            cli_module,
            "doctor_from_env",
            lambda: doctor_from_env(
                env=VALID_ENV,
                transport=httpx.MockTransport(ok_handler),
            ),
        )
        success = runner.invoke(app, ["doctor", "--json"], env={})
        assert success.exit_code == 0, success.output
        payload = json.loads(success.stdout)
        assert payload["ok"] is True
        assert payload["health"]["ok"] is True
        assert payload["auth"]["ok"] is True
        assert API_KEY not in success.output

        def bad_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/health":
                return json_response(200, {"status": "ok"})
            return error_response(403, "forbidden", "API key lacks the required scope.")

        monkeypatch.setattr(
            cli_module,
            "doctor_from_env",
            lambda: doctor_from_env(
                env=VALID_ENV,
                transport=httpx.MockTransport(bad_handler),
            ),
        )
        failure = runner.invoke(app, ["--json", "doctor"], env={})
        assert failure.exit_code == 1
        failure_payload = json.loads(failure.stdout)
        assert failure_payload["ok"] is False
        assert failure_payload["auth"]["ok"] is False
        assert failure_payload["auth"]["status"] == 403
        assert API_KEY not in failure.output

    def test_doctor_missing_env_json_reports_config_failure(self) -> None:
        result = runner.invoke(app, ["doctor", "--json"], env={})
        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["baseUrl"] is None
        assert payload["config"]["ok"] is False
        assert payload["health"]["skipped"] is True
        assert payload["auth"]["skipped"] is True

    def test_doctor_missing_env_human_reports_skipped(self) -> None:
        result = runner.invoke(app, ["doctor"], env={})
        assert result.exit_code == 1
        assert "Config: FAIL" in result.stdout
        assert "Health: SKIPPED" in result.stdout
        assert "Auth: SKIPPED" in result.stdout
        assert "Result: FAILED" in result.stdout
