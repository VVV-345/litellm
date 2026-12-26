"""本模块提供 Manager 侧项目数据目录、卡片占用与 PostgreSQL 数据库占用的统计及安全清理接口。"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends
from psycopg import Error as PsycopgError
from psycopg.errors import UndefinedTable
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from account_pool.domain import EnvironmentRecord
from account_pool.repository import database_connection

_MAX_SCAN_ENTRIES: Final = 50_000
_MAX_SCAN_DEPTH: Final = 12
_MAX_ITEMS: Final = 12
_MAX_CARDS: Final = 100
_OAUTH_BROWSER_DIR_PATTERN: Final = re.compile(r"^oauth-browser-[0-9a-f]{32}$")
_SAFE_ROLLOUT_ENTRY_PATTERN: Final = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_QUARANTINE_PREFIX: Final = ".cleanup-"
_OAUTH_BROWSER_MIN_AGE_SECONDS: Final = 2 * 3600
_RUNTIME_ROLLOUTS_MIN_AGE_SECONDS: Final = 24 * 3600

CleanupTarget = Literal["oauth_browser_temp", "runtime_rollouts"]


class ManagerStorageItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    category: Literal["data", "database"]
    label: str
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    truncated: bool = False


class ManagerCardStorageItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    card_id: str
    name: str
    provider: str
    status: str
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    truncated: bool = False


class ManagerCleanableItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: CleanupTarget
    bytes: int = Field(ge=0)
    item_count: int = Field(ge=0)
    min_age_hours: int = Field(ge=1)
    truncated: bool = False


class ManagerRolloutItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    release_id: str
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    age_hours: float = Field(ge=0.0)
    active: bool
    cleanable: bool
    truncated: bool = False


class ManagerStorageUsage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    items: tuple[ManagerStorageItem, ...]
    cards: tuple[ManagerCardStorageItem, ...] = ()
    cleanable: tuple[ManagerCleanableItem, ...] = ()
    rollout_items: tuple[ManagerRolloutItem, ...] = ()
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
    model_config = ConfigDict(extra="forbid", frozen=True)

    target: CleanupTarget
    removed_count: int = Field(ge=0)
    freed_bytes: int = Field(ge=0)


@dataclass(frozen=True, slots=True)
class _DirTotals:
    bytes: int
    file_count: int
    truncated: bool
    latest_mtime: float = 0.0


def _scan_directory(root: Path, remaining_budget: int) -> tuple[_DirTotals, int]:
    total_bytes = 0  # rebind-ok: accumulate scanned file bytes
    file_count = 0  # rebind-ok: accumulate scanned file count
    truncated = False  # rebind-ok: mark bounded depth or budget
    latest_mtime = 0.0  # rebind-ok: track newest entry mtime for cleanup age guard
    try:
        latest_mtime = max(latest_mtime, root.lstat().st_mtime)  # rebind-ok: include root mtime
    except OSError:
        pass
    budget = remaining_budget  # rebind-ok: track remaining entry budget
    queue: Final[deque[tuple[Path, int]]] = deque(((root, 0),))  # mutable-ok: bounded BFS directory traversal queue
    while queue:
        current, depth = queue.popleft()
        if depth > _MAX_SCAN_DEPTH:
            truncated = True  # rebind-ok: mark bounded depth
            continue
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if budget <= 0:
                        truncated = True  # rebind-ok: mark entry budget reached
                        break
                    budget -= 1  # rebind-ok: consume scan budget
                    try:
                        if entry.is_symlink():
                            continue
                        stat_result: Final = entry.stat(follow_symlinks=False)
                        latest_mtime = max(latest_mtime, stat_result.st_mtime)  # rebind-ok: keep newest mtime
                        if entry.is_file(follow_symlinks=False):
                            total_bytes += max(0, stat_result.st_size)  # rebind-ok: accumulate bytes
                            file_count += 1  # rebind-ok: accumulate files
                        elif entry.is_dir(follow_symlinks=False):
                            queue.append((Path(entry.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
        if budget <= 0:
            break
    return (
        _DirTotals(bytes=total_bytes, file_count=file_count, truncated=truncated, latest_mtime=latest_mtime),
        budget,
    )


def _is_strict_child(child: Path, parent: Path) -> bool:
    try:
        resolved_parent: Final = parent.resolve()
        resolved_child: Final = child.resolve()
        return resolved_child != resolved_parent and resolved_child.is_relative_to(resolved_parent)
    except OSError:
        return False


async def read_postgres_database_bytes(database_url: str) -> int | None:
    try:
        async with database_connection(database_url) as connection:
            cursor: Final = await connection.execute("SELECT pg_database_size(current_database()) AS size_bytes")
            row: Final = await cursor.fetchone()
            if row is None:
                return None
            raw: Final = row.get("size_bytes")
            return int(raw) if isinstance(raw, int) and raw >= 0 else None
    except (OSError, PsycopgError, RuntimeError, ValueError):
        return None


async def read_active_rollout_release_ids(database_url: str) -> frozenset[str] | None:
    try:
        async with database_connection(database_url) as connection:
            cursor: Final = await connection.execute(
                "SELECT DISTINCT payload->>'release_id' AS release_id "
                "FROM account_pool_runtime_rollouts WHERE phase <> 'verified'"
            )
            rows: Final = await cursor.fetchall()
    except UndefinedTable:
        # 旧库未建 rollout 状态表时 fail-closed，避免误删可能仍需恢复的历史回滚目录。
        return None
    except (OSError, PsycopgError, RuntimeError, ValueError):
        return None
    return frozenset(
        raw.strip() for row in rows if isinstance(raw := row.get("release_id"), str) and raw.strip()
    )


def _read_local_active_rollout_marker(data_root: Path) -> frozenset[str] | None:
    # 跨容器部署时 release-worker 将标记写入其独立卷，权威门禁依赖 PostgreSQL 状态表；此处仅作同目录部署兜底。
    marker: Final = data_root / "card-rollout-active.json"
    if not marker.exists():
        return frozenset()
    try:
        payload: Final = TypeAdapter(dict[str, object]).validate_json(marker.read_bytes())
    except (OSError, ValueError):
        return None
    raw_release: Final = payload.get("release_id")
    if isinstance(raw_release, str) and raw_release.strip():
        return frozenset((raw_release.strip(),))
    return None


class ManagerStorageCollector:
    def __init__(
        self,
        data_root: Path,
        *,
        database_size_reader: Callable[[], Awaitable[int | None]] | None = None,
        environment_reader: Callable[[], Awaitable[Sequence[EnvironmentRecord]]] | None = None,
        active_rollout_release_ids_reader: Callable[[], Awaitable[frozenset[str] | None]] | None = None,
        cache_ttl_seconds: float = 60.0,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._data_root: Final = data_root
        self._database_size_reader: Final = database_size_reader
        self._environment_reader: Final = environment_reader
        self._active_rollout_release_ids_reader: Final = active_rollout_release_ids_reader
        self._cache_ttl_seconds: Final = max(1.0, cache_ttl_seconds)
        self._wall_clock: Final = wall_clock
        self._lock: Final = asyncio.Lock()
        self._cached_value: ManagerStorageUsage | None = None
        self._cached_at: float = 0.0

    def invalidate(self) -> None:
        self._cached_value = None
        self._cached_at = 0.0

    def _scan_rollout_cleanable(
        self,
        rollouts_dir: Path,
        now_epoch: float,
        remaining_budget: int,
        active_release_ids: frozenset[str] | None,
    ) -> tuple[ManagerCleanableItem, tuple[ManagerRolloutItem, ...], int]:
        if not rollouts_dir.exists() or not rollouts_dir.is_dir():
            return (
                ManagerCleanableItem(
                    key="runtime_rollouts",
                    bytes=0,
                    item_count=0,
                    min_age_hours=_RUNTIME_ROLLOUTS_MIN_AGE_SECONDS // 3600,
                ),
                (),
                remaining_budget,
            )
        budget = remaining_budget  # rebind-ok: share scan entry budget across rollout subdirs
        clean_bytes = 0  # rebind-ok: accumulate eligible rollout bytes
        clean_count = 0  # rebind-ok: accumulate eligible rollout dir count
        truncated = False  # rebind-ok: propagate truncation
        rollout_items: Final[list[ManagerRolloutItem]] = []  # mutable-ok: accumulate per-rollout directory metrics
        try:
            with os.scandir(rollouts_dir) as entries:
                for entry in entries:
                    if budget <= 0:
                        truncated = True  # rebind-ok: mark entry budget reached
                        break
                    budget -= 1  # rebind-ok: consume scan budget
                    try:
                        if entry.name.startswith(_QUARANTINE_PREFIX):
                            continue
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                        totals, budget = _scan_directory(Path(entry.path), budget)  # rebind-ok: update budget
                        truncated = truncated or totals.truncated  # rebind-ok: propagate truncation
                        is_active = active_release_ids is None or entry.name in active_release_ids
                        age_seconds = max(0.0, now_epoch - totals.latest_mtime)
                        age_hours = round(age_seconds / 3600.0, 2)
                        # 仅将超过 24 小时未变动的非活跃回滚目录视作可安全批量清理，避免误删进行中的升级备份。
                        is_cleanable = (
                            not is_active
                            and not totals.truncated
                            and age_seconds >= _RUNTIME_ROLLOUTS_MIN_AGE_SECONDS
                        )
                        if is_cleanable:
                            clean_bytes += totals.bytes  # rebind-ok: accumulate bytes
                            clean_count += 1  # rebind-ok: accumulate dir count
                        rollout_items.append(
                            ManagerRolloutItem(
                                release_id=entry.name,
                                bytes=totals.bytes,
                                file_count=totals.file_count,
                                age_hours=age_hours,
                                active=is_active,
                                cleanable=is_cleanable,
                                truncated=totals.truncated,
                            )
                        )
                    except OSError:
                        continue
        except OSError:
            truncated = True  # rebind-ok: mark unreadable directory
        rollout_items.sort(key=lambda item: (-item.bytes, item.release_id))
        return (
            ManagerCleanableItem(
                key="runtime_rollouts",
                bytes=clean_bytes,
                item_count=clean_count,
                min_age_hours=_RUNTIME_ROLLOUTS_MIN_AGE_SECONDS // 3600,
                truncated=truncated,
            ),
            tuple(rollout_items[:_MAX_CARDS]),
            budget,
        )

    def _scan_data_root(
        self,
        env_by_hex: dict[str, EnvironmentRecord],
        active_release_ids: frozenset[str] | None,
    ) -> tuple[
        tuple[ManagerStorageItem, ...],
        tuple[ManagerCardStorageItem, ...],
        tuple[ManagerCleanableItem, ...],
        tuple[ManagerRolloutItem, ...],
        bool,
    ]:
        if not self._data_root.exists() or not self._data_root.is_dir():
            return (), (), (), (), False
        now_epoch: Final = self._wall_clock()
        budget = _MAX_SCAN_ENTRIES  # rebind-ok: track remaining entry budget
        items: Final[list[ManagerStorageItem]] = []  # mutable-ok: accumulate bounded top-level directory items
        cards: Final[list[ManagerCardStorageItem]] = []  # mutable-ok: accumulate per-card usage rows
        oauth_bytes = 0  # rebind-ok: accumulate eligible oauth browser temp bytes
        oauth_count = 0  # rebind-ok: accumulate eligible oauth browser temp count
        oauth_truncated = False  # rebind-ok: track oauth temp scan truncation
        rollout_cleanable: ManagerCleanableItem | None = None  # rebind-ok: capture runtime-rollouts scan result
        rollout_items: tuple[ManagerRolloutItem, ...] = ()  # rebind-ok: capture per-rollout entries
        root_bytes = 0  # rebind-ok: accumulate root files
        root_files = 0  # rebind-ok: accumulate root file count
        truncated = False  # rebind-ok: propagate scan truncation
        try:
            with os.scandir(self._data_root) as entries:
                for entry in entries:
                    if budget <= 0:
                        truncated = True  # rebind-ok: mark entry budget reached
                        break
                    budget -= 1  # rebind-ok: consume scan budget
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_file(follow_symlinks=False):
                            stat_result: Final = entry.stat(follow_symlinks=False)
                            root_bytes += max(0, stat_result.st_size)  # rebind-ok: accumulate root files
                            root_files += 1  # rebind-ok: accumulate root file count
                        elif entry.is_dir(follow_symlinks=False):
                            child_path: Final = Path(entry.path)
                            totals, budget = _scan_directory(child_path, budget)  # rebind-ok: update budget
                            truncated = truncated or totals.truncated  # rebind-ok: propagate truncation
                            items.append(
                                ManagerStorageItem(
                                    key=f"data:manager-data/{entry.name}",
                                    category="data",
                                    label=entry.name,
                                    bytes=totals.bytes,
                                    file_count=totals.file_count,
                                    truncated=totals.truncated,
                                )
                            )
                            record = env_by_hex.get(entry.name)
                            if record is not None:
                                cards.append(
                                    ManagerCardStorageItem(
                                        card_id=str(record.id),
                                        name=record.name,
                                        provider=str(record.provider),
                                        status=str(record.status),
                                        bytes=totals.bytes,
                                        file_count=totals.file_count,
                                        truncated=totals.truncated,
                                    )
                                )
                            elif _OAUTH_BROWSER_DIR_PATTERN.fullmatch(entry.name):
                                if totals.truncated:
                                    oauth_truncated = True  # rebind-ok: propagate truncation
                                elif (now_epoch - totals.latest_mtime) >= _OAUTH_BROWSER_MIN_AGE_SECONDS:
                                    oauth_bytes += totals.bytes  # rebind-ok: accumulate bytes
                                    oauth_count += 1  # rebind-ok: accumulate dirs
                            elif entry.name == "runtime-rollouts":
                                rollout_cleanable, rollout_items, budget = self._scan_rollout_cleanable(  # rebind-ok: update budget
                                    child_path,
                                    now_epoch,
                                    budget,
                                    active_release_ids,
                                )
                    except OSError:
                        continue
        except OSError:
            return (), (), (), (), False
        if root_bytes > 0 or root_files > 0:
            items.append(
                ManagerStorageItem(
                    key="data:manager-data/files",
                    category="data",
                    label="manager-data",
                    bytes=root_bytes,
                    file_count=root_files,
                    truncated=False,
                )
            )
        items.sort(key=lambda item: (-item.bytes, item.key))
        cards.sort(key=lambda item: (-item.bytes, item.card_id))
        cleanable: Final = (
            ManagerCleanableItem(
                key="oauth_browser_temp",
                bytes=oauth_bytes,
                item_count=oauth_count,
                min_age_hours=_OAUTH_BROWSER_MIN_AGE_SECONDS // 3600,
                truncated=oauth_truncated,
            ),
            rollout_cleanable
            or ManagerCleanableItem(
                key="runtime_rollouts",
                bytes=0,
                item_count=0,
                min_age_hours=_RUNTIME_ROLLOUTS_MIN_AGE_SECONDS // 3600,
            ),
        )
        return tuple(items[:_MAX_ITEMS]), tuple(cards[:_MAX_CARDS]), cleanable, rollout_items, truncated

    def _cleanup_sync(
        self,
        target: CleanupTarget,
        active_release_ids: frozenset[str] | None = frozenset(),
        entry_names: tuple[str, ...] | None = None,
    ) -> StorageCleanupResult:
        if not self._data_root.exists() or not self._data_root.is_dir():
            return StorageCleanupResult(target=target, removed_count=0, freed_bytes=0)
        if target == "runtime_rollouts" and active_release_ids is None:
            return StorageCleanupResult(target=target, removed_count=0, freed_bytes=0)
        now_epoch: Final = self._wall_clock()
        base_dir: Final = self._data_root if target == "oauth_browser_temp" else (self._data_root / "runtime-rollouts")
        min_age: Final = (
            _OAUTH_BROWSER_MIN_AGE_SECONDS if target == "oauth_browser_temp" else _RUNTIME_ROLLOUTS_MIN_AGE_SECONDS
        )
        requested_names: Final[frozenset[str] | None] = (
            frozenset(entry_names) if target == "runtime_rollouts" and entry_names is not None else None
        )
        if not base_dir.exists() or not base_dir.is_dir():
            return StorageCleanupResult(target=target, removed_count=0, freed_bytes=0)
        if target == "runtime_rollouts" and not _is_strict_child(base_dir, self._data_root):
            return StorageCleanupResult(target=target, removed_count=0, freed_bytes=0)
        removed_count = 0  # rebind-ok: count removed directories
        freed_bytes = 0  # rebind-ok: sum freed bytes
        try:
            with os.scandir(base_dir) as entries:
                candidates: Final = tuple(entries)
        except OSError:
            return StorageCleanupResult(target=target, removed_count=0, freed_bytes=0)
        for entry in candidates:
            if target == "oauth_browser_temp" and _OAUTH_BROWSER_DIR_PATTERN.fullmatch(entry.name) is None:
                continue
            if requested_names is not None and entry.name not in requested_names:
                continue
            if target == "runtime_rollouts" and active_release_ids is not None and entry.name in active_release_ids:
                continue
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                child_path = Path(entry.path)
                if not _is_strict_child(child_path, base_dir):
                    continue
                totals, _ = _scan_directory(child_path, _MAX_SCAN_ENTRIES)
                if totals.truncated:
                    continue
                # 显式勾选的非活跃回滚目录允许人工立即删除，批量清理仍严格要求超过最小年龄。
                if requested_names is None and (now_epoch - totals.latest_mtime) < min_age:
                    continue
                shutil.rmtree(child_path)
                removed_count += 1  # rebind-ok: count removed directories
                freed_bytes += totals.bytes  # rebind-ok: sum freed bytes
            except OSError:
                continue
        return StorageCleanupResult(target=target, removed_count=removed_count, freed_bytes=freed_bytes)

    async def _read_active_rollout_release_ids(self) -> frozenset[str] | None:
        local_ids: Final = await asyncio.to_thread(_read_local_active_rollout_marker, self._data_root)
        if local_ids is None:
            return None
        if self._active_rollout_release_ids_reader is None:
            return local_ids
        try:
            remote_ids: Final = await self._active_rollout_release_ids_reader()
        except Exception:
            return None
        if remote_ids is None:
            return None
        return local_ids | remote_ids

    def _collect_rollout_candidates(
        self,
        active_release_ids: frozenset[str],
        entry_names: tuple[str, ...] | None,
    ) -> tuple[tuple[str, int], ...]:
        base_dir: Final = self._data_root / "runtime-rollouts"
        if not base_dir.exists() or not base_dir.is_dir() or not _is_strict_child(base_dir, self._data_root):
            return ()
        now_epoch: Final = self._wall_clock()
        requested_names: Final[frozenset[str] | None] = frozenset(entry_names) if entry_names is not None else None
        selected: Final[list[tuple[str, int]]] = []  # mutable-ok: accumulate verified cleanup candidates
        try:
            with os.scandir(base_dir) as entries:
                candidates: Final = tuple(entries)
        except OSError:
            return ()
        for entry in candidates:
            if entry.name.startswith(_QUARANTINE_PREFIX):
                continue
            if requested_names is not None and entry.name not in requested_names:
                continue
            if entry.name in active_release_ids:
                continue
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                child_path = Path(entry.path)
                if not _is_strict_child(child_path, base_dir):
                    continue
                totals, _ = _scan_directory(child_path, _MAX_SCAN_ENTRIES)
                if totals.truncated:
                    continue
                if requested_names is None and (now_epoch - totals.latest_mtime) < _RUNTIME_ROLLOUTS_MIN_AGE_SECONDS:
                    continue
                selected.append((entry.name, totals.bytes))
            except OSError:
                continue
        return tuple(selected)

    def _quarantine_rollout_dir(self, entry_name: str) -> Path | None:
        base_dir: Final = self._data_root / "runtime-rollouts"
        child_path: Final = base_dir / entry_name
        try:
            if child_path.is_symlink() or not child_path.is_dir() or not _is_strict_child(child_path, base_dir):
                return None
            quarantine_path: Final = base_dir / f"{_QUARANTINE_PREFIX}{uuid4().hex}-{entry_name}"
            os.rename(child_path, quarantine_path)
            return quarantine_path
        except OSError:
            return None

    def _restore_rollout_dir(self, quarantine_path: Path, entry_name: str) -> None:
        base_dir: Final = self._data_root / "runtime-rollouts"
        original_path: Final = base_dir / entry_name
        try:
            if quarantine_path.exists() and not original_path.exists() and _is_strict_child(quarantine_path, base_dir):
                os.rename(quarantine_path, original_path)
        except OSError:
            pass

    def _delete_quarantined_dir(self, quarantine_path: Path) -> bool:
        base_dir: Final = self._data_root / "runtime-rollouts"
        try:
            if not quarantine_path.exists() or not _is_strict_child(quarantine_path, base_dir):
                return False
            shutil.rmtree(quarantine_path)
            return True
        except OSError:
            return False

    async def cleanup(
        self,
        target: CleanupTarget,
        entry_names: tuple[str, ...] | None = None,
    ) -> StorageCleanupResult:
        async with self._lock:
            if target != "runtime_rollouts":
                result: Final = await asyncio.to_thread(self._cleanup_sync, target, frozenset(), None)
                self.invalidate()
                return result
            active_release_ids: Final = await self._read_active_rollout_release_ids()
            if active_release_ids is None:
                self.invalidate()
                return StorageCleanupResult(target=target, removed_count=0, freed_bytes=0)
            candidates: Final = await asyncio.to_thread(
                self._collect_rollout_candidates, active_release_ids, entry_names
            )
            removed_count = 0  # rebind-ok: count verified removed rollout directories
            freed_bytes = 0  # rebind-ok: sum bytes of verified removed rollout directories
            for entry_name, entry_bytes in candidates:
                quarantine_path = await asyncio.to_thread(self._quarantine_rollout_dir, entry_name)
                if quarantine_path is None:
                    continue
                # 原子隔离后再次复核数据库 checkpoint 与本地标记，防止并发启动的 rollout 被误删。
                recheck_active = await self._read_active_rollout_release_ids()
                if recheck_active is None or entry_name in recheck_active:
                    await asyncio.to_thread(self._restore_rollout_dir, quarantine_path, entry_name)
                    continue
                if await asyncio.to_thread(self._delete_quarantined_dir, quarantine_path):
                    removed_count += 1  # rebind-ok: count removed directory
                    freed_bytes += entry_bytes  # rebind-ok: sum freed bytes
            self.invalidate()
            return StorageCleanupResult(target=target, removed_count=removed_count, freed_bytes=freed_bytes)

    async def _read_environments_by_hex(self) -> dict[str, EnvironmentRecord]:
        if self._environment_reader is None:
            return {}
        try:
            records: Final = await self._environment_reader()
            return {record.id.hex: record for record in records}
        except Exception:
            return {}

    async def collect(self, *, refresh: bool = False) -> ManagerStorageUsage:
        now: Final = time.monotonic()
        cached: Final = self._cached_value
        if not refresh and cached is not None and (now - self._cached_at) < self._cache_ttl_seconds:
            return cached
        async with self._lock:
            locked_now: Final = time.monotonic()
            locked_cached: Final = self._cached_value
            if not refresh and locked_cached is not None and (locked_now - self._cached_at) < self._cache_ttl_seconds:
                return locked_cached
            env_by_hex: Final = await self._read_environments_by_hex()
            active_release_ids: Final = await self._read_active_rollout_release_ids()
            dir_items, cards, cleanable, rollout_items, truncated = await asyncio.to_thread(
                self._scan_data_root, env_by_hex, active_release_ids
            )
            db_bytes: Final = (
                await self._database_size_reader() if self._database_size_reader is not None else None
            )
            extra: Final = (
                (
                    ManagerStorageItem(
                        key="database:postgres",
                        category="database",
                        label="postgres",
                        bytes=db_bytes,
                        file_count=0,
                        truncated=False,
                    ),
                )
                if db_bytes is not None and db_bytes >= 0
                else ()
            )
            merged: Final = tuple(sorted((*dir_items, *extra), key=lambda item: (-item.bytes, item.key)))[:_MAX_ITEMS]
            result: Final = ManagerStorageUsage(
                items=merged,
                cards=cards,
                cleanable=cleanable,
                rollout_items=rollout_items,
                truncated=truncated,
            )
            self._cached_value = result
            self._cached_at = time.monotonic()
            return result


def create_storage_router(
    collector: ManagerStorageCollector,
    require_manager: Callable[..., None],
) -> APIRouter:
    router: Final = APIRouter(dependencies=(Depends(require_manager),))

    @router.get("/api/storage-usage", response_model=ManagerStorageUsage)
    async def get_storage_usage(refresh: bool = False) -> ManagerStorageUsage:
        return await collector.collect(refresh=refresh)

    @router.post("/api/storage-cleanup", response_model=StorageCleanupResult)
    async def post_storage_cleanup(payload: StorageCleanupRequest) -> StorageCleanupResult:
        return await collector.cleanup(payload.target, payload.entry_names)

    return router
