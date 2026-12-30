from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, tzinfo
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

import txtflow_cli.client as client_module
from tests.support import (
    API_KEY,
    BASE_URL,
    BODY,
    DEVICE_ID,
    MESSAGE_ID,
    PHONE,
    bad_gzip_response,
    error_response,
    json_response,
    make_client,
    make_config,
    make_message,
    request_json,
)
from txtflow_cli.client import _sent_message_matches
from txtflow_cli.errors import (
    ApiError,
    ConfigError,
    IdempotencyConflictError,
    NetworkError,
    RequestTimeoutError,
    ResponseError,
    RetryExhaustedError,
    ValidationError,
)
from txtflow_cli.models import Message
from txtflow_cli.validation import SendRequest

OTHER_PHONE = "+15550100099"
OTHER_DEVICE_ID = "11111111-2222-4333-8444-555555555555"


def test_send_success_201_request_shape_and_result() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return json_response(201, make_message(deviceId=DEVICE_ID, deviceName="Studio phone"))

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
    assert result.message.device_id == DEVICE_ID
    assert result.message.to_dict() == make_message(deviceId=DEVICE_ID, deviceName="Studio phone")
    assert result.idempotency_key == "order-1042"
    assert result.to_dict() == {
        "message": make_message(deviceId=DEVICE_ID, deviceName="Studio phone"),
        "replayed": False,
        "idempotencyKey": "order-1042",
    }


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
    assert result.to_dict() == {
        "message": replayed_message,
        "replayed": True,
        "idempotencyKey": "order-1042",
    }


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
    message = error.message
    assert error.status_code == 429
    assert error.code == "too_many_requests"
    assert error.attempts == 3
    assert error.retry_after == 2.0
    assert "Rate limit exceeded. Please try again later." in message
    assert "Gave up after 3 attempts (HTTP 429)." in message
    assert "TxtFlow rate-limited this attempt." in message
    assert (
        "Wait before retrying with the exact same idempotency key and payload. Do not switch keys."
        in message
    )
    assert "outcome is unknown" not in message
    assert len(captured) == 3
    assert sleeps == [2.0, 2.0]
    assert {request.headers["Idempotency-Key"] for request in captured} == {"order-1042"}
    for secret in (API_KEY, BODY, PHONE):
        assert secret not in message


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
    assert "Gave up after 3 attempts (HTTP 500)." in error.message
    assert "TxtFlow server error (HTTP 500)." in error.message
    assert (
        "The outcome is unknown. Do not switch keys. Check the message status if you have a "
        "message ID, or rerun send with the exact same recipient, body, and idempotency key."
    ) in error.message
    assert "rate-limited" not in error.message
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
    assert "outcome is unknown" in str(error)
    assert "exact same recipient, body, and idempotency key" in str(error)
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


@pytest.mark.parametrize("status_code", [200, 201])
def test_send_invalid_response_json_raises_safe_response_error(status_code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text=f"<html>{API_KEY} {BODY}</html>")

    with make_client(handler) as client, pytest.raises(ResponseError) as excinfo:
        client.send_message(PHONE, BODY, "order-1042")

    text = str(excinfo.value)
    assert "not valid JSON" in text
    assert "outcome is unknown" in text
    assert "exact same recipient, body, and idempotency key" in text
    assert API_KEY not in text
    assert BODY not in text
    assert PHONE not in text


def test_send_bad_gzip_response_raises_safe_outcome_unknown_response_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return bad_gzip_response(201)

    with make_client(handler) as client, pytest.raises(ResponseError) as excinfo:
        client.send_message(PHONE, BODY, "order-1042")

    text = str(excinfo.value)
    assert calls == 1
    assert "outcome is unknown" in text
    assert "exact same recipient, body, and idempotency key" in text
    assert API_KEY not in text
    assert BODY not in text
    assert PHONE not in text
    assert "not-a-gzip" not in text


def test_send_response_missing_status_raises_response_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(201, {"id": MESSAGE_ID})

    with (
        make_client(handler) as client,
        pytest.raises(ResponseError, match="without a status") as excinfo,
    ):
        client.send_message(PHONE, BODY, "order-1042")
    assert "outcome is unknown" in str(excinfo.value)
    assert "exact same recipient, body, and idempotency key" in str(excinfo.value)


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
        {
            "to": PHONE,
            "body": BODY,
            "idempotency_key": "k1",
            "metadata": {"source": "cli"},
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


@pytest.mark.parametrize("value", ["cli", "secret-tag-998877", "api"])
def test_send_reserved_metadata_source_rejected_before_http_without_echo(value: str) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return json_response(201, make_message())

    with make_client(handler) as client, pytest.raises(ValidationError) as excinfo:
        client.send_message(
            PHONE,
            BODY,
            "order-1042",
            metadata={"orderId": "1042", "source": value},
        )

    message = str(excinfo.value)
    assert calls == 0
    assert message == "Metadata key 'source' is reserved by TxtFlow and cannot be supplied."
    assert value not in message
    assert "1042" not in message
    assert BODY not in message


@pytest.mark.parametrize("status_code", [200, 201])
def test_reserved_source_metadata_blocked_before_http_is_not_a_200_201_mismatch(
    status_code: int,
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        # Under the old behavior this response was a 200 replay conflict or a
        # 201 response mismatch solely because TxtFlow owns source=api.
        return json_response(
            status_code,
            make_message(metadata={"source": "api", "orderId": "1042"}),
        )

    with make_client(handler) as client:
        with pytest.raises(ValidationError) as excinfo:
            client.send_message(
                PHONE,
                BODY,
                "order-1042",
                metadata={"orderId": "1042", "source": "cli"},
            )

    text = str(excinfo.value)
    assert calls == 0
    assert isinstance(excinfo.value, ValidationError)
    assert not isinstance(excinfo.value, (IdempotencyConflictError, ResponseError))
    assert text == "Metadata key 'source' is reserved by TxtFlow and cannot be supplied."
    assert "already used for a different message" not in text
    assert "does not match the request" not in text
    assert "cli" not in text
    assert BODY not in text


def test_send_and_replay_with_normal_metadata_when_api_adds_source_api() -> None:
    captured: list[httpx.Request] = []
    stored: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        key = request.headers["Idempotency-Key"]
        if key in stored:
            return json_response(200, stored[key])
        payload = request_json(request)
        assert payload["metadata"] == {"orderId": "1042"}
        stored[key] = make_message(
            metadata={"source": "api", **payload["metadata"]},
        )
        return json_response(201, stored[key])

    with make_client(handler) as client:
        first = client.send_message(
            PHONE,
            BODY,
            "order-1042",
            metadata={"orderId": "1042"},
        )
        replay = client.send_message(
            PHONE,
            BODY,
            "order-1042",
            metadata={"orderId": "1042"},
        )

    assert first.replayed is False
    assert first.message.metadata == {"source": "api", "orderId": "1042"}
    assert replay.replayed is True
    assert replay.message.id == MESSAGE_ID
    assert replay.message.metadata == {"source": "api", "orderId": "1042"}
    assert len(captured) == 2
    assert {request.headers["Idempotency-Key"] for request in captured} == {"order-1042"}
    assert all(request_json(request)["metadata"] == {"orderId": "1042"} for request in captured)


def test_sent_message_matches_ignores_reserved_source_defensively() -> None:
    request = SendRequest(
        to=PHONE,
        body=BODY,
        idempotency_key="order-1042",
        metadata={"source": "cli", "orderId": "1042"},
    )
    message = Message.from_api(
        make_message(metadata={"source": "api", "orderId": "1042", "extra": "ok"})
    )
    assert _sent_message_matches(request, message) is True

    mismatched = Message.from_api(
        make_message(metadata={"source": "api", "orderId": "9999", "extra": "ok"})
    )
    assert _sent_message_matches(request, mismatched) is False


def test_send_replay_same_request_with_device_and_metadata_subset_succeeds() -> None:
    returned = make_message(
        deviceId=DEVICE_ID,
        metadata={"orderId": "1042", "source": "api", "extra": "ok"},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(200, returned)

    with make_client(handler) as client:
        result = client.send_message(
            PHONE,
            BODY,
            "order-1042",
            device_id=DEVICE_ID,
            metadata={"orderId": "1042"},
        )

    assert result.replayed is True
    assert result.message.id == MESSAGE_ID
    assert result.idempotency_key == "order-1042"


def test_send_without_device_or_metadata_accepts_any_returned_values() -> None:
    returned = make_message(
        deviceId=OTHER_DEVICE_ID,
        metadata={"anything": "goes", "source": "api"},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(200, returned)

    with make_client(handler) as client:
        result = client.send_message(PHONE, BODY, "order-1042")

    assert result.replayed is True
    assert result.message.device_id == OTHER_DEVICE_ID


@pytest.mark.parametrize(
    "overrides",
    [
        {"phoneNumber": OTHER_PHONE},
        {"body": "Different body text"},
        {"deviceId": OTHER_DEVICE_ID},
        {"deviceId": None},
        {"metadata": {"orderId": "9999", "source": "api"}},
        {"metadata": None},
        {"direction": "inbound"},
        {"status": "unknown"},
    ],
)
def test_send_replay_mismatch_raises_safe_conflict(overrides: dict[str, Any]) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return json_response(200, make_message(**overrides))

    with make_client(handler) as client, pytest.raises(IdempotencyConflictError) as excinfo:
        client.send_message(
            PHONE,
            BODY,
            "order-1042",
            device_id=DEVICE_ID,
            metadata={"orderId": "1042"},
        )

    error = excinfo.value
    text = str(error)
    assert calls == 1
    assert isinstance(error, ApiError)
    assert error.status_code == 409
    assert error.code == "idempotency_key_mismatch"
    assert error.retry_after is None
    assert "already used for a different message" in text
    assert "No new SMS was sent" in text
    assert "do not reuse this key" in text
    for secret in (
        API_KEY,
        BODY,
        PHONE,
        OTHER_PHONE,
        DEVICE_ID,
        OTHER_DEVICE_ID,
        "Different body text",
        "9999",
        "1042",
    ):
        assert secret not in text


@pytest.mark.parametrize(
    "overrides",
    [
        {"phoneNumber": OTHER_PHONE},
        {"body": "Different body text"},
        {"deviceId": OTHER_DEVICE_ID},
        {"metadata": {"orderId": "9999", "source": "api"}},
        {"direction": "inbound"},
        {"status": "unknown"},
    ],
)
def test_send_201_mismatch_raises_safe_response_error(overrides: dict[str, Any]) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        payload = make_message(
            deviceId=DEVICE_ID,
            metadata={"source": "api", "orderId": "1042"},
        )
        for key, value in overrides.items():
            if key == "metadata":
                payload["metadata"] = {"source": "api", **value}
            else:
                payload[key] = value
        return json_response(201, payload)

    with make_client(handler) as client, pytest.raises(ResponseError) as excinfo:
        client.send_message(
            PHONE,
            BODY,
            "order-1042",
            device_id=DEVICE_ID,
            metadata={"orderId": "1042"},
        )

    text = str(excinfo.value)
    assert calls == 1
    assert "does not match the request" in text
    assert "Check TxtFlow before retrying with the same idempotency key" in text
    for secret in (
        API_KEY,
        BODY,
        PHONE,
        OTHER_PHONE,
        DEVICE_ID,
        OTHER_DEVICE_ID,
        "Different body text",
        "9999",
        "1042",
    ):
        assert secret not in text


@pytest.mark.parametrize("body", ["Hello [name]", "Hello {name}", "Hello {{name}}", "Hi [ code ]"])
def test_send_template_placeholders_rejected_before_http(body: str) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return json_response(201, make_message())

    with make_client(handler) as client, pytest.raises(ValidationError) as excinfo:
        client.send_message(PHONE, body, "order-1042")

    assert calls == 0
    assert "exact preview is impossible" in str(excinfo.value)
    assert "Hello" not in str(excinfo.value)
    assert "Hi " not in str(excinfo.value)


def test_send_plain_unmatched_braces_allowed() -> None:
    body = "Use a { brace without its partner, or a ] bracket."

    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(201, make_message(body=body))

    with make_client(handler) as client:
        result = client.send_message(PHONE, body, "order-1042")

    assert result.message.body == body


@pytest.mark.parametrize("exc_type", [httpx.ConnectError, httpx.ConnectTimeout])
def test_send_connect_failures_not_retried_and_no_usable_response(
    exc_type: type[httpx.RequestError],
) -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise exc_type(f"cannot connect {API_KEY} {BODY} {PHONE}", request=request)

    with make_client(handler, sleep=sleeps.append) as client:
        with pytest.raises(NetworkError) as excinfo:
            client.send_message(PHONE, BODY, "order-1042", metadata={"orderId": "secret-tag"})

    text = str(excinfo.value)
    assert calls == 1
    assert sleeps == []
    assert "Could not connect to TxtFlow" in text
    assert "No usable response was received" in text
    assert "outcome is unknown" not in text
    for secret in (API_KEY, BODY, PHONE, "secret-tag", "cannot connect"):
        assert secret not in text


@pytest.mark.parametrize(
    "exc_type",
    [httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError],
)
def test_send_post_transmission_transport_errors_are_not_retried_and_mark_unknown(
    exc_type: type[httpx.RequestError],
) -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise exc_type(f"connection dropped {API_KEY} {BODY} {PHONE}", request=request)

    with make_client(handler, sleep=sleeps.append) as client:
        with pytest.raises(NetworkError) as excinfo:
            client.send_message(PHONE, BODY, "order-1042", metadata={"orderId": "secret-tag"})

    text = str(excinfo.value)
    assert calls == 1
    assert sleeps == []
    assert "outcome is unknown" in text
    assert "Do not switch keys" in text
    assert "exact same recipient, body, and idempotency key" in text
    assert "Could not connect" not in text
    for secret in (API_KEY, BODY, PHONE, "secret-tag", "connection dropped"):
        assert secret not in text


def test_send_error_envelope_redacts_phone_metadata_body_and_key() -> None:
    raw_to = "+1 (555) 010-0001"
    metadata_value = "secret-tag-1042"

    def handler(request: httpx.Request) -> httpx.Response:
        return error_response(
            400,
            "bad_request",
            f"Rejected {API_KEY} phone {PHONE} raw {raw_to} body {BODY} meta {metadata_value}",
        )

    with make_client(handler) as client, pytest.raises(ApiError) as excinfo:
        client.send_message(
            raw_to,
            BODY,
            "order-1042",
            metadata={"orderId": metadata_value},
        )

    text = str(excinfo.value)
    for secret in (API_KEY, BODY, PHONE, raw_to, metadata_value):
        assert secret not in text
    assert "[redacted]" in text


def test_send_422_real_error_envelope_fields_parsed_and_redacted() -> None:
    payload = {
        "error": {
            "code": "validation_error",
            "message": "Request validation failed.",
            "fields": {
                "to": f"Invalid phone {PHONE} with {API_KEY}",
                "metadata": f"Bad value {BODY} secret-tag-1042",
                "count": 5,
            },
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(422, payload)

    with make_client(handler) as client, pytest.raises(ApiError) as excinfo:
        client.send_message(
            PHONE,
            BODY,
            "order-1042",
            metadata={"orderId": "secret-tag-1042"},
        )

    error = excinfo.value
    assert error.status_code == 422
    assert error.code == "validation_error"
    assert "Request validation failed." in error.message
    assert "to: Invalid phone [redacted]" in error.message
    assert "metadata: Bad value [redacted]" in error.message
    assert "count" not in error.message
    for secret in (API_KEY, BODY, PHONE, "secret-tag-1042"):
        assert secret not in error.message


def test_send_422_real_error_fields_are_capped() -> None:
    fields = {f"field{i}": f"Problem {i} " + "x" * 200 for i in range(8)}
    payload = {
        "error": {
            "code": "validation_error",
            "message": "Request validation failed.",
            "fields": fields,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(422, payload)

    with make_client(handler) as client, pytest.raises(ApiError) as excinfo:
        client.send_message(PHONE, BODY, "order-1042")

    assert len(excinfo.value.message) <= 300
    assert "field0" in excinfo.value.message
    assert "field5" not in excinfo.value.message


@pytest.mark.parametrize(
    "retry_after",
    ["1e999", "nan", "Mon, 99 Jan 9999 99:99:99 GMT", "Mon, 01 Jan 10000 00:00:00 GMT"],
)
def test_send_429_unusable_retry_after_variants_fall_back_to_backoff(retry_after: str) -> None:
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
                headers={"Retry-After": retry_after},
            )
        return json_response(201, make_message())

    with make_client(handler, sleep=sleeps.append) as client:
        client.send_message(PHONE, BODY, "order-1042")

    assert calls == 2
    assert sleeps == [1.0]


def test_send_429_retry_after_date_overflow_falls_back_to_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def overflow(_raw: str) -> Any:
        raise OverflowError("date overflow")

    monkeypatch.setattr(client_module, "parsedate_to_datetime", overflow)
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
                headers={"Retry-After": "Mon, 01 Jan 9999 00:00:00 GMT"},
            )
        return json_response(201, make_message())

    with make_client(handler, sleep=sleeps.append) as client:
        client.send_message(PHONE, BODY, "order-1042")

    assert calls == 2
    assert sleeps == [1.0]


def test_send_429_retry_after_date_subtraction_overflow_falls_back_to_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class OverflowTZ(tzinfo):
        def utcoffset(self, dt: Any) -> Any:
            raise OverflowError("tz overflow")

        def dst(self, dt: Any) -> Any:
            return timedelta(0)

        def tzname(self, dt: Any) -> str:
            return "BAD"

    when = datetime(9999, 1, 1, tzinfo=OverflowTZ())
    monkeypatch.setattr(client_module, "parsedate_to_datetime", lambda _raw: when)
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
                headers={"Retry-After": "Mon, 01 Jan 9999 00:00:00 GMT"},
            )
        return json_response(201, make_message())

    with make_client(handler, sleep=sleeps.append) as client:
        client.send_message(PHONE, BODY, "order-1042")

    assert calls == 2
    assert sleeps == [1.0]


def test_send_blocked_when_read_only_before_http() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return json_response(201, make_message())

    config = make_config(read_only=True)
    with make_client(handler, config=config) as client:
        with pytest.raises(ConfigError) as excinfo:
            client.send_message(PHONE, BODY, "order-1042")

    assert calls == 0
    assert "TXTFLOW_READ_ONLY" in str(excinfo.value)
    assert BODY not in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)
