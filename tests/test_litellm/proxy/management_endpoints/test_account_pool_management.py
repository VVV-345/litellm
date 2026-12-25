"""验证号池管理代理路由的方法、路径与响应契约。"""

from __future__ import annotations

from typing import Final, Literal
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.account_pool_management import create_management_router
from litellm.proxy.management_endpoints.account_pool_management_models import PolicyView


class PolicyManager:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.card_id: Final = uuid4()
        self.policy: Final = PolicyView(card_id=self.card_id, version=1)

    async def request(
        self, method: Literal["GET", "POST", "PUT", "DELETE", "PATCH"], path: str, body: bytes | None
    ) -> httpx.Response:
        self.calls.append((method, path))
        if path == "/api/settings/rollback":
            return httpx.Response(200, json={"values": {}, "version": 2})
        view: Final = (
            PolicyView(card_id=self.card_id) if method == "DELETE" else self.policy
        )
        return httpx.Response(200, content=view.model_dump_json())


def authorize(user: object) -> None:
    if user != "admin":
        raise HTTPException(403)


def _app(user: object, manager: PolicyManager) -> FastAPI:
    app: Final = FastAPI()
    app.include_router(create_management_router(manager.request, authorize), prefix="/account_pool")
    app.dependency_overrides[user_api_key_auth] = lambda: user
    return app


def test_reset_policy_forwards_delete_and_returns_the_default_view() -> None:
    manager: Final = PolicyManager()

    with TestClient(_app("admin", manager)) as client:
        response: Final = client.delete(f"/account_pool/environments/{manager.card_id}/policy")

    assert response.status_code == 200
    assert response.json()["version"] == 0
    assert manager.calls == [("DELETE", f"/api/environments/{manager.card_id}/policy")]


class _DetailManager(PolicyManager):
    def __init__(self, detail: object) -> None:
        super().__init__()
        self.detail: Final = detail

    async def request(
        self, method: Literal["GET", "POST", "PUT", "DELETE", "PATCH"], path: str, body: bytes | None
    ) -> httpx.Response:
        self.calls.append((method, path))
        return httpx.Response(502, json={"detail": self.detail})


def test_policy_save_forwards_a_short_operator_detail() -> None:
    detail: Final = "当前 CLIProxyAPI 不支持托管安装 ID，请先升级适配底层；配置已保存但尚未生效"
    manager: Final = _DetailManager(detail)

    with TestClient(_app("admin", manager)) as client:
        response: Final = client.put(
            f"/account_pool/environments/{manager.card_id}/policy",
            json={"version": 1, "policy": {}},
        )

    assert response.status_code == 502
    assert response.json()["detail"] == detail


def test_policy_save_hides_non_string_upstream_details() -> None:
    manager: Final = _DetailManager({"token": "secret"})

    with TestClient(_app("admin", manager)) as client:
        response: Final = client.put(
            f"/account_pool/environments/{manager.card_id}/policy",
            json={"version": 1, "policy": {}},
        )

    assert response.status_code == 502
    assert response.json()["detail"] == "Account pool operation failed; refresh and retry"


def test_reset_policy_requires_admin() -> None:
    manager: Final = PolicyManager()

    with TestClient(_app("viewer", manager)) as client:
        response: Final = client.delete(f"/account_pool/environments/{manager.card_id}/policy")

    assert response.status_code == 403
    assert manager.calls == []


def test_saved_policy_and_settings_changes_notify_router() -> None:
    manager: Final = PolicyManager()
    on_change: Final = AsyncMock()
    app: Final = FastAPI()
    app.include_router(create_management_router(manager.request, authorize, on_change=on_change))
    app.dependency_overrides[user_api_key_auth] = lambda: "admin"
    policy: Final = f"/environments/{manager.card_id}/policy"
    with TestClient(app) as client:
        assert client.put(policy, json={"policy": {}, "version": 1}).status_code == 200
        assert on_change.await_count == 1
        assert client.delete(policy).status_code == 200
        assert on_change.await_count == 2
        assert client.post("/settings/rollback", json={"expected_version": 1, "target_version": 0}).status_code == 200
        assert on_change.await_count == 3


@pytest.mark.parametrize("plugin_id", ["..", "%2e%2e", ".", "a..b", "../foo"])
def test_management_plugin_routes_reject_path_traversal(plugin_id: str) -> None:
    manager: Final = PolicyManager()
    with TestClient(_app("admin", manager)) as client:
        assert client.post(f"/account_pool/plugins/{plugin_id}/enable").status_code in (400, 404, 405, 422)
        assert client.post(f"/account_pool/plugins/{plugin_id}/disable").status_code in (400, 404, 405, 422)
        assert client.delete(f"/account_pool/plugins/{plugin_id}").status_code in (400, 404, 405, 422)
    assert manager.calls == []


def test_management_plugin_validation_rejects_dot_segments_directly() -> None:
    from litellm.proxy.management_endpoints.account_pool_management import validate_plugin_id

    for bad in ("..", ".", "a..b", "../foo", "foo/bar", ""):
        with pytest.raises(HTTPException) as exc:
            validate_plugin_id(bad)
        assert exc.value.status_code == 400
    assert validate_plugin_id("demo_plugin-1.0") == "demo_plugin-1.0"
