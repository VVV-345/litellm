"""本模块实现 OpenAI 兼容直连渠道，负责凭据探活、模型发现和脱敏网关投影。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from types import MappingProxyType
from typing import Final
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from account_pool.channels.cliproxyapi.client import AuthorizationStart
from account_pool.channels.cliproxyapi.suppliers.base import SupplierDefinition, parse_empty_quota
from account_pool.credential_ownership import CredentialConflict, CredentialOwnership, credential_identity
from account_pool.domain import (
    AuthorizationFlow,
    EnvironmentConfiguration,
    EnvironmentRecord,
    EnvironmentStatus,
    GatewayCredential,
    GatewayEnvironment,
    OAuthCallback,
    OpenAICompatibleCredential,
    PublishedModelPrice,
    QuotaSnapshot,
    SupplierKind,
    configured_proxy_url,
    utc_now,
)
from account_pool.policies import PolicyRepository
from account_pool.provider_families import (
    GLM_CODING_PLAN_QUOTA_URLS,
    OPENCODE_GO_BASES,
    OPENCODE_GO_CATALOG_BASE,
    OPENCODE_GO_QUOTA_URL,
    catalog_providers,
    provider_family_kind,
)
from account_pool.providers.usage.glm import parse_glm_coding_quota
from account_pool.providers.usage.opencode import OPENCODE_GO_PLAN, parse_opencode_go_quota
from account_pool.shared.secrets import EnvironmentSecretDeriver, StateCipher

_GATEWAY_USER_AGENT: Final = "LiteLLM-Account-Pool"
_PUBLISHED_PRICE_CATALOGS: Final = frozenset(("opencode", "opencode_go"))


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str
    cost: JsonValue | None = None

    def published_price(self) -> PublishedModelPrice | None:
        if self.cost is None:
            return None
        try:
            return _PUBLISHED_PRICE.validate_python({
                "model": self.id,
                "input": _nested(self.cost, "text", "input", "price"),
                "output": _nested(self.cost, "output", "price"),
                "cache_read": _nested(self.cost, "text", "input", "cache", "read"),
                "cache_write": _nested(self.cost, "text", "input", "cache", "write"),
            }, strict=True)
        except ValidationError:
            # 上游报价结构不合预期时只放弃这个型号的参考价，不影响模型发现和路由。
            return None


class _ModelList(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    data: tuple[_Model, ...]


class ModelListDiscoveryError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class _ModelCatalog:
    models: tuple[str, ...]
    prices: tuple[PublishedModelPrice, ...]


_PUBLISHED_PRICE: Final = TypeAdapter(PublishedModelPrice)


def _nested(value: JsonValue, *path: str) -> JsonValue | None:
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def _model_list_error(error: httpx.HTTPError | TimeoutError | ValueError) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return f"model_list_http_{error.response.status_code}"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "model_list_timeout"
    if isinstance(error, httpx.HTTPError):
        return "model_list_network"
    return "model_list_format"


_SUPPLIER: Final = SupplierDefinition(
    kind=SupplierKind.OPENAI_COMPATIBLE,
    authorization_flow=AuthorizationFlow.BROWSER_OAUTH,
    authorization_path="",
    callback_provider_key="",
    auth_file_provider_key="",
    excluded_models_key="",
    callback_port=None,
    callback_path=None,
    quota_parser=parse_empty_quota,
)
_HEADERS: Final = TypeAdapter(tuple[tuple[str, str], ...])
_MAX_MODEL_LIST_BYTES: Final = 2 * 1024 * 1024
_MODEL_LIST_TIMEOUT_SECONDS: Final = 20
_MAX_DISPLAY_QUOTA_BYTES: Final = 64 * 1024
_MAX_PREVIEW_MODELS: Final = 500
_AZURE_WIRE_SERVER: Final = ipaddress.ip_address("168.63.129.16")
HostResolver = Callable[[str, int], Awaitable[Sequence[str]]]


def _published_prices(
    record: EnvironmentRecord, catalogs: tuple[_ModelCatalog, ...],
) -> tuple[PublishedModelPrice, ...]:
    if not _PUBLISHED_PRICE_CATALOGS & frozenset(catalog_providers(record)):
        # 报价只属于 OpenCode 卡，接口改成其他上游后清空。
        return ()
    if not catalogs:
        # 模型列表请求失败时沿用上一次的报价。
        return record.published_prices
    return tuple(dict.fromkeys(price for catalog in catalogs for price in catalog.prices))


async def _resolve_host(hostname: str, port: int) -> tuple[str, ...]:
    addresses: Final = await asyncio.get_running_loop().getaddrinfo(
        hostname,
        port,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )
    return tuple(dict.fromkeys(str(item[4][0]) for item in addresses))


def _validated_address(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        address: Final = ipaddress.ip_address(value)
    except ValueError as error:
        raise ValueError("OpenAI-compatible destination resolved to an invalid address") from error
    effective: Final = address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) else None
    checked: Final = effective or address
    if not checked.is_global or checked.is_multicast or checked == _AZURE_WIRE_SERVER:
        raise ValueError("OpenAI-compatible destination resolved to a blocked address")
    return address


async def _pin_destination(
    base_url: str, resolver: HostResolver, *, pin_https: bool
) -> tuple[str, str | None, str | None]:
    parsed: Final = urlsplit(base_url)
    hostname: Final = parsed.hostname
    if hostname is None or parsed.scheme not in {"http", "https"}:
        raise ValueError("OpenAI-compatible destination has no hostname")
    default_port: Final = 443 if parsed.scheme == "https" else 80
    port: Final = parsed.port or default_port
    try:
        addresses: Final = await resolver(hostname, port)
    except OSError as error:
        raise ValueError("OpenAI-compatible destination cannot be resolved") from error
    if not addresses:
        raise ValueError("OpenAI-compatible destination cannot be resolved")
    validated: Final = tuple(_validated_address(value) for value in addresses)
    if parsed.scheme == "https" and not pin_https:
        return base_url, None, None
    selected: Final = validated[0]
    ip_host: Final = f"[{selected.compressed}]" if isinstance(selected, ipaddress.IPv6Address) else selected.compressed
    netloc: Final = ip_host if parsed.port is None else f"{ip_host}:{parsed.port}"
    original_host: Final = f"[{hostname}]" if ":" in hostname else hostname
    host_header: Final = (
        original_host if parsed.port is None or parsed.port == default_port else f"{original_host}:{parsed.port}"
    )
    sni_hostname: Final = hostname if parsed.scheme == "https" else None
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, "")), host_header, sni_hostname


async def _validate_destination(base_url: str, resolver: HostResolver) -> tuple[str, str | None]:
    destination, host_header, _ = await _pin_destination(base_url, resolver, pin_https=False)
    return destination, host_header


resolve_host: Final[HostResolver] = _resolve_host
validate_destination: Final[Callable[[str, HostResolver], Awaitable[tuple[str, str | None]]]] = _validate_destination


class OpenAICompatibleChannel:
    def __init__(
        self,
        secrets: EnvironmentSecretDeriver,
        client: httpx.AsyncClient | None = None,
        resolver: HostResolver = _resolve_host,
        ownership: CredentialOwnership | None = None,
        policies: PolicyRepository | None = None,
    ) -> None:
        self._cipher: Final = StateCipher(secrets)
        self._secrets: Final = secrets
        self._ownership: Final = ownership
        self._policies: Final = policies
        self._client: Final = client or httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False)
        self._owns_client: Final = client is None
        self._resolver: Final = resolver

    async def _stable_client_identity(self, record: EnvironmentRecord) -> bool:
        if self._policies is None:
            return False
        view: Final = await self._policies.get(record.id)
        identity: Final = view.policy.compatible_identity
        return identity is not None and identity.stable_client_identity

    def supplier(self, kind: SupplierKind) -> SupplierDefinition:
        if kind is not SupplierKind.OPENAI_COMPATIBLE:
            raise KeyError(kind.value)
        return _SUPPLIER

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def provision(self, record: EnvironmentRecord) -> None:
        return None

    async def ensure_control_plane_connections(self, environment_id: UUID) -> None:
        return None

    async def set_running(self, record: EnvironmentRecord, running: bool) -> None:
        return None

    async def remove(self, record: EnvironmentRecord) -> None:
        return None

    async def remove_compose(self, record: EnvironmentRecord) -> None:
        return None

    async def remove_directory(self, environment_id: UUID) -> None:
        return None

    def environment_dir(self, environment_id: UUID) -> Path:
        raise RuntimeError("OpenAI-compatible cards do not have a local runtime directory")

    async def start_authorization(self, record: EnvironmentRecord) -> AuthorizationStart:
        raise RuntimeError("OpenAI-compatible cards use API keys instead of OAuth")

    async def authorization_status(self, record: EnvironmentRecord, state: str) -> str:
        raise RuntimeError("OpenAI-compatible cards use API keys instead of OAuth")

    async def submit_callback(self, record: EnvironmentRecord, callback: OAuthCallback) -> None:
        raise RuntimeError("OpenAI-compatible cards do not accept OAuth callbacks")

    async def read_account(self, record: EnvironmentRecord, *, refresh_quota: bool = False) -> EnvironmentRecord:
        configuration: Final = self._configuration(record)
        if len(configuration.credentials) != 1:
            raise CredentialConflict("一张卡片只能使用一个 API Key，请先删除多余凭证")
        recovery_models: tuple[str, ...] | None = None
        recovering: Final = (
            record.automatic_cooldown or record.cooldown_until is not None or record.status is EnvironmentStatus.COOLING_DOWN
        )
        if recovering:
            fresh: tuple[str, ...] = ()
            can_probe = record.enabled and not record.manual_cooldown
            if can_probe and (record.cooldown_until is None or record.cooldown_until <= utc_now()):
                try:
                    fresh = await self.discover_model_catalog(record)
                except (ModelListDiscoveryError, ValueError):
                    pass
            manual = tuple(f"{configuration.prefix or ''}{name}" for name in configuration.custom_models)
            recovery_models = tuple(dict.fromkeys((*manual, *fresh) if fresh else (*record.available_models, *manual)))
            # 只有本次上游确认可用才解除冷却，保留旧目录仅用于展示。
            record = record.model_copy(update={
                "available_models": recovery_models,
                "status": EnvironmentStatus.DISABLED if not record.enabled else (
                    EnvironmentStatus.READY if fresh else EnvironmentStatus.COOLING_DOWN
                ),
                **({"automatic_cooldown": False, "cooldown_until": None} if fresh else {}),
            })
        if refresh_quota:
            display_quota: Final = await self._read_display_quota(record)
            if display_quota is not None:
                previous: Final = record.display_quota
                if (
                    display_quota.refresh_status in ("failed", "unsupported")
                    and previous is not None and previous.windows
                ):
                    cached: Final = previous.model_copy(update={
                        "source": "stored_cache", "refresh_status": display_quota.refresh_status,
                        "refresh_attempted_at": display_quota.refresh_attempted_at,
                        "refresh_error": display_quota.refresh_error,
                    })
                    return record.model_copy(update={"display_quota": cached})
                now: Final = utc_now()
                incoming_names: Final = frozenset(window.name for window in display_quota.windows)
                missing: Final = tuple(
                    window for window in (() if previous is None else previous.windows)
                    if window.name not in incoming_names
                    and (window.resets_at is None or window.resets_at > now)
                )
                if missing and previous is not None:
                    # 缺失窗口未重置前沿用旧观测，避免部分响应误解除耗尽限制。
                    merged: Final = display_quota.model_copy(update={
                        "windows": tuple(sorted(
                            (*display_quota.windows, *missing), key=lambda window: window.window_minutes,
                        )),
                        "observed_at": previous.observed_at, "source": "stored_cache", "refresh_status": "partial",
                    })
                    return record.model_copy(update={"display_quota": merged})
                return record.model_copy(update={"display_quota": display_quota})
        identity: Final = credential_identity(
            json.dumps(
                {"api_key": self._cipher.open(record.id, configuration.credentials[0].api_key_ciphertext)}
            ).encode(),
            record.supplier.value,
            self._secrets,
        )
        if self._ownership is not None:
            await self._ownership.claim(record.id, identity.fingerprints)
        catalog: Final = None if recovery_models is not None else await self._discover_models(record)
        models: Final = catalog.models if catalog is not None else recovery_models or ()
        if not models and recovering:
            return record
        if not models:
            raise RuntimeError("OpenAI-compatible upstream did not report any models")
        enabled: Final = (
            tuple(model for model in record.enabled_models if model in models)
            if record.enabled_models or record.auth_file_name is not None else models
        )
        status: Final = (
            EnvironmentStatus.DISABLED
            if not record.enabled
            else EnvironmentStatus.COOLING_DOWN
            if record.manual_cooldown or (recovering and record.status is EnvironmentStatus.COOLING_DOWN)
            else EnvironmentStatus.READY
        )
        return record.model_copy(
            update={
                "auth_file_name": "encrypted-api-keys",
                "auth_index": "openai-compatible",
                "credential_fingerprints": identity.fingerprints,
                "credential_account_id": configuration.base_url,
                "available_models": models,
                "enabled_models": enabled,
                "published_prices": catalog.prices if catalog is not None else record.published_prices,
                "quota": QuotaSnapshot(observed_at=utc_now()),
                "status": status,
                "last_error": None,
            }
        )

    async def _read_display_quota(self, record: EnvironmentRecord) -> QuotaSnapshot | None:
        family: Final = provider_family_kind(record)
        if family not in ("glm", "opencode"):
            return None
        configuration: Final = self._configuration(record)
        base: Final = str(configuration.base_url).rstrip("/")
        opencode: Final = family == "opencode"
        endpoint: Final = OPENCODE_GO_QUOTA_URL if opencode else GLM_CODING_PLAN_QUOTA_URLS.get(base)
        if endpoint is None:
            return QuotaSnapshot(
                refresh_status="unsupported",
                refresh_error="此 GLM 卡片不是 Coding Plan 接入，未查询套餐额度" if family == "glm" else None,
            )
        observed_at: Final = utc_now()
        plan: Final = OPENCODE_GO_PLAN if base in OPENCODE_GO_BASES else None
        failure: Final = f"{OPENCODE_GO_PLAN if opencode else 'GLM'} 套餐额度未获取"
        try:
            credential: Final = configuration.credentials[0]
            async with asyncio.timeout(10), AsyncExitStack() as stack:
                proxy: Final = credential.proxy_url or configured_proxy_url(record) or None
                destination, host_header, sni_hostname = await _pin_destination(
                    endpoint, self._resolver, pin_https=proxy is None
                )
                use_ephemeral: Final = proxy is not None or (sni_hostname is not None and self._owns_client)
                client: Final = (
                    await stack.enter_async_context(
                        httpx.AsyncClient(proxy=proxy, timeout=10, trust_env=False, follow_redirects=False)
                    )
                    if use_ephemeral
                    else self._client
                )
                key: Final = self._cipher.open(record.id, credential.api_key_ciphertext)
                stable_identity: Final = await self._stable_client_identity(record)
                # 额度请求只带同卡密钥，不复用可自定义的推理请求头，也不跟随重定向。
                # HTTPS 直连固定 IP 时禁用连接复用，防止共享 IP 的不同域名复用旧 SNI TLS 连接。
                async with client.stream(
                    "GET",
                    destination,
                    headers={
                        **({"Host": host_header} if host_header is not None else {}),
                        "Authorization": f"Bearer {key}" if opencode else key,
                        **({"User-Agent": _GATEWAY_USER_AGENT} if stable_identity else {}),
                        **({"Connection": "close"} if sni_hostname is not None else {}),
                    },
                    extensions={"sni_hostname": sni_hostname} if sni_hostname is not None else {},
                    follow_redirects=False,
                ) as response:
                    response.raise_for_status()
                    body: Final = BytesIO()
                    async for chunk in response.aiter_bytes():
                        if body.tell() + len(chunk) > _MAX_DISPLAY_QUOTA_BYTES:
                            raise ValueError("plan quota response too large")
                        body.write(chunk)
                parse: Final = parse_opencode_go_quota if opencode else parse_glm_coding_quota
                parsed: Final = parse(body.getvalue().decode("utf-8"), observed_at)
                if parsed is not None:
                    return parsed
        except httpx.HTTPStatusError as error:
            return QuotaSnapshot(
                plan_type=plan, refresh_attempted_at=observed_at, refresh_status="failed",
                refresh_error=f"{failure}（HTTP {error.response.status_code}）",
            )
        except (httpx.HTTPError, TimeoutError, ValueError):
            pass
        return QuotaSnapshot(
            plan_type=plan, refresh_attempted_at=observed_at, refresh_status="failed", refresh_error=failure,
        )

    async def data_plane_health_check(self, record: EnvironmentRecord) -> bool:
        try:
            return bool(await self.discover_model_catalog(record))
        except (ModelListDiscoveryError, ValueError):
            return False

    async def apply_configuration(self, record: EnvironmentRecord, configuration: EnvironmentConfiguration) -> None:
        return None

    def gateway(self, record: EnvironmentRecord) -> GatewayEnvironment:
        configuration: Final = self._configuration(record)
        credentials: Final = tuple(
            GatewayCredential(
                api_key=self._cipher.open(record.id, credential.api_key_ciphertext),
                proxy_url=credential.proxy_url or configured_proxy_url(record) or None,
                weight=credential.weight,
            )
            for credential in configuration.credentials
        )
        headers: Final = (
            _HEADERS.validate_json(self._cipher.open(record.id, configuration.headers_ciphertext))
            if configuration.headers_ciphertext
            else ()
        )
        return GatewayEnvironment(
            id=record.id,
            routable=(
                (record.status is EnvironmentStatus.READY and not record.automatic_cooldown and record.cooldown_until is None)
                or (
                    record.status is EnvironmentStatus.COOLING_DOWN and record.automatic_cooldown
                    and record.cooldown_until is not None and record.cooldown_until <= utc_now()
                    and bool(record.enabled_models)
                )
            )
            and len(configuration.credentials) == 1
            and (self._ownership is None or bool(record.credential_fingerprints))
            and record.enabled
            and not record.manual_cooldown
            and not record.configuration_pending
            and record.desired_configuration_version <= record.observed_configuration_version,
            concurrency_limit=record.concurrency_limit,
            enabled_models=record.enabled_models,
            api_base=configuration.base_url,
            api_key=credentials[0].api_key,
            credentials=credentials,
            headers=headers,
            model_prefix=configuration.prefix,
            custom_llm_provider="openai",
        )

    async def _discover_models(self, record: EnvironmentRecord) -> _ModelCatalog:
        configuration: Final = self._configuration(record)
        configured_headers: Final = (
            dict(_HEADERS.validate_json(self._cipher.open(record.id, configuration.headers_ciphertext)))
            if configuration.headers_ciphertext
            else {}
        )
        headers: Final = (
            {
                **{k: v for k, v in configured_headers.items() if k.lower() != "user-agent"},
                "User-Agent": _GATEWAY_USER_AGENT,
            }
            if await self._stable_client_identity(record)
            else configured_headers
        )
        try:
            async with asyncio.timeout(_MODEL_LIST_TIMEOUT_SECONDS):
                raw_source: Final = configuration.base_url.rstrip("/")
                catalog_base: Final = OPENCODE_GO_CATALOG_BASE if raw_source in OPENCODE_GO_BASES else raw_source
                discoveries: Final = await asyncio.gather(
                    *(
                        self._request_catalog_for_credential(record, credential, headers, catalog_base)
                        for credential in configuration.credentials
                    )
                )
        except TimeoutError:
            discoveries = ()
        catalogs: Final = tuple(catalog for catalog in discoveries if catalog is not None)
        discovered: Final = tuple(dict.fromkeys(model for catalog in catalogs for model in catalog.models))
        raw: Final = tuple(dict.fromkeys((*configuration.custom_models, *discovered)))
        models: Final = tuple(
            dict.fromkeys(f"{configuration.prefix}{model}" if configuration.prefix else model for model in raw)
        )
        return _ModelCatalog(
            models if discovered else tuple(dict.fromkeys((*record.available_models, *models))),
            _published_prices(record, catalogs),
        )

    async def discover_model_catalog(self, record: EnvironmentRecord) -> tuple[str, ...]:
        configuration: Final = self._configuration(record)
        if len(configuration.credentials) != 1:
            raise CredentialConflict("一张卡片只能使用一个 API Key，请先删除多余凭证")
        credential: Final = configuration.credentials[0]
        raw_headers: Final = (
            _HEADERS.validate_json(self._cipher.open(record.id, configuration.headers_ciphertext))
            if configuration.headers_ciphertext else ()
        )
        headers: Final = (
            (
                *(pair for pair in raw_headers if pair[0].lower() != "user-agent"),
                ("User-Agent", _GATEWAY_USER_AGENT),
            )
            if await self._stable_client_identity(record)
            else raw_headers
        )
        models: Final = await self.discover_models_from_source(
            configuration.base_url, self._cipher.open(record.id, credential.api_key_ciphertext), headers,
            credential.proxy_url or configured_proxy_url(record) or None,
        )
        if not models:
            raise ModelListDiscoveryError("model_list_empty")
        return tuple(dict.fromkeys(
            f"{configuration.prefix}{model}" if configuration.prefix else model
            for model in models
        ))

    async def _request_catalog_for_credential(
        self,
        record: EnvironmentRecord,
        credential: OpenAICompatibleCredential,
        headers: Mapping[str, str],
        catalog_base: str,
    ) -> _ModelCatalog | None:
        proxy_url: Final = credential.proxy_url or configured_proxy_url(record) or None
        destination, host_header, sni_hostname = await _pin_destination(
            catalog_base, self._resolver, pin_https=proxy_url is None
        )
        return await self._request_models(
            self._cipher.open(record.id, credential.api_key_ciphertext),
            proxy_url,
            headers,
            destination,
            host_header,
            sni_hostname=sni_hostname,
        )

    async def discover_models_from_source(
        self, base_url: str, api_key: str, headers: tuple[tuple[str, str], ...], proxy_url: str | None
    ) -> tuple[str, ...] | None:
        try:
            async with asyncio.timeout(_MODEL_LIST_TIMEOUT_SECONDS):
                raw_source: Final = base_url.rstrip("/")
                catalog_base: Final = OPENCODE_GO_CATALOG_BASE if raw_source in OPENCODE_GO_BASES else raw_source
                destination, host_header, sni_hostname = await _pin_destination(
                    catalog_base, self._resolver, pin_https=proxy_url is None
                )
                catalog: Final = await self._request_models(
                    api_key,
                    proxy_url,
                    MappingProxyType(dict(headers)),
                    destination,
                    host_header,
                    bounded=True,
                    sni_hostname=sni_hostname,
                )
        except TimeoutError:
            raise ModelListDiscoveryError("model_list_timeout") from None
        if catalog is None:
            return None
        valid: Final = (
            model for value in catalog.models if (model := value.strip()) and len(model) <= 256
            and not any(character in model for character in (",", "\r", "\n"))
        )
        return tuple(dict.fromkeys(valid))[:_MAX_PREVIEW_MODELS]

    async def _request_models(
        self,
        api_key: str,
        proxy_url: str | None,
        headers: Mapping[str, str],
        destination: str,
        host_header: str | None,
        *,
        bounded: bool = False,
        sni_hostname: str | None = None,
    ) -> _ModelCatalog | None:
        use_ephemeral: Final = proxy_url is not None or (sni_hostname is not None and self._owns_client)
        client: Final = (
            httpx.AsyncClient(proxy=proxy_url, timeout=20, trust_env=False, follow_redirects=False)
            if use_ephemeral
            else self._client
        )
        catalog: Final = destination.rstrip("/")
        try:
            async with client.stream(
                "GET",
                f"{catalog}/models",
                headers={
                    **headers,
                    **({"Host": host_header} if host_header is not None else {}),
                    "Authorization": f"Bearer {api_key}",
                    **({"Connection": "close"} if sni_hostname is not None else {}),
                },
                extensions={"sni_hostname": sni_hostname} if sni_hostname is not None else {},
                follow_redirects=False,
            ) as response:
                response.raise_for_status()
                body: Final = BytesIO()
                async for chunk in response.aiter_bytes():
                    if body.tell() + len(chunk) > _MAX_MODEL_LIST_BYTES:
                        if bounded:
                            raise ModelListDiscoveryError("model_list_format")
                        return None
                    body.write(chunk)
                entries: Final = _ModelList.model_validate_json(body.getvalue()).data
                return _ModelCatalog(
                    tuple(entry.id for entry in entries),
                    tuple(dict.fromkeys(
                        price for entry in entries if (price := entry.published_price()) is not None
                    )),
                )
        except (httpx.HTTPError, TimeoutError, ValueError) as error:
            if bounded:
                raise ModelListDiscoveryError(_model_list_error(error)) from None
            return None
        finally:
            if client is not self._client:
                await client.aclose()

    @staticmethod
    def _configuration(record: EnvironmentRecord):
        if record.openai_compatible is None:
            raise RuntimeError("OpenAI-compatible configuration is missing")
        return record.openai_compatible


__all__ = ("ModelListDiscoveryError", "OpenAICompatibleChannel")
