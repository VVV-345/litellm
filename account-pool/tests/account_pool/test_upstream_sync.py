"""验证上游更新下线后，Manager 不再提供同步入口，保留设置与批量任务。"""

from pathlib import Path
from typing import Final

import pytest
from account_pool.app import create_app
from account_pool.config import Settings
from test_account_pool import _settings


def test_manager_excludes_upstream_sync_routes(tmp_path: Path) -> None:
    paths: Final = create_app(_settings(tmp_path)).openapi()["paths"]
    assert "get" in paths["/api/settings"]
    assert "post" in paths["/api/batches"]
    assert not any(path.startswith("/api/upstream-sync") for path in paths)


def test_manager_ignores_retired_upstream_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACCOUNT_POOL_UPSTREAM_SYNC_CURRENT_TAG", "unused")
    monkeypatch.setenv("ACCOUNT_POOL_LITELLM_UPSTREAM_SYNC_CURRENT_TAG", "unused")
    _settings(tmp_path)
    assert not any("upstream_sync" in field for field in Settings.model_fields)
