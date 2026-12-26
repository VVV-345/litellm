"""验证项目存储空间只读统计接口的权限校验、符号链接防护、缓存与 Manager 聚合降级。"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from litellm.proxy._types import LitellmUserRoles, UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.account_pool_endpoints import _require_proxy_admin
from litellm.proxy.management_endpoints.account_pool_storage import (
    ProjectStorageCollector,
    create_storage_router,
)


def _build_client(
    *,
    role: LitellmUserRoles,
    collector: ProjectStorageCollector,
    manager_request=None,
) -> TestClient:
    app: Final = FastAPI()
    app.include_router(
        create_storage_router(_require_proxy_admin, manager_request, collector),
        prefix="/account_pool",
    )
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(
        api_key="test-key",
        user_id="user-1",
        user_role=role,
    )
    return TestClient(app)


def test_storage_usage_requires_proxy_admin_and_skips_scan(tmp_path: Path) -> None:
    scanned = 0  # rebind-ok: test counter verifying non-admin never triggers scan

    def resolver() -> Path:
        nonlocal scanned
        scanned += 1  # rebind-ok: count resolver invocations
        return tmp_path

    collector: Final = ProjectStorageCollector(project_root_resolver=resolver, full_log_dir_resolver=lambda: None)
    client: Final = _build_client(role=LitellmUserRoles.INTERNAL_USER, collector=collector)
    response: Final = client.get("/account_pool/storage-usage")
    assert response.status_code == 403
    assert scanned == 0


def test_storage_usage_scans_readonly_skips_symlinks_and_caches(tmp_path: Path) -> None:
    project_root: Final = tmp_path / "project"
    app_dir: Final = project_root / "litellm"
    app_dir.mkdir(parents=True)
    (app_dir / "main.py").write_bytes(b"a" * 120)
    (project_root / "README.md").write_bytes(b"b" * 30)

    outside_dir: Final = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file: Final = outside_dir / "huge.bin"
    outside_file.write_bytes(b"x" * 10_000)
    try:
        (project_root / "escape_link").symlink_to(outside_file)
    except OSError:
        pass

    full_logs: Final = tmp_path / "full-logs"
    full_logs.mkdir()
    (full_logs / "req.jsonl").write_bytes(b"l" * 50)

    collector: Final = ProjectStorageCollector(
        project_root_resolver=lambda: project_root,
        full_log_dir_resolver=lambda: full_logs,
        cache_ttl_seconds=60.0,
    )
    client: Final = _build_client(role=LitellmUserRoles.PROXY_ADMIN, collector=collector)

    first: Final = client.get("/account_pool/storage-usage")
    assert first.status_code == 200
    payload: Final = first.json()
    assert payload["project_bytes"] == 200
    assert payload["project_file_count"] == 3
    assert payload["cached"] is False
    assert payload["manager_included"] is False
    assert payload["disk"]["total_bytes"] > 0
    labels: Final = tuple(item["label"] for item in payload["items"])
    assert "litellm" in labels
    assert "full-logs" in labels
    assert "escape_link" not in labels
    assert str(tmp_path) not in first.text

    (app_dir / "extra.py").write_bytes(b"c" * 40)
    second: Final = client.get("/account_pool/storage-usage")
    assert second.status_code == 200
    assert second.json()["cached"] is True
    assert second.json()["project_bytes"] == 200

    refreshed: Final = client.get("/account_pool/storage-usage?refresh=true")
    assert refreshed.status_code == 200
    assert refreshed.json()["cached"] is False
    assert refreshed.json()["project_bytes"] == 240


def test_storage_usage_merges_manager_data_and_degrades_gracefully(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_bytes(b"a" * 100)
    manager_payload_bytes: Final = (
        b'{"items":['
        b'{"key":"data:manager-data/workspaces","category":"data","label":"workspaces","bytes":300,"file_count":4},'
        b'{"key":"database:postgres","category":"database","label":"postgres","bytes":600,"file_count":0}'
        b'],"truncated":false}'
    )

    async def manager_ok(method: str, path: str) -> httpx.Response:
        assert method == "GET"
        assert path.startswith("/api/storage-usage")
        return httpx.Response(
            200,
            content=manager_payload_bytes,
            headers=(("content-type", "application/json"),),
        )

    collector: Final = ProjectStorageCollector(
        project_root_resolver=lambda: tmp_path,
        full_log_dir_resolver=lambda: None,
    )
    client: Final = _build_client(role=LitellmUserRoles.PROXY_ADMIN, collector=collector, manager_request=manager_ok)
    response: Final = client.get("/account_pool/storage-usage")
    assert response.status_code == 200
    body: Final = response.json()
    assert body["manager_included"] is True
    assert body["project_bytes"] == 1000
    assert body["project_file_count"] == 5
    assert body["items"][0]["label"] == "postgres"
    assert body["items"][0]["share_percent"] == pytest.approx(60.0)

    async def manager_down(_: str, __: str) -> httpx.Response:
        return httpx.Response(404, text="Not Found")

    fallback_client: Final = _build_client(
        role=LitellmUserRoles.PROXY_ADMIN,
        collector=ProjectStorageCollector(project_root_resolver=lambda: tmp_path, full_log_dir_resolver=lambda: None),
        manager_request=manager_down,
    )
    fallback: Final = fallback_client.get("/account_pool/storage-usage")
    assert fallback.status_code == 200
    assert fallback.json()["manager_included"] is False
    assert fallback.json()["project_bytes"] == 100


def test_storage_usage_splits_cards_category_and_proxies_cleanup(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_bytes(b"a" * 100)
    card_id: Final = "11111111-2222-3333-4444-555555555555"
    card_hex: Final = card_id.replace("-", "")
    manager_usage_bytes: Final = (
        '{"items":['
        f'{{"key":"data:manager-data/{card_hex}","category":"data","label":"{card_hex}","bytes":200,"file_count":2}},'
        '{"key":"data:manager-data/other","category":"data","label":"other","bytes":100,"file_count":1},'
        '{"key":"database:postgres","category":"database","label":"postgres","bytes":600,"file_count":0}'
        '],"cards":['
        f'{{"card_id":"{card_id}","name":"Alpha","provider":"openai","status":"ready","bytes":200,"file_count":2}}'
        '],"cleanable":['
        '{"key":"oauth_browser_temp","bytes":50,"item_count":1,"min_age_hours":2}'
        '],"truncated":false}'
    ).encode()
    calls: list[tuple[str, str, bytes | None]] = []

    async def manager_proxy(method: str, path: str, body: bytes | None = None) -> httpx.Response:
        calls.append((method, path, body))
        if method == "POST" and path == "/api/storage-cleanup":
            return httpx.Response(
                200,
                content=b'{"target":"oauth_browser_temp","removed_count":1,"freed_bytes":50}',
                headers=(("content-type", "application/json"),),
            )
        return httpx.Response(
            200,
            content=manager_usage_bytes,
            headers=(("content-type", "application/json"),),
        )

    collector: Final = ProjectStorageCollector(project_root_resolver=lambda: tmp_path, full_log_dir_resolver=lambda: None)
    non_admin: Final = _build_client(role=LitellmUserRoles.INTERNAL_USER, collector=collector, manager_request=manager_proxy)
    assert non_admin.post("/account_pool/storage-cleanup", json={"target": "oauth_browser_temp"}).status_code == 403
    assert calls == []

    admin: Final = _build_client(role=LitellmUserRoles.PROXY_ADMIN, collector=collector, manager_request=manager_proxy)
    usage: Final = admin.get("/account_pool/storage-usage").json()
    categories: Final = {entry["category"]: entry["bytes"] for entry in usage["categories"]}
    assert categories == {"app": 100, "cards": 200, "data": 100, "database": 600}
    assert sum(categories.values()) == usage["project_bytes"]
    assert usage["cards"][0]["name"] == "Alpha"
    assert usage["cleanable"][0]["key"] == "oauth_browser_temp"

    cleaned: Final = admin.post("/account_pool/storage-cleanup", json={"target": "oauth_browser_temp"})
    assert cleaned.status_code == 200
    assert cleaned.json() == {"target": "oauth_browser_temp", "removed_count": 1, "freed_bytes": 50}
    assert calls[-1] == ("POST", "/api/storage-cleanup", b'{"target":"oauth_browser_temp"}')

    refreshed: Final = admin.get("/account_pool/storage-usage").json()
    assert refreshed["cached"] is False


def test_storage_usage_and_cleanup_forward_rollout_items_and_entry_names(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_bytes(b"a" * 100)
    calls: list[tuple[str, str, bytes | None]] = []  # mutable-ok: test call recorder
    manager_usage_bytes: Final = (
        b'{"items":[],'
        b'"cleanable":[{"key":"runtime_rollouts","bytes":300,"item_count":1,"min_age_hours":24}],'
        b'"rollout_items":[{"release_id":"rel-1","bytes":300,"file_count":3,"age_hours":30.5,"active":false,"cleanable":true,"truncated":false}],'
        b'"truncated":false}'
    )

    async def manager_proxy(method: str, path: str, body: bytes | None = None) -> httpx.Response:
        calls.append((method, path, body))
        if method == "POST":
            return httpx.Response(
                200,
                content=b'{"target":"runtime_rollouts","removed_count":1,"freed_bytes":300}',
                headers=(("content-type", "application/json"),),
            )
        return httpx.Response(200, content=manager_usage_bytes, headers=(("content-type", "application/json"),))

    collector: Final = ProjectStorageCollector(project_root_resolver=lambda: tmp_path, full_log_dir_resolver=lambda: None)
    admin: Final = _build_client(role=LitellmUserRoles.PROXY_ADMIN, collector=collector, manager_request=manager_proxy)
    usage: Final = admin.get("/account_pool/storage-usage").json()
    assert usage["rollout_items"] == [
        {
            "release_id": "rel-1",
            "bytes": 300,
            "file_count": 3,
            "age_hours": 30.5,
            "active": False,
            "cleanable": True,
            "truncated": False,
        }
    ]
    assert admin.post("/account_pool/storage-cleanup", json={"target": "runtime_rollouts", "entry_names": ["../bad"]}).status_code == 422
    cleaned: Final = admin.post(
        "/account_pool/storage-cleanup",
        json={"target": "runtime_rollouts", "entry_names": ["rel-1"]},
    )
    assert cleaned.status_code == 200
    assert calls[-1] == ("POST", "/api/storage-cleanup", b'{"target":"runtime_rollouts","entry_names":["rel-1"]}')

    # 旧 Manager 不返回 rollout_items 时默认返回空数组。
    async def old_manager(method: str, path: str) -> httpx.Response:
        return httpx.Response(
            200,
            content=b'{"items":[],"truncated":false}',
            headers=(("content-type", "application/json"),),
        )

    legacy_admin: Final = _build_client(
        role=LitellmUserRoles.PROXY_ADMIN,
        collector=ProjectStorageCollector(project_root_resolver=lambda: tmp_path, full_log_dir_resolver=lambda: None),
        manager_request=old_manager,
    )
    assert legacy_admin.get("/account_pool/storage-usage").json()["rollout_items"] == []


def test_old_manager_entry_names_422_maps_to_503(tmp_path: Path) -> None:
    async def old_manager_reject(method: str, path: str, body: bytes | None = None) -> httpx.Response:
        assert method == "POST"
        assert path == "/api/storage-cleanup"
        return httpx.Response(
            422,
            json={"detail": [{"type": "extra_forbidden", "loc": ["body", "entry_names"], "msg": "Extra inputs are not permitted"}]},
        )

    collector: Final = ProjectStorageCollector(project_root_resolver=lambda: tmp_path, full_log_dir_resolver=lambda: None)
    admin: Final = _build_client(
        role=LitellmUserRoles.PROXY_ADMIN,
        collector=collector,
        manager_request=old_manager_reject,
    )
    response: Final = admin.post(
        "/account_pool/storage-cleanup",
        json={"target": "runtime_rollouts", "entry_names": ["rel-1"]},
    )
    assert response.status_code == 503
    assert "Manager" in response.json()["detail"]
