"""验证 Manager 本地存储空间只读统计接口的令牌校验、符号链接防护与数据库大小汇总。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Final

from account_pool.storage_usage import ManagerStorageCollector, create_storage_router
from fastapi import FastAPI, Header, HTTPException, status
from fastapi.testclient import TestClient


def _build_manager_client(data_dir: Path, db_size: int | None = 2048) -> TestClient:
    app: Final = FastAPI()

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        if authorization != "Bearer secret-token":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid manager token")

    async def get_db_size() -> int | None:
        return db_size

    collector: Final = ManagerStorageCollector(data_dir, database_size_reader=get_db_size)
    app.include_router(create_storage_router(collector, require_token))
    return TestClient(app)


def _item_bytes(payload: Mapping[str, object], label: str) -> int:
    items: Final = payload["items"]
    assert isinstance(items, list)
    return next(item["bytes"] for item in items if item["label"] == label)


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
