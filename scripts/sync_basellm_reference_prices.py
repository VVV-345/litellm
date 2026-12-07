"""本脚本把 BaseLLM 的公开价目表整理成号池参考价快照，由前端随版本打包，运行时不联网。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Final, Literal, cast

import httpx
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter, ValidationError

ALL_URL: Final = "https://basellm.github.io/llm-metadata/api/all.json"
MANIFEST_URL: Final = "https://basellm.github.io/llm-metadata/api/manifest.json"
SNAPSHOT_RELPATH: Final = (
    "ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/basellmReferencePrices.json"
)
Currency = Literal["CNY", "USD"]
Fetcher = Callable[[str], bytes]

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


class SyncError(RuntimeError):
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


def _tuple_if_list(value: object) -> object:
    if not isinstance(value, list):
        return value
    return tuple(cast("list[object]", value))


_Tiers = Annotated[tuple[Tier, ...], BeforeValidator(_tuple_if_list)]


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


_FIELDS: Final = TypeAdapter(Mapping[str, object])
_SOURCE_COST: Final = TypeAdapter(SourceCost)
_FIELDS_BY_VENDOR: Final = TypeAdapter(Mapping[str, Mapping[str, object]])
_Previous = Mapping[str, Mapping[str, Mapping[str, Mapping[str, object]]]]
_PREVIOUS_PROVIDERS: Final = TypeAdapter(_Previous)
_JSON_OBJECT: Final = TypeAdapter(Mapping[str, object])


def _fetch(url: str) -> bytes:
    response: Final = httpx.get(url, timeout=30, follow_redirects=False)
    if response.status_code != 200:
        raise SyncError(f"GET {url} returned {response.status_code}")
    return response.content


def _json_object(data: bytes, location: str) -> Mapping[str, object]:
    try:
        return _JSON_OBJECT.validate_json(data)
    except ValidationError as error:
        raise SyncError(f"{location} no longer has the expected structure: {error}") from error


def _fields(value: object, location: str) -> Mapping[str, object]:
    try:
        return _FIELDS.validate_python(value)
    except ValidationError as error:
        raise SyncError(f"{location} no longer has the expected structure: {error}") from error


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
        raise SyncError(f"{ALL_URL} entry {entry} has an unrecognized cost: {error}") from error


def _snapshot_price(cost: SourceCost) -> SnapshotPrice:
    return SnapshotPrice(
        input=cost.input,
        output=cost.output,
        cache_read=cost.cache_read,
        cache_write=cost.cache_write,
        currency="CNY" if cost.currency == "CNY" else "USD",
        tiers=cost.tiers,
    )


def _vendor_prices(root: Mapping[str, object], vendor: str, cny: bool) -> tuple[Vendor, int]:
    try:
        models: Final = _FIELDS_BY_VENDOR.validate_python(_fields(root[vendor], ALL_URL)["models"])
    except (ValidationError, KeyError) as error:
        raise SyncError(f"{ALL_URL} vendor {vendor} has no models mapping: {error}") from error
    costs: Final = tuple(
        (name, _token_cost(model.get("cost"), f"{vendor}/{name}")) for name, model in sorted(models.items())
    )
    prices: Final = {
        name: _snapshot_price(cost) for name, cost in costs if cost is not None and (cost.currency == "CNY") == cny
    }
    if not prices:
        raise SyncError(f"vendor {vendor} kept no token-priced {'CNY' if cny else 'USD'} models from {ALL_URL}")
    return Vendor(models=prices), len(models) - len(prices)


def _generated_at(manifest: object) -> str:
    generated: Final = _fields(manifest, MANIFEST_URL).get("generatedAt")
    if not isinstance(generated, str) or not generated:
        raise SyncError(f"{MANIFEST_URL} has no generatedAt timestamp")
    return generated


def build_snapshot(
    document: object,
    manifest: object,
    source_sha256: str,
) -> tuple[Snapshot, Mapping[str, int]]:
    root: Final = _fields(document, ALL_URL)
    missing: Final = tuple(vendor for vendor in _VENDORS if vendor not in root)
    if missing:
        raise SyncError(f"vendors missing from {ALL_URL}: {', '.join(missing)}")
    vendors: Final = {vendor: _vendor_prices(root, vendor, cny) for vendor, cny in sorted(_VENDOR_SITES)}
    return Snapshot(
        source=ALL_URL,
        license="Apache-2.0",
        source_generated_at=_generated_at(manifest),
        source_sha256=source_sha256,
        catalogs={name: Catalog(provider=vendor, cny=cny) for name, (vendor, cny) in sorted(CATALOGS.items())},
        providers={vendor: prices for vendor, (prices, _) in vendors.items()},
    ), MappingProxyType({vendor: dropped for vendor, (_, dropped) in vendors.items()})


def render(snapshot: Snapshot) -> str:
    return json.dumps(snapshot.model_dump(mode="json"), indent=2, ensure_ascii=False, sort_keys=True) + "\n"


class Arguments(BaseModel):
    model_config = ConfigDict(frozen=True)

    repo_root: Path
    all_json: Path | None = None
    manifest_json: Path | None = None


@dataclass(frozen=True, slots=True)
class VendorChange:
    kept: int
    dropped: int
    added: int
    removed: int
    changed: int


_Models = Mapping[str, Mapping[str, object]]
_NO_VENDOR: Final[Mapping[str, _Models]] = MappingProxyType({"models": MappingProxyType({})})


def describe_change(
    previous: _Previous,
    current: Snapshot,
    dropped: Mapping[str, int],
) -> Mapping[str, VendorChange]:
    return {
        vendor: _vendor_change(
            previous.get(vendor, _NO_VENDOR)["models"],
            {name: price.model_dump(mode="json") for name, price in entry.models.items()},
            dropped[vendor],
        )
        for vendor, entry in sorted(current.providers.items())
    }


def _vendor_change(
    before: Mapping[str, Mapping[str, object]],
    after: Mapping[str, Mapping[str, object]],
    dropped: int,
) -> VendorChange:
    return VendorChange(
        kept=len(after),
        dropped=dropped,
        added=sum(name not in before for name in after),
        removed=sum(name not in after for name in before),
        changed=sum(name in before and before[name] != price for name, price in after.items()),
    )


def render_summary(change: Mapping[str, VendorChange]) -> str:
    return "\n".join(
        f"{vendor}: kept={entry.kept} dropped={entry.dropped} added={entry.added} "
        f"removed={entry.removed} changed={entry.changed}"
        for vendor, entry in sorted(change.items())
    )


def _previous(output: Path) -> _Previous:
    try:
        return _PREVIOUS_PROVIDERS.validate_python(_JSON_OBJECT.validate_json(output.read_bytes())["providers"])
    except (OSError, ValueError, TypeError, KeyError, ValidationError):
        return {}


def main(argv: Sequence[str] | None = None, fetch: Fetcher = _fetch) -> int:
    parser: Final = argparse.ArgumentParser(description="Refresh the BaseLLM reference price snapshot")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--all-json", type=Path, help="recorded all.json to use instead of the download")
    parser.add_argument("--manifest-json", type=Path, help="recorded manifest.json to use instead of the download")
    args: Final = Arguments.model_validate(vars(parser.parse_args(argv)))
    output: Final = args.repo_root / SNAPSHOT_RELPATH

    try:
        document: Final = args.all_json.read_bytes() if args.all_json is not None else fetch(ALL_URL)
        manifest: Final = args.manifest_json.read_bytes() if args.manifest_json is not None else fetch(MANIFEST_URL)
        snapshot, dropped = build_snapshot(
            _json_object(document, ALL_URL),
            _json_object(manifest, MANIFEST_URL),
            hashlib.sha256(document).hexdigest(),
        )
        change: Final = describe_change(_previous(output), snapshot, dropped)
        rendered: Final = render(snapshot).encode("utf-8")
        written: Final = output.exists() and output.read_bytes() == rendered
        if not written:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(rendered)
    except (SyncError, httpx.HTTPError, OSError, ValueError) as error:
        sys.stderr.write(f"SYNC FAILED: {error}\n")
        return 1
    sys.stdout.write(f"{render_summary(change)}\n")
    sys.stdout.write(f"snapshot {'unchanged at' if written else 'written to'} {SNAPSHOT_RELPATH}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
