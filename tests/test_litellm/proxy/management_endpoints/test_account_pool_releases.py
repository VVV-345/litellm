"""本文件验证项目版本接口仅限管理员，确认票据按身份转发且协议与部署后台一致。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Final

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from litellm.proxy._types import LitellmUserRoles, UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.common_utils.resource_ownership import is_proxy_admin
from litellm.proxy.management_endpoints import account_pool_release_models as contracts
from litellm.proxy.management_endpoints.account_pool_endpoints import (
    AccountPoolManagerClient,
    create_account_pool_router,
)
from litellm.proxy.management_endpoints.account_pool_releases import create_release_router


def test_public_and_worker_contracts_match() -> None:
    source: Final = Path(__file__).resolve().parents[4] / "account-pool/account_pool/release_models.py"
    assert ast.dump(ast.parse(source.read_text(encoding="utf-8"))) == ast.dump(
        ast.parse(Path(contracts.__file__).read_text(encoding="utf-8"))
    )


@pytest.mark.parametrize("admin", (True, False))
def test_image_inventory_is_admin_only_and_does_not_create_backups(monkeypatch, admin):
    monkeypatch.setenv("ACCOUNT_POOL_RELEASE_TOKEN", "s" * 32)
    app = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_id="admin" if admin else "member")

    def require_admin(user):
        if user.user_id != "admin":
            raise HTTPException(403, "admin only")

    def transport(request):
        assert admin and request.method == "GET"
        assert str(request.url) == "http://release-worker:8092/api/releases/images"
        return httpx.Response(200, json={"versions": [], "revision": 4})

    app.include_router(
        create_release_router(require_admin, lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    )
    with TestClient(app) as client:
        response = client.get("/releases/images")
    assert response.status_code == (200 if admin else 403)
    if admin:
        assert response.json() == {
        "versions": [],
        "revision": 4,
        "dangling_image_count": 0,
        "dangling_image_bytes": 0,
        "supports_unbacked_delete": False,
        "supports_dangling_prune": False,
    }
        assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("admin", (True, False))
def test_admin_authentication_and_internal_token_forwarding(monkeypatch: pytest.MonkeyPatch, admin: bool) -> None:
    monkeypatch.setenv("ACCOUNT_POOL_RELEASE_TOKEN", "s" * 32)
    app: Final = FastAPI()

    def auth() -> UserAPIKeyAuth:
        return UserAPIKeyAuth(
            user_id="administrator", user_role=LitellmUserRoles.PROXY_ADMIN if admin else LitellmUserRoles.INTERNAL_USER
        )

    def require_admin(user: UserAPIKeyAuth) -> None:
        if not is_proxy_admin(user):
            raise HTTPException(403, "admin only")

    def transport(request: httpx.Request) -> httpx.Response:
        assert admin
        assert request.url.host == "release-worker"
        assert request.headers["Authorization"] == "Bearer " + "s" * 32
        assert len(request.headers["X-Release-Actor"]) == 64
        assert request.content == b'{"token":"' + b"a" * 64 + b'","acknowledgement":""}'
        return httpx.Response(409, json={"detail": "请等待确认倒计时结束"})

    app.dependency_overrides[user_api_key_auth] = auth
    app.include_router(
        create_release_router(require_admin, lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    )
    with TestClient(app) as client:
        response: Final = client.post("/releases/execute", json={"token": "a" * 64})
    assert response.status_code == (409 if admin else 403)
    assert "s" * 32 not in response.text
    if admin:
        assert response.json()["detail"] == "请等待确认倒计时结束"


def test_missing_worker_is_explicit_and_schema_generates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACCOUNT_POOL_RELEASE_TOKEN", raising=False)
    app: Final = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_id="admin")
    app.include_router(create_release_router(lambda _: None))
    assert "/releases" in app.openapi()["paths"]
    with TestClient(app) as client:
        response: Final = client.get("/releases")
        assert response.status_code == 503
        assert "尚未启用" in response.text


def test_mounted_release_router_uses_separate_worker_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACCOUNT_POOL_RELEASE_TOKEN", "s" * 32)
    app: Final = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(
        user_id="administrator", user_role=LitellmUserRoles.PROXY_ADMIN
    )

    def manager_client() -> AccountPoolManagerClient:
        pytest.fail("版本管理不能使用号池 Manager 客户端")

    def transport(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://release-worker:8092/api/releases/execute"
        assert request.headers["Authorization"] == "Bearer " + "s" * 32
        assert request.content == b'{"token":"' + b"a" * 64 + b'","acknowledgement":""}'
        return httpx.Response(409, json={"detail": "请等待确认倒计时结束"})

    app.include_router(
        create_account_pool_router(
            manager_client,
            release_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)),
        )
    )
    with TestClient(app) as client:
        response: Final = client.post("/account_pool/releases/execute", json={"token": "a" * 64})
    assert response.status_code == 409
    assert response.json()["detail"] == "请等待确认倒计时结束"


@pytest.mark.parametrize("admin", (True, False))
@pytest.mark.parametrize("method,path", (("GET", ""), ("POST", ""), ("POST", "/check")))
def test_auto_update_endpoints_are_admin_only_and_forward_fixed_paths(monkeypatch, admin, method, path):
    monkeypatch.setenv("ACCOUNT_POOL_RELEASE_TOKEN", "s" * 32)
    app = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_id="admin" if admin else "member")

    def require_admin(user):
        if user.user_id != "admin":
            raise HTTPException(403, "admin only")

    def transport(request):
        assert admin
        assert str(request.url) == "http://release-worker:8092/api/releases/auto-update" + path
        assert request.headers["Authorization"] == "Bearer " + "s" * 32
        return httpx.Response(200, json={"enabled": False, "interval_minutes": 5, "revision": 1})

    app.include_router(
        create_release_router(require_admin, lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    )
    with TestClient(app) as client:
        response = client.request(
            method,
            "/releases/auto-update" + path,
            json={"enabled": False, "interval_minutes": 5, "revision": 0} if method == "POST" and not path else None,
        )
    assert response.status_code == (200 if admin else 403)
    assert "s" * 32 not in response.text


@pytest.mark.parametrize("admin", [True, False])
def test_runtime_card_inventory_requires_admin_and_does_not_expose_worker_token(monkeypatch, admin):
    monkeypatch.setenv("ACCOUNT_POOL_RELEASE_TOKEN", "s" * 32)
    app = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_id="admin" if admin else "member")
    def authorize(user):
        if user.user_id != "admin":
            raise HTTPException(403, "admin only")
    def transport(request):
        assert admin and request.method == "GET" and request.url.path == "/api/releases/cards"
        assert request.headers["Authorization"] == "Bearer " + "s" * 32
        return httpx.Response(200, json={"default_image": "fixture@sha256:" + "a" * 64, "cards": []})
    app.include_router(create_release_router(authorize, lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport))))
    with TestClient(app) as client:
        response = client.get("/releases/cards")
    assert response.status_code == (200 if admin else 403)
    assert "s" * 32 not in response.text


def test_prepare_omits_default_allow_unbacked_for_older_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.setenv("ACCOUNT_POOL_RELEASE_TOKEN", "s" * 32)
    sent_bodies: list[dict[str, object]] = []  # mutable-ok: test payload recorder
    app: Final = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_id="admin")

    def authorize(_user: UserAPIKeyAuth) -> None:
        return None

    def transport(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "token": "f" * 64,
                "action": json.loads(request.content.decode("utf-8")),
                "delay_seconds": 10,
                "current_commit": None,
            },
        )

    app.include_router(
        create_release_router(authorize, lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    )
    pair_id: Final = "a" * 24
    with TestClient(app) as client:
        first: Final = client.post(
            "/releases/prepare",
            json={"action": "delete_images", "version_ids": [pair_id], "revision": 1},
        )
        second: Final = client.post(
            "/releases/prepare",
            json={"action": "delete_images", "version_ids": [pair_id], "allow_unbacked": True, "revision": 1},
        )
    assert first.status_code == 200
    assert second.status_code == 200
    assert "allow_unbacked" not in sent_bodies[0]
    assert sent_bodies[1]["allow_unbacked"] is True


def test_old_worker_422_maps_to_503_upgrade_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACCOUNT_POOL_RELEASE_TOKEN", "s" * 32)
    app: Final = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_id="admin")

    def authorize(_user: UserAPIKeyAuth) -> None:
        return None

    def old_worker_transport(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"detail": [{"type": "extra_forbidden", "loc": ["body", "allow_unbacked"], "msg": "Extra inputs are not permitted"}]},
        )

    app.include_router(
        create_release_router(authorize, lambda: httpx.AsyncClient(transport=httpx.MockTransport(old_worker_transport)))
    )
    pair_id: Final = "a" * 24
    with TestClient(app) as client:
        unbacked: Final = client.post(
            "/releases/prepare",
            json={"action": "delete_images", "version_ids": [pair_id], "allow_unbacked": True, "revision": 1},
        )
        prune: Final = client.post(
            "/releases/prepare",
            json={"action": "prune_dangling_images", "revision": 1},
        )
        other_422: Final = client.post(
            "/releases/prepare",
            json={"action": "delete_images", "version_ids": [pair_id], "revision": 1},
        )
    assert unbacked.status_code == 503
    assert "release-worker" in unbacked.json()["detail"]
    assert prune.status_code == 503
    assert "release-worker" in prune.json()["detail"]
    assert other_422.status_code == 422
