"""本模块提供 Manager 侧项目数据目录与 PostgreSQL 数据库占用的只读统计接口。"""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from fastapi import APIRouter, Depends
from psycopg import Error as PsycopgError
from pydantic import BaseModel, ConfigDict, Field

from account_pool.repository import database_connection

_MAX_SCAN_ENTRIES: Final = 50_000
_MAX_SCAN_DEPTH: Final = 12
_MAX_ITEMS: Final = 12


class ManagerStorageItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    category: Literal["data", "database"]
    label: str
    bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    truncated: bool = False


class ManagerStorageUsage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    items: tuple[ManagerStorageItem, ...]
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class _DirTotals:
    bytes: int
    file_count: int
    truncated: bool


def _scan_directory(root: Path, remaining_budget: int) -> tuple[_DirTotals, int]:
    total_bytes = 0  # rebind-ok: accumulate scanned file bytes
    file_count = 0  # rebind-ok: accumulate scanned file count
    truncated = False  # rebind-ok: mark bounded depth or budget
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
                        if entry.is_file(follow_symlinks=False):
                            stat_result: Final = entry.stat(follow_symlinks=False)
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
    return _DirTotals(bytes=total_bytes, file_count=file_count, truncated=truncated), budget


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


class ManagerStorageCollector:
    def __init__(
        self,
        data_root: Path,
        *,
        database_size_reader: Callable[[], Awaitable[int | None]] | None = None,
        cache_ttl_seconds: float = 60.0,
    ) -> None:
        self._data_root: Final = data_root
        self._database_size_reader: Final = database_size_reader
        self._cache_ttl_seconds: Final = max(1.0, cache_ttl_seconds)
        self._lock: Final = asyncio.Lock()
        self._cached_value: ManagerStorageUsage | None = None
        self._cached_at: float = 0.0

    def _scan_data_root(self) -> tuple[tuple[ManagerStorageItem, ...], bool]:
        if not self._data_root.exists() or not self._data_root.is_dir():
            return (), False
        budget = _MAX_SCAN_ENTRIES  # rebind-ok: track remaining entry budget
        items: Final[list[ManagerStorageItem]] = []  # mutable-ok: accumulate bounded top-level directory items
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
                            totals, budget = _scan_directory(  # rebind-ok: update remaining budget
                                Path(entry.path), budget
                            )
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
                    except OSError:
                        continue
        except OSError:
            return (), False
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
        return tuple(items[:_MAX_ITEMS]), truncated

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
            dir_items, truncated = await asyncio.to_thread(self._scan_data_root)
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
            result: Final = ManagerStorageUsage(items=merged, truncated=truncated)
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

    return router
