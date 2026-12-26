"""本模块提供本项目自身存储空间的只读统计接口，仅限代理管理员访问且通过后台线程与短期缓存避免阻塞主请求。"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Final, Literal, TypeAlias

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth

_DEFAULT_CACHE_TTL_SECONDS: Final = 60.0
_DEFAULT_MAX_SCAN_SECONDS: Final = 4.0
_DEFAULT_MAX_ENTRIES: Final = 150_000
_MAX_ITEMS: Final = 10
_DEFAULT_FULL_LOG_DIR: Final = Path("/var/lib/litellm/full-logs")
_SAFE_ROLLOUT_ENTRY_PATTERN: Final = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

StorageCategory: TypeAlias = Literal["app", "logs", "data", "database"]
StorageSummaryCategory: TypeAlias = Literal["app", "logs", "cards", "data", "database"]
CleanupTarget: TypeAlias = Literal["oauth_browser_temp", "runtime_rollouts"]


class StorageUsageItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str = Field(min_length=1, max_length=120)
    category: StorageCategory
    label: str = Field(min_length=1, max_length=120)
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    share_percent: float = Field(ge=0.0, le=100.0)
    truncated: bool = False


class StorageCardItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    card_id: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=80)
    status: str = Field(min_length=1, max_length=80)
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    share_percent: float = Field(ge=0.0, le=100.0)
    truncated: bool = False


class StorageCleanableItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: CleanupTarget
    bytes: int = Field(ge=0)
    item_count: int = Field(ge=0)
    min_age_hours: int = Field(ge=1)
    truncated: bool = False


class StorageCategorySummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: StorageSummaryCategory
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    share_percent: float = Field(ge=0.0, le=100.0)


class StorageRolloutItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    release_id: str = Field(min_length=1, max_length=128)
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    age_hours: float = Field(ge=0.0)
    active: bool
    cleanable: bool
    truncated: bool = False


class StorageCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    target: CleanupTarget
    entry_names: tuple[str, ...] | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _validate_entry_names(self) -> StorageCleanupRequest:
        if self.entry_names is None:
            return self
        if self.target != "runtime_rollouts":
            raise ValueError("entry_names is only supported for runtime_rollouts")
        if not self.entry_names:
            raise ValueError("entry_names must not be empty")
        for name in self.entry_names:
            if name in (".", "..") or _SAFE_ROLLOUT_ENTRY_PATTERN.fullmatch(name) is None:
                raise ValueError("invalid rollout entry name")
        return self


class StorageCleanupResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    target: CleanupTarget
    removed_count: int = Field(ge=0)
    freed_bytes: int = Field(ge=0)


class StorageDiskSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_bytes: int = Field(ge=0)
    used_bytes: int = Field(ge=0)
    free_bytes: int = Field(ge=0)
    project_share_percent: float = Field(ge=0.0, le=100.0)


class AccountPoolStorageUsage(BaseModel):
    model_config = ConfigDict(frozen=True)

    project_bytes: int = Field(ge=0)
    project_file_count: int = Field(ge=0)
    disk: StorageDiskSummary
    items: tuple[StorageUsageItem, ...] = ()
    cards: tuple[StorageCardItem, ...] = ()
    cleanable: tuple[StorageCleanableItem, ...] = ()
    rollout_items: tuple[StorageRolloutItem, ...] = ()
    categories: tuple[StorageCategorySummary, ...] = ()
    collected_at: str
    cached: bool = False
    truncated: bool = False
    manager_included: bool = False


class _ManagerStorageItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str = Field(min_length=1, max_length=120)
    category: StorageCategory
    label: str = Field(min_length=1, max_length=120)
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    truncated: bool = False


class _ManagerCardStorageItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    card_id: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=80)
    status: str = Field(min_length=1, max_length=80)
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    truncated: bool = False


class _ManagerCleanableItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: CleanupTarget
    bytes: int = Field(ge=0)
    item_count: int = Field(ge=0)
    min_age_hours: int = Field(ge=1)
    truncated: bool = False


class _ManagerRolloutItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    release_id: str = Field(min_length=1, max_length=128)
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    age_hours: float = Field(ge=0.0)
    active: bool
    cleanable: bool
    truncated: bool = False


class _ManagerStoragePayload(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: tuple[_ManagerStorageItem, ...] = ()
    cards: tuple[_ManagerCardStorageItem, ...] = ()
    cleanable: tuple[_ManagerCleanableItem, ...] = ()
    rollout_items: tuple[_ManagerRolloutItem, ...] = ()
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class _RawUsageItem:
    key: str
    category: StorageCategory
    label: str
    bytes: int
    file_count: int
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class _ScanTotals:
    bytes: int
    file_count: int
    entries_seen: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class _LocalScanSnapshot:
    items: tuple[_RawUsageItem, ...]
    total_bytes: int
    total_files: int
    disk_total: int
    disk_used: int
    disk_free: int
    truncated: bool


def _resolve_project_root() -> Path:
    raw: Final = os.getenv("ACCOUNT_POOL_STORAGE_ROOT", "").strip()
    if raw:
        configured: Final = Path(raw).expanduser()
        if configured.is_dir():
            return configured.resolve()
    return Path(__file__).resolve().parents[3]


def _resolve_full_log_dir() -> Path | None:
    raw: Final = os.getenv("ACCOUNT_POOL_FULL_LOG_DIR", "").strip()
    candidate: Final = Path(raw).expanduser() if raw else _DEFAULT_FULL_LOG_DIR
    try:
        return candidate.resolve() if candidate.is_dir() else None
    except OSError:
        return None


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _read_disk_usage(root: Path) -> tuple[int, int, int]:
    try:
        disk: Final = shutil.disk_usage(root)
    except OSError:
        return 0, 0, 0
    return max(0, int(disk.total)), max(0, int(disk.used)), max(0, int(disk.free))


def _as_cached(value: AccountPoolStorageUsage) -> AccountPoolStorageUsage:
    return AccountPoolStorageUsage(
        project_bytes=value.project_bytes,
        project_file_count=value.project_file_count,
        disk=value.disk,
        items=value.items,
        cards=value.cards,
        cleanable=value.cleanable,
        categories=value.categories,
        collected_at=value.collected_at,
        cached=True,
        truncated=value.truncated,
        manager_included=value.manager_included,
    )


def _scan_directory(
    root: Path,
    *,
    deadline: float,
    remaining_entries: int,
    seen_inodes: set[tuple[int, int]],  # mutable-ok: deduplicate hardlinks within a single read-only scan
) -> _ScanTotals:
    total_bytes = 0  # rebind-ok: accumulate scanned file bytes
    file_count = 0  # rebind-ok: accumulate scanned file count
    entries_seen = 0  # rebind-ok: bounded entry counter
    truncated = False  # rebind-ok: stop read-only scan once safety bound is reached
    pending: Final[deque[Path]] = deque((root,))  # mutable-ok: bounded BFS directory traversal queue
    while pending:
        if time.monotonic() >= deadline or entries_seen >= remaining_entries:
            truncated = True  # rebind-ok: stop read-only scan once safety bound is reached
            break
        current: Final = pending.popleft()
        try:
            scanner = os.scandir(current)  # rebind-ok: per-directory scandir iterator
        except OSError:
            continue
        with scanner:
            for entry in scanner:
                entries_seen += 1  # rebind-ok: bounded entry counter
                if entries_seen > remaining_entries or time.monotonic() >= deadline:
                    truncated = True  # rebind-ok: stop read-only scan once safety bound is reached
                    break
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat_result = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat_result.st_nlink > 1 and stat_result.st_ino != 0:
                    inode_key = (stat_result.st_dev, stat_result.st_ino)
                    if inode_key in seen_inodes:
                        continue
                    seen_inodes.add(inode_key)
                total_bytes += max(0, stat_result.st_size)  # rebind-ok: accumulate scanned file bytes
                file_count += 1  # rebind-ok: accumulate scanned file count
    return _ScanTotals(bytes=total_bytes, file_count=file_count, entries_seen=entries_seen, truncated=truncated)


def _scan_project_root(
    root: Path,
    *,
    deadline: float,
    max_entries: int,
    seen_inodes: set[tuple[int, int]],  # mutable-ok: deduplicate hardlinks within a single read-only scan
) -> tuple[tuple[_RawUsageItem, ...], int, int, int, bool]:
    items: Final[deque[_RawUsageItem]] = deque()  # mutable-ok: accumulate bounded top-level usage entries
    root_file_bytes = 0  # rebind-ok: accumulate top-level file bytes
    root_file_count = 0  # rebind-ok: accumulate top-level file count
    total_bytes = 0  # rebind-ok: accumulate project bytes
    total_files = 0  # rebind-ok: accumulate project files
    entries_used = 0  # rebind-ok: bounded entry counter
    truncated = False  # rebind-ok: stop read-only scan once safety bound is reached
    try:
        scanner: Final = os.scandir(root)
    except OSError:
        return (), 0, 0, 0, False
    with scanner:
        top_entries: Final = tuple(scanner)
    for entry in top_entries:
        if time.monotonic() >= deadline or entries_used >= max_entries:
            truncated = True  # rebind-ok: stop read-only scan once safety bound is reached
            break
        entries_used += 1  # rebind-ok: bounded entry counter
        try:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                child_totals = _scan_directory(
                    Path(entry.path),
                    deadline=deadline,
                    remaining_entries=max(1, max_entries - entries_used),
                    seen_inodes=seen_inodes,
                )
                entries_used += child_totals.entries_seen  # rebind-ok: accumulate entry budget used
                total_bytes += child_totals.bytes  # rebind-ok: accumulate project bytes
                total_files += child_totals.file_count  # rebind-ok: accumulate project files
                if child_totals.truncated:
                    truncated = True  # rebind-ok: propagate safety truncation
                if child_totals.bytes > 0 or child_totals.file_count > 0:
                    items.append(
                        _RawUsageItem(
                            key=f"app:{entry.name}",
                            category="app",
                            label=entry.name,
                            bytes=child_totals.bytes,
                            file_count=child_totals.file_count,
                            truncated=child_totals.truncated,
                        )
                    )
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            stat_result = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat_result.st_nlink > 1 and stat_result.st_ino != 0:
            inode_key = (stat_result.st_dev, stat_result.st_ino)
            if inode_key in seen_inodes:
                continue
            seen_inodes.add(inode_key)
        size = max(0, stat_result.st_size)
        root_file_bytes += size  # rebind-ok: accumulate top-level file bytes
        root_file_count += 1  # rebind-ok: accumulate top-level file count
        total_bytes += size  # rebind-ok: accumulate project bytes
        total_files += 1  # rebind-ok: accumulate project files
    if root_file_bytes > 0 or root_file_count > 0:
        items.append(
            _RawUsageItem(
                key="app:root-files",
                category="app",
                label="root-files",
                bytes=root_file_bytes,
                file_count=root_file_count,
            )
        )
    return tuple(items), total_bytes, total_files, entries_used, truncated


def _share_percent(part: int, whole: int) -> float:
    if whole <= 0 or part <= 0:
        return 0.0
    return round(min(100.0, (part * 100.0) / whole), 2)


def _category_summary(
    category: StorageSummaryCategory,
    items: tuple[_RawUsageItem, ...],
    card_keys: frozenset[str],
    project_bytes: int,
) -> StorageCategorySummary | None:
    matched: Final = tuple(item for item in items if ("cards" if item.key in card_keys else item.category) == category)
    total_bytes: Final = sum(item.bytes for item in matched)
    total_files: Final = sum(item.file_count for item in matched)
    if total_bytes == 0 and total_files == 0:
        return None
    return StorageCategorySummary(
        category=category,
        bytes=total_bytes,
        file_count=total_files,
        share_percent=_share_percent(total_bytes, project_bytes),
    )


class ProjectStorageCollector:
    def __init__(
        self,
        *,
        project_root_resolver: Callable[[], Path] = _resolve_project_root,
        full_log_dir_resolver: Callable[[], Path | None] = _resolve_full_log_dir,
        cache_ttl_seconds: float = _DEFAULT_CACHE_TTL_SECONDS,
        max_scan_seconds: float = _DEFAULT_MAX_SCAN_SECONDS,
        max_entries: int = _DEFAULT_MAX_ENTRIES,
    ) -> None:
        self._project_root_resolver: Final = project_root_resolver
        self._full_log_dir_resolver: Final = full_log_dir_resolver
        self._cache_ttl_seconds: Final = max(1.0, cache_ttl_seconds)
        self._max_scan_seconds: Final = max(0.2, max_scan_seconds)
        self._max_entries: Final = max(100, max_entries)
        self._lock: Final = asyncio.Lock()
        self._cached_at: float = 0.0
        self._cached_value: AccountPoolStorageUsage | None = None

    def invalidate(self) -> None:
        self._cached_value = None
        self._cached_at = 0.0

    def _scan_local(self) -> _LocalScanSnapshot:
        root: Final = self._project_root_resolver()
        deadline: Final = time.monotonic() + self._max_scan_seconds
        seen_inodes: Final[set[tuple[int, int]]] = set()  # mutable-ok: single-scan hardlink deduplication
        root_items, total_bytes, total_files, entries_used, root_truncated = _scan_project_root(
            root,
            deadline=deadline,
            max_entries=self._max_entries,
            seen_inodes=seen_inodes,
        )
        items: Final[deque[_RawUsageItem]] = deque(root_items)  # mutable-ok: combine root items with optional log dir
        combined_bytes = total_bytes  # rebind-ok: include external full-log volume
        combined_files = total_files  # rebind-ok: include external full-log files
        truncated = root_truncated  # rebind-ok: propagate truncation
        full_log_dir: Final = self._full_log_dir_resolver()
        if full_log_dir is not None and not _is_within(full_log_dir, root):
            log_totals: Final = _scan_directory(
                full_log_dir,
                deadline=deadline,
                remaining_entries=max(1, self._max_entries - entries_used),
                seen_inodes=seen_inodes,
            )
            combined_bytes += log_totals.bytes  # rebind-ok: include external full-log volume
            combined_files += log_totals.file_count  # rebind-ok: include external full-log files
            if log_totals.truncated:
                truncated = True  # rebind-ok: propagate truncation
            if log_totals.bytes > 0 or log_totals.file_count > 0:
                items.append(
                    _RawUsageItem(
                        key="logs:full-logs",
                        category="logs",
                        label="full-logs",
                        bytes=log_totals.bytes,
                        file_count=log_totals.file_count,
                        truncated=log_totals.truncated,
                    )
                )
        disk_total, disk_used, disk_free = _read_disk_usage(root)
        return _LocalScanSnapshot(
            items=tuple(items),
            total_bytes=combined_bytes,
            total_files=combined_files,
            disk_total=disk_total,
            disk_used=disk_used,
            disk_free=disk_free,
            truncated=truncated,
        )

    async def collect(
        self,
        *,
        refresh: bool = False,
        fetch_manager: Callable[[], Awaitable[_ManagerStoragePayload | None]] | None = None,
    ) -> AccountPoolStorageUsage:
        now: Final = time.monotonic()
        cached: Final = self._cached_value
        if not refresh and cached is not None and (now - self._cached_at) < self._cache_ttl_seconds:
            return _as_cached(cached)
        async with self._lock:
            locked_now: Final = time.monotonic()
            locked_cached: Final = self._cached_value
            if not refresh and locked_cached is not None and (locked_now - self._cached_at) < self._cache_ttl_seconds:
                return _as_cached(locked_cached)
            local_scan: Final = await asyncio.to_thread(self._scan_local)
            manager_payload: Final = await fetch_manager() if fetch_manager is not None else None
            manager_included: Final = manager_payload is not None
            extra_items: Final = (
                tuple(
                    _RawUsageItem(
                        key=item.key,
                        category=item.category,
                        label=item.label,
                        bytes=item.bytes,
                        file_count=item.file_count,
                        truncated=item.truncated,
                    )
                    for item in manager_payload.items
                )
                if manager_payload is not None
                else ()
            )
            all_raw: Final = (*local_scan.items, *extra_items)
            project_bytes: Final = local_scan.total_bytes + sum(item.bytes for item in extra_items)
            project_files: Final = local_scan.total_files + sum(item.file_count for item in extra_items)
            sorted_raw: Final = tuple(sorted(all_raw, key=lambda item: (-item.bytes, item.key)))[:_MAX_ITEMS]
            items: Final = tuple(
                StorageUsageItem(
                    key=item.key,
                    category=item.category,
                    label=item.label,
                    bytes=item.bytes,
                    file_count=item.file_count,
                    share_percent=_share_percent(item.bytes, project_bytes),
                    truncated=item.truncated,
                )
                for item in sorted_raw
            )
            card_keys: Final = frozenset(
                f"data:manager-data/{card.card_id.replace('-', '').lower()}"
                for card in (manager_payload.cards if manager_payload is not None else ())
            )
            ordered_categories: Final[tuple[StorageSummaryCategory, ...]] = (
                "logs",
                "cards",
                "database",
                "data",
                "app",
            )
            categories: Final = tuple(
                summary
                for cat in ordered_categories
                if (
                    summary := _category_summary(cat, all_raw, card_keys, project_bytes)
                )
                is not None
            )
            cards: Final = (
                tuple(
                    StorageCardItem(
                        card_id=card.card_id,
                        name=card.name,
                        provider=card.provider,
                        status=card.status,
                        bytes=card.bytes,
                        file_count=card.file_count,
                        share_percent=_share_percent(card.bytes, project_bytes),
                        truncated=card.truncated,
                    )
                    for card in sorted(manager_payload.cards, key=lambda item: (-item.bytes, item.card_id))
                )
                if manager_payload is not None
                else ()
            )
            cleanable: Final = (
                tuple(
                    StorageCleanableItem(
                        key=item.key,
                        bytes=item.bytes,
                        item_count=item.item_count,
                        min_age_hours=item.min_age_hours,
                        truncated=item.truncated,
                    )
                    for item in manager_payload.cleanable
                )
                if manager_payload is not None
                else ()
            )
            rollout_items: Final = (
                tuple(
                    StorageRolloutItem(
                        release_id=item.release_id,
                        bytes=item.bytes,
                        file_count=item.file_count,
                        age_hours=item.age_hours,
                        active=item.active,
                        cleanable=item.cleanable,
                        truncated=item.truncated,
                    )
                    for item in manager_payload.rollout_items
                )
                if manager_payload is not None
                else ()
            )
            result: Final = AccountPoolStorageUsage(
                project_bytes=project_bytes,
                project_file_count=project_files,
                disk=StorageDiskSummary(
                    total_bytes=local_scan.disk_total,
                    used_bytes=local_scan.disk_used,
                    free_bytes=local_scan.disk_free,
                    project_share_percent=_share_percent(project_bytes, local_scan.disk_total),
                ),
                items=items,
                cards=cards,
                cleanable=cleanable,
                rollout_items=rollout_items,
                categories=categories,
                collected_at=datetime.now(timezone.utc).isoformat(),
                cached=False,
                truncated=local_scan.truncated or (manager_payload.truncated if manager_payload is not None else False),
                manager_included=manager_included,
            )
            self._cached_value = result
            self._cached_at = time.monotonic()
            return result


def create_storage_router(
    require_admin: Callable[[UserAPIKeyAuth], None],
    manager_request: Callable[..., Awaitable[httpx.Response]] | None = None,
    collector: ProjectStorageCollector | None = None,
) -> APIRouter:
    router: Final = APIRouter()
    active_collector: Final = collector or ProjectStorageCollector()

    async def _fetch_manager_storage(refresh: bool) -> _ManagerStoragePayload | None:
        if manager_request is None:
            return None
        path: Final = f"/api/storage-usage?refresh={'true' if refresh else 'false'}"
        try:
            response: Final = await asyncio.wait_for(manager_request("GET", path), timeout=5.0)
        except (HTTPException, httpx.HTTPError, TimeoutError, OSError):
            return None
        if response.is_error:
            return None
        try:
            return _ManagerStoragePayload.model_validate_json(response.content)
        except ValidationError:
            return None

    @router.get("/storage-usage", response_model=AccountPoolStorageUsage)
    async def get_storage_usage(
        user_api_key_dict: Annotated[UserAPIKeyAuth, Depends(user_api_key_auth)],
        refresh: bool = False,
    ) -> AccountPoolStorageUsage:
        require_admin(user_api_key_dict)
        return await active_collector.collect(
            refresh=refresh,
            fetch_manager=lambda: _fetch_manager_storage(refresh),
        )

    @router.post("/storage-cleanup", response_model=StorageCleanupResult)
    async def post_storage_cleanup(
        payload: StorageCleanupRequest,
        user_api_key_dict: Annotated[UserAPIKeyAuth, Depends(user_api_key_auth)],
    ) -> StorageCleanupResult:
        require_admin(user_api_key_dict)
        if manager_request is None:
            raise HTTPException(status_code=503, detail="Manager storage cleanup unavailable")
        try:
            response: Final = await asyncio.wait_for(
                manager_request("POST", "/api/storage-cleanup", payload.model_dump_json(exclude_none=True).encode("utf-8")),
                timeout=30.0,
            )
        except (httpx.HTTPError, TimeoutError, OSError) as error:
            raise HTTPException(status_code=502, detail="Manager storage cleanup failed") from error
        if response.is_error:
            if (
                response.status_code == 422
                and payload.entry_names is not None
                and b"extra_forbidden" in response.content
            ):
                raise HTTPException(
                    status_code=503,
                    detail="Manager 版本较旧，暂不支持逐条清理回滚目录，请先升级 account-pool Manager",
                )
            raise HTTPException(status_code=response.status_code, detail="Manager storage cleanup rejected")
        try:
            result: Final = StorageCleanupResult.model_validate_json(response.content)
        except ValidationError as error:
            raise HTTPException(status_code=502, detail="Invalid storage cleanup response") from error
        active_collector.invalidate()
        return result

    return router
