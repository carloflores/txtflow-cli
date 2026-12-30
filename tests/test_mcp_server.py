from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import txtflow_cli.mcp_server as mcp_module
from tests.support import (
    API_KEY,
    BASE_URL,
    BODY,
    DEVICE_ID,
    MESSAGE_ID,
    PHONE,
    PROBE_MESSAGE_ID,
    FakeClock,
    error_response,
    json_response,
    make_client,
    make_message,
    request_json,
)
from txtflow_cli.mcp_server import mcp

EXPECTED_TOOLS = {
    "txtflow_doctor",
    "txtflow_preview_message",
    "txtflow_send_message",
    "txtflow_get_message",
    "txtflow_wait_for_message",
}


def list_tools():
    return asyncio.run(mcp.list_tools())


def call_tool_json(name: str, arguments: dict[str, Any]) -> Any:
    async def run() -> Any:
        result = await mcp.call_tool(name, arguments)
        assert result.is_error is False
        return json.loads(result.content[0].text)

    return asyncio.run(run())


def call_tool_error(name: str, arguments: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(mcp.call_tool(name, arguments))
    return str(excinfo.value)


def install_client(
    monkeypatch: pytest.MonkeyPatch,
    handler,
    *,
    clock: FakeClock | None = None,
    sleeps: list[float] | None = None,
    config=None,
) -> None:
    def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)
        if clock is not None:
            clock.advance(seconds)

    def build() -> Any:
        return make_client(
            handler,
            config=config,
            sleep=sleep,
            clock=clock,
        )

    monkeypatch.setattr(mcp_module, "_build_client", build)


class TestToolRegistration:
    def test_exactly_the_five_tools_are_registered(self) -> None:
        names = {tool.name for tool in list_tools()}
        assert names == EXPECTED_TOOLS

    def test_descriptions_include_required_safety_language(self) -> None:
        by_name = {tool.name: (tool.description or "") for tool in list_tools()}

        send = by_name["txtflow_send_message"].lower()
        for phrase in (
            "real sms",
            "paired android phone",
            "explicit owner approval",
            "exact recipient",
            "exact body",
            "one recipient only",
            "never bulk",
            "scheduled",
            "use preview first",
            "status 'sent' is not delivered",
        ):
            assert phrase in send

        preview = by_name["txtflow_preview_message"].lower()
        assert "makes no network call" in preview
        assert "sends no sms" in preview

        get = by_name["txtflow_get_message"].lower()
        assert "read-only" in get
        assert "status 'sent' is not delivered" in get
        assert "failurecode" in get

        wait = by_name["txtflow_wait_for_message"].lower()
        assert "read-only" in wait
        assert "status 'sent' is not delivered" in wait
        assert "between 5 and 300" in wait
        assert "never sends or retries an sms" in wait

        doctor = by_name["txtflow_doctor"].lower()
        assert "/api/health" in doctor
        assert "sends no sms" in doctor
        assert "never returns the api key" in doctor


class TestPreviewTool:
    def test_preview_is_offline_normalizes_and_returns_shape(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_client() -> None:
            raise AssertionError("preview must not build an HTTP client")

        monkeypatch.setattr(mcp_module, "_build_client", forbid_client)
        result = mcp_module.txtflow_preview_message(
            to="+1 (555) 010-0001",
            body=f"  {BODY}  ",
            idempotency_key=" order-1042 ",
            device_id=DEVICE_ID.upper(),
            metadata={"orderId": "1042"},
        )
        assert result == {
            "to": PHONE,
            "body": BODY,
            "characters": len(BODY),
            "idempotencyKey": "order-1042",
            "deviceId": DEVICE_ID,
            "metadata": {"orderId": "1042"},
        }
        assert API_KEY not in json.dumps(result)

    def test_preview_through_mcp_call_tool(self) -> None:
        result = call_tool_json(
            "txtflow_preview_message",
            {
                "to": "+1 (555) 010-0001",
                "body": BODY,
                "idempotency_key": "order-1042",
            },
        )
        assert result == {
            "to": PHONE,
            "body": BODY,
            "characters": len(BODY),
            "idempotencyKey": "order-1042",
            "deviceId": None,
            "metadata": None,
        }

    def test_preview_invalid_input_raises_safe_tool_error(self) -> None:
        secret_body = "Your OTP is 445566"
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_preview_message(
                to="123",
                body=secret_body,
                idempotency_key="k1",
            )
        assert "7 to 15 digits" in str(excinfo.value)
        assert secret_body not in str(excinfo.value)

        via_protocol = call_tool_error(
            "txtflow_preview_message",
            {"to": "123", "body": secret_body, "idempotency_key": "k1"},
        )
        assert "7 to 15 digits" in via_protocol
        assert secret_body not in via_protocol


class TestDoctorTool:
    def test_doctor_without_env_returns_structured_failure(self) -> None:
        result = mcp_module.txtflow_doctor()
        assert result["ok"] is False
        assert result["baseUrl"] is None
        assert result["config"]["ok"] is False
        assert "TXTFLOW_BASE_URL" in result["config"]["message"]
        assert result["health"]["skipped"] is True
        assert result["auth"]["skipped"] is True
        assert API_KEY not in json.dumps(result)

    def test_doctor_configured_success_through_mcp_call_tool(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/api/health":
                assert "Authorization" not in request.headers
                return json_response(200, {"status": "ok"})
            assert request.url.path == f"/v1/messages/{PROBE_MESSAGE_ID}"
            assert request.headers["Authorization"] == f"Bearer {API_KEY}"
            return error_response(404, "not_found", "Message not found.")

        from txtflow_cli.client import doctor_from_env

        monkeypatch.setattr(
            mcp_module,
            "doctor_from_env",
            lambda: doctor_from_env(
                env={"TXTFLOW_BASE_URL": BASE_URL, "TXTFLOW_API_KEY": API_KEY},
                transport=httpx.MockTransport(handler),
            ),
        )
        result = call_tool_json("txtflow_doctor", {})
        assert result["ok"] is True
        assert result["config"]["ok"] is True
        assert result["health"]["ok"] is True
        assert result["auth"]["ok"] is True
        assert result["auth"]["status"] == 404
        assert len(requests) == 2
        assert all(request.method == "GET" for request in requests)
        assert API_KEY not in json.dumps(result)

    def test_doctor_failed_probe_through_call_tool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/health":
                return json_response(200, {"status": "ok"})
            return error_response(401, "unauthorized", "API key authentication failed.")

        from txtflow_cli.client import doctor_from_env

        monkeypatch.setattr(
            mcp_module,
            "doctor_from_env",
            lambda: doctor_from_env(
                env={"TXTFLOW_BASE_URL": BASE_URL, "TXTFLOW_API_KEY": API_KEY},
                transport=httpx.MockTransport(handler),
            ),
        )
        result = call_tool_json("txtflow_doctor", {})
        assert result["ok"] is False
        assert result["health"]["ok"] is True
        assert result["auth"]["ok"] is False
        assert result["auth"]["status"] == 401
        assert API_KEY not in json.dumps(result)


class TestSendTool:
    def test_send_tool_sends_normalized_request_and_returns_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return json_response(201, make_message())

        install_client(monkeypatch, handler)
        result = mcp_module.txtflow_send_message(
            to="+1 (555) 010-0001",
            body=f"  {BODY}  ",
            idempotency_key=" order-1042 ",
            metadata={"orderId": "1042"},
        )
        assert result == {
            "message": make_message(),
            "replayed": False,
        }
        assert len(captured) == 1
        request = captured[0]
        assert request.method == "POST"
        assert str(request.url) == f"{BASE_URL}/v1/messages"
        assert request.headers["Authorization"] == f"Bearer {API_KEY}"
        assert request.headers["Idempotency-Key"] == "order-1042"
        assert request_json(request) == {
            "to": PHONE,
            "body": BODY,
            "metadata": {"orderId": "1042"},
        }

    def test_send_tool_replay_and_call_tool_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, make_message(status="delivered"))

        install_client(monkeypatch, handler)
        result = call_tool_json(
            "txtflow_send_message",
            {
                "to": PHONE,
                "body": BODY,
                "idempotency_key": "order-1042",
            },
        )
        assert result == {
            "message": make_message(status="delivered"),
            "replayed": True,
        }

    def test_send_tool_invalid_input_does_not_build_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_client() -> None:
            raise AssertionError("invalid input must fail before config or network")

        monkeypatch.setattr(mcp_module, "_build_client", forbid_client)
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_send_message(
                to="123",
                body="Sensitive body 998877",
                idempotency_key="k1",
            )
        assert "7 to 15 digits" in str(excinfo.value)
        assert "Sensitive body" not in str(excinfo.value)

        via_protocol = call_tool_error(
            "txtflow_send_message",
            {"to": "123", "body": "Sensitive body 998877", "idempotency_key": "k1"},
        )
        assert "7 to 15 digits" in via_protocol
        assert "Sensitive body" not in via_protocol

    def test_send_tool_missing_env_returns_safe_tool_error(self) -> None:
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_send_message(
                to=PHONE,
                body=BODY,
                idempotency_key="order-1042",
            )
        message = str(excinfo.value)
        assert "Missing required configuration" in message
        assert "TXTFLOW_BASE_URL" in message
        assert "TXTFLOW_API_KEY" in message
        assert BODY not in message
        assert API_KEY not in message

    def test_send_tool_api_error_is_safe_and_no_retry_for_4xx(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return error_response(400, "bad_request", "Enter a valid phone number.")

        install_client(monkeypatch, handler, sleeps=sleeps)
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_send_message(PHONE, BODY, "order-1042")
        assert "Enter a valid phone number." in str(excinfo.value)
        assert API_KEY not in str(excinfo.value)
        assert BODY not in str(excinfo.value)
        assert calls == 1
        assert sleeps == []

    def test_send_tool_5xx_exhausted_is_safe_and_bounded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(503, text=f"raw {API_KEY} {BODY}")

        install_client(monkeypatch, handler, sleeps=sleeps)
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_send_message(PHONE, BODY, "order-1042")
        text = str(excinfo.value)
        assert "Gave up after 3 attempts" in text
        assert "raw" not in text
        assert API_KEY not in text
        assert BODY not in text
        assert calls == 3
        assert sleeps == [1.0, 2.0]


class TestGetTool:
    def test_get_tool_returns_message_and_timed_out_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[httpx.Request] = []
        payload = make_message(status="sent", sentAt="2026-12-11T05:05:05+00:00")

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return json_response(200, payload)

        install_client(monkeypatch, handler)
        result = mcp_module.txtflow_get_message(MESSAGE_ID.upper())
        assert result == {"message": payload, "timedOut": False}
        assert len(captured) == 1
        request = captured[0]
        assert request.method == "GET"
        assert str(request.url) == f"{BASE_URL}/v1/messages/{MESSAGE_ID}"
        assert request.headers["Authorization"] == f"Bearer {API_KEY}"
        assert "Idempotency-Key" not in request.headers

    def test_get_tool_through_call_tool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        payload = make_message(
            status="failed",
            failureCode="lease_expired",
            errorMessage="The phone did not report a result in time.",
            failedAt="2026-12-11T05:35:00+00:00",
            attempts=3,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, payload)

        install_client(monkeypatch, handler)
        result = call_tool_json("txtflow_get_message", {"message_id": MESSAGE_ID})
        assert result == {"message": payload, "timedOut": False}

    def test_get_tool_invalid_uuid_does_not_build_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_client() -> None:
            raise AssertionError("invalid input must fail before config or network")

        monkeypatch.setattr(mcp_module, "_build_client", forbid_client)
        with pytest.raises(ToolError, match="valid UUID"):
            mcp_module.txtflow_get_message("not-a-uuid")

    def test_get_tool_api_error_returns_tool_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return error_response(404, "not_found", "Message not found.")

        install_client(monkeypatch, handler)
        with pytest.raises(ToolError, match="Message not found"):
            mcp_module.txtflow_get_message(MESSAGE_ID)
        assert calls == 1

    def test_get_tool_missing_env_returns_tool_error(self) -> None:
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_get_message(MESSAGE_ID)
        assert "Missing required configuration" in str(excinfo.value)


def _wait_handler(statuses: list[str], calls: list[str], overrides: dict[str, Any] | None = None):
    extra = overrides or {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        status = statuses[min(len(calls), len(statuses) - 1)]
        calls.append(status)
        return json_response(200, make_message(status=status, **extra))

    return handler


class TestWaitTool:
    def test_wait_tool_stops_on_delivered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []
        install_client(
            monkeypatch,
            _wait_handler(["queued", "sent", "delivered"], calls),
            clock=clock,
            sleeps=sleeps,
        )
        result = mcp_module.txtflow_wait_for_message(
            MESSAGE_ID,
            timeout_seconds=60,
            interval_seconds=5,
        )
        assert result["timedOut"] is False
        assert result["message"]["status"] == "delivered"
        assert calls == ["queued", "sent", "delivered"]
        assert sleeps == [5.0, 5.0]

    def test_wait_tool_stops_on_failed_and_preserves_failure_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []
        install_client(
            monkeypatch,
            _wait_handler(
                ["fetched", "failed"],
                calls,
                overrides={
                    "failureCode": "lease_expired",
                    "errorMessage": "The phone did not report a result in time.",
                },
            ),
            clock=clock,
            sleeps=sleeps,
        )
        result = mcp_module.txtflow_wait_for_message(MESSAGE_ID)
        assert result["timedOut"] is False
        assert result["message"]["status"] == "failed"
        assert result["message"]["failureCode"] == "lease_expired"
        assert calls == ["fetched", "failed"]
        assert sleeps == [5.0]

    def test_wait_tool_times_out_on_sent_with_last_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []
        install_client(
            monkeypatch,
            _wait_handler(["sent"], calls),
            clock=clock,
            sleeps=sleeps,
        )
        result = mcp_module.txtflow_wait_for_message(
            MESSAGE_ID,
            timeout_seconds=12,
            interval_seconds=5,
        )
        assert result["timedOut"] is True
        assert result["message"]["status"] == "sent"
        assert calls == ["sent", "sent", "sent", "sent"]
        assert sleeps == [5.0, 5.0, 2.0]
        assert clock.now == 12.0

    def test_wait_tool_through_call_tool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []
        install_client(
            monkeypatch,
            _wait_handler(["queued", "delivered"], calls),
            clock=clock,
            sleeps=sleeps,
        )
        result = call_tool_json(
            "txtflow_wait_for_message",
            {
                "message_id": MESSAGE_ID,
                "timeout_seconds": 30,
                "interval_seconds": 2,
            },
        )
        assert result["timedOut"] is False
        assert result["message"]["status"] == "delivered"
        assert sleeps == [2.0]

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"timeout_seconds": 4.9}, "between 5 and 300"),
            ({"timeout_seconds": 0}, "greater than 0"),
            ({"timeout_seconds": -1}, "greater than 0"),
            ({"timeout_seconds": 300.1}, "between 5 and 300"),
            ({"interval_seconds": 0.1}, "between 0.5 and 300"),
            ({"interval_seconds": 0}, "greater than 0"),
            ({"interval_seconds": 301}, "between 0.5 and 300"),
        ],
    )
    def test_wait_tool_rejects_out_of_range_timing_before_client(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kwargs: dict[str, float],
        expected: str,
    ) -> None:
        def forbid_client() -> None:
            raise AssertionError("invalid input must fail before config or network")

        monkeypatch.setattr(mcp_module, "_build_client", forbid_client)
        with pytest.raises(ToolError, match=expected):
            mcp_module.txtflow_wait_for_message(MESSAGE_ID, **kwargs)

    @pytest.mark.parametrize("timeout", [5, 300])
    def test_wait_tool_accepts_timeout_boundaries(
        self, monkeypatch: pytest.MonkeyPatch, timeout: float
    ) -> None:
        clock = FakeClock()
        calls: list[str] = []
        install_client(
            monkeypatch,
            _wait_handler(["delivered"], calls),
            clock=clock,
            sleeps=[],
        )
        result = mcp_module.txtflow_wait_for_message(
            MESSAGE_ID,
            timeout_seconds=timeout,
            interval_seconds=5,
        )
        assert result["timedOut"] is False
        assert calls == ["delivered"]

    def test_wait_tool_invalid_uuid_does_not_build_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_client() -> None:
            raise AssertionError("invalid input must fail before config or network")

        monkeypatch.setattr(mcp_module, "_build_client", forbid_client)
        with pytest.raises(ToolError, match="valid UUID"):
            mcp_module.txtflow_wait_for_message("bad")

    def test_wait_tool_api_error_during_poll_returns_tool_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = FakeClock()
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return json_response(200, make_message(status="queued"))
            return error_response(404, "not_found", "Message not found.")

        install_client(monkeypatch, handler, clock=clock, sleeps=[])
        with pytest.raises(ToolError, match="Message not found"):
            mcp_module.txtflow_wait_for_message(
                MESSAGE_ID,
                timeout_seconds=30,
                interval_seconds=5,
            )
        assert calls == 2

    def test_wait_tool_missing_env_returns_tool_error(self) -> None:
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_wait_for_message(MESSAGE_ID)
        assert "Missing required configuration" in str(excinfo.value)
