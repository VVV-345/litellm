"""每日定时从 BaseLLM 拉取最新公开参考价快照并原子缓存到本地文件。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Final, Literal

import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter, ValidationError

from account_pool.domain import utc_now

ALL_URL: Final = "https://basellm.github.io/llm-metadata/api/all.json"
MANIFEST_URL: Final = "https://basellm.github.io/llm-metadata/api/manifest.json"
Currency = Literal["CNY", "USD"]
AsyncFetcher = Callable[[str], Awaitable[bytes]]

_LOGGER: Final = logging.getLogger(__name__)
_DEFAULT_INTERVAL_SECONDS: Final = 86400.0
_DEFAULT_RETRY_SECONDS: Final = 3600.0
_MAX_MANIFEST_BYTES: Final = 1024 * 1024
_MAX_ALL_BYTES: Final = 16 * 1024 * 1024

# 目录代号 -> (BaseLLM 厂商, 是否国内站)。国内站只收带人民币标记的条目，其余是折算值或国际站价。
CATALOGS: Final[Mapping[str, tuple[str, bool]]] = MappingProxyType(
    {
        "bigmodel.cn": ("zhipuai", True),
        "zai": ("zai", False),
        "moonshot": ("moonshotai", False),
        "moonshot_cn": ("moonshotai-cn", True),
        "minimax_cn": ("minimax-cn", True),
        "volcengine": ("volcengine", True),
        "deepseek": ("deepseek", False),
    }
)
_VENDOR_SITES: Final = frozenset(CATALOGS.values())
_VENDORS: Final = tuple(sorted({vendor for vendor, _ in _VENDOR_SITES}))


class ReferencePriceError(RuntimeError):
    pass


class ContextTier(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    size: int = Field(gt=0)
    type: Literal["context"]


class Tier(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    input: float = Field(ge=0, allow_inf_nan=False)
    output: float = Field(ge=0, allow_inf_nan=False)
    cache_read: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cache_write: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    tier: ContextTier


_Tiers = Annotated[tuple[Tier, ...], BeforeValidator(lambda value: tuple(value) if isinstance(value, list) else value)]


class SourceCost(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="ignore")

    input: float = Field(ge=0, allow_inf_nan=False)
    output: float = Field(ge=0, allow_inf_nan=False)
    cache_read: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cache_write: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    currency: Currency | None = None
    tiers: _Tiers = ()


class SnapshotPrice(BaseModel):
    model_config = ConfigDict(frozen=True)

    input: float
    output: float
    cache_read: float | None
    cache_write: float | None
    currency: Currency
    tiers: tuple[Tier, ...]


class Vendor(BaseModel):
    model_config = ConfigDict(frozen=True)

    models: Mapping[str, SnapshotPrice]


class Catalog(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    cny: bool


class Snapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: str
    license: str
    source_generated_at: str
    source_sha256: str
    catalogs: Mapping[str, Catalog]
    providers: Mapping[str, Vendor]


class ReferencePricesView(BaseModel):
    model_config = ConfigDict(frozen=True)

    snapshot: Snapshot | None = None
    fetched_at: datetime | None = None
    last_error: str | None = None


_FIELDS: Final = TypeAdapter(Mapping[str, object])
_SOURCE_COST: Final = TypeAdapter(SourceCost)
_FIELDS_BY_VENDOR: Final = TypeAdapter(Mapping[str, Mapping[str, object]])


def _fields(value: object, location: str) -> Mapping[str, object]:
    try:
        return _FIELDS.validate_python(value)
    except ValidationError as error:
        raise ReferencePriceError(f"{location} no longer has the expected structure: {error}") from error


def _token_cost(cost: object, entry: str) -> SourceCost | None:
    try:
        fields: Final = _FIELDS.validate_python(cost)
    except ValidationError:
        return None
    if "input" not in fields and "output" not in fields:
        return None
    try:
        return _SOURCE_COST.validate_python(fields)
    except ValidationError as error:
        raise ReferencePriceError(f"{ALL_URL} entry {entry} has an unrecognized cost: {error}") from error


def _vendor_prices(root: Mapping[str, object], vendor: str, cny: bool) -> Vendor:
    try:
        models: Final = _FIELDS_BY_VENDOR.validate_python(_fields(root[vendor], ALL_URL)["models"])
    except (ValidationError, KeyError) as error:
        raise ReferencePriceError(f"{ALL_URL} vendor {vendor} has no models mapping: {error}") from error
    costs: Final = tuple(
        (name, _token_cost(model.get("cost"), f"{vendor}/{name}")) for name, model in sorted(models.items())
    )
    prices: Final = {
        name: SnapshotPrice(
            **cost.model_dump(exclude={"currency"}),
            currency="CNY" if cost.currency == "CNY" else "USD",
        )
        for name, cost in costs
        if cost is not None and (cost.currency == "CNY") == cny
    }
    if not prices:
        raise ReferencePriceError(f"vendor {vendor} kept no token-priced {'CNY' if cny else 'USD'} models from {ALL_URL}")
    return Vendor(models=prices)


def _generated_at(manifest: object) -> str:
    generated: Final = _fields(manifest, MANIFEST_URL).get("generatedAt")
    if not isinstance(generated, str) or not generated:
        raise ReferencePriceError(f"{MANIFEST_URL} has no generatedAt timestamp")
    return generated


def build_snapshot(document: object, manifest: object, source_sha256: str) -> Snapshot:
    root: Final = _fields(document, ALL_URL)
    missing: Final = tuple(vendor for vendor in _VENDORS if vendor not in root)
    if missing:
        raise ReferencePriceError(f"vendors missing from {ALL_URL}: {', '.join(missing)}")
    return Snapshot(
        source=ALL_URL,
        license="Apache-2.0",
        source_generated_at=_generated_at(manifest),
        source_sha256=source_sha256,
        catalogs={name: Catalog(provider=vendor, cny=cny) for name, (vendor, cny) in sorted(CATALOGS.items())},
        providers={
            vendor: _vendor_prices(root, vendor, cny) for vendor, cny in sorted(_VENDOR_SITES)
        },
    )


async def _default_fetch(url: str) -> bytes:
    max_bytes: Final = _MAX_MANIFEST_BYTES if url == MANIFEST_URL else _MAX_ALL_BYTES
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False, trust_env=False) as client:
        response: Final = await client.get(url)
        if response.status_code != 200:
            raise ReferencePriceError(f"GET {url} returned {response.status_code}")
        if len(response.content) > max_bytes:
            raise ReferencePriceError(f"GET {url} exceeded {max_bytes} bytes")
        return response.content


class BaseLLMReferencePriceStore:
    def __init__(
        self,
        cache_path: Path,
        *,
        fetch: AsyncFetcher | None = None,
        interval_seconds: float = _DEFAULT_INTERVAL_SECONDS,
        retry_seconds: float = _DEFAULT_RETRY_SECONDS,
    ) -> None:
        self._cache_path: Final = cache_path
        self._fetch: Final = fetch or _default_fetch
        self._interval_seconds: Final = max(60.0, interval_seconds)
        self._retry_seconds: Final = max(10.0, retry_seconds)
        self._lock: Final = asyncio.Lock()
        self._view: ReferencePricesView = self._load_cached()

    def view(self) -> ReferencePricesView:
        return self._view

    def _load_cached(self) -> ReferencePricesView:
        try:
            if not self._cache_path.is_file():
                return ReferencePricesView()
            return ReferencePricesView.model_validate_json(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _LOGGER.warning("Failed to load cached BaseLLM reference prices; ignoring cache")
            return ReferencePricesView()

    def _save_cached(self, value: ReferencePricesView) -> None:
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path: Final = self._cache_path.with_name(f".{self._cache_path.name}.{os.getpid()}.tmp")
            temp_path.write_text(value.model_dump_json() + "\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(temp_path, 0o600)
            os.replace(temp_path, self._cache_path)
        except OSError as error:
            _LOGGER.warning("Failed to persist BaseLLM reference prices: %s", error.__class__.__name__)

    async def refresh_once(self, *, force: bool = False) -> ReferencePricesView:
        async with self._lock:
            try:
                manifest_raw: Final = await self._fetch(MANIFEST_URL)
                manifest_doc: Final[object] = json.loads(manifest_raw)
                generated_at: Final = _generated_at(manifest_doc)
                existing: Final = self._view.snapshot
                now: Final = utc_now()
                if not force and existing is not None and existing.source_generated_at == generated_at:
                    unchanged: Final = self._view.model_copy(
                        update=MappingProxyType({"fetched_at": now, "last_error": None})
                    )
                    self._view = unchanged
                    self._save_cached(unchanged)
                    return unchanged
                all_raw: Final = await self._fetch(ALL_URL)
                all_doc: Final[object] = json.loads(all_raw)
                snapshot: Final = build_snapshot(all_doc, manifest_doc, hashlib.sha256(all_raw).hexdigest())
                updated: Final = ReferencePricesView(snapshot=snapshot, fetched_at=now, last_error=None)
                self._view = updated
                self._save_cached(updated)
                return updated
            except Exception as error:
                _LOGGER.warning("BaseLLM reference price refresh failed: %s", error.__class__.__name__)
                failed: Final = self._view.model_copy(
                    update=MappingProxyType({"last_error": error.__class__.__name__})
                )
                self._view = failed
                self._save_cached(failed)
                return failed

    def _initial_due(self) -> bool:
        if self._view.snapshot is None or self._view.fetched_at is None:
            return True
        return (utc_now() - self._view.fetched_at).total_seconds() >= self._interval_seconds

    async def run_until_cancelled(self, stopped: asyncio.Event) -> None:
        if self._initial_due():
            await self.refresh_once()
        while not stopped.is_set():
            wait_seconds = self._retry_seconds if self._view.last_error else self._interval_seconds
            try:
                await asyncio.wait_for(stopped.wait(), timeout=wait_seconds)
                return
            except TimeoutError:
                await self.refresh_once()
            except asyncio.CancelledError:
                return


def create_reference_prices_router(
    store: BaseLLMReferencePriceStore,
    require_manager: Callable[..., object],
) -> APIRouter:
    router: Final = APIRouter()

    @router.get("/api/reference-prices", dependencies=[Depends(require_manager)])
    async def get_reference_prices() -> ReferencePricesView:
        return store.view()

    @router.post("/api/reference-prices/refresh", dependencies=[Depends(require_manager)])
    async def refresh_reference_prices() -> ReferencePricesView:
        return await store.refresh_once(force=True)

    return router
