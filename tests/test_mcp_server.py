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
    make_config,
    make_message,
    request_json,
)
from txtflow_cli.mcp_server import mcp
from txtflow_cli.models import Message

EXPECTED_TOOLS = {
    "txtflow_doctor",
    "txtflow_preview_message",
    "txtflow_send_message",
    "txtflow_get_message",
    "txtflow_wait_for_message",
}
OTHER_PHONE = "+15550100099"
SENSITIVE_MESSAGE_KEYS = {
    "body",
    "metadata",
    "phoneNumber",
    "deviceId",
    "deviceName",
    "occurredAt",
    "retryOfId",
}


def minimal(message: dict[str, Any]) -> dict[str, Any]:
    return Message.from_api(message).to_status_dict()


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


class TestProfileResolverInMcp:
    def test_mcp_build_client_uses_saved_profile_and_env_wins(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import txtflow_cli.profiles as profiles

        profiles.save_profile(
            server_url="https://profile.txtflow.test",
            workspace={
                "id": "11111111-1111-4111-8111-111111111111",
                "name": "Personal",
                "role": "owner",
            },
            api_key={
                "id": "22222222-2222-4222-8222-222222222222",
                "name": "CLI key",
                "prefix": "tf_live_prof",
                "lastFour": "1234",
                "scopes": ["messages:read"],
            },
            device=None,
            created_at="2026-12-30T00:00:00Z",
            secret="tf_live_profile_secret_1234567890",
        )
        client = mcp_module._build_client()
        try:
            assert client.base_url == "https://profile.txtflow.test"
            assert client._config.source == "profile"
            assert client._config.read_only_scope is True
        finally:
            client.close()

        monkeypatch.setenv("TXTFLOW_BASE_URL", BASE_URL)
        monkeypatch.setenv("TXTFLOW_API_KEY", API_KEY)
        env_client = mcp_module._build_client()
        try:
            assert env_client.base_url == BASE_URL
            assert env_client._config.source == "environment"
            assert env_client._config.read_only_scope is False
        finally:
            env_client.close()


class TestToolRegistration:
    def test_exactly_the_five_tools_are_registered(self) -> None:
        names = {tool.name for tool in list_tools()}
        assert names == EXPECTED_TOOLS

    def test_server_instructions_scope_reply_and_consent_limitations_correctly(self) -> None:
        instructions = (mcp.instructions or "").lower()
        assert "txtflow itself can receive inbound sms and dashboard replies" in instructions
        assert (
            "this cli/mcp and txtflow's public api v1 cannot read replies, contacts, or threads"
            in instructions
        )
        assert "check the operator's stop/opt-out suppression list" in instructions
        assert "outside this tool" in instructions
        assert "cannot receive" not in instructions

    def test_descriptions_include_required_safety_language(self) -> None:
        by_name = {tool.name: (tool.description or "") for tool in list_tools()}

        send = by_name["txtflow_send_message"].lower()
        for phrase in (
            "real sms",
            "paired android phone",
            "explicit per-call owner approval",
            "exact previewed recipient",
            "exact body",
            "idempotency key",
            "device and metadata",
            "one recipient only",
            "never bulk",
            "scheduled",
            "use preview first",
            "status 'sent' is not delivered",
            "annotations are hints only",
            "cannot prove approval",
            "txtflow_read_only",
            "without body, metadata, phone number or device fields",
            "metadata key 'source' is reserved by txtflow and rejected",
            "the api adds source=api internally",
        ):
            assert phrase in send

        preview = by_name["txtflow_preview_message"].lower()
        assert "makes no network call" in preview
        assert "sends no sms" in preview
        assert "sensitive" in preview
        assert "approving owner" in preview
        assert "template placeholders" in preview
        assert "reserved metadata" in preview
        assert "the api adds source=api internally" in preview

        get = by_name["txtflow_get_message"].lower()
        assert "read-only" in get
        assert "status 'sent' is not delivered" in get
        assert "failurecode" in get
        assert "without body, metadata, phone number or device fields" in get

        wait = by_name["txtflow_wait_for_message"].lower()
        assert "read-only" in wait
        assert "status 'sent' is not delivered" in wait
        assert "between 5 and 300" in wait
        assert "between 2 and 300" in wait
        assert "polling budget" in wait
        assert "not a hard process deadline" in wait
        assert "per connect, read, write and pool phase" in wait
        assert "host tool timeout" in wait
        assert "max 300s" in wait
        assert "never sends or retries an sms" in wait
        assert "without body, metadata, phone number or device fields" in wait

        doctor = by_name["txtflow_doctor"].lower()
        assert "/api/health" in doctor
        assert "sends no sms" in doctor
        assert "never returns the api key" in doctor
        assert "read access only" in doctor
        assert "messages:write" in doctor
        assert "only http 404" in doctor

    def test_every_tool_has_official_annotations_and_titles(self) -> None:
        by_name = {tool.name: tool for tool in list_tools()}

        expected_read_only = {
            "txtflow_doctor": ("TxtFlow Doctor", True),
            "txtflow_preview_message": ("Preview TxtFlow Message", False),
            "txtflow_get_message": ("Get TxtFlow Message Status", True),
            "txtflow_wait_for_message": ("Wait for TxtFlow Message", True),
        }
        for name, (title, open_world) in expected_read_only.items():
            annotations = by_name[name].annotations
            assert annotations is not None, name
            assert annotations.title == title
            assert by_name[name].title == title
            assert annotations.read_only_hint is True
            assert annotations.destructive_hint is False
            assert annotations.idempotent_hint is True
            assert annotations.open_world_hint is open_world
            wire = annotations.model_dump(by_alias=True, exclude_none=True)
            assert wire["readOnlyHint"] is True
            assert wire["destructiveHint"] is False

        send = by_name["txtflow_send_message"]
        annotations = send.annotations
        assert annotations is not None
        assert annotations.title == "Send TxtFlow SMS"
        assert send.title == "Send TxtFlow SMS"
        assert annotations.read_only_hint is False
        assert annotations.destructive_hint is True
        assert annotations.idempotent_hint is True
        assert annotations.open_world_hint is True
        wire = annotations.model_dump(by_alias=True, exclude_none=True)
        assert wire["readOnlyHint"] is False
        assert wire["destructiveHint"] is True
        assert wire["idempotentHint"] is True
        assert wire["openWorldHint"] is True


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

    def test_preview_works_when_read_only_env_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TXTFLOW_READ_ONLY", "1")
        result = call_tool_json(
            "txtflow_preview_message",
            {
                "to": PHONE,
                "body": BODY,
                "idempotency_key": "order-1042",
            },
        )
        assert result["to"] == PHONE
        assert result["body"] == BODY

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

    @pytest.mark.parametrize(
        "body",
        ["Hello [name]", "Hello {name}", "Hello {{name}}"],
    )
    def test_preview_template_placeholder_raises_safe_tool_error(self, body: str) -> None:
        secret_body = f"Your OTP {body} is 998877"
        via_protocol = call_tool_error(
            "txtflow_preview_message",
            {"to": PHONE, "body": secret_body, "idempotency_key": "k1"},
        )
        assert "exact preview is impossible" in via_protocol
        assert "Your OTP" not in via_protocol
        assert "998877" not in via_protocol

    @pytest.mark.parametrize("value", ["cli", "api", "secret-tag-998877"])
    def test_preview_reserved_source_metadata_is_safe_tool_error_without_client(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        def forbid_client() -> None:
            raise AssertionError("reserved metadata must fail before config or network")

        monkeypatch.setattr(mcp_module, "_build_client", forbid_client)
        arguments = {
            "to": PHONE,
            "body": BODY,
            "idempotency_key": "order-1042",
            "metadata": {"orderId": "1042", "source": value},
        }
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_preview_message(
                to=PHONE,
                body=BODY,
                idempotency_key="order-1042",
                metadata={"orderId": "1042", "source": value},
            )
        texts = [str(excinfo.value), call_tool_error("txtflow_preview_message", arguments)]
        for text in texts:
            assert "Metadata key 'source' is reserved by TxtFlow and cannot be supplied." in text
            assert value not in text
            assert BODY not in text
            assert "1042" not in text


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

    def test_doctor_with_read_only_env_still_works(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/health":
                return json_response(200, {"status": "ok"})
            return error_response(404, "not_found", "Message not found.")

        from txtflow_cli.client import doctor_from_env

        monkeypatch.setattr(
            mcp_module,
            "doctor_from_env",
            lambda: doctor_from_env(
                env={
                    "TXTFLOW_BASE_URL": BASE_URL,
                    "TXTFLOW_API_KEY": API_KEY,
                    "TXTFLOW_READ_ONLY": "1",
                },
                transport=httpx.MockTransport(handler),
            ),
        )
        result = call_tool_json("txtflow_doctor", {})
        assert result["ok"] is True
        assert result["auth"]["ok"] is True

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://[::1",
            "https://127.0.0.1:bad",
            "https://example.com:abc",
            "https://example.com?",
            "https://example.com#",
        ],
    )
    def test_doctor_invalid_url_returns_structured_failure(
        self, monkeypatch: pytest.MonkeyPatch, base_url: str
    ) -> None:
        monkeypatch.setenv("TXTFLOW_BASE_URL", base_url)
        monkeypatch.setenv("TXTFLOW_API_KEY", API_KEY)
        result = mcp_module.txtflow_doctor()
        assert result["ok"] is False
        assert result["baseUrl"] is None
        assert result["config"]["ok"] is False
        assert result["health"]["skipped"] is True
        assert result["auth"]["skipped"] is True
        assert API_KEY not in json.dumps(result)
        assert "UnexpectedToolError" not in json.dumps(result)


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
            "message": minimal(make_message()),
            "replayed": False,
            "idempotencyKey": "order-1042",
        }
        assert SENSITIVE_MESSAGE_KEYS.isdisjoint(result["message"])
        assert BODY not in json.dumps(result)
        assert PHONE not in json.dumps(result)
        assert "orderId" not in json.dumps(result)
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
            "message": minimal(make_message(status="delivered")),
            "replayed": True,
            "idempotencyKey": "order-1042",
        }
        assert SENSITIVE_MESSAGE_KEYS.isdisjoint(result["message"])
        assert BODY not in json.dumps(result)
        assert PHONE not in json.dumps(result)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"phoneNumber": OTHER_PHONE},
            {"body": "Different body"},
            {"deviceId": "11111111-2222-4333-8444-555555555555"},
            {"metadata": {"source": "api", "orderId": "9999"}},
        ],
    )
    def test_send_tool_replay_mismatch_is_safe_tool_error(
        self, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
    ) -> None:
        other_device = "11111111-2222-4333-8444-555555555555"

        def handler(request: httpx.Request) -> httpx.Response:
            payload = make_message(
                deviceId=DEVICE_ID,
                metadata={"source": "api", "orderId": "1042"},
            )
            payload.update(overrides)
            return json_response(200, payload)

        install_client(monkeypatch, handler)
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_send_message(
                PHONE,
                BODY,
                "order-1042",
                device_id=DEVICE_ID,
                metadata={"orderId": "1042"},
            )
        text = str(excinfo.value)
        assert "already used for a different message" in text
        assert "No new SMS was sent" in text
        assert "do not reuse this key" in text
        for secret in (
            API_KEY,
            BODY,
            PHONE,
            OTHER_PHONE,
            DEVICE_ID,
            other_device,
            "Different body",
            "9999",
            "1042",
        ):
            assert secret not in text

    def test_send_tool_201_mismatch_is_safe_tool_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            body = "Different body"
            return json_response(201, make_message(body=body))

        install_client(monkeypatch, handler)
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_send_message(PHONE, BODY, "order-1042")
        text = str(excinfo.value)
        assert "does not match the request" in text
        assert "Check TxtFlow before retrying with the same idempotency key" in text
        for secret in (API_KEY, BODY, PHONE, "Different body"):
            assert secret not in text

    @pytest.mark.parametrize("body", ["Hello [name]", "Hello {name}", "Hello {{name}}"])
    def test_send_tool_template_placeholder_is_safe_tool_error(
        self, monkeypatch: pytest.MonkeyPatch, body: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("HTTP should not be called")

        install_client(monkeypatch, handler)
        secret_body = f"Your OTP {body} is 998877"
        via_protocol = call_tool_error(
            "txtflow_send_message",
            {"to": PHONE, "body": secret_body, "idempotency_key": "order-1042"},
        )
        assert "exact preview is impossible" in via_protocol
        assert "Your OTP" not in via_protocol
        assert "998877" not in via_protocol

    @pytest.mark.parametrize("value", ["cli", "api", "secret-tag-998877"])
    def test_send_reserved_source_metadata_is_safe_tool_error_without_client(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        def forbid_client() -> None:
            raise AssertionError("reserved metadata must fail before config or network")

        def forbid_send(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("reserved metadata must make no HTTP request")

        monkeypatch.setattr(mcp_module, "_build_client", forbid_client)
        monkeypatch.setattr(httpx.Client, "send", forbid_send)
        arguments = {
            "to": PHONE,
            "body": BODY,
            "idempotency_key": "order-1042",
            "metadata": {"orderId": "1042", "source": value},
        }
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_send_message(
                to=PHONE,
                body=BODY,
                idempotency_key="order-1042",
                metadata={"orderId": "1042", "source": value},
            )
        texts = [str(excinfo.value), call_tool_error("txtflow_send_message", arguments)]
        for text in texts:
            assert "Metadata key 'source' is reserved by TxtFlow and cannot be supplied." in text
            assert value not in text
            assert BODY not in text
            assert "1042" not in text
            assert API_KEY not in text

    @pytest.mark.parametrize("status_code", [200, 201])
    def test_send_tool_reserved_source_never_reaches_200_or_201_mismatch(
        self, monkeypatch: pytest.MonkeyPatch, status_code: int
    ) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return json_response(
                status_code,
                make_message(metadata={"source": "api", "orderId": "1042"}),
            )

        install_client(monkeypatch, handler)
        text = call_tool_error(
            "txtflow_send_message",
            {
                "to": PHONE,
                "body": BODY,
                "idempotency_key": "order-1042",
                "metadata": {"orderId": "1042", "source": "cli"},
            },
        )
        assert "Metadata key 'source' is reserved by TxtFlow and cannot be supplied." in text
        assert "already used for a different message" not in text
        assert "does not match the request" not in text
        assert "cli" not in text
        assert BODY not in text
        assert calls == 0

    def test_send_tool_blocked_when_read_only_env_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_send(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("no HTTP call should happen in read-only mode")

        monkeypatch.setenv("TXTFLOW_BASE_URL", BASE_URL)
        monkeypatch.setenv("TXTFLOW_API_KEY", API_KEY)
        monkeypatch.setenv("TXTFLOW_READ_ONLY", "1")
        monkeypatch.setattr(httpx.Client, "send", forbid_send)
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_send_message(PHONE, BODY, "order-1042")
        text = str(excinfo.value)
        assert "TXTFLOW_READ_ONLY" in text
        assert "real SMS sends are disabled" in text
        assert API_KEY not in text
        assert BODY not in text

        via_protocol = call_tool_error(
            "txtflow_send_message",
            {"to": PHONE, "body": BODY, "idempotency_key": "order-1042"},
        )
        assert "TXTFLOW_READ_ONLY" in via_protocol
        assert BODY not in via_protocol

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://[::1",
            "https://127.0.0.1:bad",
            "https://example.com:abc",
            "https://example.com?",
            "https://example.com#",
        ],
    )
    def test_send_tool_invalid_base_url_is_safe_tool_error(
        self, monkeypatch: pytest.MonkeyPatch, base_url: str
    ) -> None:
        def forbid_send(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("no HTTP call should happen with an invalid URL")

        monkeypatch.setenv("TXTFLOW_BASE_URL", base_url)
        monkeypatch.setenv("TXTFLOW_API_KEY", API_KEY)
        monkeypatch.setattr(httpx.Client, "send", forbid_send)
        with pytest.raises(ToolError) as excinfo:
            mcp_module.txtflow_send_message(PHONE, BODY, "order-1042")
        text = str(excinfo.value)
        assert "TXTFLOW_BASE_URL" in text
        assert "Traceback" not in text
        assert "InvalidURL" not in text
        assert "UnexpectedToolError" not in text
        assert API_KEY not in text
        assert BODY not in text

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
        assert "Gave up after 3 attempts (HTTP 503)." in text
        assert (
            "The outcome is unknown. Do not switch keys. Check the message status if you have a "
            "message ID, or rerun send with the exact same recipient, body, and idempotency key."
        ) in text
        assert "rate-limited" not in text
        assert "raw" not in text
        assert API_KEY not in text
        assert BODY not in text
        assert calls == 3
        assert sleeps == [1.0, 2.0]

    def test_send_tool_429_exhausted_is_safe_and_bounded_via_protocol(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return error_response(
                429,
                "too_many_requests",
                f"Rate limit exceeded. {API_KEY} {BODY}",
                headers={"Retry-After": "2"},
            )

        install_client(monkeypatch, handler, sleeps=sleeps)
        text = call_tool_error(
            "txtflow_send_message",
            {"to": PHONE, "body": BODY, "idempotency_key": "order-1042"},
        )
        assert "Gave up after 3 attempts (HTTP 429)." in text
        assert "TxtFlow rate-limited this attempt." in text
        assert (
            "Wait before retrying with the exact same idempotency key and payload. "
            "Do not switch keys."
        ) in text
        assert "outcome is unknown" not in text
        assert API_KEY not in text
        assert BODY not in text
        assert PHONE not in text
        assert calls == 3
        assert sleeps == [2.0, 2.0]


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
        assert result == {"message": minimal(payload), "timedOut": False}
        assert SENSITIVE_MESSAGE_KEYS.isdisjoint(result["message"])
        assert BODY not in json.dumps(result)
        assert PHONE not in json.dumps(result)
        assert "orderId" not in json.dumps(result)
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
        assert result == {"message": minimal(payload), "timedOut": False}
        assert SENSITIVE_MESSAGE_KEYS.isdisjoint(result["message"])

    def test_get_tool_works_in_read_only_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, make_message(status="delivered"))

        install_client(monkeypatch, handler, config=make_config(read_only=True))
        result = mcp_module.txtflow_get_message(MESSAGE_ID)
        assert result["message"]["status"] == "delivered"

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
        assert SENSITIVE_MESSAGE_KEYS.isdisjoint(result["message"])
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
        assert SENSITIVE_MESSAGE_KEYS.isdisjoint(result["message"])
        assert calls == ["sent", "sent", "sent"]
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
        assert SENSITIVE_MESSAGE_KEYS.isdisjoint(result["message"])
        assert sleeps == [2.0]

    def test_wait_tool_works_in_read_only_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []
        install_client(
            monkeypatch,
            _wait_handler(["delivered"], calls),
            clock=clock,
            sleeps=sleeps,
            config=make_config(read_only=True),
        )
        result = mcp_module.txtflow_wait_for_message(MESSAGE_ID)
        assert result["message"]["status"] == "delivered"

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"timeout_seconds": 4.9}, "between 5 and 300"),
            ({"timeout_seconds": 0}, "greater than 0"),
            ({"timeout_seconds": -1}, "greater than 0"),
            ({"timeout_seconds": 300.1}, "between 5 and 300"),
            ({"interval_seconds": 0.5}, "between 2 and 300"),
            ({"interval_seconds": 1.9}, "between 2 and 300"),
            ({"interval_seconds": 0}, "greater than 0"),
            ({"interval_seconds": 301}, "between 2 and 300"),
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

    @pytest.mark.parametrize(
        ("timeout", "interval"),
        [(5, 2), (300, 300), (120, 5)],
    )
    def test_wait_tool_accepts_timeout_and_interval_boundaries(
        self, monkeypatch: pytest.MonkeyPatch, timeout: float, interval: float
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
            interval_seconds=interval,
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
