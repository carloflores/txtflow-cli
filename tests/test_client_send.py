from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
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
    error_response,
    json_response,
    make_client,
    make_message,
    request_json,
)
from txtflow_cli.errors import (
    ApiError,
    NetworkError,
    RequestTimeoutError,
    ResponseError,
    RetryExhaustedError,
    ValidationError,
)


def test_send_success_201_request_shape_and_result() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return json_response(201, make_message())

    client = make_client(handler)
    result = client.send_message(
        to="+1 (555) 010-0001",
        body=f"  {BODY}  ",
        idempotency_key="  order-1042  ",
        device_id=DEVICE_ID.upper(),
        metadata={"orderId": "1042"},
    )
    client.close()

    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == f"{BASE_URL}/v1/messages"
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["Idempotency-Key"] == "order-1042"
    assert "Accept" in request.headers
    assert request_json(request) == {
        "to": PHONE,
        "body": BODY,
        "deviceId": DEVICE_ID,
        "metadata": {"orderId": "1042"},
    }

    assert result.replayed is False
    assert result.message.id == MESSAGE_ID
    assert result.message.status == "queued"
    assert result.message.phone_number == PHONE
    assert result.message.body == BODY
    assert result.message.failure_code is None
    assert result.message.to_dict() == make_message()
    assert result.to_dict() == {"message": make_message(), "replayed": False}


def test_send_omits_optional_fields_when_unset() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return json_response(201, make_message())

    with make_client(handler) as client:
        client.send_message(PHONE, BODY, "order-1042")

    assert request_json(captured[0]) == {"to": PHONE, "body": BODY}


def test_send_replay_200_sets_replayed_true() -> None:
    captured: list[httpx.Request] = []
    replayed_message = make_message(
        status="delivered",
        sentAt="2026-12-11T05:05:05+00:00",
        deliveredAt="2026-12-11T05:05:08+00:00",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return json_response(200, replayed_message)

    with make_client(handler) as client:
        result = client.send_message(PHONE, BODY, "order-1042")

    assert len(captured) == 1
    assert captured[0].headers["Idempotency-Key"] == "order-1042"
    assert result.replayed is True
    assert result.message.status == "delivered"
    assert result.to_dict() == {"message": replayed_message, "replayed": True}


@pytest.mark.parametrize(
    ("status", "code", "server_message"),
    [
        (400, "bad_request", "Enter a valid phone number."),
        (401, "unauthorized", "API key authentication failed."),
        (403, "forbidden", "API key lacks the required scope."),
        (404, "not_found", "Device not found."),
        (409, "conflict", "Request conflicts with the message."),
        (422, "validation_error", "Request validation failed."),
    ],
)
def test_send_non_retryable_4xx_not_retried(status: int, code: str, server_message: str) -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return error_response(status, code, server_message)

    with make_client(handler, sleep=sleeps.append) as client:
        with pytest.raises(ApiError) as excinfo:
            client.send_message(PHONE, BODY, "order-1042")

    error = excinfo.value
    assert error.status_code == status
    assert error.code == code
    assert error.message == server_message
    assert calls == 1
    assert sleeps == []
    assert API_KEY not in str(error)
    assert BODY not in str(error)


def test_send_422_fastapi_detail_excludes_input_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "detail": [
                    {
                        "loc": ["body", "to"],
                        "msg": "Invalid phone number",
                        "input": f"{BODY} {API_KEY}",
                    }
                ]
            },
        )

    with make_client(handler) as client, pytest.raises(ApiError) as excinfo:
        client.send_message(PHONE, BODY, "order-1042")

    error = excinfo.value
    assert error.status_code == 422
    assert error.code == "validation_error"
    assert "to: Invalid phone number" in error.message
    assert "Request validation failed" in error.message
    assert BODY not in error.message
    assert API_KEY not in error.message


def test_send_429_retry_after_retries_same_key_and_caps_delay() -> None:
    captured: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if len(captured) == 1:
            return error_response(
                429,
                "too_many_requests",
                "Rate limit exceeded. Please try again later.",
                headers={"Retry-After": "7"},
            )
        if len(captured) == 2:
            return error_response(
                429,
                "too_many_requests",
                "Rate limit exceeded. Please try again later.",
                headers={"Retry-After": "120"},
            )
        return json_response(201, make_message())

    with make_client(handler, sleep=sleeps.append) as client:
        result = client.send_message(PHONE, BODY, "order-1042")

    assert result.replayed is False
    assert len(captured) == 3
    assert sleeps == [7.0, 30.0]
    keys = {request.headers["Idempotency-Key"] for request in captured}
    assert keys == {"order-1042"}
    bodies = {json.dumps(request_json(request), sort_keys=True) for request in captured}
    assert len(bodies) == 1
    assert {request.headers["Authorization"] for request in captured} == {f"Bearer {API_KEY}"}


def test_send_429_without_usable_retry_after_uses_backoff() -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return error_response(
                429,
                "too_many_requests",
                "Rate limit exceeded.",
                headers={"Retry-After": "soon"},
            )
        return json_response(201, make_message())

    with make_client(handler, sleep=sleeps.append) as client:
        client.send_message(PHONE, BODY, "order-1042")

    assert calls == 2
    assert sleeps == [1.0]


def test_send_429_http_date_retry_after_in_the_past_retries_immediately() -> None:
    calls = 0
    sleeps: list[float] = []
    past_date = format_datetime(datetime.now(UTC) - timedelta(seconds=60), usegmt=True)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return error_response(
                429,
                "too_many_requests",
                "Rate limit exceeded.",
                headers={"Retry-After": past_date},
            )
        return json_response(201, make_message())

    with make_client(handler, sleep=sleeps.append) as client:
        client.send_message(PHONE, BODY, "order-1042")

    assert calls == 2
    assert sleeps == [0.0]


def test_send_429_exhausted_is_bounded_and_keeps_same_key() -> None:
    captured: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return error_response(
            429,
            "too_many_requests",
            "Rate limit exceeded. Please try again later.",
            headers={"Retry-After": "2"},
        )

    with make_client(handler, sleep=sleeps.append) as client:
        with pytest.raises(RetryExhaustedError) as excinfo:
            client.send_message(PHONE, BODY, "order-1042")

    error = excinfo.value
    assert error.status_code == 429
    assert error.code == "too_many_requests"
    assert error.attempts == 3
    assert error.retry_after == 2.0
    assert "Gave up after 3 attempts" in error.message
    assert len(captured) == 3
    assert sleeps == [2.0, 2.0]
    assert {request.headers["Idempotency-Key"] for request in captured} == {"order-1042"}


def test_send_5xx_retries_with_backoff_and_same_key() -> None:
    captured: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if len(captured) == 1:
            return error_response(503, "unavailable", "Service temporarily unavailable.")
        if len(captured) == 2:
            return httpx.Response(500, text="Internal Server Error")
        return json_response(201, make_message())

    with make_client(handler, sleep=sleeps.append) as client:
        result = client.send_message(PHONE, BODY, "order-1042")

    assert result.replayed is False
    assert len(captured) == 3
    assert sleeps == [1.0, 2.0]
    assert {request.headers["Idempotency-Key"] for request in captured} == {"order-1042"}


def test_send_5xx_exhausted_bounded_same_key_and_no_raw_body() -> None:
    captured: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            500,
            text=f"Traceback with {API_KEY} and message body {BODY}",
        )

    with make_client(handler, sleep=sleeps.append) as client:
        with pytest.raises(RetryExhaustedError) as excinfo:
            client.send_message(PHONE, BODY, "order-1042")

    error = excinfo.value
    assert error.status_code == 500
    assert error.attempts == 3
    assert "Gave up after 3 attempts" in error.message
    assert "TxtFlow server error (HTTP 500)." in error.message
    assert len(captured) == 3
    assert sleeps == [1.0, 2.0]
    assert {request.headers["Idempotency-Key"] for request in captured} == {"order-1042"}
    assert API_KEY not in str(error)
    assert BODY not in str(error)
    assert "Traceback" not in str(error)


def test_send_timeout_retries_with_backoff_and_same_key() -> None:
    captured: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if len(captured) <= 2:
            raise httpx.ReadTimeout("timed out", request=request)
        return json_response(201, make_message())

    with make_client(handler, sleep=sleeps.append) as client:
        result = client.send_message(PHONE, BODY, "order-1042")

    assert result.replayed is False
    assert len(captured) == 3
    assert sleeps == [1.0, 2.0]
    assert {request.headers["Idempotency-Key"] for request in captured} == {"order-1042"}


def test_send_timeout_exhausted_bounded_same_key_and_safe_message() -> None:
    captured: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        raise httpx.ReadTimeout(f"timeout {API_KEY} {BODY}", request=request)

    with make_client(handler, sleep=sleeps.append) as client:
        with pytest.raises(RequestTimeoutError) as excinfo:
            client.send_message(PHONE, BODY, "order-1042")

    error = excinfo.value
    assert error.attempts == 3
    assert "timed out after 3 attempt(s)" in str(error)
    assert "same idempotency key" in str(error)
    assert len(captured) == 3
    assert sleeps == [1.0, 2.0]
    assert {request.headers["Idempotency-Key"] for request in captured} == {"order-1042"}
    assert API_KEY not in str(error)
    assert BODY not in str(error)


def test_send_connect_error_is_not_retried_and_does_not_echo_exception() -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError(f"cannot connect {API_KEY} {BODY}", request=request)

    with make_client(handler, sleep=sleeps.append) as client:
        with pytest.raises(NetworkError) as excinfo:
            client.send_message(PHONE, BODY, "order-1042")

    assert calls == 1
    assert sleeps == []
    assert "Could not connect to TxtFlow" in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)
    assert BODY not in str(excinfo.value)


def test_send_error_envelope_redacts_key_and_body_if_server_echoes_them() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response(
            400,
            "bad_request",
            f"Rejected {API_KEY} with body {BODY}",
        )

    with make_client(handler) as client, pytest.raises(ApiError) as excinfo:
        client.send_message(PHONE, BODY, "order-1042")

    text = str(excinfo.value)
    assert API_KEY not in text
    assert BODY not in text
    assert "[redacted]" in text


def test_send_invalid_response_json_raises_safe_response_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, text=f"<html>{API_KEY} {BODY}</html>")

    with make_client(handler) as client, pytest.raises(ResponseError) as excinfo:
        client.send_message(PHONE, BODY, "order-1042")

    assert "not valid JSON" in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)
    assert BODY not in str(excinfo.value)


def test_send_response_missing_status_raises_response_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(201, {"id": MESSAGE_ID})

    with make_client(handler) as client, pytest.raises(ResponseError, match="without a status"):
        client.send_message(PHONE, BODY, "order-1042")


def test_send_unexpected_2xx_not_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return json_response(202, {"accepted": True})

    with make_client(handler) as client, pytest.raises(ApiError) as excinfo:
        client.send_message(PHONE, BODY, "order-1042")

    assert calls == 1
    assert excinfo.value.status_code == 202
    assert "HTTP 202" in excinfo.value.message


@pytest.mark.parametrize(
    "kwargs",
    [
        {"to": "123", "body": BODY, "idempotency_key": "k1"},
        {"to": PHONE, "body": "   ", "idempotency_key": "k1"},
        {"to": PHONE, "body": BODY, "idempotency_key": ""},
        {"to": PHONE, "body": BODY, "idempotency_key": "k" * 65},
        {"to": PHONE, "body": BODY, "idempotency_key": "k1", "device_id": "nope"},
        {
            "to": PHONE,
            "body": BODY,
            "idempotency_key": "k1",
            "metadata": {"count": 3},
        },
    ],
)
def test_send_validation_failure_makes_no_request(kwargs: dict[str, Any]) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return json_response(201, make_message())

    with make_client(handler) as client, pytest.raises(ValidationError):
        client.send_message(**kwargs)

    assert calls == 0
