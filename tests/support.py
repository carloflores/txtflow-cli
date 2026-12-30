"""Shared fixtures and helpers for tests. No real network calls are ever made."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from txtflow_cli.client import TxtFlowClient
from txtflow_cli.config import TxtFlowConfig

API_KEY = "tf_live_test_secret_key_1234567890"
BASE_URL = "https://txtflow.test"
MESSAGE_ID = "cff7636f-7ca3-4c46-b110-c40c25da229c"
PHONE = "+15550100001"
BODY = "Your order is ready for pickup."
DEVICE_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
PROBE_MESSAGE_ID = "00000000-0000-0000-0000-000000000000"


def make_config(**overrides: Any) -> TxtFlowConfig:
    values: dict[str, Any] = {"base_url": BASE_URL, "api_key": API_KEY}
    values.update(overrides)
    return TxtFlowConfig(**values)


def make_message(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": MESSAGE_ID,
        "direction": "outbound",
        "status": "queued",
        "phoneNumber": PHONE,
        "body": BODY,
        "deviceId": None,
        "deviceName": None,
        "failureCode": None,
        "errorMessage": None,
        "attempts": 0,
        "occurredAt": "2026-12-11T05:05:00+00:00",
        "queuedAt": "2026-12-11T05:05:00+00:00",
        "sentAt": None,
        "deliveredAt": None,
        "failedAt": None,
        "createdAt": "2026-12-11T05:05:00+00:00",
        "updatedAt": "2026-12-11T05:05:00+00:00",
        "retryOfId": None,
        "metadata": {"source": "api", "orderId": "1042"},
    }
    data.update(overrides)
    return data


def json_response(
    status_code: int,
    payload: Any,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return httpx.Response(status_code, json=payload, headers=headers)


def error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return json_response(
        status_code,
        {"error": {"code": code, "message": message}},
        headers=headers,
    )


def bad_gzip_response(status_code: int = 200) -> httpx.Response:
    """A response whose body raises httpx.DecodingError only when read."""

    return httpx.Response(
        status_code,
        headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
        stream=httpx.ByteStream(b"not-gzip"),
    )


def request_json(request: httpx.Request) -> Any:
    return json.loads(request.content.decode("utf-8"))


def make_client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    config: TxtFlowConfig | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    max_attempts: int = 3,
) -> TxtFlowClient:
    return TxtFlowClient(
        config or make_config(),
        transport=httpx.MockTransport(handler),
        sleep=sleep if sleep is not None else (lambda _seconds: None),
        clock=clock if clock is not None else time.monotonic,
        max_attempts=max_attempts,
    )


class FakeClock:
    """Deterministic monotonic clock advanced only by ``sleep``."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def advance(self, seconds: float) -> None:
        self.now += seconds
