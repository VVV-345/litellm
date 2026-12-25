"""本模块提供只读「版本与追踪」接口，面向所有已登录用户展示仓库锁定版本，并按天（24h）白名单查询上游 GitHub 最新正式版。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal, Protocol, TypeAlias
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from litellm.proxy.auth.user_api_key_auth import user_api_key_auth

CheckStatus: TypeAlias = Literal["snapshot", "ok", "error"]
ComparisonStatus: TypeAlias = Literal["up_to_date", "update_available", "behind", "reference_only", "unknown"]
ProjectGroup: TypeAlias = Literal["core", "browser", "infra", "framework"]

DEFAULT_CACHE_TTL_SECONDS: Final = 86_400.0
DEFAULT_REFRESH_COOLDOWN_SECONDS: Final = 60.0
DEFAULT_FETCH_TIMEOUT_SECONDS: Final = 5.0
_DEFAULT_REPO_ROOT: Final = Path(__file__).resolve().parents[3]

_GITHUB_REPOS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "litellm": "BerriAI/litellm",
        "cliproxyapi": "router-for-me/CLIProxyAPI",
        "cockpit": "jlcodes99/cockpit-tools",
        "camoufox": "daijro/camoufox",
    }
)
_EMPTY_MAP: Final[Mapping[str, object]] = MappingProxyType({})
_EMPTY_OBS: Final[Mapping[str, _ReleaseObservation]] = MappingProxyType({})
_SEMVER_RE: Final = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?")


class TrackedProjectItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    group: ProjectGroup
    repository: str | None = None
    current_version: str = Field(min_length=1, max_length=120)
    current_ref: str | None = None
    patch_sha256: str | None = None
    license: str | None = None
    latest_version: str | None = None
    latest_url: str | None = None
    latest_published_at: str | None = None
    observed_date: str | None = None
    check_status: CheckStatus = "snapshot"
    check_error: str | None = None
    status: ComparisonStatus = "unknown"
    note_key: str | None = None


class TrackedComponentItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    group: Literal["infra", "framework"]
    version: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=120)
    note_key: str | None = None


class TrackedProjectsResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    product_series: str
    product_tag: str | None = None
    cache_ttl_seconds: int
    last_checked_at: str | None = None
    next_auto_check_at: str | None = None
    cached: bool = False
    refresh_throttled: bool = False
    projects: tuple[TrackedProjectItem, ...]
    components: tuple[TrackedComponentItem, ...]


class _ReleaseObservation(BaseModel):
    model_config = ConfigDict(frozen=True)

    tag: str | None = None
    url: str | None = None
    published_at: str | None = None
    check_status: CheckStatus
    check_error: str | None = None


class ReleaseFetcher(Protocol):
    def __call__(self, repo: str) -> Awaitable[_ReleaseObservation]: ...


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _read_json(path: Path) -> Mapping[str, object] | None:
    raw: Final = _read_text(path)
    if raw is None:
        return None
    try:
        parsed: Final = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return MappingProxyType(parsed) if isinstance(parsed, dict) else None


def _as_map(value: object) -> Mapping[str, object]:
    return MappingProxyType(value) if isinstance(value, dict) else _EMPTY_MAP


def _as_str(value: object, fallback: str | None = None) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else fallback


def _short_sha(sha: str | None) -> str | None:
    return sha[:10] if sha and len(sha) >= 10 else sha


def _safe_http_url(raw: object) -> str | None:
    value: Final = _as_str(raw)
    if value is None:
        return None
    try:
        parsed: Final = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return value


def _parse_version_tuple(
    raw: str | None,
) -> tuple[int, int, int, int, tuple[tuple[int, int, str], ...]] | None:
    if not raw:
        return None
    match: Final = _SEMVER_RE.search(raw)
    if match is None:
        return None
    major: Final = int(match.group(1))
    minor: Final = int(match.group(2))
    patch: Final = int(match.group(3) or "0")
    prerelease_raw: Final = match.group(4) or ""
    # 按 SemVer 2.0 拆分预发布段，数字标识按数值比较，+build 元数据不参与排序。
    identifiers: Final = tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in prerelease_raw.split(".")
        if part
    )
    return (major, minor, patch, 0 if identifiers else 1, identifiers)


def _compare_status(
    project_id: str,
    current_version: str,
    latest_version: str | None,
) -> ComparisonStatus:
    if not latest_version:
        return "unknown"
    if project_id == "cockpit":
        return "reference_only"
    current_t: Final = _parse_version_tuple(current_version)
    latest_t: Final = _parse_version_tuple(latest_version)
    if current_t is None or latest_t is None:
        return "unknown"
    if latest_t > current_t:
        return "behind" if project_id == "litellm" else "update_available"
    return "up_to_date"


def _iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _load_pyproject_version(repo_root: Path) -> str:
    raw: Final = _read_text(repo_root / "pyproject.toml")
    if raw is None:
        return "1.100.0"
    match: Final = re.search(r'(?m)^version\s*=\s*"([^"]+)"', raw)
    return match.group(1) if match else "1.100.0"


def _load_camoufox_binary_version(repo_root: Path) -> str:
    raw: Final = _read_text(repo_root / "account-pool" / "browser-worker" / "Dockerfile")
    if raw is None:
        return "v158.0.1-beta.41"
    match: Final = re.search(r"/camoufox/releases/download/(v[0-9A-Za-z._-]+)/", raw)
    return match.group(1) if match else "v158.0.1-beta.41"


def _load_lock_package_version(repo_root: Path, package_name: str, fallback: str) -> str:
    raw: Final = _read_text(repo_root / "account-pool" / "browser-worker" / "requirements.lock")
    if raw is None:
        return fallback
    pattern: Final = re.compile(rf"(?m)^{re.escape(package_name)}==([0-9A-Za-z._+-]+)")
    match: Final = pattern.search(raw)
    return match.group(1) if match else fallback


def _load_frontend_deps(
    repo_root: Path,
    manifest_deps: Mapping[str, object] = _EMPTY_MAP,
) -> tuple[TrackedComponentItem, ...]:
    pkg: Final = _read_json(repo_root / "ui" / "litellm-dashboard" / "package.json")
    deps: Final = _as_map(pkg.get("dependencies")) if pkg else manifest_deps
    dev_deps: Final = _as_map(pkg.get("devDependencies")) if pkg else manifest_deps

    def pick(name: str, fallback: str, *, is_dev: bool = False) -> str:
        source_map: Final = dev_deps if is_dev else deps
        return _as_str(source_map.get(name), fallback) or fallback

    return (
        TrackedComponentItem(
            id="fw-next",
            name="Next.js",
            group="framework",
            version=pick("next", "16.4.6"),
            source="ui/litellm-dashboard/package.json",
        ),
        TrackedComponentItem(
            id="fw-react",
            name="React",
            group="framework",
            version=pick("react", "19.2.8"),
            source="ui/litellm-dashboard/package.json",
        ),
        TrackedComponentItem(
            id="fw-base-ui",
            name="@base-ui/react",
            group="framework",
            version=pick("@base-ui/react", "^1.6.0"),
            source="ui/litellm-dashboard/package.json",
        ),
        TrackedComponentItem(
            id="fw-tailwind",
            name="Tailwind CSS",
            group="framework",
            version=pick("tailwindcss", "4.3.2", is_dev=True),
            source="ui/litellm-dashboard/package.json",
        ),
        TrackedComponentItem(
            id="fw-recharts",
            name="Recharts",
            group="framework",
            version=pick("recharts", "3.9.2"),
            source="ui/litellm-dashboard/package.json",
        ),
        TrackedComponentItem(
            id="fw-i18next",
            name="i18next",
            group="framework",
            version=pick("i18next", "^26.3.6"),
            source="ui/litellm-dashboard/package.json",
        ),
        TrackedComponentItem(
            id="fw-dayjs",
            name="dayjs",
            group="framework",
            version=pick("dayjs", "1.11.19"),
            source="ui/litellm-dashboard/package.json",
        ),
    )


def _load_build_manifest(repo_root: Path) -> Mapping[str, object]:
    local_manifest: Final = _read_json(repo_root / "tracked-versions.json")
    if local_manifest is not None:
        return local_manifest
    if not (repo_root / "deploy" / "VERSION").is_file():
        app_manifest: Final = _read_json(Path("/app/tracked-versions.json"))
        if app_manifest is not None:
            return app_manifest
    return _EMPTY_MAP


def _load_snapshot(
    repo_root: Path,
) -> tuple[str, str | None, tuple[TrackedProjectItem, ...], tuple[TrackedComponentItem, ...]]:
    manifest: Final = _load_build_manifest(repo_root)
    product_series: Final = (
        (_read_text(repo_root / "deploy" / "VERSION") or _as_str(manifest.get("product_series")) or "v2.2").strip()
        or "v2.2"
    )
    product_tag: Final = _as_str(os.environ.get("LITELLM_RELEASE_TAG") or os.environ.get("DEPLOY_TAG"))
    sources: Final = _read_json(repo_root / "account-pool" / "cliproxy-adapter" / "sources.json") or _EMPTY_MAP
    cpa: Final = _as_map(sources.get("cliproxyapi"))
    cockpit: Final = _as_map(sources.get("cockpit"))
    patch: Final = _as_map(sources.get("patch"))

    manifest_litellm: Final = _as_str(manifest.get("litellm_version"))
    litellm_version: Final = (
        _load_pyproject_version(repo_root)
        if (repo_root / "pyproject.toml").is_file() or manifest_litellm is None
        else manifest_litellm
    )
    cpa_commit: Final = _as_str(
        cpa.get("commit"),
        _as_str(manifest.get("cpa_commit"), "a628a52688b93c182cad12b55381c8869661caab"),
    )
    cpa_upstream_head: Final = _as_str(
        sources.get("official_upstream_observed_head"),
        _as_str(manifest.get("cpa_upstream_head"), "bdfbde680ea9ab11d8d8565cf4dc451234caea05"),
    )
    cpa_observed_date: Final = _as_str(
        sources.get("observed_date"),
        _as_str(manifest.get("cpa_observed_date"), "2026-12-20"),
    )
    cpa_patch_sha: Final = _as_str(patch.get("sha256"), _as_str(manifest.get("cpa_patch_sha")))
    cockpit_commit: Final = _as_str(
        cockpit.get("commit"),
        _as_str(manifest.get("cockpit_commit"), "76fbea02ba8ab5a071205a0bfa59ef4db5cc64b4"),
    )
    cockpit_license: Final = _as_str(
        cockpit.get("license"),
        _as_str(manifest.get("cockpit_license"), "CC-BY-NC-SA-4.0"),
    )

    camoufox_ver: Final = (
        _load_camoufox_binary_version(repo_root)
        if (repo_root / "account-pool" / "browser-worker" / "Dockerfile").is_file()
        else _as_str(manifest.get("camoufox_ver"), "v158.0.1-beta.41") or "v158.0.1-beta.41"
    )
    lock_exists: Final = (repo_root / "account-pool" / "browser-worker" / "requirements.lock").is_file()
    camoufox_sdk: Final = (
        _load_lock_package_version(repo_root, "camoufox", "0.5.9")
        if lock_exists
        else _as_str(manifest.get("camoufox_sdk"), "0.5.9") or "0.5.9"
    )
    playwright_ver: Final = (
        _load_lock_package_version(repo_root, "playwright", "1.62.0")
        if lock_exists
        else _as_str(manifest.get("playwright_ver"), "1.62.0") or "1.62.0"
    )
    manifest_frontend_deps: Final = _as_map(manifest.get("frontend_deps"))

    projects: Final = (
        TrackedProjectItem(
            id="litellm",
            name="LiteLLM",
            group="core",
            repository="https://github.com/BerriAI/litellm",
            current_version=f"v{litellm_version}",
            current_ref="4ba8517134",
            license="MIT / LGPL-3.0",
            latest_version="v1.114.0",
            latest_url="https://github.com/BerriAI/litellm/releases/tag/v1.114.0",
            observed_date="2026-12-18",
            check_status="snapshot",
            status=_compare_status("litellm", f"v{litellm_version}", "v1.114.0"),
            note_key="litellm",
        ),
        TrackedProjectItem(
            id="cliproxyapi",
            name="CLIProxyAPI",
            group="core",
            repository="https://github.com/router-for-me/CLIProxyAPI",
            current_version="v8.1.32",
            current_ref=_short_sha(cpa_commit),
            patch_sha256=cpa_patch_sha,
            license="MIT",
            latest_version="v8.1.32",
            latest_url="https://github.com/router-for-me/CLIProxyAPI/releases/tag/v8.1.32",
            observed_date=cpa_observed_date,
            check_status="snapshot",
            status=_compare_status("cliproxyapi", "v8.1.32", "v8.1.32"),
            note_key="cliproxyapi",
        ),
        TrackedProjectItem(
            id="cockpit",
            name="Cockpit Tools",
            group="core",
            repository="https://github.com/jlcodes99/cockpit-tools",
            current_version="v1.3.73+",
            current_ref=_short_sha(cockpit_commit),
            license=cockpit_license,
            latest_version="v1.6.2",
            latest_url="https://github.com/jlcodes99/cockpit-tools/releases/tag/v1.6.2",
            observed_date="2026-12-18",
            check_status="snapshot",
            status="reference_only",
            note_key="cockpit",
        ),
        TrackedProjectItem(
            id="camoufox",
            name="Camoufox",
            group="browser",
            repository="https://github.com/daijro/camoufox",
            current_version=camoufox_ver,
            current_ref=f"sdk {camoufox_sdk} · playwright {playwright_ver}",
            license="MPL-2.0",
            latest_version=camoufox_ver,
            latest_url=f"https://github.com/daijro/camoufox/releases/tag/{camoufox_ver}",
            observed_date=cpa_observed_date,
            check_status="snapshot",
            status="up_to_date",
            note_key="camoufox",
        ),
    )

    infra_components: Final = (
        TrackedComponentItem(
            id="infra-postgres",
            name="PostgreSQL",
            group="infra",
            version="postgres:16@sha256:c3107782...",
            source="deploy/docker-compose.yml",
        ),
        TrackedComponentItem(
            id="infra-socket-proxy",
            name="Docker Socket Proxy",
            group="infra",
            version="tecnativa/docker-socket-proxy@sha256:1f5038b5...",
            source="deploy/docker-compose.yml",
        ),
        TrackedComponentItem(
            id="infra-docker-cli",
            name="Docker CLI",
            group="infra",
            version="docker:29-cli@sha256:3f474320...",
            source="account-pool/Dockerfile",
        ),
        TrackedComponentItem(
            id="infra-uv",
            name="uv",
            group="infra",
            version="0.11.7 (LiteLLM) / 0.11.24 (Manager)",
            source="Dockerfile / account-pool/Dockerfile",
            note_key="versionDiff",
        ),
        TrackedComponentItem(
            id="infra-node",
            name="Node.js",
            group="infra",
            version="24.19-alpine3.24 (UI) / 24.15.0-bookworm-slim (Worker)",
            source="Dockerfile / browser-worker/Dockerfile",
            note_key="versionDiff",
        ),
        TrackedComponentItem(
            id="infra-python",
            name="Python",
            group="infra",
            version="3.13.7-slim-bookworm (Manager) / 3.12-slim-bookworm (Worker)",
            source="account-pool/Dockerfile / browser-worker/Dockerfile",
        ),
        TrackedComponentItem(
            id="infra-wolfi",
            name="Wolfi Base",
            group="infra",
            version="cgr.dev/chainguard/wolfi-base@sha256:103eb3f4...",
            source="Dockerfile",
        ),
        TrackedComponentItem(
            id="infra-cpa-base",
            name="CLIProxyAPI Build Base",
            group="infra",
            version=f"golang:1.26-bookworm / debian:bookworm ({_short_sha(cpa_upstream_head)})",
            source=".github/workflows/publish-deployment-images.yml",
            note_key="mutableTag",
        ),
    )

    return product_series, product_tag, projects, (*infra_components, *_load_frontend_deps(repo_root, manifest_frontend_deps))


async def _fetch_github_latest_release(repo: str) -> _ReleaseObservation:
    url: Final = f"https://api.github.com/repos/{repo}/releases/latest"
    headers: Final = MappingProxyType(
        {
            "Accept": "application/vnd.github+json",
            "User-Agent": "litellm-account-pool-tracker/1.0",
        }
    )
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_FETCH_TIMEOUT_SECONDS, follow_redirects=False) as client:
            response: Final = await client.get(url, headers=headers)
    except httpx.TimeoutException:
        return _ReleaseObservation(check_status="error", check_error="timeout")
    except httpx.HTTPError:
        return _ReleaseObservation(check_status="error", check_error="network_error")

    if response.status_code in (403, 429):
        return _ReleaseObservation(check_status="error", check_error="rate_limited")
    if response.is_error:
        return _ReleaseObservation(check_status="error", check_error=f"http_{response.status_code}")

    try:
        payload: Final = response.json()
    except ValueError:
        return _ReleaseObservation(check_status="error", check_error="invalid_response")
    if not isinstance(payload, dict):
        return _ReleaseObservation(check_status="error", check_error="invalid_response")

    tag: Final = _as_str(payload.get("tag_name"))
    if tag is None:
        return _ReleaseObservation(check_status="error", check_error="missing_tag")
    html_url: Final = _safe_http_url(payload.get("html_url"))
    published_at: Final = _as_str(payload.get("published_at"))
    return _ReleaseObservation(
        tag=tag,
        url=html_url,
        published_at=published_at,
        check_status="ok",
    )


def _merge_observation(
    item: TrackedProjectItem,
    obs: _ReleaseObservation | None,
    observed_date: str | None,
) -> TrackedProjectItem:
    if obs is None:
        return item
    latest_version: Final = obs.tag or item.latest_version
    latest_url: Final = _safe_http_url(obs.url) or _safe_http_url(item.latest_url)
    return item.model_copy(
        update={  # mutable-ok: pydantic model_copy expects a plain dict mapping
            "latest_version": latest_version,
            "latest_url": latest_url,
            "latest_published_at": obs.published_at or item.latest_published_at,
            "observed_date": observed_date if obs.check_status == "ok" else item.observed_date,
            "check_status": obs.check_status,
            "check_error": obs.check_error,
            "status": _compare_status(item.id, item.current_version, latest_version),
        }
    )


class TrackedProjectsService:
    def __init__(
        self,
        *,
        repo_root: Path = _DEFAULT_REPO_ROOT,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        refresh_cooldown_seconds: float = DEFAULT_REFRESH_COOLDOWN_SECONDS,
        fetcher: ReleaseFetcher = _fetch_github_latest_release,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._repo_root = repo_root
        self._cache_ttl_seconds = cache_ttl_seconds
        self._refresh_cooldown_seconds = refresh_cooldown_seconds
        self._fetcher = fetcher
        self._clock = clock
        self._lock = asyncio.Lock()
        self._last_checked_epoch: float | None = None
        self._observations: Mapping[str, _ReleaseObservation] = _EMPTY_OBS  # rebind-ok: atomic snapshot swap under lock
        self._snapshot: tuple[str, str | None, tuple[TrackedProjectItem, ...], tuple[TrackedComponentItem, ...]] | None = None  # rebind-ok: lazy cached immutable snapshot

    async def _get_snapshot(
        self,
    ) -> tuple[str, str | None, tuple[TrackedProjectItem, ...], tuple[TrackedComponentItem, ...]]:
        if self._snapshot is not None:
            return self._snapshot
        loaded: Final = await asyncio.to_thread(_load_snapshot, self._repo_root)
        self._snapshot = loaded
        return loaded

    def _build_response(
        self,
        snapshot: tuple[str, str | None, tuple[TrackedProjectItem, ...], tuple[TrackedComponentItem, ...]],
        *,
        cached: bool,
        refresh_throttled: bool,
    ) -> TrackedProjectsResponse:
        series, tag, base_projects, components = snapshot
        checked_at_iso: Final = (
            _iso_from_epoch(self._last_checked_epoch) if self._last_checked_epoch is not None else None
        )
        next_check_iso: Final = (
            _iso_from_epoch(self._last_checked_epoch + self._cache_ttl_seconds)
            if self._last_checked_epoch is not None
            else None
        )
        observed_date: Final = checked_at_iso[:10] if checked_at_iso else None
        merged_projects: Final = tuple(
            _merge_observation(item, self._observations.get(item.id), observed_date)
            for item in base_projects
        )
        return TrackedProjectsResponse(
            product_series=series,
            product_tag=tag,
            cache_ttl_seconds=int(self._cache_ttl_seconds),
            last_checked_at=checked_at_iso,
            next_auto_check_at=next_check_iso,
            cached=cached,
            refresh_throttled=refresh_throttled,
            projects=merged_projects,
            components=components,
        )

    def _cached_or_throttled(
        self,
        snapshot: tuple[str, str | None, tuple[TrackedProjectItem, ...], tuple[TrackedComponentItem, ...]],
        now: float,
        *,
        refresh: bool,
    ) -> TrackedProjectsResponse | None:
        if self._last_checked_epoch is None:
            return None
        age: Final = now - self._last_checked_epoch
        if not refresh and age < self._cache_ttl_seconds:
            return self._build_response(snapshot, cached=True, refresh_throttled=False)
        if refresh and age < self._refresh_cooldown_seconds:
            return self._build_response(snapshot, cached=True, refresh_throttled=True)
        return None

    async def get_tracked_projects(self, *, refresh: bool = False) -> TrackedProjectsResponse:
        snapshot: Final = await self._get_snapshot()
        early: Final = self._cached_or_throttled(snapshot, self._clock(), refresh=refresh)
        if early is not None:
            return early

        async with self._lock:
            now: Final = self._clock()
            locked_early: Final = self._cached_or_throttled(snapshot, now, refresh=refresh)
            if locked_early is not None:
                return locked_early

            keys: Final = tuple(_GITHUB_REPOS.keys())
            results: Final = await asyncio.gather(*(self._fetcher(_GITHUB_REPOS[key]) for key in keys))
            merged: Final = MappingProxyType(
                {  # mutable-ok: wrapped immediately in MappingProxyType for atomic cache swap
                    key: (
                        obs
                        if obs.check_status == "ok"
                        else _ReleaseObservation(
                            tag=prev.tag if prev is not None else None,
                            url=prev.url if prev is not None else None,
                            published_at=prev.published_at if prev is not None else None,
                            check_status="error",
                            check_error=obs.check_error,
                        )
                    )
                    for key, obs in zip(keys, results, strict=True)
                    for prev in (self._observations.get(key),)
                }
            )
            self._observations = merged
            self._last_checked_epoch = now
            return self._build_response(snapshot, cached=False, refresh_throttled=False)


def create_tracked_projects_router(service: TrackedProjectsService | None = None) -> APIRouter:
    router: Final = APIRouter()
    active_service: Final = service or TrackedProjectsService()

    @router.get("/tracked-projects", response_model=TrackedProjectsResponse, dependencies=(Depends(user_api_key_auth),))
    async def get_tracked_projects(refresh: bool = False) -> TrackedProjectsResponse:
        return await active_service.get_tracked_projects(refresh=refresh)

    return router
