from __future__ import annotations

import json
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import txtflow_cli.cli as cli_module
import txtflow_cli.profiles as profiles
from tests.support import BASE_URL, json_response, request_json
from txtflow_cli.cli import app
from txtflow_cli.client import doctor_from_env
from txtflow_cli.config import load_config
from txtflow_cli.onboarding import OnboardingClient

runner = CliRunner()
_ORIGINAL_READ_PASSWORD = cli_module._read_password
EMAIL = "owner@example.com"
PASSWORD = "correct-horse-battery-staple"
WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"
WORKSPACE_ID_2 = "66666666-6666-4666-8666-666666666666"
USER_ID = "55555555-5555-4555-8555-555555555555"
OTHER_USER_ID = "77777777-7777-4777-8777-777777777777"
CLI_TOKEN = "tf_cli_fake_token_for_tests_1234567890"
RAW_KEY = "tf_live_created_secret_key_1234567890"
DEVICE_ID = "33333333-3333-4333-8333-333333333333"
PAIRING_ID = "44444444-4444-4444-8444-444444444444"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeCliServer:
    """In-memory /api/cli/v1 fake for connect/disconnect CLI tests."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None, Any]] = []
        self.workspaces = [
            {
                "id": WORKSPACE_ID,
                "name": "Personal",
                "slug": "personal",
                "isPersonal": True,
                "role": "owner",
                "createdAt": "2026-12-30T00:00:00Z",
            }
        ]
        self.keys: dict[str, dict[str, Any]] = {}
        self.devices: dict[str, dict[str, Any]] = {}
        self.pairings: dict[str, dict[str, Any]] = {}
        self.pairing_status_sequence: list[str] = ["paired"]
        self.pairing_status_errors: list[tuple[int, dict[str, str] | None]] = []
        self.pairing_status_payloads: list[dict[str, Any]] = []
        self.pairing_status_timeouts = 0
        self.key_create_timeout = False
        self.key_create_status: int | None = None
        self.key_create_result_status: int | None = None
        self.user_id = USER_ID
        self.fail_delete_key = 0
        self.fail_delete_device = 0
        self.fail_list_keys = 0
        self.fail_cancel_pairing = 0
        self.cancel_pairing_without_device = False
        self.pair_on_cancel = False
        self.logout_calls = 0
        self._key_counter = 0
        self._pairing_counter = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        workspace_id = request.headers.get("X-Workspace-Id")
        body = request_json(request) if request.content else None
        self.calls.append((request.method, path, workspace_id, body))
        if (
            request.headers.get("Authorization") != f"Bearer {CLI_TOKEN}"
            and path != "/api/cli/v1/login"
        ):
            return httpx.Response(
                401,
                json={"error": {"code": "unauthorized", "message": "CLI authentication failed."}},
            )
        if request.method == "POST" and path == "/api/cli/v1/login":
            assert body is not None
            if body.get("password") != PASSWORD:
                return httpx.Response(
                    401,
                    json={
                        "error": {"code": "unauthorized", "message": "Incorrect email or password."}
                    },
                )
            return json_response(
                200,
                {
                    "token": CLI_TOKEN,
                    "tokenType": "Bearer",
                    "expiresAt": "2026-12-30T15:20:00Z",
                    "expiresInSeconds": 1200,
                    "user": {
                        "id": self.user_id,
                        "name": "Owner",
                        "email": body.get("email", EMAIL),
                        "emailVerified": False,
                    },
                },
            )
        if request.method == "POST" and path == "/api/cli/v1/logout":
            self.logout_calls += 1
            return httpx.Response(204)
        if request.method == "GET" and path == "/api/cli/v1/workspaces":
            return json_response(200, self.workspaces)
        if request.method == "GET" and path == "/api/cli/v1/api-keys":
            if self.fail_list_keys > 0:
                self.fail_list_keys -= 1
                return httpx.Response(
                    500,
                    json={"error": {"code": "server_error", "message": "Temporary list failure."}},
                )
            return json_response(200, self._active_keys(workspace_id))
        if request.method == "POST" and path == "/api/cli/v1/api-keys":
            assert body is not None
            if self.key_create_status is not None:
                return httpx.Response(
                    self.key_create_status,
                    json={
                        "error": {
                            "code": "server_error"
                            if self.key_create_status >= 500
                            else "too_many_requests",
                            "message": "Simulated key creation failure.",
                        }
                    },
                )
            key = self._create_key(body["name"], body["scopes"], workspace_id)
            if self.key_create_timeout:
                raise httpx.ReadTimeout("simulated lost response", request=request)
            if self.key_create_result_status is not None:
                if self.key_create_result_status in {204, 304}:
                    return httpx.Response(self.key_create_result_status)
                if 300 <= self.key_create_result_status <= 399:
                    return httpx.Response(
                        self.key_create_result_status,
                        headers={"Location": "https://elsewhere.example/key"},
                    )
                return httpx.Response(
                    self.key_create_result_status,
                    json={
                        "error": {
                            "code": "unexpected_status",
                            "message": "Simulated unexpected key creation status.",
                        }
                    },
                )
            return json_response(
                201,
                {
                    "id": key["id"],
                    "name": key["name"],
                    "key": key["key"],
                    "prefix": key["prefix"],
                    "lastFour": key["lastFour"],
                    "scopes": key["scopes"],
                    "createdAt": key["createdAt"],
                },
            )
        match = re.fullmatch(r"/api/cli/v1/api-keys/([^/]+)", path)
        if request.method == "DELETE" and match:
            key_id = match.group(1)
            key = self.keys.get(key_id)
            if key is None or key["workspaceId"] != workspace_id:
                return httpx.Response(
                    404, json={"error": {"code": "not_found", "message": "API key not found."}}
                )
            if self.fail_delete_key > 0:
                self.fail_delete_key -= 1
                return httpx.Response(
                    500,
                    json={"error": {"code": "server_error", "message": "Temporary key failure."}},
                )
            if key["revokedAt"] is None:
                key["revokedAt"] = datetime.now(UTC).isoformat()
            return httpx.Response(204)
        if request.method == "GET" and path == "/api/cli/v1/devices":
            return json_response(
                200,
                [
                    {"id": device["id"], "name": device["name"]}
                    for device in self.devices.values()
                    if device["workspaceId"] == workspace_id and device["revokedAt"] is None
                ],
            )
        if request.method == "POST" and path == "/api/cli/v1/pairing-codes":
            self._pairing_counter += 1
            pairing_id = f"44444444-4444-4444-8444-{self._pairing_counter:012d}"
            pairing = {
                "id": pairing_id,
                "code": "ABCD-EFGH",
                "qrPayload": "txtflow://pair?server=https%3A%2F%2Fphone.example&code=ABCD-EFGH",
                "expiresAt": "2026-12-30T00:10:00Z",
                "expiresInSeconds": 600,
            }
            self.pairings[pairing_id] = {
                "workspaceId": workspace_id,
                "device": None,
                "cancelled": False,
                "code": pairing["code"],
            }
            return json_response(201, pairing)
        match = re.fullmatch(r"/api/cli/v1/pairing-codes/([^/]+)", path)
        if request.method == "GET" and match:
            pairing_id = match.group(1)
            pairing = self.pairings.get(pairing_id)
            if pairing is None or pairing["workspaceId"] != workspace_id:
                return httpx.Response(
                    404, json={"error": {"code": "not_found", "message": "Pairing code not found."}}
                )
            if pairing.get("cancelled"):
                return json_response(
                    200,
                    {
                        "id": pairing_id,
                        "status": "expired",
                        "expiresAt": "2026-12-30T00:10:00Z",
                        "device": None,
                    },
                )
            if self.pairing_status_timeouts > 0:
                self.pairing_status_timeouts -= 1
                raise httpx.ReadTimeout("simulated pairing poll timeout", request=request)
            if self.pairing_status_payloads:
                return json_response(200, self.pairing_status_payloads.pop(0))
            if self.pairing_status_errors:
                error_status, error_headers = self.pairing_status_errors.pop(0)
                return httpx.Response(
                    error_status,
                    json={"error": {"code": "server_error", "message": "Temporary poll failure."}},
                    headers=error_headers or {},
                )
            status = (
                self.pairing_status_sequence.pop(0)
                if len(self.pairing_status_sequence) > 1
                else self.pairing_status_sequence[0]
            )
            if status == "paired" and pairing["device"] is None:
                self._pair_device(pairing, workspace_id)
            device = pairing["device"]
            return json_response(
                200,
                {
                    "id": pairing_id,
                    "status": status,
                    "expiresAt": "2026-12-30T00:10:00Z",
                    "device": (
                        {"id": device["id"], "name": device["name"]} if device is not None else None
                    ),
                },
            )
        if request.method == "DELETE" and match:
            pairing_id = match.group(1)
            pairing = self.pairings.get(pairing_id)
            if pairing is None or pairing["workspaceId"] != workspace_id:
                return httpx.Response(
                    404, json={"error": {"code": "not_found", "message": "Pairing code not found."}}
                )
            if self.fail_cancel_pairing > 0:
                self.fail_cancel_pairing -= 1
                return httpx.Response(
                    500,
                    json={
                        "error": {
                            "code": "server_error",
                            "message": "Temporary pairing cancel failure.",
                        }
                    },
                )
            if pairing["device"] is None and self.pair_on_cancel:
                self._pair_device(pairing, workspace_id)
            if self.cancel_pairing_without_device:
                if pairing["device"] is None:
                    self._pair_device(pairing, workspace_id)
                return json_response(
                    200,
                    {
                        "id": pairing_id,
                        "status": "paired",
                        "expiresAt": "2026-12-30T00:10:00Z",
                        "device": None,
                    },
                )
            if pairing["device"] is not None:
                device = pairing["device"]
                return json_response(
                    200,
                    {
                        "id": pairing_id,
                        "status": "paired",
                        "expiresAt": "2026-12-30T00:10:00Z",
                        "device": {"id": device["id"], "name": device["name"]},
                    },
                )
            pairing["cancelled"] = True
            return json_response(
                200,
                {
                    "id": pairing_id,
                    "status": "expired",
                    "expiresAt": "2026-12-30T00:10:00Z",
                    "device": None,
                },
            )
        match = re.fullmatch(r"/api/cli/v1/devices/([^/]+)", path)
        if request.method == "DELETE" and match:
            device_id = match.group(1)
            device = self.devices.get(device_id)
            if device is None or device["workspaceId"] != workspace_id:
                return httpx.Response(
                    404, json={"error": {"code": "not_found", "message": "Device not found."}}
                )
            if self.fail_delete_device > 0:
                self.fail_delete_device -= 1
                return httpx.Response(
                    500,
                    json={
                        "error": {"code": "server_error", "message": "Temporary device failure."}
                    },
                )
            device["revokedAt"] = datetime.now(UTC).isoformat()
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.method} {path}")

    def _pair_device(self, pairing: dict[str, Any], workspace_id: str | None) -> dict[str, Any]:
        device = {
            "id": f"33333333-3333-4333-8333-{len(self.devices) + 1:012d}",
            "name": "Kitchen phone",
            "workspaceId": workspace_id,
            "revokedAt": None,
        }
        self.devices[device["id"]] = device
        pairing["device"] = device
        return device

    def pair_with_code(self, code: str) -> str | None:
        for pairing in self.pairings.values():
            if pairing.get("code") != code:
                continue
            if pairing.get("cancelled") or pairing["device"] is not None:
                return None
            return self._pair_device(pairing, pairing["workspaceId"])["id"]
        return None

    def _create_key(self, name: str, scopes: list[str], workspace_id: str | None) -> dict[str, Any]:
        self._key_counter += 1
        key_id = f"22222222-2222-4222-8222-{self._key_counter:012d}"
        key = {
            "id": key_id,
            "name": name,
            "key": f"{RAW_KEY}_{self._key_counter}",
            "prefix": RAW_KEY[:12],
            "lastFour": RAW_KEY[-4:],
            "scopes": list(scopes),
            "createdAt": datetime.now(UTC).isoformat(),
            "createdByUserId": self.user_id,
            "workspaceId": workspace_id,
            "revokedAt": None,
        }
        self.keys[key_id] = key
        return key

    def _active_keys(self, workspace_id: str | None) -> list[dict[str, Any]]:
        return [
            {
                "id": key["id"],
                "name": key["name"],
                "prefix": key["prefix"],
                "lastFour": key["lastFour"],
                "scopes": key["scopes"],
                "lastUsedAt": None,
                "revokedAt": None,
                "createdAt": key["createdAt"],
                "createdByUserId": key["createdByUserId"],
            }
            for key in self.keys.values()
            if key["workspaceId"] == workspace_id and key["revokedAt"] is None
        ]

    def active_keys(self) -> list[dict[str, Any]]:
        return [key for key in self.keys.values() if key["revokedAt"] is None]

    def active_devices(self) -> list[dict[str, Any]]:
        return [device for device in self.devices.values() if device["revokedAt"] is None]

    def delete_calls(self) -> list[str]:
        return [path for method, path, _, _ in self.calls if method == "DELETE"]


def install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    server: FakeCliServer,
    *,
    stdin_tty: bool = True,
    stdout_tty: bool = False,
    password: str = PASSWORD,
    clock: FakeClock | None = None,
) -> FakeClock:
    clock = clock or FakeClock()
    monkeypatch.setattr(
        cli_module,
        "OnboardingClient",
        lambda server_url: OnboardingClient(
            server_url, transport=httpx.MockTransport(server.handle)
        ),
    )
    monkeypatch.setattr(cli_module, "_stdin_is_tty", lambda: stdin_tty)
    monkeypatch.setattr(cli_module, "_stdout_is_tty", lambda: stdout_tty)
    monkeypatch.setattr(
        cli_module,
        "_read_password",
        (lambda: password) if stdin_tty else _ORIGINAL_READ_PASSWORD,
    )
    monkeypatch.setattr(cli_module, "_monotonic", clock.monotonic)
    monkeypatch.setattr(cli_module, "_sleep", clock.sleep)
    return clock


def connect_args(*extra: str) -> list[str]:
    return [
        "connect",
        "--server",
        BASE_URL,
        "--email",
        EMAIL,
        "--workspace",
        WORKSPACE_ID,
        *extra,
    ]


def saved_profile() -> dict[str, Any] | None:
    return profiles.load_profile_metadata()


def _pair_device_in_server(server: FakeCliServer, pairing_id: str) -> str:
    pairing = server.pairings[pairing_id]
    device = {
        "id": f"33333333-3333-4333-8333-{len(server.devices) + 1:012d}",
        "name": "Kitchen phone",
        "workspaceId": WORKSPACE_ID,
        "revokedAt": None,
    }
    server.devices[device["id"]] = device
    pairing["device"] = device
    return device["id"]


class TestConnect:
    def test_connect_full_flow_read_only_qr_and_profile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_sequence = ["pending", "paired"]
        clock = install_fakes(monkeypatch, server, stdout_tty=True)

        result = runner.invoke(
            app,
            connect_args("--device-name", "Kitchen phone", "--scope", "read"),
            env={},
        )
        assert result.exit_code == 0, result.output
        assert "Connected TxtFlow" in result.stdout
        assert "Workspace: Personal" in result.stdout
        assert "messages:read" in result.stdout
        assert "read-only" in result.stdout
        # QR rendered to a TTY, and pairing details come from the payload.
        assert any(ch in result.stdout for ch in "█▀▄")
        assert "Server: https://phone.example" in result.stdout
        assert "Code: ABCD-EFGH" in result.stdout
        assert PASSWORD not in result.output
        assert CLI_TOKEN not in result.output
        assert RAW_KEY not in result.output
        assert clock.sleeps == [2.0]

        assert [call[:3] for call in server.calls[:4]] == [
            ("POST", "/api/cli/v1/login", None),
            ("GET", "/api/cli/v1/workspaces", None),
            ("POST", "/api/cli/v1/pairing-codes", WORKSPACE_ID),
            ("GET", "/api/cli/v1/pairing-codes/44444444-4444-4444-8444-000000000001", WORKSPACE_ID),
        ]
        login_body = server.calls[0][3]
        assert login_body["email"] == EMAIL
        assert login_body["password"] == PASSWORD
        assert login_body["clientName"].startswith("txtflow-cli ")
        key_create = next(
            call for call in server.calls if call[:2] == ("POST", "/api/cli/v1/api-keys")
        )
        assert key_create[2] == WORKSPACE_ID
        assert key_create[3]["scopes"] == ["messages:read"]
        assert re.fullmatch(
            r"txtflow-cli/[A-Za-z0-9._-]+/\d{8}T\d{6}Z/[0-9a-f]{6}",
            key_create[3]["name"],
        )
        assert server.logout_calls == 1

        metadata = saved_profile()
        assert metadata is not None
        assert metadata["server_url"] == BASE_URL
        assert metadata["workspace"].id == WORKSPACE_ID
        assert metadata["api_key"].read_only is True
        assert metadata["api_key"].secret_backend == "file"
        assert metadata["device"] is not None and metadata["device"].name == "Kitchen phone"
        assert not profiles.pending_exists()
        config_text = profiles.config_path().read_text(encoding="utf-8")
        credentials_text = profiles.credentials_path().read_text(encoding="utf-8")
        assert RAW_KEY not in config_text
        assert f"{RAW_KEY}_1" not in config_text
        assert f"{RAW_KEY}_1" in credentials_text
        assert CLI_TOKEN not in config_text and CLI_TOKEN not in credentials_text
        assert PASSWORD not in config_text and PASSWORD not in credentials_text
        if os.name == "posix":
            assert stat.S_IMODE(profiles.config_dir().stat().st_mode) == 0o700
            assert stat.S_IMODE(profiles.config_path().stat().st_mode) == 0o600
            assert stat.S_IMODE(profiles.credentials_path().stat().st_mode) == 0o600

        config = load_config()
        assert config.source == "profile"
        assert config.read_only_scope is True
        assert config.base_url == BASE_URL
        assert config.api_key == f"{RAW_KEY}_1"

    def test_connect_json_output_has_no_secrets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server, stdout_tty=False)
        result = runner.invoke(app, connect_args("--json"), env={})
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["connected"] is True
        assert payload["profile"] == "default"
        assert payload["serverUrl"] == BASE_URL
        assert payload["workspace"]["id"] == WORKSPACE_ID
        assert payload["apiKey"]["scopes"] == ["messages:read"]
        assert payload["apiKey"]["secretBackend"] == "file"
        assert payload["device"]["name"] == "Kitchen phone"
        combined = result.stdout + result.stderr
        assert RAW_KEY not in combined
        assert PASSWORD not in combined
        assert CLI_TOKEN not in combined
        assert "ABCD-EFGH" in result.stderr  # pairing instructions stay off stdout
        assert "█" not in result.stdout

    def test_connect_no_qr_and_no_pair(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server, stdout_tty=True)
        result = runner.invoke(app, connect_args("--no-qr", "--no-pair"), env={})
        assert result.exit_code == 0, result.output
        assert not any(ch in result.stdout for ch in "█▀▄")
        assert "Device: not paired" in result.stdout
        assert not any("pairing-codes" in call[1] for call in server.calls)
        metadata = saved_profile()
        assert metadata is not None and metadata["device"] is None
        key_call = next(
            call for call in server.calls if call[:2] == ("POST", "/api/cli/v1/api-keys")
        )
        assert key_call[3]["scopes"] == ["messages:read"]

    def test_connect_read_write_scope_creates_both(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args("--scope", "read-write", "--no-pair"), env={})
        assert result.exit_code == 0, result.output
        key_call = next(
            call for call in server.calls if call[:2] == ("POST", "/api/cli/v1/api-keys")
        )
        assert key_call[3]["scopes"] == ["messages:read", "messages:write"]
        metadata = saved_profile()
        assert metadata is not None and metadata["api_key"].read_only is False
        config = load_config()
        assert config.read_only_scope is False

    def test_connect_invalid_scope_fails_before_network(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args("--scope", "admin"), env={})
        assert result.exit_code == 1
        assert "--scope must be 'read' or 'read-write'." in result.stderr
        assert server.calls == []

    def test_connect_chooses_non_personal_workspace_by_name_or_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.workspaces = [
            {
                "id": WORKSPACE_ID,
                "name": "Team",
                "slug": "team",
                "isPersonal": False,
                "role": "owner",
                "createdAt": "2026-12-30T00:00:00Z",
            },
            {
                "id": WORKSPACE_ID_2,
                "name": "Shared",
                "slug": "shared",
                "isPersonal": False,
                "role": "member",
                "createdAt": "2026-12-30T00:00:00Z",
            },
        ]
        install_fakes(monkeypatch, server, stdin_tty=True)
        prompts: list[str] = []

        def choose_first(label: str, *, err: bool = False) -> str:
            prompts.append(label)
            return "1"

        monkeypatch.setattr(cli_module, "_prompt_text", choose_first)
        result = runner.invoke(
            app,
            ["connect", "--server", BASE_URL, "--email", EMAIL, "--no-pair"],
            env={},
        )
        assert result.exit_code == 0, result.output
        assert prompts and prompts[0] == "Workspace number, name, or UUID"
        key_call = next(
            call for call in server.calls if call[:2] == ("POST", "/api/cli/v1/api-keys")
        )
        assert key_call[2] == WORKSPACE_ID
        assert not profiles.pending_exists()
        assert profiles.profile_exists()
        assert server.logout_calls == 1

    def test_connect_workspace_selection_by_name_and_member_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.workspaces = [
            {
                "id": WORKSPACE_ID,
                "name": "Team",
                "slug": "team",
                "isPersonal": False,
                "role": "owner",
                "createdAt": "2026-12-30T00:00:00Z",
            },
            {
                "id": WORKSPACE_ID_2,
                "name": "Shared",
                "slug": "shared",
                "isPersonal": False,
                "role": "member",
                "createdAt": "2026-12-30T00:00:00Z",
            },
        ]
        fake_clock = install_fakes(monkeypatch, server)
        result = runner.invoke(
            app,
            [
                "connect",
                "--server",
                BASE_URL,
                "--email",
                EMAIL,
                "--workspace",
                "Team",
                "--no-pair",
            ],
            env={},
        )
        assert result.exit_code == 0, result.output
        key_call = next(
            call for call in server.calls if call[:2] == ("POST", "/api/cli/v1/api-keys")
        )
        assert key_call[2] == WORKSPACE_ID

        profiles.remove_local_profile()
        server.calls.clear()
        member = runner.invoke(
            app,
            [
                "connect",
                "--server",
                BASE_URL,
                "--email",
                EMAIL,
                "--workspace",
                "Shared",
                "--no-pair",
            ],
            env={},
        )
        assert member.exit_code == 1
        assert "not eligible" in member.stderr
        assert server.logout_calls == 2
        assert not profiles.pending_exists()
        _ = fake_clock

    def test_connect_confirmed_expired_pairing_creates_no_key_or_profile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_sequence = ["expired"]
        install_fakes(monkeypatch, server)
        expired = runner.invoke(app, connect_args(), env={})
        assert expired.exit_code == 1
        assert "pairing code expired" in expired.stderr.lower()
        assert "No API key was created." in expired.stderr
        assert server.active_keys() == []
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()
        assert server.logout_calls == 1
        assert not any(call[:2] == ("POST", "/api/cli/v1/api-keys") for call in server.calls)

    def test_connect_pairing_deadline_without_confirmation_keeps_pending_then_disconnect_cancels(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_sequence = ["pending"]
        clock = install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "Pairing was not confirmed before the polling deadline" in result.stderr
        assert "Pending state with the pairing ID was kept" in result.stderr
        assert "No API key was created." in result.stderr
        assert clock.sleeps
        pending = profiles.read_pending()
        assert pending is not None
        pairing_id = pending.get("pairingId")
        assert isinstance(pairing_id, str) and pairing_id
        assert pending.get("device") is None
        assert server.active_keys() == []
        assert not any(call[:2] == ("POST", "/api/cli/v1/api-keys") for call in server.calls)
        assert not profiles.profile_exists()
        assert server.logout_calls == 1

        server.calls.clear()
        disconnect = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert disconnect.exit_code == 0, disconnect.output
        assert json.loads(disconnect.stdout)["pendingCleaned"] is True
        assert (
            "DELETE",
            f"/api/cli/v1/pairing-codes/{pairing_id}",
            WORKSPACE_ID,
        ) in [call[:3] for call in server.calls]
        assert server.pair_with_code("ABCD-EFGH") is None
        assert server.active_devices() == []
        assert not profiles.pending_exists()

    def test_connect_refuses_existing_profile_and_pending_state(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        first = runner.invoke(app, connect_args(), env={})
        assert first.exit_code == 0, first.output
        calls_after_first = len(server.calls)

        metadata = saved_profile()
        assert metadata is not None
        second = runner.invoke(app, connect_args("--no-pair"), env={})
        assert second.exit_code == 1
        assert "already exists" in second.stderr
        assert "txtflow disconnect" in second.stderr
        assert metadata["server_url"] in second.stderr
        assert metadata["api_key"].name in second.stderr
        assert metadata["api_key"].id in second.stderr
        assert "messages:read" in second.stderr
        assert metadata["device"] is not None
        assert metadata["device"].id in second.stderr
        assert RAW_KEY not in second.output
        assert len(server.calls) == calls_after_first

        profiles.remove_local_profile()
        profiles.write_pending(
            {
                "version": 1,
                "serverUrl": BASE_URL,
                "workspace": {"id": WORKSPACE_ID, "name": "Personal", "role": "owner"},
                "scopes": ["messages:read"],
                "createdAt": "2026-12-30T00:00:00Z",
                "device": None,
            }
        )
        third = runner.invoke(app, connect_args("--no-pair"), env={})
        assert third.exit_code == 1
        assert "unfinished" in third.stderr.lower()
        assert "txtflow disconnect" in third.stderr
        assert len(server.calls) == calls_after_first
        profiles.clear_pending()

    def test_connect_warns_when_env_connection_variables_are_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        result = runner.invoke(
            app,
            connect_args("--no-pair"),
            env={"TXTFLOW_BASE_URL": "https://env.example", "TXTFLOW_API_KEY": "tf_live_envkey"},
        )
        assert result.exit_code == 0, result.output
        assert "will override the saved profile" in result.stderr
        config = load_config()
        assert config.source == "profile"
        assert config.base_url == BASE_URL

    def test_connect_requires_tty_for_password_and_sends_no_request_without_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server, stdin_tty=False)
        result = runner.invoke(app, connect_args("--no-pair"), env={})
        assert result.exit_code == 1
        assert "interactive terminal" in result.stderr
        assert "password" in result.stderr.lower()
        assert server.calls == []
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()

    def test_connect_missing_server_or_email_without_tty_fails_before_network(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server, stdin_tty=False)
        no_server = runner.invoke(app, ["connect", "--email", EMAIL, "--no-pair"], env={})
        assert no_server.exit_code == 1
        assert "--server is required" in no_server.stderr
        no_email = runner.invoke(app, ["connect", "--server", BASE_URL, "--no-pair"], env={})
        assert no_email.exit_code == 1
        assert "--email is required" in no_email.stderr
        assert server.calls == []

    def test_connect_bad_login_is_safe_and_does_not_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server, password="wrong-password")
        result = runner.invoke(app, connect_args("--no-pair"), env={})
        assert result.exit_code == 1
        assert "Incorrect email or password." in result.stderr
        assert "wrong-password" not in result.output
        assert [call[:2] for call in server.calls] == [("POST", "/api/cli/v1/login")]
        assert not profiles.pending_exists()

    def test_connect_unsupported_server_shows_clear_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="<html>missing</html>")

        monkeypatch.setattr(
            cli_module,
            "OnboardingClient",
            lambda server_url: OnboardingClient(server_url, transport=httpx.MockTransport(handler)),
        )
        monkeypatch.setattr(cli_module, "_stdin_is_tty", lambda: True)
        monkeypatch.setattr(cli_module, "_read_password", lambda: PASSWORD)
        result = runner.invoke(app, connect_args("--no-pair"), env={})
        assert result.exit_code == 1
        assert "/api/cli/v1" in result.stderr
        assert "Upgrade the server" in result.stderr
        assert PASSWORD not in result.output

    def test_connect_key_timeout_cleanup_success_clears_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.key_create_timeout = True
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "cleanup completed" in result.stderr
        assert "no profile was saved" in result.stderr
        assert RAW_KEY not in result.output
        assert server.active_keys() == []
        assert server.active_devices() == []
        assert len(server.delete_calls()) == 2
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()
        assert server.logout_calls == 1

    def test_connect_key_timeout_cleanup_failure_keeps_pending_then_disconnect_recovers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.key_create_timeout = True
        server.fail_delete_key = 1
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "cleanup could not be confirmed" in result.stderr
        assert "Pending state was kept" in result.stderr
        assert "txtflow disconnect" in result.stderr
        assert not profiles.profile_exists()
        assert profiles.pending_exists()
        assert len(server.active_keys()) == 1
        # Device unpair succeeded even though key revocation failed; cleanup is idempotent.
        assert server.active_devices() == []
        assert server.logout_calls == 1

        disconnect = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes"], env={})
        assert disconnect.exit_code == 0, disconnect.output
        assert "Disconnected TxtFlow" in disconnect.stdout
        assert server.active_keys() == []
        assert not profiles.pending_exists()
        assert not profiles.profile_exists()
        assert server.logout_calls == 2
        assert len(server.delete_calls()) == 4  # cleanup attempt + retry key + device twice

    def test_connect_definitive_key_rejection_unpairs_device_and_clears_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.key_create_status = 429
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "No API key was created; cleanup completed." in result.stderr
        assert server.keys == {}
        assert server.active_devices() == []
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()
        assert server.logout_calls == 1

    def test_connect_5xx_key_creation_is_ambiguous_and_runs_cleanup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.key_create_status = 500
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "did not return a usable response" in result.stderr
        assert "cleanup completed" in result.stderr
        assert server.active_devices() == []
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()

    def test_connect_save_failure_revokes_key_and_unpairs_device(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)

        def fail_save(**kwargs: Any) -> Any:
            raise profiles.ConfigError("simulated local disk failure")

        monkeypatch.setattr(cli_module, "save_profile", fail_save)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "simulated local disk failure" in result.stderr
        assert "revoked and the paired device was removed" in result.stderr
        assert "no profile was saved" in result.stderr
        assert server.active_keys() == []
        assert server.active_devices() == []
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()
        assert server.logout_calls == 1
        assert RAW_KEY not in result.output

    def test_connect_save_failure_with_failed_cleanup_keeps_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.fail_delete_key = 1
        install_fakes(monkeypatch, server)

        def fail_save(**kwargs: Any) -> Any:
            raise profiles.ConfigError("simulated local disk failure")

        monkeypatch.setattr(cli_module, "save_profile", fail_save)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "remote cleanup could not be confirmed" in result.stderr
        assert profiles.pending_exists()
        assert not profiles.profile_exists()
        assert server.logout_calls == 1


class TestDisconnect:
    def _connected(self, monkeypatch: pytest.MonkeyPatch, server: FakeCliServer) -> None:
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 0, result.output

    def test_disconnect_success_revokes_saved_key_device_and_removes_profile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        self._connected(monkeypatch, server)
        key = next(iter(server.keys.values()))
        device = next(iter(server.devices.values()))
        server.calls.clear()

        result = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes"], env={})
        assert result.exit_code == 0, result.output
        assert "Disconnected TxtFlow." in result.stdout
        assert f"Revoked API key: {key['id']}" in result.stdout
        assert f"Unpaired device: {device['id']}" in result.stdout
        assert server.keys[key["id"]]["revokedAt"] is not None
        assert server.devices[device["id"]]["revokedAt"] is not None
        assert not profiles.profile_exists()
        assert not profiles.credentials_path().exists()
        assert not profiles.pending_exists()
        assert server.logout_calls == 2
        assert all(
            call[2] == WORKSPACE_ID
            for call in server.calls
            if call[1].startswith(("/api/cli/v1/api-keys/", "/api/cli/v1/devices/"))
        )
        assert RAW_KEY not in result.output
        assert PASSWORD not in result.output

    def test_disconnect_json_output(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = FakeCliServer()
        self._connected(monkeypatch, server)
        result = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["disconnected"] is True
        assert payload["localOnly"] is False
        assert payload["serverUrl"] == BASE_URL
        assert len(payload["revokedApiKeys"]) == 1
        assert len(payload["unpairedDevices"]) == 1
        assert payload["removedProfile"] is True
        assert RAW_KEY not in result.stdout
        assert CLI_TOKEN not in result.stdout

    def test_disconnect_local_only_makes_no_network_calls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        self._connected(monkeypatch, server)
        server.calls.clear()
        result = runner.invoke(app, ["disconnect", "--local-only", "--yes"], env={})
        assert result.exit_code == 0, result.output
        assert "Local TxtFlow profile and pending state removed." in result.stdout
        assert "not revoked" in result.stdout
        assert "environment variables are unaffected" in result.stdout.lower()
        assert server.calls == []
        assert len(server.active_keys()) == 1
        assert len(server.active_devices()) == 1
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()

    def test_disconnect_requires_confirmation_without_tty_or_yes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        self._connected(monkeypatch, server)
        server.calls.clear()
        install_fakes(monkeypatch, server, stdin_tty=False)
        result = runner.invoke(app, ["disconnect", "--email", EMAIL], env={})
        assert result.exit_code == 1
        assert "pass --yes" in result.stderr
        assert server.calls == []
        assert profiles.profile_exists()

    def test_disconnect_cancel_and_confirm_prompts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = FakeCliServer()
        self._connected(monkeypatch, server)
        server.calls.clear()
        install_fakes(monkeypatch, server, stdin_tty=True)
        monkeypatch.setattr(cli_module, "_confirm", lambda question, default=False, **_: False)
        cancelled = runner.invoke(app, ["disconnect", "--email", EMAIL, "--json"], env={})
        assert cancelled.exit_code == 0, cancelled.output
        assert json.loads(cancelled.stdout) == {"disconnected": False, "cancelled": True}
        assert server.calls == []
        assert profiles.profile_exists()

        monkeypatch.setattr(cli_module, "_confirm", lambda question, default=False, **_: True)
        confirmed = runner.invoke(app, ["disconnect", "--email", EMAIL], env={})
        assert confirmed.exit_code == 0, confirmed.output
        assert "Disconnected TxtFlow." in confirmed.stdout
        assert not profiles.profile_exists()

    def test_disconnect_local_only_requires_yes_or_confirmation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        self._connected(monkeypatch, server)
        install_fakes(monkeypatch, server, stdin_tty=False)
        refused = runner.invoke(app, ["disconnect", "--local-only"], env={})
        assert refused.exit_code == 1
        assert "pass --yes" in refused.stderr
        assert profiles.profile_exists()

        install_fakes(monkeypatch, server, stdin_tty=True)
        monkeypatch.setattr(cli_module, "_confirm", lambda question, default=False, **_: False)
        cancelled = runner.invoke(app, ["disconnect", "--local-only"], env={})
        assert cancelled.exit_code == 0
        assert "Disconnect cancelled." in cancelled.stdout
        assert profiles.profile_exists()

        monkeypatch.setattr(cli_module, "_confirm", lambda question, default=False, **_: True)
        confirmed = runner.invoke(app, ["disconnect", "--local-only"], env={})
        assert confirmed.exit_code == 0
        assert not profiles.profile_exists()
        assert len(server.active_keys()) == 1

    def test_disconnect_partial_failure_keeps_profile_and_retry_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        self._connected(monkeypatch, server)
        key = next(iter(server.keys.values()))
        device = next(iter(server.devices.values()))
        server.fail_delete_device = 1
        server.calls.clear()

        first = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes"], env={})
        assert first.exit_code == 1
        assert "Disconnect incomplete" in first.stderr
        assert "unpair device" in first.stderr
        assert "Local profile/pending state was kept" in first.stderr
        assert server.keys[key["id"]]["revokedAt"] is not None
        assert server.devices[device["id"]]["revokedAt"] is None
        assert profiles.profile_exists()
        assert server.logout_calls == 2

        retry = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes"], env={})
        assert retry.exit_code == 0, retry.output
        assert server.devices[device["id"]]["revokedAt"] is not None
        assert not profiles.profile_exists()
        assert server.logout_calls == 3
        key_deletes = [
            call for call in server.calls if call[0] == "DELETE" and "/api-keys/" in call[1]
        ]
        device_deletes = [
            call for call in server.calls if call[0] == "DELETE" and "/devices/" in call[1]
        ]
        assert len(key_deletes) == 2
        assert len(device_deletes) == 2

    def test_disconnect_without_profile_or_pending_is_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, ["disconnect", "--yes"], env={})
        assert result.exit_code == 1
        assert "No saved TxtFlow profile or pending connection found." in result.stderr
        local = runner.invoke(app, ["disconnect", "--local-only", "--yes"], env={})
        assert local.exit_code == 1
        assert "No saved TxtFlow profile or pending connection found." in local.stderr
        assert server.calls == []

    def test_disconnect_requires_tty_for_password_before_network(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        self._connected(monkeypatch, server)
        server.calls.clear()
        install_fakes(monkeypatch, server, stdin_tty=False)
        result = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes"], env={})
        assert result.exit_code == 1
        assert "interactive terminal" in result.stderr
        assert server.calls == []
        assert profiles.profile_exists()


class TestStoreIsolation:
    def test_preview_and_version_never_touch_profile_or_keychain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store: dict[str, str] = {}
        monkeypatch.setattr(profiles, "keychain_available", lambda: True)
        monkeypatch.setattr(profiles, "keychain_get", lambda: store.get("default"))
        monkeypatch.setattr(
            profiles, "keychain_set", lambda value: store.__setitem__("default", value)
        )
        monkeypatch.setattr(profiles, "keychain_delete", lambda: store.pop("default", None))
        profiles.save_profile(
            server_url=BASE_URL,
            workspace={"id": WORKSPACE_ID, "name": "Personal", "role": "owner"},
            api_key={
                "id": "22222222-2222-4222-8222-222222222222",
                "name": "CLI key",
                "prefix": "tf_live_test",
                "lastFour": "7890",
                "scopes": ["messages:read"],
            },
            device=None,
            created_at="2026-12-30T00:00:00Z",
            secret="tf_live_secret_for_isolation_test",
        )
        # With the keychain unavailable, load_config must fail closed for runtime commands.
        monkeypatch.setattr(profiles, "keychain_available", lambda: False)

        preview = runner.invoke(
            app,
            [
                "preview",
                "--to",
                "+15550100001",
                "--body",
                "Hello",
                "--idempotency-key",
                "iso-1",
            ],
            env={},
        )
        assert preview.exit_code == 0, preview.output
        version = runner.invoke(app, ["version"], env={})
        assert version.exit_code == 0, version.output

        doctor = runner.invoke(app, ["doctor", "--json"], env={})
        assert doctor.exit_code == 1
        payload = json.loads(doctor.stdout)
        assert payload["source"] is None
        assert payload["readOnly"] is False
        assert "keychain" in payload["config"]["message"]

    def test_doctor_human_prints_source_and_read_only_without_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profiles.save_profile(
            server_url=BASE_URL,
            workspace={"id": WORKSPACE_ID, "name": "Personal", "role": "owner"},
            api_key={
                "id": "22222222-2222-4222-8222-222222222222",
                "name": "CLI key",
                "prefix": "tf_live_test",
                "lastFour": "7890",
                "scopes": ["messages:read"],
            },
            device=None,
            created_at="2026-12-30T00:00:00Z",
            secret="tf_live_secret_for_doctor_test",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/health":
                return json_response(200, {"status": "ok"})
            return httpx.Response(
                404, json={"error": {"code": "not_found", "message": "Message not found."}}
            )

        monkeypatch.setattr(
            cli_module,
            "doctor_from_env",
            lambda: doctor_from_env(transport=httpx.MockTransport(handler)),
        )
        result = runner.invoke(app, ["doctor"], env={})
        assert result.exit_code == 0, result.output
        assert "Source: profile (read-only; sends blocked locally)" in result.stdout
        assert "tf_live_secret_for_doctor_test" not in result.output


def _pending_from_metadata(
    metadata: dict[str, Any],
    *,
    creator: str = USER_ID,
) -> dict[str, Any]:
    device = metadata["device"]
    return {
        "version": 1,
        "serverUrl": metadata["server_url"],
        "workspace": {
            "id": metadata["workspace"].id,
            "name": metadata["workspace"].name,
            "role": metadata["workspace"].role,
        },
        "scopes": list(metadata["api_key"].scopes),
        "createdByUserId": creator,
        "createdAt": metadata["created_at"],
        "device": (
            {"id": device.id, "name": device.name, "pairedAt": device.paired_at}
            if device is not None
            else None
        ),
        "apiKey": {"name": metadata["api_key"].name},
    }


class TestKeyCreateRecovery:
    @pytest.mark.parametrize("status", [200, 202, 204, 302, 307, 408, 425])
    def test_key_created_but_non_success_status_revokes_key_and_clears_pending(
        self, monkeypatch: pytest.MonkeyPatch, status: int
    ) -> None:
        server = FakeCliServer()
        server.key_create_result_status = status
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "cleanup completed" in result.stderr
        assert "no profile was saved" in result.stderr
        assert RAW_KEY not in result.output
        assert server.active_keys() == []
        assert server.active_devices() == []
        assert any(call[:2] == ("GET", "/api/cli/v1/api-keys") for call in server.calls)
        assert len(server.delete_calls()) == 2
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()
        assert server.logout_calls == 1

    def test_true_definitive_400_rejection_runs_full_lookup_and_clears_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.key_create_status = 400
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "No API key was created; cleanup completed." in result.stderr
        assert any(call[:2] == ("GET", "/api/cli/v1/api-keys") for call in server.calls)
        assert server.active_devices() == []
        assert not profiles.pending_exists()
        assert not profiles.profile_exists()

    def test_key_lookup_failure_keeps_pending_for_manual_cleanup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.key_create_timeout = True
        server.fail_list_keys = 1
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "cleanup could not be confirmed" in result.stderr
        assert "Pending state was kept" in result.stderr
        assert "txtflow disconnect" in result.stderr
        assert profiles.pending_exists()
        assert not profiles.profile_exists()
        assert len(server.active_keys()) == 1

    def test_multiple_matching_keys_keeps_pending(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = FakeCliServer()
        server.key_create_timeout = True
        label = "txtflow-cli/test/20261230T000000Z/abcdef"
        monkeypatch.setattr(cli_module, "_key_label", lambda: label)
        server._create_key(label, ["messages:read"], WORKSPACE_ID)
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "multiple API keys matched the pending label" in result.stderr
        assert profiles.pending_exists()
        assert len(server.active_keys()) == 2

    def test_plus_10_minute_local_clock_skew_still_matches_pending_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.key_create_timeout = True
        install_fakes(monkeypatch, server)
        monkeypatch.setattr(
            cli_module,
            "_utc_now",
            lambda: datetime.now(UTC) + timedelta(minutes=10),
        )
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "cleanup completed" in result.stderr
        assert server.active_keys() == []
        assert server.active_devices() == []
        assert not profiles.pending_exists()
        assert not profiles.profile_exists()
        assert len(server.delete_calls()) == 2


class TestPairingRobustness:
    def test_pairing_poll_503_retried_then_succeeds_with_retry_after(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_sequence = ["pending", "paired"]
        server.pairing_status_errors = [(503, {"Retry-After": "5"})]
        clock = install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 0, result.output
        assert clock.sleeps == [5.0, 2.0]
        assert profiles.profile_exists()
        assert len(server.active_devices()) == 1
        assert len(server.active_keys()) == 1

    @pytest.mark.parametrize("status_code", [401, 403, 404])
    def test_pairing_poll_non_retryable_error_keeps_pending_and_disconnect_unpairs_late_phone(
        self, monkeypatch: pytest.MonkeyPatch, status_code: int
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_errors = [(status_code, None)]
        install_fakes(monkeypatch, server)

        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "Pending state with the pairing ID was kept" in result.stderr
        assert "pairing code may still be active" in result.stderr
        assert "`txtflow disconnect`" in result.stderr
        pending = profiles.read_pending()
        assert pending is not None
        pairing_id = pending.get("pairingId")
        assert isinstance(pairing_id, str) and pairing_id
        assert pending.get("device") is None
        assert server.active_keys() == []
        assert server.active_devices() == []
        assert not profiles.profile_exists()
        assert server.logout_calls == 1

        # The code is still valid server-side, so a phone can pair after the CLI stopped.
        paired_id = server.pair_with_code("ABCD-EFGH")
        assert paired_id is not None
        server.pairing_status_sequence = ["paired"]
        server.calls.clear()
        disconnect = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert disconnect.exit_code == 0, disconnect.output
        payload = json.loads(disconnect.stdout)
        assert payload["pendingCleaned"] is True
        assert payload["unpairedDevices"] == [paired_id]
        assert server.active_devices() == []
        assert not profiles.pending_exists()
        assert not profiles.profile_exists()

    def test_pairing_poll_401_late_phone_disconnect_failure_keeps_pending_then_retry_cleans(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_errors = [(401, None)]
        install_fakes(monkeypatch, server)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        paired_id = server.pair_with_code("ABCD-EFGH")
        assert paired_id is not None
        pending = profiles.read_pending()
        assert pending is not None
        pairing_id = pending.get("pairingId")
        assert isinstance(pairing_id, str) and pairing_id

        server.pairing_status_sequence = ["paired"]
        server.fail_delete_device = 1
        failed = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes"], env={})
        assert failed.exit_code == 1
        assert "Disconnect incomplete" in failed.stderr
        assert "unpair device" in failed.stderr
        assert "Local profile/pending state was kept" in failed.stderr
        assert len(server.active_devices()) == 1
        still_pending = profiles.read_pending()
        assert still_pending is not None and still_pending.get("pairingId") == pairing_id

        retry = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert retry.exit_code == 0, retry.output
        assert json.loads(retry.stdout)["pendingCleaned"] is True
        assert server.active_devices() == []
        assert not profiles.pending_exists()

    def test_pairing_poll_malformed_200_keeps_pending_and_disconnect_cancels_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_payloads = [{"id": "not-a-real-pairing", "status": "mystery"}]
        install_fakes(monkeypatch, server)

        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "unexpected pairing status response" in result.stderr
        assert "Pending state with the pairing ID was kept" in result.stderr
        pending = profiles.read_pending()
        assert pending is not None
        pairing_id = pending.get("pairingId")
        assert isinstance(pairing_id, str) and pairing_id
        assert pending.get("device") is None
        assert server.active_keys() == []
        assert server.active_devices() == []
        assert not profiles.profile_exists()

        server.pairing_status_sequence = ["pending"]
        server.calls.clear()
        disconnect = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert disconnect.exit_code == 0, disconnect.output
        payload = json.loads(disconnect.stdout)
        assert payload["pendingCleaned"] is True
        assert payload["unpairedDevices"] == []
        assert (
            "DELETE",
            f"/api/cli/v1/pairing-codes/{pairing_id}",
            WORKSPACE_ID,
        ) in [call[:3] for call in server.calls]
        assert server.pair_with_code("ABCD-EFGH") is None
        assert server.active_devices() == []
        assert not profiles.pending_exists()

    def test_pairing_poll_paired_response_without_device_keeps_pending_for_disconnect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_payloads = [
            {
                "id": "44444444-4444-4444-8444-000000000001",
                "status": "paired",
                "expiresAt": "2026-12-30T00:10:00Z",
            }
        ]
        install_fakes(monkeypatch, server)

        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "unexpected paired-device response" in result.stderr
        assert "Pending state with the pairing ID was kept" in result.stderr
        pending = profiles.read_pending()
        assert pending is not None
        assert pending.get("pairingId") == "44444444-4444-4444-8444-000000000001"
        assert pending.get("device") is None
        assert server.active_keys() == []
        assert server.active_devices() == []
        assert not profiles.profile_exists()

        paired_id = server.pair_with_code("ABCD-EFGH")
        assert paired_id is not None
        server.pairing_status_sequence = ["paired"]
        server.calls.clear()
        disconnect = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert disconnect.exit_code == 0, disconnect.output
        payload = json.loads(disconnect.stdout)
        assert payload["pendingCleaned"] is True
        assert payload["unpairedDevices"] == [paired_id]
        assert server.active_devices() == []
        assert not profiles.pending_exists()

    def test_pairing_poll_timeouts_until_deadline_keep_pending_for_disconnect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_timeouts = 10_000
        clock = install_fakes(monkeypatch, server)

        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "Pairing was not confirmed before the polling deadline" in result.stderr
        assert "Pending state with the pairing ID was kept" in result.stderr
        assert clock.sleeps
        pending = profiles.read_pending()
        assert pending is not None
        pairing_id = pending.get("pairingId")
        assert isinstance(pairing_id, str) and pairing_id
        assert pending.get("device") is None
        assert server.active_keys() == []
        assert server.active_devices() == []
        assert not profiles.profile_exists()

        server.pairing_status_timeouts = 0
        paired_id = server.pair_with_code("ABCD-EFGH")
        assert paired_id is not None
        server.pairing_status_sequence = ["paired"]
        disconnect = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert disconnect.exit_code == 0, disconnect.output
        payload = json.loads(disconnect.stdout)
        assert payload["unpairedDevices"] == [paired_id]
        assert server.active_devices() == []
        assert not profiles.pending_exists()

    def test_pending_write_failure_after_pairing_unpairs_device(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        real_write_pending = cli_module.write_pending

        def failing_write_pending(data: dict[str, Any], env: Any = None) -> None:
            if data.get("device"):
                raise profiles.ConfigError("simulated pending write failure")
            real_write_pending(data, env=env)

        monkeypatch.setattr(cli_module, "write_pending", failing_write_pending)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "simulated pending write failure" in result.stderr
        assert "paired device was unpaired" in result.stderr
        assert server.active_devices() == []
        assert server.active_keys() == []
        assert not profiles.profile_exists()
        assert not profiles.pending_exists()

    def test_pending_write_failure_and_unpair_failure_keeps_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.fail_delete_device = 5
        install_fakes(monkeypatch, server)
        real_write_pending = cli_module.write_pending

        def failing_write_pending(data: dict[str, Any], env: Any = None) -> None:
            if data.get("device"):
                raise profiles.ConfigError("simulated pending write failure")
            real_write_pending(data, env=env)

        monkeypatch.setattr(cli_module, "write_pending", failing_write_pending)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        device = next(iter(server.active_devices()))
        assert "could not be unpaired" in result.stderr
        assert device["name"] in result.stderr
        assert device["id"] in result.stderr
        assert "manually in the TxtFlow dashboard (Devices)" in result.stderr
        assert "do not rely on `txtflow disconnect` alone" in result.stderr
        assert "finish cleanup" not in result.stderr
        assert profiles.pending_exists()
        pending = profiles.read_pending()
        assert pending is not None and pending.get("pairingId")
        assert pending.get("device") is None
        assert len(server.active_devices()) == 1
        assert server.active_keys() == []

    def test_pending_write_failure_unpair_failure_then_disconnect_resolves_pairing_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.fail_delete_device = 1
        install_fakes(monkeypatch, server)
        real_write_pending = cli_module.write_pending

        def failing_write_pending(data: dict[str, Any], env: Any = None) -> None:
            if data.get("device"):
                raise profiles.ConfigError("simulated pending write failure")
            real_write_pending(data, env=env)

        monkeypatch.setattr(cli_module, "write_pending", failing_write_pending)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        device = next(iter(server.active_devices()))
        assert device["id"] in result.stderr
        assert device["name"] in result.stderr
        assert "do not rely on `txtflow disconnect` alone" in result.stderr
        pending = profiles.read_pending()
        assert pending is not None
        pairing_id = pending.get("pairingId")
        assert isinstance(pairing_id, str) and pairing_id
        assert pending.get("device") is None
        assert len(server.active_devices()) == 1

        server.calls.clear()
        disconnect = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert disconnect.exit_code == 0, disconnect.output
        payload = json.loads(disconnect.stdout)
        assert payload["unpairedDevices"] == [device["id"]]
        assert payload["pendingCleaned"] is True
        assert server.active_devices() == []
        assert not profiles.pending_exists()
        assert any(
            call[:3] == ("GET", f"/api/cli/v1/pairing-codes/{pairing_id}", WORKSPACE_ID)
            for call in server.calls
        )

    def test_keyboard_interrupt_during_polling_keeps_pending_and_logs_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_sequence = ["pending"]
        install_fakes(monkeypatch, server)

        def interrupt(_seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(cli_module, "_sleep", interrupt)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "interrupted while waiting for the phone to pair" in result.stderr
        assert profiles.pending_exists()
        assert not profiles.profile_exists()
        assert server.active_keys() == []
        assert server.logout_calls == 1

    def test_keyboard_interrupt_after_pairing_unpairs_device_and_keeps_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        real_write_pending = cli_module.write_pending

        def interrupting_write_pending(data: dict[str, Any], env: Any = None) -> None:
            if data.get("device"):
                raise KeyboardInterrupt
            real_write_pending(data, env=env)

        monkeypatch.setattr(cli_module, "write_pending", interrupting_write_pending)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "interrupted after the phone paired" in result.stderr
        assert server.active_devices() == []
        assert server.active_keys() == []
        assert profiles.pending_exists()
        assert not profiles.profile_exists()

    def test_keyboard_interrupt_after_pairing_unpair_failure_reports_device_and_manual_action(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.fail_delete_device = 1
        install_fakes(monkeypatch, server)
        real_write_pending = cli_module.write_pending

        def interrupting_write_pending(data: dict[str, Any], env: Any = None) -> None:
            if data.get("device"):
                raise KeyboardInterrupt
            real_write_pending(data, env=env)

        monkeypatch.setattr(cli_module, "write_pending", interrupting_write_pending)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        device = next(iter(server.active_devices()))
        assert "interrupted after the phone paired" in result.stderr
        assert device["name"] in result.stderr
        assert device["id"] in result.stderr
        assert "could not be unpaired" in result.stderr
        assert "manually in the TxtFlow dashboard (Devices)" in result.stderr
        assert profiles.pending_exists()
        pending = profiles.read_pending()
        assert pending is not None and pending.get("pairingId")
        assert len(server.active_devices()) == 1
        assert server.active_keys() == []

    def test_keyboard_interrupt_during_retry_after_sleep_after_server_pairing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_sequence = ["paired"]
        server.pairing_status_errors = [(503, {"Retry-After": "4"})]
        install_fakes(monkeypatch, server)
        paired_device: dict[str, str] = {}

        def interrupt_after_server_pairing(seconds: float) -> None:
            assert seconds == 4.0
            pairing_id = next(iter(server.pairings))
            paired_device["id"] = _pair_device_in_server(server, pairing_id)
            raise KeyboardInterrupt

        monkeypatch.setattr(cli_module, "_sleep", interrupt_after_server_pairing)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "interrupted while waiting for the phone to pair" in result.stderr
        assert "was unpaired" in result.stderr
        assert server.active_devices() == []
        assert server.active_keys() == []
        assert not profiles.profile_exists()
        pending = profiles.read_pending()
        assert pending is not None
        assert isinstance(pending.get("pairingId"), str) and pending["pairingId"]
        assert pending["device"]["id"] == paired_device["id"]

        disconnect = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert disconnect.exit_code == 0, disconnect.output
        assert json.loads(disconnect.stdout)["unpairedDevices"] == [paired_device["id"]]
        assert server.active_devices() == []
        assert not profiles.pending_exists()

    def test_abort_before_paired_then_phone_pairs_later_disconnect_resolves_pairing_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.pairing_status_sequence = ["pending"]
        install_fakes(monkeypatch, server)

        def interrupt(_seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(cli_module, "_sleep", interrupt)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        assert "interrupted while waiting for the phone to pair" in result.stderr
        pending = profiles.read_pending()
        assert pending is not None
        pairing_id = pending.get("pairingId")
        assert isinstance(pairing_id, str) and pairing_id
        assert pending.get("device") is None
        assert server.active_devices() == []
        assert not profiles.profile_exists()

        device_id = _pair_device_in_server(server, pairing_id)
        server.pairing_status_sequence = ["paired"]
        disconnect = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert disconnect.exit_code == 0, disconnect.output
        payload = json.loads(disconnect.stdout)
        assert payload["unpairedDevices"] == [device_id]
        assert payload["pendingCleaned"] is True
        assert server.active_devices() == []
        assert not profiles.pending_exists()


class TestJsonPromptPurity:
    def test_connect_json_interactive_workspace_choice_stdout_is_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        server.workspaces = [
            {
                "id": WORKSPACE_ID,
                "name": "Team",
                "slug": "team",
                "isPersonal": False,
                "role": "owner",
                "createdAt": "2026-12-30T00:00:00Z",
            }
        ]
        install_fakes(monkeypatch, server, stdin_tty=True)
        result = runner.invoke(
            app,
            ["connect", "--server", BASE_URL, "--email", EMAIL, "--no-pair", "--json"],
            env={},
            input="1\n",
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["connected"] is True
        assert payload["workspace"]["id"] == WORKSPACE_ID
        assert "Choose an owner/admin workspace" in result.stderr
        assert "Workspace number, name, or UUID" in result.stderr
        assert "Choose an owner/admin workspace" not in result.stdout

    def test_connect_json_server_and_email_prompts_stdout_is_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server, stdin_tty=True)
        result = runner.invoke(
            app,
            ["connect", "--workspace", WORKSPACE_ID, "--no-pair", "--json"],
            env={},
            input=f"{BASE_URL}\n{EMAIL}\n",
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["connected"] is True
        assert "TxtFlow server URL" in result.stderr
        assert "TxtFlow account email" in result.stderr
        assert "TxtFlow server URL" not in result.stdout

    def test_disconnect_json_confirmation_stdout_is_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        connected = runner.invoke(app, connect_args(), env={})
        assert connected.exit_code == 0, connected.output
        result = runner.invoke(
            app,
            ["disconnect", "--email", EMAIL, "--json"],
            env={},
            input="y\n",
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["disconnected"] is True
        assert "Disconnect TxtFlow will" in result.stderr
        assert "Disconnect TxtFlow will" not in result.stdout
        assert server.active_keys() == []
        assert server.active_devices() == []

    def test_disconnect_local_only_json_confirmation_stdout_is_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        connected = runner.invoke(app, connect_args(), env={})
        assert connected.exit_code == 0, connected.output
        result = runner.invoke(
            app,
            ["disconnect", "--local-only", "--json"],
            env={},
            input="y\n",
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["disconnected"] is True
        assert payload["localOnly"] is True
        assert "Delete local TxtFlow profile" in result.stderr


class TestPendingDisconnectRecovery:
    def test_pending_only_disconnect_from_different_account_reports_ids(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        connected = runner.invoke(app, connect_args(), env={})
        assert connected.exit_code == 0, connected.output
        metadata = saved_profile()
        assert metadata is not None
        key_id = metadata["api_key"].id
        device_id = metadata["device"].id
        pending = _pending_from_metadata(metadata, creator=USER_ID)
        profiles.remove_local_profile()
        profiles.write_pending(pending)
        server.user_id = OTHER_USER_ID
        server.calls.clear()

        result = runner.invoke(
            app,
            ["disconnect", "--email", "other-owner@example.com", "--yes", "--json"],
            env={},
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["disconnected"] is True
        assert payload["localOnly"] is False
        assert payload["revokedApiKeys"] == [key_id]
        assert payload["unpairedDevices"] == [device_id]
        assert payload["pendingCleaned"] is True
        assert payload["removedProfile"] is False
        assert payload["removedPending"] is True
        assert server.active_keys() == []
        assert server.active_devices() == []
        assert not profiles.pending_exists()
        assert server.calls[0][:2] == ("POST", "/api/cli/v1/login")
        assert server.calls[0][3]["email"] == "other-owner@example.com"

    def test_connect_and_disconnect_respect_active_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        with profiles.connection_lock():
            connect = runner.invoke(app, connect_args("--no-pair"), env={})
            assert connect.exit_code == 1
            assert "already running" in connect.stderr
            assert server.calls == []
            disconnect = runner.invoke(app, ["disconnect", "--local-only", "--yes"], env={})
            assert disconnect.exit_code == 1
            assert "already running" in disconnect.stderr
        after = runner.invoke(app, connect_args("--no-pair"), env={})
        assert after.exit_code == 0, after.output
        assert server.active_keys()

    def test_leftover_credentials_only_cleanup_via_disconnect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        profiles.config_dir().mkdir(mode=0o700, parents=True)
        profiles.credentials_path().write_text(
            json.dumps({"version": 1, "apiKey": RAW_KEY}), encoding="utf-8"
        )
        assert profiles.profile_exists() is True

        local = runner.invoke(app, ["disconnect", "--local-only", "--yes", "--json"], env={})
        assert local.exit_code == 0, local.output
        payload = json.loads(local.stdout)
        assert payload["disconnected"] is True
        assert payload["localOnly"] is True
        assert payload["removedProfile"] is True
        assert not profiles.credentials_path().exists()
        assert not profiles.profile_exists()
        assert server.calls == []

        profiles.config_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
        profiles.credentials_path().write_text(
            json.dumps({"version": 1, "apiKey": RAW_KEY}), encoding="utf-8"
        )
        default = runner.invoke(app, ["disconnect", "--json"], env={})
        assert default.exit_code == 0, default.output
        payload = json.loads(default.stdout)
        assert payload["disconnected"] is True
        assert payload["localOnly"] is True
        assert payload["removedProfile"] is True
        assert not profiles.credentials_path().exists()
        assert server.calls == []

    def _interrupt_before_pairing(
        self, monkeypatch: pytest.MonkeyPatch, server: FakeCliServer
    ) -> str:
        server.pairing_status_sequence = ["pending"]
        install_fakes(monkeypatch, server)

        def interrupt(_seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(cli_module, "_sleep", interrupt)
        result = runner.invoke(app, connect_args(), env={})
        assert result.exit_code == 1
        pending = profiles.read_pending()
        assert pending is not None
        pairing_id = pending.get("pairingId")
        assert isinstance(pairing_id, str) and pairing_id
        assert pending.get("device") is None
        return pairing_id

    def test_disconnect_cancels_pending_pairing_code_and_blocks_later_pair(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        pairing_id = self._interrupt_before_pairing(monkeypatch, server)
        server.calls.clear()

        result = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["disconnected"] is True
        assert payload["pendingCleaned"] is True
        assert payload["unpairedDevices"] == []
        assert (
            "DELETE",
            f"/api/cli/v1/pairing-codes/{pairing_id}",
            WORKSPACE_ID,
        ) in [call[:3] for call in server.calls]
        assert not profiles.pending_exists()
        assert server.active_devices() == []
        assert server.pair_with_code("ABCD-EFGH") is None

    def test_disconnect_cancel_failure_keeps_pending_and_retry_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        pairing_id = self._interrupt_before_pairing(monkeypatch, server)
        server.fail_cancel_pairing = 1

        failed = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes"], env={})
        assert failed.exit_code == 1
        assert "Disconnect incomplete" in failed.stderr
        assert "cancel pending pairing" in failed.stderr
        assert "may still be active" in failed.stderr
        assert profiles.pending_exists()
        pending = profiles.read_pending()
        assert pending is not None and pending.get("pairingId") == pairing_id
        assert server.active_devices() == []

        retried = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert retried.exit_code == 0, retried.output
        assert json.loads(retried.stdout)["pendingCleaned"] is True
        assert not profiles.pending_exists()
        assert server.active_devices() == []
        assert server.pair_with_code("ABCD-EFGH") is None

    def test_disconnect_pairing_cancel_race_discovers_and_unpairs_device(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        pairing_id = self._interrupt_before_pairing(monkeypatch, server)
        server.pair_on_cancel = True

        result = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["pendingCleaned"] is True
        assert len(payload["unpairedDevices"]) == 1
        assert server.active_devices() == []
        assert not profiles.pending_exists()
        assert any(
            call[:3] == ("DELETE", f"/api/cli/v1/pairing-codes/{pairing_id}", WORKSPACE_ID)
            for call in server.calls
        )

    def test_disconnect_cancel_paired_without_device_keeps_pending_then_retry_unpairs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        pairing_id = self._interrupt_before_pairing(monkeypatch, server)
        server.cancel_pairing_without_device = True

        failed = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes"], env={})
        assert failed.exit_code == 1
        assert "Disconnect incomplete" in failed.stderr
        assert "reported paired without a device ID" in failed.stderr
        assert "TxtFlow dashboard (Devices)" in failed.stderr
        assert "retry `txtflow disconnect`" in failed.stderr
        assert "txtflow disconnect --local-only --yes" in failed.stderr
        assert "Local profile/pending state was kept" in failed.stderr
        assert profiles.pending_exists()
        pending = profiles.read_pending()
        assert pending is not None and pending.get("pairingId") == pairing_id
        active = server.active_devices()
        assert len(active) == 1
        device_id = active[0]["id"]

        server.cancel_pairing_without_device = False
        server.pairing_status_sequence = ["paired"]
        retried = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert retried.exit_code == 0, retried.output
        payload = json.loads(retried.stdout)
        assert payload["pendingCleaned"] is True
        assert payload["unpairedDevices"] == [device_id]
        assert server.active_devices() == []
        assert not profiles.pending_exists()

    def test_disconnect_clears_expired_pending_pairing_without_cancel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        pairing_id = self._interrupt_before_pairing(monkeypatch, server)
        server.pairings[pairing_id]["cancelled"] = True
        server.calls.clear()

        result = runner.invoke(app, ["disconnect", "--email", EMAIL, "--yes", "--json"], env={})
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["pendingCleaned"] is True
        assert not profiles.pending_exists()
        assert not any(
            call[0] == "DELETE" and "/pairing-codes/" in call[1] for call in server.calls
        )

    def test_keychain_metadata_unavailable_backend_local_only_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        store = {"default": RAW_KEY}
        monkeypatch.setattr(profiles, "keychain_available", lambda: True)
        monkeypatch.setattr(profiles, "keychain_get", lambda: store.get("default"))
        monkeypatch.setattr(
            profiles, "keychain_set", lambda value: store.__setitem__("default", value)
        )
        monkeypatch.setattr(profiles, "keychain_delete", lambda: store.pop("default", None))
        profiles.save_profile(
            server_url=BASE_URL,
            workspace={"id": WORKSPACE_ID, "name": "Personal", "role": "owner"},
            api_key={
                "id": "22222222-2222-4222-8222-222222222222",
                "name": "CLI key",
                "prefix": "tf_live_test",
                "lastFour": "7890",
                "scopes": ["messages:read"],
            },
            device=None,
            created_at="2026-12-30T00:00:00Z",
            secret=RAW_KEY,
        )
        profiles.write_pending(
            {
                "version": 1,
                "serverUrl": BASE_URL,
                "workspace": {"id": WORKSPACE_ID, "name": "Personal", "role": "owner"},
                "device": None,
            }
        )
        assert profiles.load_profile_metadata()["api_key"].secret_backend == "keychain"
        monkeypatch.setattr(profiles, "keychain_available", lambda: False)

        result = runner.invoke(app, ["disconnect", "--local-only", "--yes", "--json"], env={})
        assert result.exit_code == 1
        assert "keychain backend is unavailable" in result.stderr
        assert profiles.config_path().exists()
        assert profiles.pending_path().exists()
        assert store["default"] == RAW_KEY

    def test_local_only_corrupt_config_unavailable_keychain_warns_and_removes_files(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = FakeCliServer()
        install_fakes(monkeypatch, server)
        profiles.config_dir().mkdir(mode=0o700, parents=True)
        profiles.config_path().write_text("{not valid json", encoding="utf-8")
        profiles.credentials_path().write_text("{}", encoding="utf-8")
        profiles.pending_path().write_text("{}", encoding="utf-8")

        result = runner.invoke(app, ["disconnect", "--local-only", "--yes", "--json"], env={})
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["disconnected"] is True
        assert payload["localOnly"] is True
        warnings = " ".join(payload["warnings"]).lower()
        assert "keychain" in warnings
        assert "manually" in warnings
        assert not profiles.config_path().exists()
        assert not profiles.credentials_path().exists()
        assert not profiles.pending_path().exists()
        assert server.calls == []
