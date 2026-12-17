"""本文件验证号池代理 API 的权限、管理器鉴权和响应边界。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Final, Literal, TypedDict
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from litellm.proxy._types import LitellmUserRoles, ProxyException, UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.account_pool_endpoints import (
    _ENVIRONMENT,
    AccountPoolManagerClient,
    _browser_relay_url,
    _relay_browser_websocket,
    create_account_pool_router,
)
from litellm.proxy.management_endpoints.account_pool_management_models import AccountPolicy, ErrorLogRecord, ErrorStats
from litellm.proxy.management_endpoints.account_pool_native_routing import (
    RoutingQuota,
    RoutingSnapshot,
    snapshots,
)
from litellm.proxy.management_endpoints.account_pool_observability import AccountPoolDashboardStats

_MANAGER_TOKEN: Final = "m" * 32
_ENVIRONMENT_ID: Final = uuid4()


def test_bound_model_catalog_proxy_keeps_manager_auth_and_admin_scope() -> None:
    requests: Final[list[httpx.Request]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=["model-a", "model-new"])

    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient(
            "http://manager.test", _MANAGER_TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        )

    path: Final = f"/account_pool/environments/{_ENVIRONMENT_ID}/model-catalog"
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)) as client:
        response: Final = client.post(path)
        assert response.status_code == 200 and response.json() == ["model-a", "model-new"]
        assert _MANAGER_TOKEN not in response.text
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].url.path == f"/api/environments/{_ENVIRONMENT_ID}/model-catalog"
    assert requests[0].headers["Authorization"] == f"Bearer {_MANAGER_TOKEN}"
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.INTERNAL_USER), factory)) as client:
        assert client.post(path).status_code == 403
    assert len(requests) == 1


@pytest.mark.parametrize("action,extra", [("quota-reset", {"recover": True}), ("access-token-fallback", {})])
def test_quota_verification_proxy_preserves_confirmation_binding_and_admin_guard(action, extra) -> None:
    calls = []
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"passed": False, "restored": False, "reason": "authentication_failed"})
    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient("http://manager.test", _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    payload = {"model": "gpt-6-astra", "confirmed": True, **extra}
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)) as client:
        response = client.post(f"/account_pool/environments/{_ENVIRONMENT_ID}/{action}/verify", json=payload)
        assert response.status_code == 200
        assert response.json()["restored"] is False
    assert calls[0].url.path == f"/api/environments/{_ENVIRONMENT_ID}/{action}/verify"
    assert calls[0].extensions["timeout"]["read"] == 120.0
    assert json.loads(calls[0].content) == payload
    assert calls[0].headers["Authorization"] == f"Bearer {_MANAGER_TOKEN}"
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.INTERNAL_USER), factory)) as client:
        response = client.post(f"/account_pool/environments/{_ENVIRONMENT_ID}/{action}/verify", json=payload)
        assert response.status_code == 403
    assert len(calls) == 1
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)) as client:
        response = client.post(f"/account_pool/environments/{_ENVIRONMENT_ID}/{action}/verify", json={**payload, "confirmed": False})
        assert response.status_code == 422
    assert len(calls) == 1


def test_credential_refresh_proxy_requires_confirmation_version_and_admin():
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200,json={"saved":True,"reason":"saved","status":{"last_result":"saved"}})
    def factory():
        return AccountPoolManagerClient("http://manager.test",_MANAGER_TOKEN,client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    path = f"/account_pool/environments/{_ENVIRONMENT_ID}/credentials/refresh"
    payload = {"version":4,"confirmed":True}
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)) as client:
        response = client.post(path,json=payload)
        assert response.status_code == 200 and response.json()["saved"] is True
        assert client.post(path,json={"version":4,"confirmed":False}).status_code == 422
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.INTERNAL_USER),factory)) as client:
        assert client.post(path,json=payload).status_code == 403
    assert len(calls) == 1 and json.loads(calls[0].content) == payload
    assert calls[0].extensions["timeout"]["read"] == 120.0


class _BrowserWebSocket:
    def __init__(self) -> None:
        self._messages: list[dict[str, str]] = [
            {"type": "websocket.receive", "text": "hello"},
            {"type": "websocket.disconnect"},
        ]

    async def receive(self) -> dict[str, str]:
        return self._messages.pop(0)

    async def send_text(self, message: str) -> None:
        return None

    async def send_bytes(self, message: bytes) -> None:
        return None


class _BrowserRelay:
    def __init__(self) -> None:
        self.sent: list[str | bytes] = []

    async def send(self, message: str | bytes) -> None:
        self.sent.append(message)

    async def recv(self) -> str | bytes:
        await asyncio.Future()
        return ""


def test_browser_relay_url_preserves_non_ticket_query_parameters() -> None:
    session_id: Final = uuid4()
    url: Final = _browser_relay_url(
        session_id,
        "vnc.html",
        (("ticket", "secret"), ("path", "websockify"), ("token", "a b")),
    )

    assert url == (
        f"http://oauth-control-{session_id.hex}:8093/vnc.html?path=websockify&token=a+b"
    )


@pytest.mark.asyncio
async def test_browser_relay_cancels_the_other_direction_after_browser_disconnect() -> None:
    browser: Final = _BrowserWebSocket()
    relay: Final = _BrowserRelay()

    await _relay_browser_websocket(browser, relay)

    assert relay.sent == ["hello"]


def test_retired_channel_logs_remain_parseable_at_the_proxy_boundary() -> None:
    current: Final = ErrorLogRecord(
        channel="cliproxyapi",
        supplier="openai_codex",
        card_id=_ENVIRONMENT_ID,
        environment_id=_ENVIRONMENT_ID,
        account_id=_ENVIRONMENT_ID,
        operation="configuration",
        stage="configuration",
        message="Historical event",
    )
    payload: Final = {
        **current.model_dump(mode="json"),
        "channel": "freebuff2api",
        "supplier": "freebuff",
    }

    restored: Final = ErrorLogRecord.model_validate(payload)

    assert restored.channel == "freebuff2api"
    assert restored.supplier == "freebuff"


def test_legacy_desktop_policy_fields_are_ignored_at_the_proxy_boundary() -> None:
    policy: Final = AccountPolicy.model_validate(
        {
            "codex": {
                "responses_compact_enabled": True,
                "compact_ui": True,
                "model_context_window": 200000,
                "model_auto_compact_token_limit": 180000,
                "experimental_context_management": True,
            }
        }
    )

    assert policy.codex is not None
    assert policy.codex.responses_compact_enabled is True
    assert policy.codex.allow_valid_access_after_refresh_failure is True
    assert set(policy.codex.model_dump()) == {
        "identity_fingerprint_mode",
        "cli_only",
        "allow_app_server",
        "allow_app_server_clients",
        "responses_compact_enabled",
        "identity_confuse",
        "disable_codex_cloaking",
        "allow_valid_access_after_refresh_failure",
    }


def test_compatible_identity_reaches_gateway_candidate_without_enabling_legacy_cards() -> None:
    from account_pool.policies import AccountPolicy as ManagerPolicy
    from account_pool.policies import persisted_policy_payload

    from litellm.proxy.management_endpoints.account_pool_gateway_contracts import Candidate

    old: Final = ManagerPolicy.model_validate({"openai_compatible": {"fingerprint_profile": "ignored"}})
    assert "compatible_identity" not in persisted_policy_payload(old)
    manager: Final = ManagerPolicy.model_validate({"compatible_identity": {"protect_user_identifiers": True}})
    candidate: Final = Candidate.model_validate({
        "id": _ENVIRONMENT_ID, "channel": "openai_compatible", "supplier": "openai_compatible",
        "environment_version": 1, "policy_version": 1, "enabled_models": ["example"], "api_base": "https://example.test",
        "api_key": "fixture", "concurrency_limit": 1, "policy": persisted_policy_payload(manager),
    })
    identity: Final = candidate.policy.compatible_identity
    assert identity is not None and identity.protect_user_identifiers and not identity.stable_client_identity
    assert ManagerPolicy.model_validate_json(candidate.policy.model_dump_json()) == manager
    assert AccountPolicy.model_validate_json(old.model_dump_json()).compatible_identity is None


@pytest.mark.parametrize("config", [{}, {"compatible_identity": {}}, {"compatible_identity": {"custom_metadata_verified": True}}])
def test_inactive_compatible_identity_uses_legacy_wire_shape(config) -> None:
    from account_pool.gateway_contracts import Candidate as ManagerCandidate
    from account_pool.policies import AccountPolicy as ManagerPolicy
    from account_pool.policies import persisted_policy_payload

    from litellm.proxy.management_endpoints.account_pool_management_models import PolicyUpdate

    write: Final = PolicyUpdate.model_validate({"version": 0, "policy": config})
    read: Final = ManagerCandidate.model_validate({
        "id": _ENVIRONMENT_ID, "channel": "openai_compatible", "supplier": "openai_compatible",
        "environment_version": 1, "policy_version": 1, "enabled_models": [], "api_base": "https://example.test",
        "api_key": "fixture", "concurrency_limit": 1, "policy": config,
    })
    for policy in (json.loads(write.model_dump_json())["policy"], json.loads(read.model_dump_json())["policy"]):
        assert "compatible_identity" not in policy
        assert policy["codex"] is None and policy["transport"]["read_timeout_seconds"] is None
    assert "compatible_identity" not in persisted_policy_payload(read.policy)
    for policy_type in (ManagerPolicy, AccountPolicy):
        assert "compatible_identity" in policy_type.model_json_schema(mode="serialization")["properties"]
        assert policy_type.model_validate(config).compatible_identity is None
        stripped: Final = policy_type.model_validate({
            "compatible_identity": {
                "stable_client_identity": True,
                "protect_user_identifiers": False,
                "custom_metadata_verified": True,
            }
        })
        assert stripped.compatible_identity is not None
        assert stripped.compatible_identity.custom_metadata_verified is False


def test_proxy_policy_normalizes_app_server_originators() -> None:
    policy: Final = AccountPolicy.model_validate({"codex": {"allow_app_server_clients": [" Codex_App ", "codex_app"]}})

    assert policy.codex is not None
    assert policy.codex.allow_app_server_clients == ("codex_app",)
    with pytest.raises(ValueError, match="originators"):
        AccountPolicy.model_validate({"codex": {"allow_app_server_clients": ["has space"]}})


class _ManagerEnvironment(TypedDict):
    id: str
    version: int
    desired_state: str
    operation_id: None
    desired_configuration_version: int
    observed_configuration_version: int
    name: str
    provider: str
    channel: str
    supplier: str
    configuration_pending: bool
    status: str
    enabled: bool
    manual_cooldown: bool
    concurrency_limit: int
    proxy_mode: str
    proxy_profile_id: None
    available_models: list[str]
    enabled_models: list[str]
    quota: dict[str, object]
    model_quotas: list[object]
    cooldown_until: None
    automatic_cooldown: bool
    last_error: None
    created_at: str
    updated_at: str


class _ManagerAuthorization(TypedDict):
    environment: _ManagerEnvironment
    flow: str
    authorization_url: str
    ssh_command: str | None
    user_code: str | None
    expires_at: str


def _authorization_response(environment: _ManagerEnvironment) -> _ManagerAuthorization:
    flow: Final = "browser_oauth"
    return {
        "environment": environment,
        "flow": flow,
        "authorization_url": "https://example.com/oauth",
        "ssh_command": "ssh -N example.com",
        "user_code": None,
        "expires_at": "2026-01-01T00:05:00Z",
    }


def _manager_response(request: httpx.Request) -> httpx.Response:
    environment: Final[_ManagerEnvironment] = {
        "id": str(_ENVIRONMENT_ID),
        "version": 3,
        "desired_state": "awaiting_authorization",
        "operation_id": None,
        "desired_configuration_version": 1,
        "observed_configuration_version": 1,
        "name": "Test environment",
        "provider": "openai",
        "channel": "cliproxyapi",
        "supplier": "openai_codex",
        "configuration_pending": False,
        "status": "awaiting_authorization",
        "enabled": True,
        "manual_cooldown": False,
        "concurrency_limit": 2,
        "proxy_mode": "default_gateway",
        "proxy_profile_id": None,
        "available_models": ["gpt-5"],
        "enabled_models": ["gpt-5"],
        "quota": {"observed_at": None, "plan_type": None, "windows": []},
        "model_quotas": [],
        "cooldown_until": None,
        "automatic_cooldown": False,
        "last_error": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    forwarded_bodies: Final[list[dict[str, object]]] = []
    if request.url.path == "/api/environments" and request.method == "POST":
        forwarded_bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json=_authorization_response(environment),
            request=request,
        )
    if request.url.path == f"/api/environments/{_ENVIRONMENT_ID}/authorize" and request.method == "POST":
        return httpx.Response(
            200,
            json=_authorization_response(environment),
            request=request,
        )
    if request.url.path == "/api/environments":
        return httpx.Response(
            200,
            json=[
                {
                    "id": str(_ENVIRONMENT_ID),
                    "version": 3,
                    "desired_state": "ready",
                    "operation_id": None,
                    "desired_configuration_version": 1,
                    "observed_configuration_version": 1,
                    "name": "Test environment",
                    "provider": "openai",
                    "channel": "cliproxyapi",
                    "supplier": "openai_codex",
                    "configuration_pending": False,
                    "status": "ready",
                    "enabled": True,
                    "manual_cooldown": False,
                    "concurrency_limit": 2,
                    "proxy_mode": "default_gateway",
                    "proxy_profile_id": None,
                    "available_models": ["gpt-5"],
                    "enabled_models": ["gpt-5"],
                    "quota": {"observed_at": None, "plan_type": None, "windows": []},
                    "model_quotas": [],
                    "cooldown_until": None,
                    "automatic_cooldown": True,
                    "auth_file_bound": True,
                    "last_error": None,
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:00:00Z",
                }
            ],
            request=request,
        )
    return httpx.Response(404, request=request)


def _app(user: UserAPIKeyAuth, manager_factory: Callable[[], AccountPoolManagerClient]) -> FastAPI:
    app: Final = FastAPI()
    app.include_router(create_account_pool_router(manager_factory))
    app.dependency_overrides[user_api_key_auth] = lambda: user
    return app


def _manager_factory() -> AccountPoolManagerClient:
    return AccountPoolManagerClient(
        "http://manager.test",
        _MANAGER_TOKEN,
        client=httpx.AsyncClient(transport=httpx.MockTransport(_manager_response)),
    )


def test_model_preview_routes_only_admin_valid_requests_without_echoing_keys() -> None:
    requests: Final[list[httpx.Request]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=["glm-fixture"])

    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient(
            "http://manager.test", _MANAGER_TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    path: Final = "/account_pool/openai-compatible/models"
    payload: Final = {"base_url": "https://api.z.ai/api/paas/v4", "credential": {"api_key": "fixture-preview"}}
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.INTERNAL_USER), factory)) as client:
        assert client.post(path, json=payload).status_code == 403
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)) as client:
        invalid: Final = client.post(path, json={**payload, "credential": {"api_key": ["fixture-preview"]}})
        assert invalid.status_code == 422 and "fixture-preview" not in invalid.text
        assert not requests
        result: Final = client.post(path, json=payload)
        assert result.status_code == 200 and result.json() == ["glm-fixture"]
    assert len(requests) == 1 and requests[0].url.path == "/api/openai-compatible/models"
    assert requests[0].method == "POST" and b'"api_key":"fixture-preview"' in requests[0].content


@pytest.mark.parametrize(
    ("base_url", "model"),
    (
        ("https://opencode.ai/inference/go/openai/v1", "kimi-k3"),
        ("https://api.z.ai/api/paas/v4", "glm-5.2"),
        ("https://openai-compatible.example/v1", "custom-model"),
    ),
    ids=("opencode-go", "glm", "openai-compatible"),
)
def test_model_preview_uses_real_gateway_auth(monkeypatch: pytest.MonkeyPatch, base_url: str, model: str) -> None:
    from litellm.proxy import proxy_server

    admin_key: Final = "sk-fixture-model-preview-admin"
    payload: Final = {"base_url": base_url, "credential": {"api_key": "fixture-preview"}}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/api/openai-compatible/models"
        assert json.loads(request.content)["base_url"] == base_url
        assert json.loads(request.content)["credential"]["api_key"] == "fixture-preview"
        assert request.headers["Authorization"] == f"Bearer {_MANAGER_TOKEN}"
        return httpx.Response(200, json=[model])

    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient(
            "http://manager.test", _MANAGER_TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    monkeypatch.setattr(proxy_server, "master_key", admin_key)
    monkeypatch.setattr(proxy_server, "general_settings", {})
    app: Final = FastAPI(exception_handlers={ProxyException: proxy_server.openai_exception_handler})
    app.include_router(create_account_pool_router(factory))
    with TestClient(app) as client:
        response: Final = client.post(
            "/account_pool/openai-compatible/models", json=payload, headers={"Authorization": f"Bearer {admin_key}"},
        )

    assert response.status_code == 200, response.text
    assert response.json() == [model]


def test_model_preview_address_exception_does_not_relax_other_gateway_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import Depends

    from litellm.proxy import proxy_server

    admin_key: Final = "sk-fixture-model-preview-admin"
    auth: Final = {"Authorization": f"Bearer {admin_key}"}
    preview: Final = "/account_pool/openai-compatible/models"
    payload: Final = {"base_url": "https://example.com/v1", "credential": {"api_key": "fixture-preview"}}

    def factory() -> AccountPoolManagerClient:
        pytest.fail("Rejected request reached the Manager")

    monkeypatch.setattr(proxy_server, "master_key", admin_key)
    monkeypatch.setattr(proxy_server, "general_settings", {})
    app: Final = FastAPI(exception_handlers={ProxyException: proxy_server.openai_exception_handler})
    app.include_router(create_account_pool_router(factory))

    @app.post("/v1/chat/completions", dependencies=[Depends(user_api_key_auth)])
    async def unexpected_inference() -> None:
        pytest.fail("Caller-supplied base_url reached the inference endpoint")

    with TestClient(app) as client:
        unauthenticated: Final = client.post(preview, json=payload)
        assert unauthenticated.status_code == 401
        assert "base_url" not in unauthenticated.text
        other_field: Final = client.post(preview, json={**payload, "api_base": payload["base_url"]}, headers=auth)
        assert other_field.status_code == 401
        assert "api_base is not allowed" in other_field.text
        for path in ("/v1/chat/completions", "/account_pool/openai-compatible"):
            outside_preview: Final = client.post(path, json=payload, headers=auth)
            assert outside_preview.status_code == 401
            assert "base_url is not allowed" in outside_preview.text


@pytest.mark.parametrize("replace", [None, "true"])
def test_auth_file_upload_forwards_explicit_replacement_and_preserves_conflict(replace: str | None) -> None:
    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/auth-files"
            assert b'name="replace"\r\n\r\n' + (replace or "false").encode() in request.content
            return httpx.Response(409, json={"detail": "card already has a credential"}, request=request)

        return AccountPoolManagerClient(
            "http://manager.test", _MANAGER_TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )

    user: Final = UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN)
    form: Final = {"card_id": str(_ENVIRONMENT_ID), **({"replace": replace} if replace else {})}
    with TestClient(_app(user, factory)) as client:
        response: Final = client.post(
            "/account_pool/auth-files", data=form, files={"file": ("auth.json", b"{}", "application/json")}
        )
    assert response.status_code == 409
    assert "card already has a credential" in response.text


def test_proxy_forwards_auth_file_refresh_controls() -> None:
    requests: Final[list[tuple[str, str, bytes]]] = []

    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, request.url.path, request.content))
            return httpx.Response(200, json={"interval_minutes": 15}, request=request)

        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)

    with TestClient(app) as client:
        status: Final = client.get("/account_pool/auth-files/refresh/status")
        updated: Final = client.put("/account_pool/auth-files/refresh/interval", json={"interval_minutes": 30})
        refreshed: Final = client.post("/account_pool/auth-files/refresh")

    assert status.status_code == 200
    assert status.json()["interval_minutes"] == 15
    assert updated.status_code == 200
    assert refreshed.status_code == 200
    assert requests == [
        ("GET", "/api/auth-files/refresh/status", b""),
        ("PUT", "/api/auth-files/refresh/interval", b'{"interval_minutes":30}'),
        ("POST", "/api/auth-files/refresh", b""),
    ]


def test_proxy_forwards_oauth_browser_session_lifecycle_without_exposing_manager_token() -> None:
    session_id: Final = uuid4()
    start_payload: Final = {
        "id": str(session_id),
        "environment_id": str(_ENVIRONMENT_ID),
        "status": "active",
        "created_at": "2026-01-01T00:00:00Z",
        "expires_at": "2026-01-01T00:10:00Z",
        "ticket": "browser-ticket-secret",
    }
    view_payload: Final = {key: value for key, value in start_payload.items() if key != "ticket"}
    calls: Final[list[tuple[str, str, str]]] = []

    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path, request.headers.get("authorization", "")))
            if request.method == "POST":
                return httpx.Response(201, json=start_payload, request=request)
            return httpx.Response(200, json=view_payload, request=request)

        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)
    with TestClient(app) as client:
        started: Final = client.post(f"/account_pool/environments/{_ENVIRONMENT_ID}/oauth-browser-sessions")
        observed: Final = client.get(f"/account_pool/oauth-browser-sessions/{session_id}")
        cancelled: Final = client.delete(f"/account_pool/oauth-browser-sessions/{session_id}")

    assert started.status_code == 200
    assert started.json()["ticket"] == "browser-ticket-secret"
    assert observed.status_code == 200
    assert cancelled.status_code == 200
    assert all(token == f"Bearer {_MANAGER_TOKEN}" for _, _, token in calls)


def test_proxy_admin_can_read_automatic_cooldown_metadata() -> None:
    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _manager_factory)

    with TestClient(app) as client:
        response: Final = client.get("/account_pool/environments")

    assert response.status_code == 200
    assert response.json()[0]["automatic_cooldown"] is True


def test_proxy_admin_can_create_environment_from_manager_authorization_response() -> None:
    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _manager_factory)

    with TestClient(app) as client:
        response: Final = client.post("/account_pool/environments", json={"name": "Test environment"})

    assert response.status_code == 200
    assert response.json()["environment"]["id"] == str(_ENVIRONMENT_ID)
    assert response.json()["flow"] == "browser_oauth"


def test_create_forwards_selected_channel_and_supplier_to_manager_unchanged() -> None:
    forwarded: dict[str, object] = {}

    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/environments" and request.method == "POST":
                forwarded.update(json.loads(request.content))
                return httpx.Response(200, json=_authorization_response(_ENVIRONMENT_FIXTURE), request=request)
            return httpx.Response(404, request=request)

        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)

    with TestClient(app) as client:
        response: Final = client.post(
            "/account_pool/environments",
            json={
                "name": "Claude account",
                "channel": "cliproxyapi",
                "supplier": "anthropic_claude",
                "proxy_profile_id": "proxy-us",
            },
        )

    assert response.status_code == 200
    assert forwarded == {
        "name": "Claude account",
        "provider": "openai",
        "channel": "cliproxyapi",
        "supplier": "anthropic_claude",
        "proxy_profile_id": "proxy-us",
    }


def test_create_rejects_unknown_channel_and_supplier_values() -> None:
    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _manager_factory)

    with TestClient(app) as client:
        bad_channel: Final = client.post(
            "/account_pool/environments", json={"name": "Test environment", "channel": "unknown"}
        )
        bad_supplier: Final = client.post(
            "/account_pool/environments", json={"name": "Test environment", "supplier": "unknown"}
        )

    assert bad_channel.status_code == 422
    assert bad_supplier.status_code == 422


def test_xai_direct_credential_is_forwarded_to_manager() -> None:
    forwarded: Final[dict[str, object]] = {}

    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/direct-credentials" and request.method == "POST":
                forwarded.update(json.loads(request.content))
                return httpx.Response(200, json=_ENVIRONMENT_FIXTURE, request=request)
            return httpx.Response(404, request=request)

        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)
    with TestClient(app) as client:
        response: Final = client.post(
            "/account_pool/direct-credentials",
            json={"name": "xAI API", "supplier": "xai", "credential": {"api_key": "secret"}},
        )

    assert response.status_code == 200
    assert forwarded["supplier"] == "xai"


def test_vertex_creation_forwards_idempotency_key_to_manager() -> None:
    forwarded_key: list[str | None] = []

    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            forwarded_key.append(request.headers.get("Idempotency-Key"))
            return httpx.Response(200, json=_ENVIRONMENT_FIXTURE, request=request)

        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)

    with TestClient(app) as client:
        response: Final = client.post(
            "/account_pool/vertex",
            data={"name": "Vertex account", "location": "us-central1"},
            files={"file": ("service-account.json", b'{"project_id":"demo"}', "application/json")},
            headers={"Idempotency-Key": "operation-123"},
        )

    assert response.status_code == 200
    assert forwarded_key == ["operation-123"]


@pytest.mark.parametrize(
    "path, payload",
    [
        ("openai-compatible", {"json": {"name": "Compatible", "channel": "openai_compatible",
                                        "supplier": "openai_compatible"}}),
        ("direct-credentials", {"json": {"name": "xAI", "supplier": "xai", "credential": {"api_key": "test"}}}),
        ("vertex", {"data": {"name": "Vertex"}, "files": {"file": ("auth.json", b"{}", "application/json")}}),
        (f"environments/{_ENVIRONMENT_ID}/refresh", {}),
    ],
)
def test_saved_card_survives_reconciliation_failure(monkeypatch, path, payload):
    reconcile = AsyncMock(side_effect=RuntimeError("router unavailable"))
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_endpoints.reconcile_configured_account_pool", reconcile
    )

    def manager(request):
        assert request.url.path == f"/api/{path}"
        reconcile.assert_not_awaited()
        return httpx.Response(200, json=_ENVIRONMENT_FIXTURE)

    app = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _gateway_factory(manager))
    with TestClient(app) as client:
        response = client.post(f"/account_pool/{path}", **payload)
    assert response.status_code == 200
    assert response.json()["id"] == _ENVIRONMENT_FIXTURE["id"]
    reconcile.assert_awaited_once_with()


def test_proxy_admin_can_read_channel_and_supplier_metadata() -> None:
    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _manager_factory)

    with TestClient(app) as client:
        response: Final = client.get("/account_pool/environments")

    assert response.status_code == 200
    first: Final = response.json()[0]
    assert first["channel"] == "cliproxyapi"
    assert first["supplier"] == "openai_codex"
    assert first["auth_file_bound"] is True
    assert first["configuration_pending"] is False


@pytest.mark.parametrize("role", (LitellmUserRoles.PROXY_ADMIN, LitellmUserRoles.INTERNAL_USER))
@pytest.mark.parametrize("days", [1, 7, 14, 30, 90])
def test_dashboard_uses_standard_statistics_and_requires_admin(role: LitellmUserRoles, days: int) -> None:
    def factory() -> AccountPoolManagerClient:
        pytest.fail("Standard statistics must not depend on the account manager")

    expected_days = days

    async def read_dashboard(*, days: int = 30) -> AccountPoolDashboardStats:
        assert days == expected_days
        assert role == LitellmUserRoles.PROXY_ADMIN
        return AccountPoolDashboardStats(
            summary=ErrorStats(total_requests=4, succeeded_requests=3, failed_requests=1, statistics_source="litellm"),
            cards=(),
            occurred_from=datetime(2026, 9, 1, tzinfo=timezone.utc),
        )

    app: Final = FastAPI()
    app.include_router(create_account_pool_router(factory, dashboard_reader=read_dashboard))
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_role=role)

    with TestClient(app) as client:
        response: Final = client.get(f"/account_pool/dashboard?days={days}")

    assert response.status_code == (200 if role == LitellmUserRoles.PROXY_ADMIN else 403)
    if role == LitellmUserRoles.PROXY_ADMIN:
        assert response.json()["summary"]["total_requests"] == 4
        assert response.json()["statistics_source"] == "litellm"
        assert response.json()["gateway_latency"]["sample_count"] == 0


def test_malformed_manager_environment_response_is_rejected() -> None:
    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/environments":
                return httpx.Response(200, json=[{"id": "not-a-uuid"}], request=request)
            return httpx.Response(404, request=request)

        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)

    with TestClient(app) as client:
        response: Final = client.get("/account_pool/environments")

    assert response.status_code == 502


_ENVIRONMENT_FIXTURE: Final = {
    "id": str(_ENVIRONMENT_ID),
    "version": 3,
    "desired_state": "awaiting_authorization",
    "operation_id": None,
    "desired_configuration_version": 1,
    "observed_configuration_version": 1,
    "name": "Test environment",
    "provider": "openai",
    "channel": "cliproxyapi",
    "supplier": "openai_codex",
    "configuration_pending": False,
    "status": "awaiting_authorization",
    "enabled": True,
    "manual_cooldown": False,
    "concurrency_limit": 2,
    "proxy_mode": "default_gateway",
    "proxy_profile_id": None,
    "available_models": ["gpt-5"],
    "enabled_models": ["gpt-5"],
    "quota": {"observed_at": None, "plan_type": None, "windows": []},
    "model_quotas": [],
    "cooldown_until": None,
    "automatic_cooldown": False,
    "last_error": None,
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
}


def test_proxy_admin_can_reauthorize_environment_from_manager_response() -> None:
    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _manager_factory)

    with TestClient(app) as client:
        response: Final = client.post(f"/account_pool/environments/{_ENVIRONMENT_ID}/authorize")

    assert response.status_code == 200
    assert response.json()["environment"]["id"] == str(_ENVIRONMENT_ID)
    assert response.json()["authorization_url"] == "https://example.com/oauth"


def test_proxy_admin_can_submit_a_delete_batch(monkeypatch) -> None:
    reconcile: Final = AsyncMock()
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_endpoints.reconcile_configured_account_pool", reconcile
    )
    forwarded: dict[str, object] = {}
    job_id: Final = uuid4()

    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/batches" and request.method == "POST":
                forwarded.update(json.loads(request.content))
                return httpx.Response(
                    202,
                    json={
                        "job_id": str(job_id),
                        "action": "delete",
                        "created_at": "2026-09-10T00:00:00Z",
                        "items": [
                            {
                                "account_id": str(_ENVIRONMENT_ID),
                                "status": "queued",
                                "attempts": 0,
                                "message": None,
                                "finished_at": None,
                            }
                        ],
                    },
                    request=request,
                )
            return httpx.Response(404, request=request)

        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)
    payload: Final = {
        "job_id": str(job_id),
        "action": "delete",
        "targets": [{"account_id": str(_ENVIRONMENT_ID), "version": 3, "policy_version": 0}],
        "policy": None,
    }

    with TestClient(app) as client:
        response: Final = client.post("/account_pool/batches", json=payload)

    assert response.status_code == 202
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["action"] == "delete"
    assert forwarded == payload
    reconcile.assert_awaited_once_with()


def test_proxy_admin_can_read_batch_authorization_details() -> None:
    job_id: Final = uuid4()

    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/batches" and request.method == "GET":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "job_id": str(job_id),
                            "action": "authorize",
                            "created_at": "2026-09-10T00:00:00Z",
                            "items": [
                                {
                                    "account_id": str(_ENVIRONMENT_ID),
                                    "status": "succeeded",
                                    "attempts": 1,
                                    "message": "Authorization details generated",
                                    "authorization": {
                                        "flow": "device_code",
                                        "authorization_url": "https://example.com/device",
                                        "ssh_command": None,
                                        "user_code": "ABCD-1234",
                                        "expires_at": "2026-09-10T00:05:00Z",
                                    },
                                    "finished_at": "2026-09-10T00:00:01Z",
                                }
                            ],
                        }
                    ],
                    request=request,
                )
            return httpx.Response(404, request=request)

        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)

    with TestClient(app) as client:
        response: Final = client.get("/account_pool/batches")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()[0]["action"] == "authorize"
    assert response.json()[0]["items"][0]["authorization"]["user_code"] == "ABCD-1234"


def test_proxy_admin_viewer_cannot_read_or_manage_account_pool() -> None:
    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN_VIEW_ONLY), _manager_factory)

    with TestClient(app) as client:
        response: Final = client.get("/account_pool/environments")

    assert response.status_code == 403
    assert response.json()["detail"] == "Only proxy admins can manage the account pool"


@pytest.mark.asyncio
async def test_manager_client_rejects_missing_or_short_token() -> None:
    client: Final = AccountPoolManagerClient(
        "http://manager.test",
        "short",
        client=httpx.AsyncClient(transport=httpx.MockTransport(_manager_response)),
    )

    with pytest.raises(Exception) as raised:
        await client.request("GET", "/api/environments")

    assert getattr(raised.value, "status_code", None) == 503
    await client.close()


def _gateway_factory(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Callable[[], AccountPoolManagerClient]:
    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    return factory


def test_proxy_admin_can_list_and_switch_proxy_gateways() -> None:
    switch_bodies: Final[list[dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/proxy-gateways" and request.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {
                        "port": 7891,
                        "profile_id": "clash-gateway-7891",
                        "name": "Clash 端口 7891",
                        "proxy_url": "http://host.docker.internal:7891",
                        "current_node": "美国01",
                    }
                ],
                request=request,
            )
        if request.url.path == "/api/proxy-gateways/7891" and request.method == "PUT":
            switch_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "port": 7891,
                    "profile_id": "clash-gateway-7891",
                    "name": "Clash 端口 7891",
                    "proxy_url": "http://host.docker.internal:7891",
                    "current_node": "日本02",
                },
                request=request,
            )
        return httpx.Response(404, request=request)

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _gateway_factory(handler))

    with TestClient(app) as client:
        listing: Final = client.get("/account_pool/proxy-gateways")
        switched: Final = client.put("/account_pool/proxy-gateways/7891", json={"node_name": "日本02"})

    assert listing.status_code == 200
    assert listing.json()[0]["current_node"] == "美国01"
    assert switched.status_code == 200
    assert switched.json()["current_node"] == "日本02"
    assert switch_bodies == [{"node_name": "日本02"}]


def test_proxy_admin_can_read_proxy_gateway_configuration_location() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/proxy-gateways/configuration" and request.method == "GET":
            return httpx.Response(200, json={"config_path": "/opt/litellm/mihomo/config.yaml"}, request=request)
        return httpx.Response(404, request=request)

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _gateway_factory(handler))

    with TestClient(app) as client:
        response: Final = client.get("/account_pool/proxy-gateways/configuration")

    assert response.status_code == 200
    assert response.json() == {"config_path": "/opt/litellm/mihomo/config.yaml"}


@pytest.mark.parametrize("role", (LitellmUserRoles.PROXY_ADMIN, LitellmUserRoles.PROXY_ADMIN_VIEW_ONLY))
def test_proxy_catalog_routes_preserve_admin_boundary_and_redact_secrets(role: LitellmUserRoles) -> None:
    identity: Final = str(uuid4())
    isp: Final = {"id": identity, "name": "ISP", "protocol": "http", "host": "proxy.test", "port": 1234,
                  "expires_on": None, "enabled": True, "credentials_configured": True, "bound_ports": [],
                  "last_probe": None, "password": "never-return"}
    profile: Final = {"id": identity, "name": "file", "created_at": "2026-10-14T00:00:00Z", "active": False,
                      "content": "never-return"}
    operations: Final = (
        ("GET", "/proxy-isps", None, [isp]),
        ("POST", f"/proxy-isps/{identity}/probe", None, {"profile_id": identity, "status": "ok",
         "checked_at": "2026-10-15T00:00:00Z", "exit_ip": "8.8.8.8", "delay_ms": 42,
         "error": None, "password": "never-return"}),
        ("POST", "/proxy-isps/import", {"content": "proxy.test:1234:user:pass"}, [isp]),
        ("PUT", f"/proxy-isps/{identity}", {
            k: v for k, v in isp.items() if k not in {"id", "bound_ports", "credentials_configured", "last_probe"}
        }, isp),
        ("PUT", f"/proxy-isps/{identity}", {"name": "renamed subscription", "enabled": False}, {
            **isp, "source": "subscription", "protocol": None, "host": None, "port": None,
            "proxy_type": "vless", "name": "renamed subscription", "enabled": False,
        }),
        ("DELETE", f"/proxy-isps/{identity}", None, None),
        ("GET", "/proxy-gateways/configurations", None, [profile]),
        ("POST", "/proxy-gateways/configurations", {"name": "file", "content": "proxies: []"}, profile),
        ("PUT", f"/proxy-gateways/configurations/{identity}/activate", None, profile),
        ("DELETE", f"/proxy-gateways/configurations/{identity}", None, None),
    )
    for method, path, body, payload in operations:
        def handler(request: httpx.Request) -> httpx.Response:
            assert role == LitellmUserRoles.PROXY_ADMIN
            assert request.url.path == "/api" + path
            assert request.method == method
            return httpx.Response(204) if payload is None else httpx.Response(200, json=payload)

        app: Final = _app(UserAPIKeyAuth(user_role=role), _gateway_factory(handler))
        with TestClient(app) as client:
            response: Final = client.request(method, "/account_pool" + path, json=body)
        assert response.status_code == (403 if role != LitellmUserRoles.PROXY_ADMIN else 204 if payload is None else 201 if method == "POST" and not path.endswith("/probe") else 200)
        assert "never-return" not in response.text


@pytest.mark.parametrize("role", (LitellmUserRoles.PROXY_ADMIN, LitellmUserRoles.PROXY_ADMIN_VIEW_ONLY))
def test_proxy_admin_forwards_isp_subscription_front_binding_and_gateway_probe(role: LitellmUserRoles) -> None:
    identity: Final = str(uuid4())
    gateway: Final = {
        "port": 7891,
        "profile_id": "clash-gateway-7891",
        "name": "Clash 端口 7891",
        "proxy_url": "http://host.docker.internal:7891",
        "current_node": f"account-pool-isp-7891-{identity.replace('-', '')}",
        "isp_profile_id": identity,
        "front_node_name": "airport-a",
    }
    subscription: Final = {
        "configured": True,
        "refreshed_at": "2026-10-22T00:00:00Z",
        "node_count": 2,
        "enabled_node_count": 1,
        "url": "never-return-subscription-url",
    }
    probe: Final = {
        "port": 7891,
        "checked_at": "2026-10-22T00:00:00Z",
        "ip_status": "ok",
        "exit_ip": "8.8.8.8",
        "country": "United States",
        "region": "California",
        "city": "Mountain View",
        "isp": "Example operator",
        "openai_status": "response",
        "openai_http_status": 401,
        "error_body": "never-return-upstream-body",
    }
    expected: Final = {
        ("GET", "/api/proxy-isps/subscription"): (None, subscription),
        ("PUT", "/api/proxy-isps/subscription"): (
            {"url": "https://isp.example/sub.yaml"}, subscription,
        ),
        ("POST", "/api/proxy-isps/subscription/refresh"): (None, subscription),
        ("PUT", "/api/proxy-gateways/7891/front"): ({"node_name": "airport-a"}, gateway),
        ("POST", "/api/proxy-gateways/7891/probe"): (None, probe),
    }
    received: list[tuple[str, str, dict[str, object] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.method, request.url.path
        assert key in expected
        assert request.headers["Authorization"] == f"Bearer {_MANAGER_TOKEN}"
        body = None if not request.content else json.loads(request.content)
        received.append((request.method, request.url.path, body))
        return httpx.Response(200, json=expected[key][1], request=request)

    app: Final = _app(UserAPIKeyAuth(user_role=role), _gateway_factory(handler))
    with TestClient(app) as client:
        responses = (
            client.get("/account_pool/proxy-isps/subscription"),
            client.put("/account_pool/proxy-isps/subscription", json={"url": "https://isp.example/sub.yaml"}),
            client.post("/account_pool/proxy-isps/subscription/refresh"),
            client.put("/account_pool/proxy-gateways/7891/front", json={"node_name": "airport-a"}),
            client.post("/account_pool/proxy-gateways/7891/probe"),
        )

    assert all(response.status_code == (200 if role == LitellmUserRoles.PROXY_ADMIN else 403) for response in responses)
    assert received == (
        [(method, path, body) for (method, path), (body, _) in expected.items()]
        if role == LitellmUserRoles.PROXY_ADMIN else []
    )
    if role == LitellmUserRoles.PROXY_ADMIN:
        assert responses[0].json()["node_count"] == 2
        assert responses[3].json()["front_node_name"] == "airport-a"
        assert responses[4].json()["openai_http_status"] == 401
        assert "never-return" not in "".join(response.text for response in responses)


@pytest.mark.parametrize("operation", ("import", "update"))
def test_invalid_isp_request_never_echoes_credentials(operation: str) -> None:
    secret: Final = "must-not-echo-private-password"
    path, body = (
        ("/account_pool/proxy-isps/import", {"content": {"password": secret}})
        if operation == "import" else
        (f"/account_pool/proxy-isps/{uuid4()}", {
            "name": "ISP", "protocol": "http", "host": "proxy.test", "port": 80,
            "enabled": True, "password": {"invalid": secret},
        })
    )

    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("invalid payload must not reach the manager")

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _gateway_factory(handler))
    with TestClient(app) as client:
        response: Final = client.request("POST" if operation == "import" else "PUT", path, json=body)
    assert response.status_code == 422
    assert secret not in response.text


def test_proxy_admin_can_update_proxy_gateway_configuration() -> None:
    bodies: Final[list[dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/proxy-gateways/configuration"
        assert request.method == "PUT"
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"config_path": "/opt/litellm/mihomo/config.yaml"}, request=request)

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _gateway_factory(handler))

    with TestClient(app) as client:
        response: Final = client.put(
            "/account_pool/proxy-gateways/configuration",
            json={"url": "https://example.test/config.yaml"},
        )

    assert response.status_code == 200
    assert response.json() == {"config_path": "/opt/litellm/mihomo/config.yaml"}
    assert bodies == [{"name": None, "content": None, "url": "https://example.test/config.yaml"}]


@pytest.mark.parametrize("role", (LitellmUserRoles.PROXY_ADMIN, LitellmUserRoles.PROXY_ADMIN_VIEW_ONLY))
def test_proxy_gateway_delay_is_forwarded_only_for_admins(role: LitellmUserRoles) -> None:
    payload: Final = [
        {
            "port": 7891,
            "current_node": "US01",
            "status": "timeout",
            "delay_ms": None,
            "checked_at": "2026-09-08T12:00:00Z",
            "gateway_status": "error",
            "gateway_delay_ms": None,
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert role == LitellmUserRoles.PROXY_ADMIN
        assert request.url.path == "/api/proxy-gateways/delay"
        assert request.method == "POST"
        assert request.headers["Authorization"] == f"Bearer {_MANAGER_TOKEN}"
        return httpx.Response(200, json=payload, request=request)

    app: Final = _app(UserAPIKeyAuth(user_role=role), _gateway_factory(handler))
    with TestClient(app) as client:
        response: Final = client.post("/account_pool/proxy-gateways/delay")

    assert response.status_code == (200 if role == LitellmUserRoles.PROXY_ADMIN else 403)
    if role == LitellmUserRoles.PROXY_ADMIN:
        assert response.json() == payload


def test_proxy_admin_can_list_clash_nodes_and_manager_errors_propagate() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/proxy-gateways/nodes" and request.method == "GET":
            return httpx.Response(
                200,
                json=[{"name": "美国01", "proxy_type": "Shadowsocks"}, {"name": "日本02", "proxy_type": "Vmess"}],
                request=request,
            )
        if request.url.path == "/api/proxy-gateways" and request.method == "GET":
            return httpx.Response(502, json={"detail": "clash controller returned status 502"})
        return httpx.Response(404, request=request)

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _gateway_factory(handler))

    with TestClient(app) as client:
        nodes: Final = client.get("/account_pool/proxy-gateways/nodes")
        broken: Final = client.get("/account_pool/proxy-gateways")

    assert nodes.status_code == 200
    assert [node["name"] for node in nodes.json()] == ["美国01", "日本02"]
    assert broken.status_code == 502
    assert broken.json()["detail"] == "clash controller returned status 502"


@pytest.mark.parametrize("target,suffix", [("cliproxyapi", ""), ("litellm", "/litellm")])
def test_proxy_admin_can_manage_upstream_compatibility_workflow(
    target: Literal["cliproxyapi", "litellm"], suffix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "account-pool"))
    from account_pool.upstream_sync import UpstreamSyncView as ManagerUpstreamSyncView

    requested: list[tuple[str, str]] = []
    report: Final = {
        "schema_version": 1,
        "state": "pr_created",
        "target_sha": "a" * 40,
        "pull_request_url": "https://github.com/VVV-345/litellm/pull/42",
        "action": "analyze",
        "request_id": "af094d6b-f0da-4ad6-aa59-7704393a81a4",
        "target_tag": "v7.3.2",
        "base_sha": "e851070a0d08fb631d5ee7c64ecfab9a30ecbd2a",
        "candidate_sha": "92589ae0e0592e5469fb5f2e7859ab9664155419",
        "conflict_files": [],
        "failed_steps": [],
        "message": "passed",
        "workflow_url": "https://github.com/VVV-345/CLIProxyAPI/actions/runs/1",
        "updated_at": "2026-09-14T12:00:00Z",
    }

    def factory() -> AccountPoolManagerClient:
        def handler(request: httpx.Request) -> httpx.Response:
            requested.append((request.method, request.url.path))
            if request.url.path == f"/api/upstream-sync{suffix}":
                assert request.url.params["request_id"] == report["request_id"]
                assert request.url.params["refresh"] == "true"
                return httpx.Response(
                    200,
                    json=ManagerUpstreamSyncView.model_validate(
                        {
                            "target": target,
                            "upstream_repository": "router-for-me/CLIProxyAPI",
                            "fork_repository": "VVV-345/CLIProxyAPI",
                            "sync_branch": "codex/upstream-sync",
                            "current_tag": "v7.2.146",
                            "latest_tag": "v7.3.2",
                            "latest_release_url": "https://github.com/router-for-me/CLIProxyAPI/releases/tag/v7.3.2",
                            "update_available": True,
                            "dispatch_configured": True,
                            "report": report,
                        }
                    ).model_dump(mode="json"),
                    request=request,
                )
            if request.url.path == f"/api/upstream-sync{suffix}/codex-review":
                return httpx.Response(
                    200,
                    json={
                        "filename": "codex-upstream-review-v7.3.2.md",
                        "branch": "codex/upstream-sync",
                        "target_tag": "v7.3.2",
                        "content": "# Review\n",
                    },
                    request=request,
                )
            return httpx.Response(
                202,
                json={
                    "request_id": "c24d4fcb-ff4a-424e-b86e-e3fe7a9ce649",
                    "action": "promote" if request.url.path.endswith("promote") else "analyze",
                    "target_tag": "v7.3.2",
                    "state": "queued",
                },
                request=request,
            )

        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    app: Final = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)

    with TestClient(app) as client:
        status_response: Final = client.get(
            f"/account_pool/upstream-sync{suffix}",
            params={"request_id": report["request_id"], "refresh": "true"},
        )
        analysis_response: Final = client.post(f"/account_pool/upstream-sync{suffix}/analyze")
        promotion_response: Final = client.post(f"/account_pool/upstream-sync{suffix}/promote")
        review_response: Final = client.get(f"/account_pool/upstream-sync{suffix}/codex-review")

    assert status_response.status_code == 200
    assert status_response.json()["target"] == target
    for response in (status_response, analysis_response, promotion_response, review_response):
        assert response.headers["cache-control"] == "no-store"
    assert status_response.json()["report"]["state"] == "pr_created"
    assert status_response.json()["report"]["pull_request_url"].endswith("/42")
    assert analysis_response.status_code == 202
    assert analysis_response.json()["action"] == "analyze"
    assert promotion_response.status_code == 202
    assert promotion_response.json()["action"] == "promote"
    assert review_response.json()["branch"] == "codex/upstream-sync"
    assert requested == [
        ("GET", f"/api/upstream-sync{suffix}"),
        ("POST", f"/api/upstream-sync{suffix}/analyze"),
        ("POST", f"/api/upstream-sync{suffix}/promote"),
        ("GET", f"/api/upstream-sync{suffix}/codex-review"),
    ]


@pytest.mark.parametrize("suffix", ["", "/litellm"])
@pytest.mark.parametrize(
    "method,action", [("GET", ""), ("POST", "/analyze"), ("POST", "/promote"), ("GET", "/codex-review")]
)
def test_upstream_workflows_reject_non_admin_without_contacting_manager(suffix: str, method: str, action: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("Unauthorized upstream request reached Manager")

    app = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.INTERNAL_USER), _gateway_factory(handler))
    with TestClient(app) as client:
        response = client.request(method, f"/account_pool/upstream-sync{suffix}{action}")
    assert response.status_code == 403


@pytest.mark.parametrize("suffix", ["", "/litellm"])
def test_upstream_rate_limit_is_distinguishable_without_leaking_manager_detail(suffix: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"detail": "sensitive upstream detail"}, request=request)

    app = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _gateway_factory(handler))
    with TestClient(app) as client:
        response = client.get(f"/account_pool/upstream-sync{suffix}")
    assert response.status_code == 429
    assert (
        response.json()["detail"]
        == "GitHub API rate limit exceeded; retry later or configure this target's GitHub token"
    )


@pytest.mark.parametrize("root_path", ["", "/", "/luna", "/luna/"])
def test_browser_ticket_exchange_sets_scoped_cookie_without_fetching_worker(root_path: str) -> None:
    session_id = uuid4()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.headers.get("authorization")))
        return httpx.Response(
            200,
            json={
                "id": str(session_id),
                "environment_id": str(_ENVIRONMENT_ID),
                "status": "active",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            },
        )

    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient(
            "http://manager.test", _MANAGER_TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )

    app = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)
    with TestClient(app, base_url="https://testserver", root_path=root_path) as client:
        response = client.post(
            f"/account_pool/oauth-browser-sessions/{session_id}/browser",
            headers={"Authorization": "Bearer temporary-ticket"},
        )
    assert response.status_code == 204
    cookie = response.headers["set-cookie"]
    assert f"Path={root_path.rstrip('/')}/account_pool/oauth-browser-sessions/{session_id}/browser/" in cookie
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=strict" in cookie
    assert response.headers["cache-control"] == "no-store"
    assert calls == [(f"/internal/oauth-browser-sessions/{session_id}/ticket/consume", "Bearer temporary-ticket")]
    assert response.content == b""


def test_browser_static_assets_keep_relative_paths_and_do_not_forward_credentials() -> None:
    session_id = uuid4()
    calls = []

    def manager(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/ticket/validate")
        assert request.headers["authorization"] == "Bearer temporary-ticket"
        return httpx.Response(
            200,
            json={
                "id": str(session_id),
                "environment_id": str(_ENVIRONMENT_ID),
                "status": "active",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            },
        )

    def relay(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=b"<html>noVNC</html>", headers={"Content-Type": "text/html; charset=utf-8"})

    app = FastAPI()
    app.include_router(
        create_account_pool_router(
            lambda: AccountPoolManagerClient(
                "http://manager.test", _MANAGER_TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(manager))
            ),
            browser_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(relay)),
        )
    )
    with TestClient(app) as client:
        response = client.get(
            f"/account_pool/oauth-browser-sessions/{session_id}/browser/vnc.html?resize=scale",
            headers={"Cookie": "account_pool_browser_ticket=temporary-ticket"},
        )
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert str(calls[0].url).endswith("/vnc.html?resize=scale")
    assert "authorization" not in calls[0].headers and "cookie" not in calls[0].headers
    expected_relay_token = hmac.new(
        _MANAGER_TOKEN.encode("utf-8"),
        f"oauth-browser-relay:{session_id.hex}".encode(),
        hashlib.sha256,
    ).hexdigest()
    assert calls[0].headers["x-account-pool-relay-auth"] == expected_relay_token


@pytest.mark.parametrize("origin", [None, "https://evil.example"])
def test_browser_websocket_rejects_missing_or_cross_origin_even_with_ticket(origin: str | None) -> None:
    session_id = uuid4()
    headers = {"Cookie": "account_pool_browser_ticket=temporary-ticket"}
    if origin:
        headers["Origin"] = origin
    app = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _manager_factory)
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(
                f"/account_pool/oauth-browser-sessions/{session_id}/browser/websockify", headers=headers
            ):
                pass
    assert closed.value.code == 1008


def test_browser_websocket_accepts_https_origin_behind_forwarded_proto() -> None:
    session_id = uuid4()
    headers = {
        "Origin": "https://testserver",
        "X-Forwarded-Proto": "https",
        "Cookie": "account_pool_browser_ticket=temporary-ticket",
    }

    def manager(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "missing"})

    app = _app(
        UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN),
        lambda: AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(manager)),
        ),
    )
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(
                f"/account_pool/oauth-browser-sessions/{session_id}/browser/websockify", headers=headers
            ):
                pass
    assert closed.value.code == 1008 and closed.value.reason == "OAuth browser session is unavailable"


def test_browser_query_ticket_cannot_authenticate_static_assets() -> None:
    app = _app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), _manager_factory)
    with TestClient(app) as client:
        response = client.get(f"/account_pool/oauth-browser-sessions/{uuid4()}/browser/vnc.html?ticket=secret")
    assert response.status_code == 401


def test_browser_websocket_relays_binary_and_closes_after_upstream_disconnect() -> None:
    import threading

    from websockets.sync.server import serve

    import litellm.proxy.management_endpoints.account_pool_endpoints as endpoints

    session_id = uuid4()

    def manager(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": str(session_id),
                "environment_id": str(_ENVIRONMENT_ID),
                "status": "active",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
            },
        )

    def echo(connection):
        assert connection.recv() == b"RFB hello"
        connection.send(b"RFB reply")

    with serve(echo, "127.0.0.1", 0) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        port = server.socket.getsockname()[1]

        def dial(url: str):
            assert url == f"ws://oauth-control-{session_id.hex}:8093/websockify"
            return endpoints.connect(f"ws://127.0.0.1:{port}/websockify", proxy=None)

        app = FastAPI()
        app.include_router(
            create_account_pool_router(
                lambda: AccountPoolManagerClient(
                    "http://manager.test",
                    _MANAGER_TOKEN,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(manager)),
                ),
                browser_websocket_connect=dial,
            )
        )
        with TestClient(app) as client:
            with client.websocket_connect(
                f"/account_pool/oauth-browser-sessions/{session_id}/browser/websockify",
                headers={"Origin": "http://testserver", "Cookie": "account_pool_browser_ticket=temporary-ticket"},
                subprotocols=["binary"],
            ) as websocket:
                assert websocket.accepted_subprotocol == "binary"
                websocket.send_bytes(b"RFB hello")
                assert websocket.receive_bytes() == b"RFB reply"
                with pytest.raises(WebSocketDisconnect):
                    websocket.receive_bytes()
        server.shutdown()
        worker.join(timeout=5)


def test_browser_websocket_forwards_derived_relay_auth_header() -> None:
    import hashlib
    import hmac
    import threading

    from websockets.sync.server import serve

    import litellm.proxy.management_endpoints.account_pool_endpoints as endpoints

    session_id = uuid4()
    seen_headers: list[dict[str, str]] = []
    expected_token = hmac.new(
        _MANAGER_TOKEN.encode("utf-8"),
        f"oauth-browser-relay:{session_id.hex}".encode(),
        hashlib.sha256,
    ).hexdigest()

    def manager(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": str(session_id),
                "environment_id": str(_ENVIRONMENT_ID),
                "status": "active",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
            },
        )

    def echo(connection):
        seen_headers.append({k.lower(): v for k, v in connection.request.headers.items()})
        assert connection.recv() == b"RFB hi"
        connection.send(b"RFB ok")

    with serve(echo, "127.0.0.1", 0) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        port = server.socket.getsockname()[1]

        def dial(url: str, *, headers=None):
            assert url == f"ws://oauth-control-{session_id.hex}:8093/websockify"
            return endpoints.connect(f"ws://127.0.0.1:{port}/websockify", additional_headers=headers, proxy=None)

        app = FastAPI()
        app.include_router(
            create_account_pool_router(
                lambda: AccountPoolManagerClient(
                    "http://manager.test",
                    _MANAGER_TOKEN,
                    client=httpx.AsyncClient(transport=httpx.MockTransport(manager)),
                ),
                browser_websocket_connect=dial,
            )
        )
        with TestClient(app) as client:
            with client.websocket_connect(
                f"/account_pool/oauth-browser-sessions/{session_id}/browser/websockify",
                headers={"Origin": "http://testserver", "Cookie": "account_pool_browser_ticket=temporary-ticket"},
            ) as websocket:
                websocket.send_bytes(b"RFB hi")
                assert websocket.receive_bytes() == b"RFB ok"
        server.shutdown()
        worker.join(timeout=5)
    assert seen_headers[0]["x-account-pool-relay-auth"] == expected_token


def test_browser_start_has_timeout_for_worker_health_gate() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == 240.0
        return httpx.Response(503)

    async def run():
        manager = AccountPoolManagerClient(
            "http://manager.test", _MANAGER_TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )
        await manager.request("POST", f"/api/environments/{_ENVIRONMENT_ID}/oauth-browser-sessions")

    asyncio.run(run())


def test_routing_status_reports_the_snapshot_and_rejects_unknown_cards() -> None:
    card: Final = uuid4()
    previous: Final = snapshots.values
    snapshots.replace(
        {
            str(card): RoutingSnapshot(
                quota=RoutingQuota(remaining_percent=90, observed_at=datetime.now(timezone.utc)),
                quota_reserve_percent=10,
            )
        }
    )
    user: Final = UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN)
    try:
        with TestClient(_app(user, _manager_factory)) as client:
            found: Final = client.get(f"/account_pool/routing-status?card_id={card}&model=shared")
            missing: Final = client.get(f"/account_pool/routing-status?card_id={uuid4()}&model=shared")
    finally:
        snapshots.replace(previous)

    assert found.status_code == 200
    assert found.json()["eligible"] is True
    assert found.json()["resolved_model"] == "shared"
    assert missing.status_code == 404


def test_manual_oauth_callback_admin_guard_and_manager_forwarding() -> None:
    calls: Final[list[httpx.Request]] = []
    payload: Final = {"state": "synthetic-state-value", "code": "synthetic-code"}
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(409, json={"detail": "OAuth callback has already been consumed"})
    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient("http://manager.test", _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    path: Final = f"/account_pool/environments/{_ENVIRONMENT_ID}/oauth-callback"
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.INTERNAL_USER), factory)) as client:
        assert client.post(path, json=payload).status_code == 403
    assert not calls
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)) as client:
        assert client.post(path, json=payload).status_code == 409
        invalid: Final = client.post(path, json={"code": "synthetic-code"})
        assert invalid.status_code == 422
        assert "synthetic-code" not in invalid.text
    assert len(calls) == 1
    assert calls[0].url.path == f"/api/environments/{_ENVIRONMENT_ID}/oauth-callback"
    assert json.loads(calls[0].content) == payload
    assert calls[0].headers["Authorization"] == f"Bearer {_MANAGER_TOKEN}"


@pytest.mark.parametrize("days", ["0", "91", "-1", "invalid"])
def test_dashboard_rejects_invalid_range_without_reading_statistics(days):
    async def reader(*, days=30):
        pytest.fail("invalid range must be rejected before querying")
    app = FastAPI()
    app.include_router(create_account_pool_router(dashboard_reader=reader))
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN)
    with TestClient(app) as client:
        assert client.get(f"/account_pool/dashboard?days={days}").status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,expected",
    [
        ("POST", "/api/environments/test/oauth-browser-sessions", 240.0),
        ("GET", "/api/environments/test/oauth-browser-sessions", 30.0),
        ("POST", "/api/environments/test/quota-reset", 120.0),
        ("POST", "/api/environments/test/access-token-fallback/verify", 120.0),
        ("POST", "/api/environments/test/credentials/refresh", 120.0),
    ],
)
async def test_browser_creation_timeout_leaves_other_manager_requests_unchanged(
    method: Literal["POST", "GET"],
    path: str,
    expected: float,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == expected
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=30.0) as transport:
        manager: Final = AccountPoolManagerClient("http://manager.test", "m" * 32, client=transport)
        response: Final = await manager.request(method, path)
        assert response.status_code == 200


@pytest.mark.parametrize("credit_id", [None, "123"])
def test_glm_reset_proxy_preserves_credit_selection_without_breaking_legacy_codex(credit_id) -> None:
    calls = []
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={
            "request_id": str(uuid4()), "environment_id": str(_ENVIRONMENT_ID), "status": "prepared",
            "credit_id": "123", "before": {"available": 1, "eligible": True, "quota": {}, "cards": [{
                "id": "123", "reset_type": "FIVE_HOUR", "grant_type": "DIRECT", "expires_at": "2099-01-01T00:00:00Z", "eligible": True,
            }]}, "windows_reset": 0, "verification": "not_run",
        })
    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient("http://manager.test", _MANAGER_TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    payload = {"previous_request_id": None, **({"credit_id": credit_id} if credit_id is not None else {})}
    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)) as client:
        response = client.post(f"/account_pool/environments/{_ENVIRONMENT_ID}/quota-reset/prepare", json=payload)
        assert response.status_code == 200
        assert response.json()["before"]["cards"][0]["reset_type"] == "FIVE_HOUR"
    assert json.loads(calls[0].content) == ({"credit_id": credit_id} if credit_id is not None else {})


def test_list_environments_preserves_and_defaults_in_flight_concurrency() -> None:
    base: Final = json.loads(
        _manager_response(httpx.Request("GET", "http://manager.test/api/environments")).content
    )[0]
    with_in_flight: Final = {**base, "in_flight": 3}
    without_in_flight: Final = {**base, "id": str(uuid4())}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/environments"
        return httpx.Response(200, json=[with_in_flight, without_in_flight])

    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)) as client:
        response: Final = client.get("/account_pool/environments")
        assert response.status_code == 200
        items: Final = response.json()
        assert items[0]["in_flight"] == 3
        assert items[1]["in_flight"] == 0


def test_card_response_keeps_published_prices_and_omits_them_when_empty() -> None:
    published: Final = {"model": "glm-5.3", "input": 0.56, "output": 1.76, "cache_read": 0.104, "cache_write": 0}
    card: Final = {
        "id": str(_ENVIRONMENT_ID), "version": 0, "provider": "openai", "name": "opencode", "status": "ready",
        "enabled": True, "manual_cooldown": False,
        "concurrency_limit": 1, "proxy_mode": "default_gateway", "proxy_profile_id": None,
        "available_models": ["glm-5.3"], "enabled_models": ["glm-5.3"], "quota": {}, "cooldown_until": None,
        "last_error": None, "created_at": "2026-12-06T00:00:00Z", "updated_at": "2026-12-06T00:00:00Z",
        "published_prices": [published],
    }
    without: Final = {name: value for name, value in card.items() if name != "published_prices"}

    assert _ENVIRONMENT.validate_python(card).model_dump(mode="json")["published_prices"] == [published]
    assert "published_prices" not in _ENVIRONMENT.validate_python(without).model_dump(mode="json")


def test_proxy_admin_can_read_and_refresh_reference_prices() -> None:
    snapshot: Final = {
        "source": "https://basellm.github.io/llm-metadata/api/all.json",
        "license": "Apache-2.0",
        "source_generated_at": "2026-12-06T05:53:20.085Z",
        "source_sha256": "abc123",
        "catalogs": {"bigmodel.cn": {"provider": "zhipuai", "cny": True}},
        "providers": {
            "zhipuai": {
                "models": {
                    "glm-5.3": {"input": 8, "output": 28, "cache_read": 2, "cache_write": 0, "currency": "CNY", "tiers": []}
                }
            }
        },
    }
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path in ("/api/reference-prices", "/api/reference-prices/refresh"):
            return httpx.Response(
                200,
                json={"snapshot": snapshot, "fetched_at": "2026-12-07T02:00:00Z", "last_error": None},
                request=request,
            )
        return httpx.Response(404, request=request)

    def factory() -> AccountPoolManagerClient:
        return AccountPoolManagerClient(
            "http://manager.test",
            _MANAGER_TOKEN,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN), factory)) as client:
        fetched = client.get("/account_pool/reference-prices")
        assert fetched.status_code == 200
        assert fetched.json()["snapshot"]["providers"]["zhipuai"]["models"]["glm-5.3"]["input"] == 8

        refreshed = client.post("/account_pool/reference-prices/refresh")
        assert refreshed.status_code == 200
        assert refreshed.json()["last_error"] is None

    assert calls == [("GET", "/api/reference-prices"), ("POST", "/api/reference-prices/refresh")]

    with TestClient(_app(UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN_VIEW_ONLY), factory)) as viewer:
        denied = viewer.get("/account_pool/reference-prices")
        assert denied.status_code == 403
