"""通过已保存的 ISP 检测出口和近似位置，不修改代理配置或返回凭据。"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import IPv6Address, ip_address
from time import perf_counter
from typing import Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import BaseModel, ConfigDict, Field, IPvAnyAddress, field_validator

from account_pool.proxy_catalog import ISPProbeResult, ISPProxyProfile

_MAX_PROBE_RESPONSE_BYTES: Final = 64 * 1024
_AZURE_WIRE_SERVER: Final = ip_address("168.63.129.16")
_OPENAI_MODELS_URL: Final = "https://api.openai.com/v1/models"
_EXIT_IP_URL: Final = "https://api.ipify.org?format=json"


def _is_global_probe_ip(value: str) -> bool:
    try:
        parsed: Final = ip_address(value)
    except ValueError:
        return False
    effective: Final = parsed.ipv4_mapped if isinstance(parsed, IPv6Address) else None
    checked: Final = effective or parsed
    return checked.is_global and not checked.is_multicast and checked != _AZURE_WIRE_SERVER


def _validate_probe_host(host: str) -> bool:
    """校验 ISP 代理主机名非内网/回环/元数据地址；返回 True 表示已是合法公网 IP 字面量。"""
    normalized: Final = host.strip().strip("[]").rstrip(".").lower()
    if not normalized or any(ch.isspace() for ch in normalized):
        raise ValueError("invalid proxy host")
    try:
        ip_address(normalized)
    except ValueError:
        if (
            normalized == "localhost"
            or "." not in normalized
            or normalized.endswith((".localhost", ".local", ".internal"))
        ):
            raise ValueError("proxy host targets a blocked internal name") from None
        return False
    if not _is_global_probe_ip(normalized):
        raise ValueError("proxy host targets a blocked address")
    return True


async def _resolve_probe_host(host: str, port: int) -> tuple[str, ...]:
    answers: Final = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return tuple(dict.fromkeys(str(answer[4][0]) for answer in answers))


class _ExitIP(BaseModel):
    ip: IPvAnyAddress


class _Connection(BaseModel):
    isp: str | None = Field(default=None, max_length=200)


class _Location(BaseModel):
    success: bool
    ip: IPvAnyAddress
    country: str | None = Field(default=None, max_length=200)
    region: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, max_length=200)
    connection: _Connection = Field(default_factory=_Connection)


class ProxyLocation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    exit_ip: IPvAnyAddress
    country_code: str = Field(pattern=r"^[A-Z]{2}$")
    country: str = Field(min_length=1, max_length=200)
    region: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, max_length=200)
    timezone: str = Field(min_length=1, max_length=80)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("invalid IANA timezone") from error
        return value


class _Timezone(BaseModel):
    id: str


class _BrowserLocation(_Location):
    country_code: str
    timezone: _Timezone


class GatewayISPProbeResult(BaseModel):
    model_config = {"frozen": True}

    port: int = Field(ge=1, le=65535)
    checked_at: datetime
    ip_status: Literal["ok", "timeout", "error"]
    exit_ip: str | None = None
    country: str | None = None
    region: str | None = None
    city: str | None = None
    isp: str | None = None
    openai_status: Literal["response", "timeout", "error"]
    openai_http_status: int | None = Field(default=None, ge=100, le=599)


def _client(proxy: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(proxy=proxy, timeout=6.0, trust_env=False, follow_redirects=False)


@dataclass(frozen=True, slots=True)
class ProxyLocationProbe:
    client_factory: Callable[[str], AbstractAsyncContextManager[httpx.AsyncClient]] = _client

    async def locate(self, proxy_url: str) -> ProxyLocation:
        if not proxy_url:
            raise ValueError("a selected proxy is required")
        async with asyncio.timeout(12), self.client_factory(proxy_url) as client:
            address: Final = _ExitIP.model_validate_json(await _read_limited(client, _EXIT_IP_URL)).ip
            if not address.is_global:
                raise ValueError("exit IP is not public")
            location: Final = _BrowserLocation.model_validate_json(
                await _read_limited(client, f"https://ipwho.is/{address}")
            )
            if not location.success or location.ip != address or not location.country:
                raise ValueError("proxy location could not be confirmed")
            return ProxyLocation(
                exit_ip=address, country_code=location.country_code, country=location.country,
                region=location.region, city=location.city, timezone=location.timezone.id,
            )


class ISPProbe:
    def __init__(
        self,
        client_factory: Callable[[str], AbstractAsyncContextManager[httpx.AsyncClient]] = _client,
        resolver: Callable[[str, int], Awaitable[tuple[str, ...]]] | None = None,
    ) -> None:
        self._client_factory: Final = client_factory
        self._resolver: Final = resolver
        self._slots: Final = asyncio.Semaphore(3)

    async def probe(self, profile: ISPProxyProfile) -> ISPProbeResult:
        checked_at: Final = datetime.now(timezone.utc)
        try:
            async with asyncio.timeout(12), self._slots:
                return await self._probe(profile, checked_at)
        except (httpx.TimeoutException, TimeoutError):
            return ISPProbeResult(profile_id=profile.id, status="timeout", checked_at=checked_at, error="timeout")
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            return ISPProbeResult(profile_id=profile.id, status="error", checked_at=checked_at, error="probe_failed")

    async def _probe(self, profile: ISPProxyProfile, checked_at: datetime) -> ISPProbeResult:
        is_ip_literal: Final = _validate_probe_host(profile.host)
        if not is_ip_literal and (self._resolver is not None or self._client_factory is _client):
            resolve: Final = self._resolver or _resolve_probe_host
            try:
                addresses: Final = await resolve(profile.host, profile.port)
            except OSError as error:
                raise ValueError("proxy host cannot be resolved") from error
            if not addresses or any(not _is_global_probe_ip(addr) for addr in addresses):
                raise ValueError("proxy host resolved to a blocked address")
        proxy: Final = str(httpx.URL(
            scheme=profile.protocol, host=profile.host, port=profile.port,
            username=profile.username, password=profile.password,
        ))
        async with self._client_factory(proxy) as client:
            started: Final = perf_counter()
            raw_exit: Final = await _read_limited(client, _EXIT_IP_URL)
            address: Final = str(_ExitIP.model_validate_json(raw_exit).ip)
            if not ip_address(address).is_global:
                raise ValueError("invalid exit IP")
            result: Final = ISPProbeResult(
                profile_id=profile.id, status="ok", checked_at=checked_at, exit_ip=address,
                delay_ms=max(0, round((perf_counter() - started) * 1000)),
            )
            try:
                async with asyncio.timeout(4):
                    raw_location: Final = await _read_limited(client, f"https://ipwho.is/{address}")
                    location: Final = _Location.model_validate_json(raw_location)
                    if not location.success or str(location.ip) != address:
                        return result
                    return result.model_copy(update={
                        "country": location.country, "region": location.region, "city": location.city,
                        "isp": location.connection.isp,
                    })
            except (httpx.HTTPError, ValueError, TimeoutError):
                return result


class GatewayISPProbe:
    def __init__(
        self,
        client_factory: Callable[[str], AbstractAsyncContextManager[httpx.AsyncClient]] = _client,
    ) -> None:
        self._client_factory: Final = client_factory
        self._slots: Final = asyncio.Semaphore(3)

    async def probe(self, port: int, proxy_url: str) -> GatewayISPProbeResult:
        checked_at: Final = datetime.now(timezone.utc)
        ip_status: Literal["ok", "timeout", "error"] = "error"
        exit_ip: str | None = None
        country: str | None = None
        region: str | None = None
        city: str | None = None
        isp: str | None = None
        openai_status: Literal["response", "timeout", "error"] = "error"
        openai_http_status: int | None = None
        try:
            async with asyncio.timeout(18), self._slots:
                async with self._client_factory(proxy_url) as client:
                    try:
                        body: Final = await _read_limited(client, _EXIT_IP_URL)
                        address: Final = str(_ExitIP.model_validate_json(body).ip)
                        if not ip_address(address).is_global:
                            raise ValueError("exit IP is not public")
                        ip_status = "ok"
                        exit_ip = address
                        try:
                            location_body: Final = await _read_limited(client, f"https://ipwho.is/{address}")
                            location: Final = _Location.model_validate_json(location_body)
                            if location.success and str(location.ip) == address:
                                country = location.country
                                region = location.region
                                city = location.city
                                isp = location.connection.isp
                        except (httpx.HTTPError, ValueError, TimeoutError):
                            pass
                    except (httpx.TimeoutException, TimeoutError):
                        ip_status = "timeout"
                    except (httpx.HTTPError, ValueError):
                        ip_status = "error"
                    try:
                        async with client.stream("GET", _OPENAI_MODELS_URL) as response:
                            openai_http_status = response.status_code
                        openai_status = "response"
                    except (httpx.TimeoutException, TimeoutError):
                        openai_status = "timeout"
                    except httpx.HTTPError:
                        openai_status = "error"
        except (httpx.TimeoutException, TimeoutError):
            ip_status = "timeout"
            openai_status = "timeout"
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            ip_status = "error"
            openai_status = "error"
        return GatewayISPProbeResult(
            port=port,
            checked_at=checked_at,
            ip_status=ip_status,
            exit_ip=exit_ip,
            country=country,
            region=region,
            city=city,
            isp=isp,
            openai_status=openai_status,
            openai_http_status=openai_http_status,
        )

async def _read_limited(client: httpx.AsyncClient, url: str) -> bytes:
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        body: bytes = b""
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > _MAX_PROBE_RESPONSE_BYTES:
                raise ValueError("probe response is too large")
            body += chunk
    return body
