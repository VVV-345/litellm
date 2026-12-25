"""验证版本与追踪只读接口的每日缓存、权限范围与上游失败回退行为。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.tracked_projects import (
    DEFAULT_CACHE_TTL_SECONDS,
    TrackedProjectsService,
    _ReleaseObservation,
    create_tracked_projects_router,
)


@dataclass
class _TestState:
    now: float = 1_700_000_000.0
    fail: bool = False
    call_count: int = 0


def _seed_repo(tmp_path: Path) -> None:
    (tmp_path / "deploy").mkdir(parents=True)
    (tmp_path / "deploy" / "VERSION").write_text("v2.2\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.100.0"\n', encoding="utf-8")
    adapter_dir: Final = tmp_path / "account-pool" / "cliproxy-adapter"
    adapter_dir.mkdir(parents=True)
    payload: Final = MappingProxyType(
        {
            "cliproxyapi": MappingProxyType({"commit": "a628a52688b93c182cad12b55381c8869661caab"}),
            "cockpit": MappingProxyType(
                {"commit": "76fbea02ba8ab5a071205a0bfa59ef4db5cc64b4", "license": "CC-BY-NC-SA-4.0"}
            ),
            "official_upstream_observed_head": "bdfbde680ea9ab11d8d8565cf4dc451234caea05",
            "observed_date": "2026-12-20",
            "patch": MappingProxyType(
                {"sha256": "57765a0af5798873cc9dbe95c6e27dc464c6a43991bdb0e5418ae946ff2691db"}
            ),
        }
    )
    (adapter_dir / "sources.json").write_text(
        json.dumps(payload, default=dict),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_caches_upstream_checks_for_one_day_and_compares_versions(tmp_path: Path) -> None:
    _seed_repo(tmp_path)
    state: Final = _TestState()

    async def fake_fetcher(repo: str) -> _ReleaseObservation:
        state.call_count += 1
        if repo == "BerriAI/litellm":
            return _ReleaseObservation(
                tag="v1.115.0",
                url="https://github.com/BerriAI/litellm/releases/tag/v1.115.0",
                check_status="ok",
            )
        if repo == "router-for-me/CLIProxyAPI":
            return _ReleaseObservation(
                tag="v8.1.33",
                url="https://github.com/router-for-me/CLIProxyAPI/releases/tag/v8.1.33",
                check_status="ok",
            )
        if repo == "jlcodes99/cockpit-tools":
            return _ReleaseObservation(tag="v1.6.3", check_status="ok")
        return _ReleaseObservation(tag="v158.0.1-beta.41", check_status="ok")

    service: Final = TrackedProjectsService(
        repo_root=tmp_path,
        fetcher=fake_fetcher,
        clock=lambda: state.now,
    )

    first: Final = await service.get_tracked_projects()
    assert first.cached is False
    assert state.call_count == 4
    by_id: Final = MappingProxyType({item.id: item for item in first.projects})
    assert by_id["litellm"].status == "behind"
    assert by_id["litellm"].latest_version == "v1.115.0"
    assert by_id["cliproxyapi"].status == "update_available"
    assert by_id["cockpit"].status == "reference_only"
    assert by_id["camoufox"].status == "up_to_date"

    state.now += 3600.0
    second: Final = await service.get_tracked_projects()
    assert second.cached is True
    assert state.call_count == 4

    refreshed_manual: Final = await service.get_tracked_projects(refresh=True)
    assert refreshed_manual.refresh_throttled is False
    assert state.call_count == 8

    immediate: Final = await service.get_tracked_projects(refresh=True)
    assert immediate.refresh_throttled is True
    assert state.call_count == 8

    state.now += DEFAULT_CACHE_TTL_SECONDS + 1.0
    auto_refreshed: Final = await service.get_tracked_projects()
    assert auto_refreshed.cached is False
    assert state.call_count == 12


@pytest.mark.asyncio
async def test_failed_check_preserves_last_observation_without_faking_up_to_date(tmp_path: Path) -> None:
    _seed_repo(tmp_path)
    state: Final = _TestState()

    async def fake_fetcher(repo: str) -> _ReleaseObservation:
        if state.fail:
            return _ReleaseObservation(check_status="error", check_error="rate_limited")
        if repo == "router-for-me/CLIProxyAPI":
            return _ReleaseObservation(tag="v8.2.0", check_status="ok")
        return _ReleaseObservation(tag="v1.114.0", check_status="ok")

    service: Final = TrackedProjectsService(repo_root=tmp_path, fetcher=fake_fetcher, clock=lambda: state.now)

    await service.get_tracked_projects()
    state.fail = True
    state.now += DEFAULT_CACHE_TTL_SECONDS + 10.0
    second: Final = await service.get_tracked_projects()
    cpa: Final = next(item for item in second.projects if item.id == "cliproxyapi")
    assert cpa.check_status == "error"
    assert cpa.check_error == "rate_limited"
    assert cpa.latest_version == "v8.2.0"
    assert cpa.status == "update_available"


def test_endpoint_allows_non_admin_authenticated_users(tmp_path: Path) -> None:
    _seed_repo(tmp_path)

    async def fake_fetcher(_repo: str) -> _ReleaseObservation:
        return _ReleaseObservation(check_status="error", check_error="network_error")

    app: Final = FastAPI()
    service: Final = TrackedProjectsService(repo_root=tmp_path, fetcher=fake_fetcher)
    app.include_router(create_tracked_projects_router(service), prefix="/account_pool")
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_role="internal_user", user_id="u1")

    client: Final = TestClient(app)
    response: Final = client.get("/account_pool/tracked-projects")
    assert response.status_code == 200
    body: Final = response.json()
    assert body["product_series"] == "v2.2"
    assert len(body["projects"]) == 4


@pytest.mark.asyncio
async def test_prerelease_comparison_and_manifest_snapshot_caching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from litellm.proxy.management_endpoints import tracked_projects as module

    assert module._compare_status("camoufox", "v158.0.1-beta.41", "v158.0.1") == "update_available"
    assert module._compare_status("camoufox", "v158.0.1-beta.41", "v158.0.1-beta.41") == "up_to_date"

    manifest: Final = MappingProxyType(
        {
            "product_series": "v2.9",
            "litellm_version": "1.105.2",
            "cpa_commit": "1234567890abcdef",
            "camoufox_ver": "v158.0.1-beta.41",
            "frontend_deps": MappingProxyType({"next": "16.5.0"}),
        }
    )
    (tmp_path / "tracked-versions.json").write_text(json.dumps(manifest, default=dict), encoding="utf-8")

    load_calls = 0
    real_load: Final = module._load_snapshot

    def counting_load(root: Path):
        nonlocal load_calls
        load_calls += 1
        return real_load(root)

    monkeypatch.setattr(module, "_load_snapshot", counting_load)

    async def fake_fetcher(_repo: str) -> _ReleaseObservation:
        return _ReleaseObservation(check_status="error", check_error="offline")

    service: Final = TrackedProjectsService(repo_root=tmp_path, fetcher=fake_fetcher)
    first: Final = await service.get_tracked_projects()
    second: Final = await service.get_tracked_projects()
    assert first.product_series == "v2.9"
    assert second.cached is True
    assert load_calls == 1
    assert any(c.id == "fw-next" and c.version == "16.5.0" for c in first.components)
    assert any(p.id == "litellm" and p.current_version == "v1.105.2" for p in first.projects)


def test_semver_prerelease_numeric_sort_build_metadata_and_safe_urls() -> None:
    import litellm.proxy.management_endpoints.tracked_projects as module

    assert module._compare_status("camoufox", "v158.0.1-beta.9", "v158.0.1-beta.41") == "update_available"
    assert module._compare_status("camoufox", "v158.0.1-beta.41", "v158.0.1-beta.9") == "up_to_date"
    assert module._compare_status("camoufox", "v1.0.0+build.123", "v1.0.0") == "up_to_date"
    assert module._safe_http_url("javascript:alert(1)") is None
    assert module._safe_http_url("https://github.com/BerriAI/litellm") == "https://github.com/BerriAI/litellm"
