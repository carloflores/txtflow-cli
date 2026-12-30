from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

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
)
from txtflow_cli.client import doctor_from_env
from txtflow_cli.errors import (
    ApiError,
    NetworkError,
    RequestTimeoutError,
    ResponseError,
    ValidationError,
)


class TestGetMessage:
    def test_get_message_success_request_shape_and_parsing(self) -> None:
        captured: list[httpx.Request] = []
        payload = make_message(
            status="delivered",
            deviceId=DEVICE_ID,
            deviceName="Studio phone",
            attempts=1,
            sentAt="2026-12-11T05:05:05+00:00",
            deliveredAt="2026-12-11T05:05:08+00:00",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return json_response(200, payload)

        with make_client(handler) as client:
            message = client.get_message(MESSAGE_ID.upper())

        assert len(captured) == 1
        request = captured[0]
        assert request.method == "GET"
        assert str(request.url) == f"{BASE_URL}/v1/messages/{MESSAGE_ID}"
        assert request.headers["Authorization"] == f"Bearer {API_KEY}"
        assert "Idempotency-Key" not in request.headers
        assert "Content-Type" not in request.headers

        assert message.id == MESSAGE_ID
        assert message.status == "delivered"
        assert message.phone_number == PHONE
        assert message.body == BODY
        assert message.device_id == DEVICE_ID
        assert message.device_name == "Studio phone"
        assert message.attempts == 1
        assert message.sent_at == "2026-12-11T05:05:05+00:00"
        assert message.delivered_at == "2026-12-11T05:05:08+00:00"
        assert message.metadata == {"source": "api", "orderId": "1042"}
        assert message.is_terminal is True
        assert message.to_dict() == payload

    def test_get_message_failed_fields_preserved(self) -> None:
        payload = make_message(
            status="failed",
            failureCode="lease_expired",
            errorMessage="The phone did not report a result in time.",
            failedAt="2026-12-11T05:35:00+00:00",
            attempts=3,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, payload)

        with make_client(handler) as client:
            message = client.get_message(MESSAGE_ID)

        assert message.status == "failed"
        assert message.failure_code == "lease_expired"
        assert message.error_message == "The phone did not report a result in time."
        assert message.failed_at == "2026-12-11T05:35:00+00:00"
        assert message.attempts == 3
        assert message.is_terminal is True
        assert message.to_dict() == payload

    @pytest.mark.parametrize("status", ["queued", "fetched", "sent"])
    def test_non_terminal_statuses(self, status: str) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, make_message(status=status))

        with make_client(handler) as client:
            message = client.get_message(MESSAGE_ID)

        assert message.is_terminal is False

    @pytest.mark.parametrize(
        ("status", "code", "server_message"),
        [
            (404, "not_found", "Message not found."),
            (401, "unauthorized", "API key authentication failed."),
            (403, "forbidden", "API key lacks the required scope."),
            (409, "conflict", "Invalid state transition."),
            (500, "server_error", "Unexpected server error."),
        ],
    )
    def test_get_message_errors_not_retried(
        self, status: int, code: str, server_message: str
    ) -> None:
        calls = 0
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return error_response(status, code, server_message)

        with make_client(handler, sleep=sleeps.append) as client:
            with pytest.raises(ApiError) as excinfo:
                client.get_message(MESSAGE_ID)

        error = excinfo.value
        assert error.status_code == status
        assert error.code == code
        assert error.message == server_message
        assert calls == 1
        assert sleeps == []
        assert API_KEY not in str(error)

    def test_get_message_invalid_uuid_makes_no_request(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("HTTP should not be called")

        with make_client(handler) as client:
            with pytest.raises(ValidationError, match="valid UUID"):
                client.get_message("not-a-uuid")

    def test_get_message_timeout_and_network_errors_are_safe(self) -> None:
        def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout(f"timeout {API_KEY} {BODY}", request=request)

        with make_client(timeout_handler) as client:
            with pytest.raises(RequestTimeoutError) as excinfo:
                client.get_message(MESSAGE_ID)
        assert excinfo.value.attempts == 1
        assert "status request timed out" in str(excinfo.value)
        assert API_KEY not in str(excinfo.value)
        assert BODY not in str(excinfo.value)

        def connect_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"connect {API_KEY} {BODY}", request=request)

        with make_client(connect_handler) as client:
            with pytest.raises(NetworkError) as excinfo2:
                client.get_message(MESSAGE_ID)
        assert "Could not connect to TxtFlow" in str(excinfo2.value)
        assert API_KEY not in str(excinfo2.value)
        assert BODY not in str(excinfo2.value)

    def test_get_message_invalid_json_and_shape_are_safe(self) -> None:
        def text_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=f"<html>{API_KEY} {BODY}</html>")

        with make_client(text_handler) as client, pytest.raises(ResponseError) as excinfo:
            client.get_message(MESSAGE_ID)
        assert "not valid JSON" in str(excinfo.value)
        assert API_KEY not in str(excinfo.value)
        assert BODY not in str(excinfo.value)

        def list_handler(request: httpx.Request) -> httpx.Response:
            return json_response(200, ["not", "a", "message"])

        with make_client(list_handler) as client:
            with pytest.raises(ResponseError, match="unexpected message response"):
                client.get_message(MESSAGE_ID)


def _wait_client(
    statuses: list[str],
    *,
    overrides: dict[str, dict[str, Any]] | None = None,
):
    clock = FakeClock()
    calls: list[str] = []
    sleeps: list[float] = []
    extra = overrides or {}

    def handler(request: httpx.Request) -> httpx.Response:
        status = statuses[min(len(calls), len(statuses) - 1)]
        calls.append(status)
        return json_response(200, make_message(status=status, **extra.get(status, {})))

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    client = make_client(handler, sleep=sleep, clock=clock)
    return client, calls, sleeps, clock


class TestWaitForMessage:
    def test_stops_on_delivered(self) -> None:
        client, calls, sleeps, _clock = _wait_client(["queued", "sent", "delivered"])
        with client:
            result = client.wait_for_message(MESSAGE_ID, timeout_seconds=60, interval_seconds=5)
        assert result.timed_out is False
        assert result.message.status == "delivered"
        assert calls == ["queued", "sent", "delivered"]
        assert sleeps == [5.0, 5.0]
        assert result.to_dict()["timedOut"] is False
        assert result.to_dict()["message"]["status"] == "delivered"

    def test_stops_on_failed_and_preserves_failure_fields(self) -> None:
        client, calls, sleeps, _clock = _wait_client(
            ["fetched", "failed"],
            overrides={
                "failed": {
                    "failureCode": "lease_expired",
                    "errorMessage": "The phone did not report a result in time.",
                    "failedAt": "2026-12-11T05:35:00+00:00",
                }
            },
        )
        with client:
            result = client.wait_for_message(MESSAGE_ID, timeout_seconds=60, interval_seconds=5)
        assert result.timed_out is False
        assert result.message.status == "failed"
        assert result.message.failure_code == "lease_expired"
        assert result.message.error_message == "The phone did not report a result in time."
        assert calls == ["fetched", "failed"]
        assert sleeps == [5.0]

    def test_times_out_on_sent_with_last_message(self) -> None:
        client, calls, sleeps, clock = _wait_client(["sent"])
        with client:
            result = client.wait_for_message(MESSAGE_ID, timeout_seconds=12, interval_seconds=5)
        assert result.timed_out is True
        assert result.message.status == "sent"
        assert result.message.is_terminal is False
        assert calls == ["sent", "sent", "sent", "sent"]
        assert sleeps == [5.0, 5.0, 2.0]
        assert clock.now == 12.0
        assert result.to_dict()["timedOut"] is True

    def test_times_out_on_queued_when_interval_exceeds_timeout(self) -> None:
        client, calls, sleeps, clock = _wait_client(["queued"])
        with client:
            result = client.wait_for_message(MESSAGE_ID, timeout_seconds=6, interval_seconds=10)
        assert result.timed_out is True
        assert result.message.status == "queued"
        assert calls == ["queued", "queued"]
        assert sleeps == [6.0]
        assert clock.now == 6.0

    def test_delivered_on_deadline_poll_is_not_timed_out(self) -> None:
        client, calls, sleeps, clock = _wait_client(["sent", "sent", "sent", "delivered"])
        with client:
            result = client.wait_for_message(MESSAGE_ID, timeout_seconds=12, interval_seconds=5)
        assert result.timed_out is False
        assert result.message.status == "delivered"
        assert calls == ["sent", "sent", "sent", "delivered"]
        assert sleeps == [5.0, 5.0, 2.0]
        assert clock.now == 12.0

    def test_terminal_first_poll_does_not_sleep(self) -> None:
        client, calls, sleeps, _clock = _wait_client(["delivered"])
        with client:
            result = client.wait_for_message(MESSAGE_ID, timeout_seconds=120, interval_seconds=5)
        assert result.timed_out is False
        assert calls == ["delivered"]
        assert sleeps == []

    @pytest.mark.parametrize(
        ("message_id", "timeout", "interval"),
        [
            ("not-a-uuid", 10.0, 1.0),
            (MESSAGE_ID, 0, 1.0),
            (MESSAGE_ID, -5, 1.0),
            (MESSAGE_ID, float("nan"), 1.0),
            (MESSAGE_ID, 10.0, 0),
            (MESSAGE_ID, 10.0, -1.0),
        ],
    )
    def test_invalid_wait_arguments_make_no_request(
        self, message_id: str, timeout: float, interval: float
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("HTTP should not be called")

        with make_client(handler) as client, pytest.raises(ValidationError):
            client.wait_for_message(message_id, timeout_seconds=timeout, interval_seconds=interval)

    def test_api_error_during_poll_propagates(self) -> None:
        clock = FakeClock()
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return json_response(200, make_message(status="queued"))
            return error_response(404, "not_found", "Message not found.")

        with make_client(handler, sleep=clock.sleep, clock=clock) as client:
            with pytest.raises(ApiError) as excinfo:
                client.wait_for_message(MESSAGE_ID, timeout_seconds=30, interval_seconds=5)
        assert excinfo.value.status_code == 404
        assert calls == 2


def _doctor_handler(
    *,
    health_response: httpx.Response,
    probe_response: httpx.Response,
    requests: list[httpx.Request],
):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/health":
            return health_response
        if request.url.path == f"/v1/messages/{PROBE_MESSAGE_ID}":
            return probe_response
        return httpx.Response(599, text="unexpected path")

    return handler


class TestDoctor:
    def test_doctor_ok_checks_health_without_auth_and_probe_read_only(self) -> None:
        requests: list[httpx.Request] = []
        handler = _doctor_handler(
            health_response=json_response(200, {"status": "ok"}),
            probe_response=error_response(404, "not_found", "Message not found."),
            requests=requests,
        )

        with make_client(handler) as client:
            report = client.doctor()

        assert report == {
            "ok": True,
            "baseUrl": BASE_URL,
            "config": {
                "ok": True,
                "status": None,
                "skipped": False,
                "message": "Configuration loaded.",
            },
            "health": {
                "ok": True,
                "status": 200,
                "skipped": False,
                "message": "TxtFlow is healthy.",
            },
            "auth": {
                "ok": True,
                "status": 404,
                "skipped": False,
                "message": "API key accepted (probe message not found).",
            },
        }
        assert len(requests) == 2
        assert [request.method for request in requests] == ["GET", "GET"]
        assert requests[0].url.path == "/api/health"
        assert "Authorization" not in requests[0].headers
        assert requests[1].url.path == f"/v1/messages/{PROBE_MESSAGE_ID}"
        assert requests[1].headers["Authorization"] == f"Bearer {API_KEY}"
        assert API_KEY not in json.dumps(report)
        assert BODY not in json.dumps(report)

    def test_doctor_probe_200_is_also_accepted(self) -> None:
        requests: list[httpx.Request] = []
        handler = _doctor_handler(
            health_response=json_response(200, {"status": "ok"}),
            probe_response=json_response(200, make_message(id=PROBE_MESSAGE_ID)),
            requests=requests,
        )
        with make_client(handler) as client:
            report = client.doctor()
        assert report["ok"] is True
        assert report["auth"]["ok"] is True
        assert report["auth"]["status"] == 200
        assert report["auth"]["message"] == "API key accepted."
        assert report["auth"]["skipped"] is False

    @pytest.mark.parametrize(
        ("status", "code", "message"),
        [
            (401, "unauthorized", "API key authentication failed."),
            (403, "forbidden", "API key lacks the required scope."),
        ],
    )
    def test_doctor_probe_auth_failures_fail_overall(
        self, status: int, code: str, message: str
    ) -> None:
        requests: list[httpx.Request] = []
        handler = _doctor_handler(
            health_response=json_response(200, {"status": "ok"}),
            probe_response=error_response(status, code, f"{message} (key {API_KEY})"),
            requests=requests,
        )
        with make_client(handler) as client:
            report = client.doctor()
        assert report["ok"] is False
        assert report["health"]["ok"] is True
        assert report["auth"]["ok"] is False
        assert report["auth"]["status"] == status
        assert "API key" in report["auth"]["message"]
        assert API_KEY not in json.dumps(report)
        assert len(requests) == 2

    def test_doctor_probe_500_fails_without_retry(self) -> None:
        requests: list[httpx.Request] = []
        handler = _doctor_handler(
            health_response=json_response(200, {"status": "ok"}),
            probe_response=error_response(500, "server_error", "Unexpected server error."),
            requests=requests,
        )
        sleeps: list[float] = []
        with make_client(handler, sleep=sleeps.append) as client:
            report = client.doctor()
        assert report["ok"] is False
        assert report["auth"]["ok"] is False
        assert report["auth"]["status"] == 500
        assert report["auth"]["message"] == "Unexpected server error."
        assert len(requests) == 2
        assert sleeps == []

    def test_doctor_health_503_fails_but_still_checks_auth(self) -> None:
        requests: list[httpx.Request] = []
        handler = _doctor_handler(
            health_response=json_response(503, {"status": "degraded"}),
            probe_response=error_response(404, "not_found", "Message not found."),
            requests=requests,
        )
        with make_client(handler) as client:
            report = client.doctor()
        assert report["ok"] is False
        assert report["health"] == {
            "ok": False,
            "status": 503,
            "skipped": False,
            "message": "TxtFlow health check failed (HTTP 503).",
        }
        assert report["auth"]["ok"] is True
        assert len(requests) == 2

    def test_doctor_health_unexpected_200_body_fails(self) -> None:
        requests: list[httpx.Request] = []
        handler = _doctor_handler(
            health_response=json_response(200, {"status": "weird"}),
            probe_response=error_response(404, "not_found", "Message not found."),
            requests=requests,
        )
        with make_client(handler) as client:
            report = client.doctor()
        assert report["ok"] is False
        assert report["health"]["ok"] is False
        assert report["health"]["status"] == 200
        assert "unexpected response" in report["health"]["message"]

    def test_doctor_timeouts_are_reported_safely(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout(f"timed out {API_KEY} {BODY}", request=request)

        with make_client(handler) as client:
            report = client.doctor()
        assert report["ok"] is False
        assert report["health"]["ok"] is False
        assert report["health"]["status"] is None
        assert report["health"]["message"] == "Health check timed out after 15s."
        assert report["auth"]["ok"] is False
        assert report["auth"]["status"] is None
        assert report["auth"]["message"] == "Auth probe timed out after 15s."
        assert API_KEY not in json.dumps(report)
        assert BODY not in json.dumps(report)

    def test_doctor_connect_errors_are_reported_safely(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"failed {API_KEY} {BODY}", request=request)

        with make_client(handler) as client:
            report = client.doctor()
        assert report["ok"] is False
        assert "Could not reach TxtFlow." in report["health"]["message"]
        assert "Could not reach TxtFlow for the auth probe." in report["auth"]["message"]
        assert API_KEY not in json.dumps(report)
        assert BODY not in json.dumps(report)

    def test_doctor_from_env_missing_config_skips_network(self) -> None:
        report = doctor_from_env(env={})
        assert report["ok"] is False
        assert report["baseUrl"] is None
        assert report["config"]["ok"] is False
        assert report["config"]["skipped"] is False
        assert report["config"]["status"] is None
        assert "TXTFLOW_BASE_URL" in report["config"]["message"]
        assert "TXTFLOW_API_KEY" in report["config"]["message"]
        for key in ("health", "auth"):
            assert report[key] == {
                "ok": False,
                "status": None,
                "skipped": True,
                "message": "Skipped: configuration is incomplete.",
            }

    def test_doctor_from_env_with_valid_env_and_mock_transport(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/health":
                return json_response(200, {"status": "ok"})
            return error_response(404, "not_found", "Message not found.")

        report = doctor_from_env(
            env={"TXTFLOW_BASE_URL": BASE_URL, "TXTFLOW_API_KEY": API_KEY},
            transport=httpx.MockTransport(handler),
        )
        assert report["ok"] is True
        assert report["baseUrl"] == BASE_URL
        assert report["config"]["ok"] is True
        assert API_KEY not in json.dumps(report)

    def test_doctor_from_env_invalid_url_does_not_leak_key(self) -> None:
        report = doctor_from_env(env={"TXTFLOW_BASE_URL": "not-a-url", "TXTFLOW_API_KEY": API_KEY})
        assert report["ok"] is False
        assert report["baseUrl"] is None
        assert report["health"]["skipped"] is True
        assert report["auth"]["skipped"] is True
        assert API_KEY not in json.dumps(report)
        assert "http:// or https://" in report["config"]["message"]
