"""验证 Manager 本地存储空间只读统计接口的令牌校验、符号链接防护与数据库大小汇总。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Final
from uuid import uuid4

from account_pool.domain import EnvironmentRecord, EnvironmentStatus, Provider, ProxyMode, QuotaSnapshot, utc_now
from account_pool.storage_usage import ManagerStorageCollector, create_storage_router
from fastapi import FastAPI, Header, HTTPException, status
from fastapi.testclient import TestClient


def _build_manager_client(
    data_dir: Path,
    db_size: int | None = 2048,
    *,
    environments: Sequence[EnvironmentRecord] = (),
    now_epoch: float = 1_800_000_000.0,
) -> TestClient:
    app: Final = FastAPI()

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        if authorization != "Bearer secret-token":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid manager token")

    async def get_db_size() -> int | None:
        return db_size

    async def list_environments() -> Sequence[EnvironmentRecord]:
        return environments

    collector: Final = ManagerStorageCollector(
        data_dir,
        database_size_reader=get_db_size,
        environment_reader=list_environments,
        wall_clock=lambda: now_epoch,
    )
    app.include_router(create_storage_router(collector, require_token))
    return TestClient(app)


def _item_bytes(payload: Mapping[str, object], label: str) -> int:
    items: Final = payload["items"]
    assert isinstance(items, list)
    return next(item["bytes"] for item in items if item["label"] == label)


def _card_record(name: str) -> EnvironmentRecord:
    now: Final = utc_now()
    return EnvironmentRecord(
        id=uuid4(),
        name=name,
        provider=Provider.OPENAI,
        status=EnvironmentStatus.READY,
        enabled=True,
        manual_cooldown=False,
        concurrency_limit=2,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        proxy_profile_id=None,
        available_models=(),
        enabled_models=(),
        auth_file_name=None,
        auth_index=None,
        quota=QuotaSnapshot(),
        cooldown_until=None,
        oauth_state=None,
        oauth_expires_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


def test_manager_storage_requires_token_and_reports_readonly_breakdown(tmp_path: Path) -> None:
    data_dir: Final = tmp_path / "data"
    workspaces: Final = data_dir / "workspaces"
    workspaces.mkdir(parents=True)
    (workspaces / "card.json").write_bytes(b"x" * 256)
    state_dir: Final = data_dir / "host-state"
    state_dir.mkdir(parents=True)
    (state_dir / "state.json").write_bytes(b"y" * 64)

    client: Final = _build_manager_client(data_dir, db_size=4096)
    unauthorized: Final = client.get("/api/storage-usage")
    assert unauthorized.status_code == 401

    response: Final = client.get("/api/storage-usage", headers=(("Authorization", "Bearer secret-token"),))
    assert response.status_code == 200
    payload: Final = response.json()
    assert _item_bytes(payload, "workspaces") == 256
    assert _item_bytes(payload, "host-state") == 64
    assert _item_bytes(payload, "postgres") == 4096
    assert str(tmp_path) not in response.text


def test_manager_storage_maps_cards_and_cleans_only_expired_temp_dirs(tmp_path: Path) -> None:
    import os

    now_epoch: Final = 1_800_000_000.0
    data_dir: Final = tmp_path / "data"
    card: Final = _card_record("主号 Codex")
    card_dir: Final = data_dir / card.id.hex
    card_dir.mkdir(parents=True)
    card_file: Final = card_dir / "auth.json"
    card_file.write_bytes(b"c" * 128)
    os.utime(card_file, (now_epoch - 90_000, now_epoch - 90_000))
    os.utime(card_dir, (now_epoch - 90_000, now_epoch - 90_000))

    old_browser: Final = data_dir / f"oauth-browser-{'a' * 32}"
    old_browser.mkdir()
    old_browser_file: Final = old_browser / "cache.bin"
    old_browser_file.write_bytes(b"o" * 300)
    os.utime(old_browser_file, (now_epoch - 10_000, now_epoch - 10_000))
    os.utime(old_browser, (now_epoch - 10_000, now_epoch - 10_000))

    fresh_browser: Final = data_dir / f"oauth-browser-{'b' * 32}"
    fresh_browser.mkdir()
    fresh_browser_file: Final = fresh_browser / "active.bin"
    fresh_browser_file.write_bytes(b"f" * 50)
    os.utime(fresh_browser_file, (now_epoch - 60, now_epoch - 60))
    os.utime(fresh_browser, (now_epoch - 60, now_epoch - 60))

    old_rollout: Final = data_dir / "runtime-rollouts" / "rel-old"
    old_rollout.mkdir(parents=True)
    old_rollout_file: Final = old_rollout / "backup.bin"
    old_rollout_file.write_bytes(b"r" * 400)
    os.utime(old_rollout_file, (now_epoch - 100_000, now_epoch - 100_000))
    os.utime(old_rollout, (now_epoch - 100_000, now_epoch - 100_000))

    fresh_rollout: Final = data_dir / "runtime-rollouts" / "rel-fresh"
    fresh_rollout.mkdir(parents=True)
    fresh_rollout_file: Final = fresh_rollout / "backup.bin"
    fresh_rollout_file.write_bytes(b"n" * 70)
    os.utime(fresh_rollout_file, (now_epoch - 600, now_epoch - 600))
    os.utime(fresh_rollout, (now_epoch - 600, now_epoch - 600))

    client: Final = _build_manager_client(data_dir, db_size=0, environments=(card,), now_epoch=now_epoch)
    headers: Final = (("Authorization", "Bearer secret-token"),)

    assert client.post("/api/storage-cleanup", json={"target": "oauth_browser_temp"}).status_code == 401

    usage: Final = client.get("/api/storage-usage", headers=headers).json()
    assert len(usage["cards"]) == 1
    assert usage["cards"][0]["name"] == "主号 Codex"
    assert usage["cards"][0]["bytes"] == 128
    cleanable: Final = {entry["key"]: entry for entry in usage["cleanable"]}
    assert cleanable["oauth_browser_temp"]["bytes"] == 300
    assert cleanable["oauth_browser_temp"]["item_count"] == 1
    assert cleanable["runtime_rollouts"]["bytes"] == 400
    assert cleanable["runtime_rollouts"]["item_count"] == 1

    cleaned_oauth: Final = client.post("/api/storage-cleanup", headers=headers, json={"target": "oauth_browser_temp"})
    assert cleaned_oauth.status_code == 200
    assert cleaned_oauth.json() == {"target": "oauth_browser_temp", "removed_count": 1, "freed_bytes": 300}
    assert not old_browser.exists()
    assert fresh_browser.exists()
    assert card_dir.exists()

    cleaned_rollout: Final = client.post("/api/storage-cleanup", headers=headers, json={"target": "runtime_rollouts"})
    assert cleaned_rollout.status_code == 200
    assert cleaned_rollout.json() == {"target": "runtime_rollouts", "removed_count": 1, "freed_bytes": 400}
    assert not old_rollout.exists()
    assert fresh_rollout.exists()
    assert card_dir.exists()

    after: Final = client.get("/api/storage-usage", headers=headers).json()
    after_cleanable: Final = {entry["key"]: entry for entry in after["cleanable"]}
    assert after_cleanable["oauth_browser_temp"]["item_count"] == 0
    assert after_cleanable["runtime_rollouts"]["item_count"] == 0


def test_storage_cleanup_protects_active_rollouts_and_fails_closed(tmp_path: Path) -> None:
    import os

    now_epoch: Final = 1_800_000_000.0
    data_dir: Final = tmp_path / "manager-data"
    active_dir: Final = data_dir / "runtime-rollouts" / "rel-active"
    active_dir.mkdir(parents=True)
    active_file: Final = active_dir / "backup.bin"
    active_file.write_bytes(b"a" * 500)
    os.utime(active_file, (now_epoch - 100_000, now_epoch - 100_000))
    os.utime(active_dir, (now_epoch - 100_000, now_epoch - 100_000))

    stale_dir: Final = data_dir / "runtime-rollouts" / "rel-stale"
    stale_dir.mkdir(parents=True)
    stale_file: Final = stale_dir / "backup.bin"
    stale_file.write_bytes(b"s" * 200)
    os.utime(stale_file, (now_epoch - 100_000, now_epoch - 100_000))
    os.utime(stale_dir, (now_epoch - 100_000, now_epoch - 100_000))

    headers: Final = (("Authorization", "Bearer secret-token"),)

    async def fail_reader() -> frozenset[str] | None:
        raise RuntimeError("db unavailable")

    fail_app: Final = FastAPI()

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        if authorization != "Bearer secret-token":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid manager token")

    fail_collector: Final = ManagerStorageCollector(
        data_dir,
        active_rollout_release_ids_reader=fail_reader,
        wall_clock=lambda: now_epoch,
    )
    fail_app.include_router(create_storage_router(fail_collector, require_token))
    fail_client: Final = TestClient(fail_app)
    fail_usage: Final = fail_client.get("/api/storage-usage", headers=headers).json()
    fail_cleanable: Final = {entry["key"]: entry for entry in fail_usage["cleanable"]}
    assert fail_cleanable["runtime_rollouts"]["item_count"] == 0
    assert fail_client.post("/api/storage-cleanup", headers=headers, json={"target": "runtime_rollouts"}).json() == {
        "target": "runtime_rollouts",
        "removed_count": 0,
        "freed_bytes": 0,
    }
    assert active_dir.exists()
    assert stale_dir.exists()

    async def active_reader() -> frozenset[str] | None:
        return frozenset(("rel-active",))

    app: Final = FastAPI()
    collector: Final = ManagerStorageCollector(
        data_dir,
        active_rollout_release_ids_reader=active_reader,
        wall_clock=lambda: now_epoch,
    )
    app.include_router(create_storage_router(collector, require_token))
    client: Final = TestClient(app)
    usage: Final = client.get("/api/storage-usage", headers=headers).json()
    cleanable: Final = {entry["key"]: entry for entry in usage["cleanable"]}
    assert cleanable["runtime_rollouts"]["bytes"] == 200
    assert cleanable["runtime_rollouts"]["item_count"] == 1
    assert client.post("/api/storage-cleanup", headers=headers, json={"target": "runtime_rollouts"}).json() == {
        "target": "runtime_rollouts",
        "removed_count": 1,
        "freed_bytes": 200,
    }
    assert active_dir.exists()
    assert not stale_dir.exists()


def test_rollout_items_and_selective_cleanup_respect_active_and_validation(tmp_path: Path) -> None:
    import os

    now_epoch: Final = 1_800_000_000.0
    data_dir: Final = tmp_path / "manager-data"
    active_dir: Final = data_dir / "runtime-rollouts" / "rel-active"
    active_dir.mkdir(parents=True)
    active_file: Final = active_dir / "backup.bin"
    active_file.write_bytes(b"a" * 500)
    os.utime(active_file, (now_epoch - 100_000, now_epoch - 100_000))
    os.utime(active_dir, (now_epoch - 100_000, now_epoch - 100_000))

    expired_dir: Final = data_dir / "runtime-rollouts" / "rel-expired"
    expired_dir.mkdir(parents=True)
    expired_file: Final = expired_dir / "backup.bin"
    expired_file.write_bytes(b"e" * 300)
    os.utime(expired_file, (now_epoch - 100_000, now_epoch - 100_000))
    os.utime(expired_dir, (now_epoch - 100_000, now_epoch - 100_000))

    recent_dir: Final = data_dir / "runtime-rollouts" / "rel-recent"
    recent_dir.mkdir(parents=True)
    recent_file: Final = recent_dir / "backup.bin"
    recent_file.write_bytes(b"r" * 120)
    os.utime(recent_file, (now_epoch - 600, now_epoch - 600))
    os.utime(recent_dir, (now_epoch - 600, now_epoch - 600))

    async def active_reader() -> frozenset[str] | None:
        return frozenset(("rel-active",))

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        if authorization != "Bearer secret-token":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid manager token")

    app: Final = FastAPI()
    collector: Final = ManagerStorageCollector(
        data_dir,
        active_rollout_release_ids_reader=active_reader,
        wall_clock=lambda: now_epoch,
    )
    app.include_router(create_storage_router(collector, require_token))
    client: Final = TestClient(app)
    headers: Final = (("Authorization", "Bearer secret-token"),)

    usage: Final = client.get("/api/storage-usage", headers=headers).json()
    by_id: Final = {item["release_id"]: item for item in usage["rollout_items"]}
    assert by_id["rel-active"]["active"] is True
    assert by_id["rel-active"]["cleanable"] is False
    assert by_id["rel-expired"]["active"] is False
    assert by_id["rel-expired"]["cleanable"] is True
    assert by_id["rel-recent"]["active"] is False
    assert by_id["rel-recent"]["cleanable"] is False

    for bad_payload in (
        {"target": "oauth_browser_temp", "entry_names": ("rel-recent",)},
        {"target": "runtime_rollouts", "entry_names": ()},
        {"target": "runtime_rollouts", "entry_names": ("../escape",)},
        {"target": "runtime_rollouts", "entry_names": ("a/b",)},
        {"target": "runtime_rollouts", "entry_names": ("..",)},
    ):
        assert client.post("/api/storage-cleanup", headers=headers, json=bad_payload).status_code == 422

    # 显式尝试删除活跃目录时应跳过保护。
    protected_res: Final = client.post(
        "/api/storage-cleanup",
        headers=headers,
        json={"target": "runtime_rollouts", "entry_names": ["rel-active"]},
    )
    assert protected_res.status_code == 200
    assert protected_res.json() == {"target": "runtime_rollouts", "removed_count": 0, "freed_bytes": 0}
    assert active_dir.exists()

    # 显式删除非活跃的 24h 内目录允许人工立即清理，不影响其他目录。
    selective_res: Final = client.post(
        "/api/storage-cleanup",
        headers=headers,
        json={"target": "runtime_rollouts", "entry_names": ["rel-recent", "rel-active"]},
    )
    assert selective_res.status_code == 200
    assert selective_res.json() == {"target": "runtime_rollouts", "removed_count": 1, "freed_bytes": 120}
    assert not recent_dir.exists()
    assert expired_dir.exists()
    assert active_dir.exists()


def test_rollout_cleanup_rechecks_active_after_quarantine_and_restores(tmp_path: Path) -> None:
    import os

    now_epoch: Final = 1_800_000_000.0
    data_dir: Final = tmp_path / "manager-data"
    raced_dir: Final = data_dir / "runtime-rollouts" / "rel-raced"
    raced_dir.mkdir(parents=True)
    raced_file: Final = raced_dir / "backup.bin"
    raced_file.write_bytes(b"z" * 256)
    os.utime(raced_file, (now_epoch - 100_000, now_epoch - 100_000))
    os.utime(raced_dir, (now_epoch - 100_000, now_epoch - 100_000))

    calls = 0  # rebind-ok: simulate active rollout starting between initial scan and quarantine recheck

    async def racing_active_reader() -> frozenset[str] | None:
        nonlocal calls
        calls += 1  # rebind-ok: advance simulated DB read count
        return frozenset() if calls == 1 else frozenset(("rel-raced",))

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        if authorization != "Bearer secret-token":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid manager token")

    app: Final = FastAPI()
    collector: Final = ManagerStorageCollector(
        data_dir,
        active_rollout_release_ids_reader=racing_active_reader,
        wall_clock=lambda: now_epoch,
    )
    app.include_router(create_storage_router(collector, require_token))
    client: Final = TestClient(app)
    res: Final = client.post(
        "/api/storage-cleanup",
        headers=(("Authorization", "Bearer secret-token"),),
        json={"target": "runtime_rollouts", "entry_names": ["rel-raced"]},
    )
    assert res.status_code == 200
    assert res.json() == {"target": "runtime_rollouts", "removed_count": 0, "freed_bytes": 0}
    assert calls >= 2
    assert raced_dir.exists()
    assert raced_file.read_bytes() == b"z" * 256
    leftovers: Final = tuple(p.name for p in (data_dir / "runtime-rollouts").iterdir() if p.name.startswith(".cleanup-"))
    assert leftovers == ()


async def test_read_active_rollout_release_ids_fails_closed_on_undefined_table(
    tmp_path: Path, monkeypatch
) -> None:
    import os
    from contextlib import asynccontextmanager

    import account_pool.storage_usage as storage_mod
    from psycopg.errors import UndefinedTable

    class MissingTableConnection:
        async def execute(self, _sql: str):
            raise UndefinedTable("account_pool_runtime_rollouts does not exist")

    @asynccontextmanager
    async def fake_db_conn(_database_url: str):
        yield MissingTableConnection()

    monkeypatch.setattr(storage_mod, "database_connection", fake_db_conn)
    assert await storage_mod.read_active_rollout_release_ids("postgresql://unused") is None

    now_epoch: Final = 1_800_000_000.0
    data_dir: Final = tmp_path / "manager-data"
    stale_dir: Final = data_dir / "runtime-rollouts" / "rel-old"
    stale_dir.mkdir(parents=True)
    stale_file: Final = stale_dir / "backup.bin"
    stale_file.write_bytes(b"s" * 200)
    os.utime(stale_file, (now_epoch - 100_000, now_epoch - 100_000))
    os.utime(stale_dir, (now_epoch - 100_000, now_epoch - 100_000))

    collector: Final = ManagerStorageCollector(
        data_dir,
        active_rollout_release_ids_reader=lambda: storage_mod.read_active_rollout_release_ids("postgresql://unused"),
        wall_clock=lambda: now_epoch,
    )
    cleaned: Final = await collector.cleanup("runtime_rollouts", ("rel-old",))
    assert cleaned.removed_count == 0
    assert cleaned.freed_bytes == 0
    assert stale_dir.exists()
