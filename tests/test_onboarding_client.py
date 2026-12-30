from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

import txtflow_cli.onboarding as onboarding_module
from tests.support import bad_gzip_response, error_response, json_response, request_json
from txtflow_cli.errors import (
    ApiError,
    ConfigError,
    NetworkError,
    RequestTimeoutError,
    ResponseError,
)
from txtflow_cli.onboarding import UNSUPPORTED_SERVER_MESSAGE, OnboardingClient

BASE_URL = "https://txtflow.test"
TOKEN = "tf_cli_test_token_abcdefghijklmnopqrstuvwxyz"
EMAIL = "owner@example.com"
PASSWORD = "correct-horse-battery-staple"
WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"
KEY_ID = "22222222-2222-4222-8222-222222222222"
DEVICE_ID = "33333333-3333-4333-8333-333333333333"
PAIRING_ID = "44444444-4444-4444-8444-444444444444"

LOGIN_RESPONSE = {
    "token": TOKEN,
    "tokenType": "Bearer",
    "expiresAt": "2026-12-30T15:20:00Z",
    "expiresInSeconds": 1200,
    "user": {
        "id": "55555555-5555-4555-8555-555555555555",
        "name": "Owner",
        "email": EMAIL,
        "emailVerified": False,
    },
}
WORKSPACES_RESPONSE = [
    {
        "id": WORKSPACE_ID,
        "name": "Personal",
        "slug": "personal",
        "isPersonal": True,
        "role": "owner",
        "createdAt": "2026-12-30T00:00:00Z",
    }
]
KEY_CREATED_RESPONSE = {
    "id": KEY_ID,
    "name": "txtflow-cli/test/20261230T000000Z/abcdef",
    "key": "tf_live_created_secret_key_1234567890",
    "prefix": "tf_live_crea",
    "lastFour": "7890",
    "scopes": ["messages:read"],
    "createdAt": "2026-12-30T00:00:00Z",
}
PAIRING_RESPONSE = {
    "id": PAIRING_ID,
    "code": "ABCD-EFGH",
    "qrPayload": "txtflow://pair?server=https%3A%2F%2Ftxtflow.test&code=ABCD-EFGH",
    "expiresAt": "2026-12-30T00:10:00Z",
    "expiresInSeconds": 600,
}


def make_onboarding(handler) -> OnboardingClient:
    return OnboardingClient(BASE_URL, transport=httpx.MockTransport(handler))


class TestServerUrlValidation:
    def test_https_and_loopback_http_are_allowed(self) -> None:
        for url in ("https://txtflow.test", "https://txtflow.test/", "http://127.0.0.1:8000"):
            with OnboardingClient(
                url, transport=httpx.MockTransport(lambda r: json_response(500, {}))
            ) as client:
                assert client.base_url in {"https://txtflow.test", "http://127.0.0.1:8000"}

    def test_remote_http_is_rejected_even_when_runtime_override_is_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TXTFLOW_ALLOW_INSECURE_HTTP", "1")
        with pytest.raises(ConfigError, match="plain http://"):
            OnboardingClient("http://txtflow.test")

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "not-a-url",
            "ftp://txtflow.test",
            "https://user:secret@txtflow.test",
            "https://txtflow.test?x=1",
            "https://txtflow.test#",
            "http://[::1",
            "https://example.com:abc",
        ],
    )
    def test_invalid_urls_are_safe_config_errors(self, url: str) -> None:
        with pytest.raises(ConfigError) as excinfo:
            OnboardingClient(url)
        assert "secret" not in str(excinfo.value).replace("must not include credentials", "")


class TestLogin:
    def test_login_request_shape_response_and_no_cookies(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            assert request.method == "POST"
            assert request.url.path == "/api/cli/v1/login"
            assert "authorization" not in request.headers
            assert "cookie" not in request.headers
            assert request_json(request) == {
                "email": EMAIL,
                "password": PASSWORD,
                "clientName": "txtflow-cli test",
            }
            return json_response(200, LOGIN_RESPONSE)

        with make_onboarding(handler) as client:
            data = client.login(EMAIL, PASSWORD, "txtflow-cli test")
        assert data == LOGIN_RESPONSE
        assert len(requests) == 1

    def test_login_401_is_safe_and_redacts_echoed_password(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return error_response(
                401,
                "unauthorized",
                f"Incorrect email or password. {PASSWORD}",
            )

        with make_onboarding(handler) as client:
            with pytest.raises(ApiError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        error = excinfo.value
        assert error.status_code == 401
        assert error.code == "unauthorized"
        assert "Incorrect email or password." in str(error)
        assert PASSWORD not in str(error)
        assert "[redacted]" in str(error)

    def test_login_404_shows_clear_unsupported_server_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="<html>not found</html>")

        with make_onboarding(handler) as client:
            with pytest.raises(ConfigError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        assert str(excinfo.value) == UNSUPPORTED_SERVER_MESSAGE
        assert "/api/cli/v1" in str(excinfo.value)

    def test_login_429_includes_retry_after_seconds(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return error_response(
                429,
                "too_many_requests",
                "Too many requests. Please try again later.",
                headers={"Retry-After": "7"},
            )

        with make_onboarding(handler) as client:
            with pytest.raises(ApiError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        error = excinfo.value
        assert error.status_code == 429
        assert error.retry_after == 7.0
        assert "Try again after 7 seconds." in str(error)
        assert PASSWORD not in str(error)

    @pytest.mark.parametrize("seconds", ["600", "3600"])
    def test_login_429_honors_large_server_retry_after_without_send_clamp(
        self, seconds: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return error_response(
                429,
                "too_many_requests",
                "Slow down.",
                headers={"Retry-After": seconds},
            )

        with make_onboarding(handler) as client:
            with pytest.raises(ApiError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        error = excinfo.value
        assert error.retry_after == float(seconds)
        assert f"Try again after {seconds} seconds." in str(error)
        assert PASSWORD not in str(error)

    def test_login_429_honors_http_date_retry_after(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fixed_now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        monkeypatch.setattr(onboarding_module, "_utc_now", lambda: fixed_now)
        retry_date = format_datetime(fixed_now + timedelta(seconds=1200), usegmt=True)

        def handler(request: httpx.Request) -> httpx.Response:
            return error_response(
                429,
                "too_many_requests",
                "Slow down.",
                headers={"Retry-After": retry_date},
            )

        with make_onboarding(handler) as client:
            with pytest.raises(ApiError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        error = excinfo.value
        assert error.retry_after == 1200.0
        assert "Try again after 1200 seconds." in str(error)

    @pytest.mark.parametrize(
        ("status_code", "content_type", "body", "expected"),
        [
            (401, "text/html", "<html>Unauthorized</html>", "login or authentication failed"),
            (429, "text/plain", "Too many requests", "rate-limited"),
            (500, "text/html", "<html>Server error</html>", "onboarding server error"),
            (503, "text/plain", "Unavailable", "onboarding server error"),
        ],
    )
    def test_non_envelope_errors_use_onboarding_safe_fallbacks(
        self,
        status_code: int,
        content_type: str,
        body: str,
        expected: str,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status_code,
                text=body,
                headers={"Content-Type": content_type},
            )

        with make_onboarding(handler) as client:
            with pytest.raises(ApiError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        message = str(excinfo.value)
        assert excinfo.value.status_code == status_code
        assert expected in message.lower()
        assert "TXTFLOW_API_KEY" not in message
        assert "API key" not in message
        assert PASSWORD not in message

    @pytest.mark.parametrize("status_code", [401, 429, 500])
    def test_non_envelope_errors_on_cli_calls_never_mention_api_key(self, status_code: int) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text="<html>plain error</html>")

        with make_onboarding(handler) as client:
            with pytest.raises(ApiError) as excinfo:
                client.list_api_keys(TOKEN, WORKSPACE_ID)
        message = str(excinfo.value)
        assert excinfo.value.status_code == status_code
        assert "TXTFLOW_API_KEY" not in message
        assert "API key" not in message
        assert TOKEN not in message

    @pytest.mark.parametrize("status_code", [401, 403, 429])
    @pytest.mark.parametrize("raw_message", ["\x00", "\x7f", "   ", "\t\n", "Unauthorized"])
    def test_sanitized_empty_or_generic_envelope_messages_use_onboarding_fallbacks(
        self, status_code: int, raw_message: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return error_response(
                status_code,
                "server_error",
                raw_message,
                headers={"Retry-After": "600"} if status_code == 429 else None,
            )

        with make_onboarding(handler) as client:
            with pytest.raises(ApiError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        error = excinfo.value
        message = str(error)
        assert error.status_code == status_code
        expected = {
            401: "login or authentication failed",
            403: "not allowed",
            429: "rate-limited",
        }[status_code]
        assert expected in message.lower()
        assert "TXTFLOW_API_KEY" not in message
        assert "API key" not in message
        assert PASSWORD not in message
        if status_code == 429:
            assert "Try again after 600 seconds." in message

    @pytest.mark.parametrize(
        "response",
        [
            json_response(200, {"token": "tf_cli_ok"}),
            json_response(200, {**LOGIN_RESPONSE, "tokenType": "Basic"}),
            json_response(200, {**LOGIN_RESPONSE, "token": "not-cli"}),
            json_response(200, {**LOGIN_RESPONSE, "expiresInSeconds": "soon"}),
            json_response(200, []),
            httpx.Response(200, text="not json"),
            bad_gzip_response(200),
        ],
    )
    def test_login_malformed_success_is_safe_response_error(self, response: httpx.Response) -> None:
        with make_onboarding(lambda request: response) as client:
            with pytest.raises(ResponseError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        assert PASSWORD not in str(excinfo.value)
        assert TOKEN not in str(excinfo.value)

    def test_transport_failures_map_to_safe_errors(self) -> None:
        def timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow", request=request)

        with make_onboarding(timeout) as client:
            with pytest.raises(RequestTimeoutError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        assert "timed out" in str(excinfo.value)
        assert PASSWORD not in str(excinfo.value)

        def connect_failure(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("dns secret detail", request=request)

        with make_onboarding(connect_failure) as client:
            with pytest.raises(NetworkError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        assert "Could not connect to TxtFlow" in str(excinfo.value)
        assert "dns secret detail" not in str(excinfo.value)
        assert PASSWORD not in str(excinfo.value)

        def protocol_failure(request: httpx.Request) -> httpx.Response:
            raise httpx.RemoteProtocolError("peer reset", request=request)

        with make_onboarding(protocol_failure) as client:
            with pytest.raises(NetworkError) as excinfo:
                client.login(EMAIL, PASSWORD, "txtflow-cli test")
        assert "interrupted" in str(excinfo.value)
        assert "peer reset" not in str(excinfo.value)


class TestWorkspaceKeyDevicePairingMethods:
    def test_logout_workspaces_and_delete_methods(self) -> None:
        seen: list[tuple[str, str, str | None, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    request.method,
                    request.url.path,
                    request.headers.get("authorization"),
                    request.headers.get("x-workspace-id"),
                )
            )
            path = request.url.path
            if path == "/api/cli/v1/logout":
                return httpx.Response(204)
            if path == "/api/cli/v1/workspaces":
                return json_response(200, WORKSPACES_RESPONSE)
            if path == f"/api/cli/v1/api-keys/{KEY_ID}":
                return httpx.Response(204)
            if path == f"/api/cli/v1/devices/{DEVICE_ID}":
                return httpx.Response(204)
            raise AssertionError(path)

        with make_onboarding(handler) as client:
            client.logout(TOKEN)
            workspaces = client.list_workspaces(TOKEN)
            client.delete_api_key(TOKEN, WORKSPACE_ID, KEY_ID)
            client.delete_device(TOKEN, WORKSPACE_ID, DEVICE_ID)

        assert workspaces == WORKSPACES_RESPONSE
        assert seen == [
            ("POST", "/api/cli/v1/logout", f"Bearer {TOKEN}", None),
            ("GET", "/api/cli/v1/workspaces", f"Bearer {TOKEN}", None),
            ("DELETE", f"/api/cli/v1/api-keys/{KEY_ID}", f"Bearer {TOKEN}", WORKSPACE_ID),
            ("DELETE", f"/api/cli/v1/devices/{DEVICE_ID}", f"Bearer {TOKEN}", WORKSPACE_ID),
        ]

    def test_api_key_list_create_and_device_list(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            path = request.url.path
            if request.method == "GET" and path == "/api/cli/v1/api-keys":
                return json_response(
                    200,
                    [
                        {
                            "id": KEY_ID,
                            "name": "CLI key",
                            "prefix": "tf_live_abc",
                            "lastFour": "7890",
                            "scopes": ["messages:read"],
                            "lastUsedAt": None,
                            "revokedAt": None,
                            "createdAt": "2026-12-30T00:00:00Z",
                            "createdByUserId": LOGIN_RESPONSE["user"]["id"],
                        }
                    ],
                )
            if request.method == "POST" and path == "/api/cli/v1/api-keys":
                return json_response(201, KEY_CREATED_RESPONSE)
            if request.method == "GET" and path == "/api/cli/v1/devices":
                return json_response(200, [])
            raise AssertionError((request.method, path))

        with make_onboarding(handler) as client:
            keys = client.list_api_keys(TOKEN, WORKSPACE_ID)
            created = client.create_api_key(
                TOKEN,
                WORKSPACE_ID,
                "txtflow-cli/test/20261230T000000Z/abcdef",
                ["messages:read"],
            )
            devices = client.list_devices(TOKEN, WORKSPACE_ID)

        assert len(keys) == 1
        assert created == KEY_CREATED_RESPONSE
        assert devices == []
        assert all(request.headers["Authorization"] == f"Bearer {TOKEN}" for request in requests)
        assert all(request.headers["X-Workspace-Id"] == WORKSPACE_ID for request in requests)
        assert request_json(requests[1]) == {
            "name": "txtflow-cli/test/20261230T000000Z/abcdef",
            "scopes": ["messages:read"],
        }
        assert requests[1].headers["Content-Type"] == "application/json"

    def test_pairing_create_and_status(self) -> None:
        requests: list[httpx.Request] = []
        paired_status = {
            "id": PAIRING_ID,
            "status": "paired",
            "expiresAt": "2026-12-30T00:10:00Z",
            "device": {
                "id": DEVICE_ID,
                "name": "Kitchen phone",
                "platform": "android",
                "serviceRunning": True,
                "isOnline": True,
                "active": True,
                "pollingIntervalMinutes": 15,
                "configVersion": 1,
                "createdAt": "2026-12-30T00:00:00Z",
            },
        }

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            path = request.url.path
            if request.method == "POST" and path == "/api/cli/v1/pairing-codes":
                return json_response(201, PAIRING_RESPONSE)
            if request.method == "GET" and path == f"/api/cli/v1/pairing-codes/{PAIRING_ID}":
                return json_response(200, paired_status)
            raise AssertionError((request.method, path))

        with make_onboarding(handler) as client:
            pairing = client.create_pairing_code(TOKEN, WORKSPACE_ID, "Kitchen phone")
            status = client.get_pairing_status(TOKEN, WORKSPACE_ID, PAIRING_ID)

        assert pairing == PAIRING_RESPONSE
        assert status == paired_status
        assert request_json(requests[0]) == {"deviceName": "Kitchen phone"}
        assert requests[1].headers["X-Workspace-Id"] == WORKSPACE_ID

    def test_pairing_create_without_device_name_sends_empty_object(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return json_response(201, PAIRING_RESPONSE)

        with make_onboarding(handler) as client:
            client.create_pairing_code(TOKEN, WORKSPACE_ID)

        assert request_json(requests[0]) == {}

    def test_api_errors_redact_token_and_never_echo_raw_exception(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return error_response(
                403,
                "forbidden",
                f"You do not have permission. token={TOKEN}",
            )

        with make_onboarding(handler) as client:
            with pytest.raises(ApiError) as excinfo:
                client.list_api_keys(TOKEN, WORKSPACE_ID)
        assert excinfo.value.status_code == 403
        assert TOKEN not in str(excinfo.value)
        assert "[redacted]" in str(excinfo.value)

    def test_malformed_create_key_response_is_ambiguous_response_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return json_response(201, {"id": KEY_ID})

        with make_onboarding(handler) as client:
            with pytest.raises(ResponseError) as excinfo:
                client.create_api_key(TOKEN, WORKSPACE_ID, "key", ["messages:read"])
        assert "may have been created" in str(excinfo.value)
        assert TOKEN not in str(excinfo.value)

    @pytest.mark.parametrize(
        "payload",
        [
            {"id": PAIRING_ID, "status": "unknown", "expiresAt": "2026-12-30T00:10:00Z"},
            {
                "id": PAIRING_ID,
                "status": "paired",
                "expiresAt": "2026-12-30T00:10:00Z",
                "device": "bad",
            },
            {"id": PAIRING_ID, "status": "pending"},
            [],
        ],
    )
    def test_malformed_pairing_status_is_response_error(self, payload: Any) -> None:
        with make_onboarding(lambda request: json_response(200, payload)) as client:
            with pytest.raises(ResponseError):
                client.get_pairing_status(TOKEN, WORKSPACE_ID, PAIRING_ID)

    def test_workspaces_and_lists_validate_shape(self) -> None:
        with make_onboarding(lambda request: json_response(200, {"not": "a list"})) as client:
            with pytest.raises(ResponseError):
                client.list_workspaces(TOKEN)
            with pytest.raises(ResponseError):
                client.list_api_keys(TOKEN, WORKSPACE_ID)
            with pytest.raises(ResponseError):
                client.list_devices(TOKEN, WORKSPACE_ID)

        with make_onboarding(lambda request: json_response(200, [{"id": "x"}])) as client:
            with pytest.raises(ResponseError):
                client.list_workspaces(TOKEN)

    def test_cancel_pairing_code_uses_delete_and_validates_status(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            assert request.method == "DELETE"
            assert request.url.path == f"/api/cli/v1/pairing-codes/{PAIRING_ID}"
            return json_response(
                200,
                {
                    "id": PAIRING_ID,
                    "status": "expired",
                    "expiresAt": "2026-12-30T00:10:00Z",
                    "device": None,
                },
            )

        with make_onboarding(handler) as client:
            result = client.cancel_pairing_code(TOKEN, WORKSPACE_ID, PAIRING_ID)
        assert result["status"] == "expired"
        assert requests[0].headers["X-Workspace-Id"] == WORKSPACE_ID
        assert requests[0].headers["Authorization"] == f"Bearer {TOKEN}"

    def test_path_segments_are_url_quoted(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.raw_path.decode("ascii"))
            return httpx.Response(204)

        with make_onboarding(handler) as client:
            client.delete_api_key(TOKEN, WORKSPACE_ID, "id/../other")
            client.delete_device(TOKEN, WORKSPACE_ID, "dev?x=1")

        assert seen == [
            "/api/cli/v1/api-keys/id%2F..%2Fother",
            "/api/cli/v1/devices/dev%3Fx%3D1",
        ]

    def test_no_redirect_following(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(307, headers={"Location": "https://evil.example/steal"})

        with make_onboarding(handler) as client:
            with pytest.raises(ApiError) as excinfo:
                client.list_workspaces(TOKEN)
        assert excinfo.value.status_code == 307
        assert "evil.example" not in str(excinfo.value)

    def test_json_serialization_never_includes_token_in_client_repr(self) -> None:
        with make_onboarding(lambda request: json_response(200, WORKSPACES_RESPONSE)) as client:
            assert TOKEN not in repr(client)
            assert json.dumps(client.list_workspaces(TOKEN))
