"""验证 ISP 检测出口、近似位置及失败脱敏，不接触真实代理。"""

from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from account_pool.proxy_catalog import ISPProxyProfile


@pytest.mark.asyncio
async def test_browser_location_uses_selected_proxy_and_checks_its_exit_ip():
    from account_pool.isp_probe import ProxyLocationProbe

    proxies = []

    def handler(request):
        if request.url.host == "api.ipify.org":
            return httpx.Response(200, json={"ip": "8.8.8.8"})
        assert str(request.url) == "https://ipwho.is/8.8.8.8"
        return httpx.Response(200, json={
            "success": True, "ip": "8.8.8.8", "country_code": "US", "country": "United States",
            "region": "California", "city": "Mountain View", "timezone": {"id": "America/Los_Angeles"},
        })

    @asynccontextmanager
    async def factory(proxy):
        proxies.append(proxy)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield client

    result = await ProxyLocationProbe(client_factory=factory).locate("http://selected-proxy.test:8080")
    assert proxies == ["http://selected-proxy.test:8080"]
    assert str(result.exit_ip) == "8.8.8.8"
    assert result.country_code == "US"
    assert result.timezone == "America/Los_Angeles"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["private_ip", "mismatch", "timezone", "unavailable", "redirect", "oversized"])
async def test_browser_location_rejects_unconfirmed_results_without_direct_fallback(failure):
    from account_pool.isp_probe import ProxyLocationProbe

    proxies = []

    def handler(request):
        if request.url.host == "api.ipify.org":
            return httpx.Response(200, json={"ip": "127.0.0.1" if failure == "private_ip" else "8.8.8.8"})
        if failure == "unavailable":
            return httpx.Response(503)
        if failure == "redirect":
            return httpx.Response(302, headers={"location": "https://unapproved.example.test"})
        if failure == "oversized":
            return httpx.Response(200, content=b" " * 65537)
        return httpx.Response(200, json={
            "success": True, "ip": "1.1.1.1" if failure == "mismatch" else "8.8.8.8",
            "country_code": "US", "country": "United States", "timezone": {"id": "invalid/timezone"},
        })

    @asynccontextmanager
    async def factory(proxy):
        proxies.append(proxy)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield client

    with pytest.raises((ValueError, httpx.HTTPError)):
        await ProxyLocationProbe(client_factory=factory).locate("http://selected-proxy.test:8080")
    assert proxies == ["http://selected-proxy.test:8080"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "timeout", "connect", "geo", "invalid_ip", "private_ip", "geo_timeout", "mismatch"])
async def test_isp_probe_uses_proxy_and_preserves_partial_results(failure):
    from account_pool.isp_probe import ISPProbe

    profile = ISPProxyProfile(
        id=uuid4(), name="not a location", protocol="socks5", host="proxy.example", port=1080,
        username="user@name", password="secret:/@",
    )
    requests = []
    proxies = []

    def handler(request):
        requests.append(request)
        assert "proxy-authorization" not in request.headers
        if request.url.host == "api.ipify.org":
            if failure == "timeout":
                raise httpx.ReadTimeout("secret:/@", request=request)
            if failure == "connect":
                raise httpx.ConnectError("secret:/@", request=request)
            return httpx.Response(200, json={"ip": "invalid" if failure == "invalid_ip" else "127.0.0.1" if failure == "private_ip" else "8.8.8.8"})
        assert str(request.url) == "https://ipwho.is/8.8.8.8"
        if failure == "geo_timeout":
            raise httpx.ReadTimeout("secret:/@", request=request)
        if failure == "geo":
            return httpx.Response(429)
        return httpx.Response(200, json={
            "success": True, "ip": "1.1.1.1" if failure == "mismatch" else "8.8.8.8", "country": "United States", "region": "California",
            "city": "Mountain View", "connection": {"isp": "Example operator"},
        })

    @asynccontextmanager
    async def factory(proxy):
        proxies.append(proxy)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield client

    result = await ISPProbe(client_factory=factory).probe(profile)
    assert result.profile_id == profile.id
    assert result.checked_at.tzinfo is not None
    assert proxies == ["socks5://user%40name:secret%3A%2F%40@proxy.example:1080"]
    assert "secret" not in result.model_dump_json()
    if failure in ("timeout", "connect", "invalid_ip", "private_ip"):
        assert result.status == ("timeout" if failure == "timeout" else "error")
        assert result.exit_ip is None
        assert result.delay_ms is None
        assert len(requests) == 1
    else:
        assert result.status == "ok"
        assert result.exit_ip == "8.8.8.8"
        assert result.delay_ms >= 0
        assert result.country == (None if failure in ("geo", "geo_timeout", "mismatch") else "United States")
        assert result.city == (None if failure in ("geo", "geo_timeout", "mismatch") else "Mountain View")
        assert result.isp == (None if failure in ("geo", "geo_timeout", "mismatch") else "Example operator")


@pytest.mark.asyncio
async def test_catalog_probe_does_not_change_or_save_profile():
    from datetime import datetime, timezone

    from account_pool.isp_probe import ISPProbeResult
    from account_pool.proxy_catalog_service import ProxyCatalogService

    profile = ISPProxyProfile(id=uuid4(), name="ISP", protocol="http", host="proxy.example", port=80)

    class Repository:
        def __init__(self):
            self.saved = []

        async def get_isp(self, identity):
            return profile if identity == profile.id else None

        async def save_isp_probe(self, result):
            self.saved.append(result)
            return result

    class Probe:
        async def probe(self, value):
            assert value is profile
            return ISPProbeResult(profile_id=value.id, status="timeout", checked_at=datetime.now(timezone.utc))

    repository = Repository()
    service = ProxyCatalogService(repository, probe=Probe())
    result = await service.probe_isp(profile.id)
    assert result.status == "timeout"
    assert repository.saved == [result]
    with pytest.raises(ValueError, match="not found"):
        await service.probe_isp(uuid4())


@pytest.mark.asyncio
async def test_manager_probe_route_auth_unknown_profile_and_read_only_result():
    from datetime import datetime, timezone

    from account_pool.api import create_router
    from account_pool.isp_probe import ISPProbeResult
    from account_pool.proxy_catalog_service import ProxyCatalogService
    from fastapi import FastAPI

    profile = ISPProxyProfile(id=uuid4(), name="ISP", protocol="http", host="proxy.example", port=80)
    calls = []

    class Repository:
        async def get_isp(self, identity):
            calls.append(identity)
            return profile if identity == profile.id else None

        async def save_isp_probe(self, result):
            return result

    class Probe:
        async def probe(self, value):
            return ISPProbeResult(profile_id=value.id, status="ok", checked_at=datetime.now(timezone.utc),
                                  exit_ip="8.8.8.8", delay_ms=12)

    app = FastAPI()
    app.include_router(create_router(object(), "manager-test", proxy_catalog=ProxyCatalogService(Repository(), probe=Probe())))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = f"/api/proxy-isps/{profile.id}/probe"
        assert (await client.post(path)).status_code == 401
        assert calls == []
        headers = {"Authorization": "Bearer manager-test"}
        response = await client.post(path, headers=headers)
        assert response.status_code == 200
        assert response.json()["exit_ip"] == "8.8.8.8"
        assert response.json()["delay_ms"] == 12
        missing = await client.post(f"/api/proxy-isps/{uuid4()}/probe", headers=headers)
        assert missing.status_code == 404


@pytest.mark.asyncio
async def test_default_probe_client_disables_environment_proxies_and_redirects():
    from account_pool.isp_probe import _client

    async with _client("http://user:secret@proxy.example:1080") as client:
        assert client.trust_env is False
        assert client.follow_redirects is False
        assert client.timeout.read == 6


@pytest.mark.asyncio
async def test_invalid_saved_proxy_address_returns_redacted_failure():
    from account_pool.isp_probe import ISPProbe

    profile = ISPProxyProfile(id=uuid4(), name="bad", protocol="http", host="bad:host", port=80,
                              password="do-not-return")
    result = await ISPProbe().probe(profile)
    assert result.status == "error"
    assert "do-not-return" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "ip_timeout", "ip_error", "openai_timeout", "openai_error"])
async def test_gateway_probe_uses_listener_and_separates_ip_and_openai_outcomes(failure):
    from account_pool.isp_probe import GatewayISPProbe

    requests = []
    proxies = []

    def handler(request):
        requests.append(request)
        if request.url.host == "api.ipify.org":
            if failure == "ip_timeout":
                raise httpx.ReadTimeout("sensitive upstream body", request=request)
            if failure == "ip_error":
                raise httpx.ConnectError("sensitive upstream body", request=request)
            return httpx.Response(200, json={"ip": "8.8.8.8"})
        if request.url.host == "ipwho.is":
            return httpx.Response(200, json={
                "success": True,
                "ip": "8.8.8.8",
                "country": "United States",
                "region": "California",
                "city": "Mountain View",
                "connection": {"isp": "Example operator"},
            })
        assert str(request.url) == "https://api.openai.com/v1/models"
        if failure == "openai_timeout":
            raise httpx.ReadTimeout("sensitive upstream body", request=request)
        if failure == "openai_error":
            raise httpx.ConnectError("sensitive upstream body", request=request)
        return httpx.Response(401, json={"error": {"message": "sensitive upstream body"}})

    @asynccontextmanager
    async def factory(proxy):
        proxies.append(proxy)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield client

    result = await GatewayISPProbe(client_factory=factory).probe(7891, "http://host.docker.internal:7891")

    assert result.port == 7891
    assert proxies == ["http://host.docker.internal:7891"]
    expected_hosts = ["api.ipify.org"]
    if failure not in {"ip_timeout", "ip_error"}:
        expected_hosts.append("ipwho.is")
    expected_hosts.append("api.openai.com")
    assert [request.url.host for request in requests] == expected_hosts
    assert result.ip_status == (
        "timeout" if failure == "ip_timeout" else "error" if failure == "ip_error" else "ok"
    )
    assert result.exit_ip == (None if failure in {"ip_timeout", "ip_error"} else "8.8.8.8")
    assert result.openai_status == (
        "timeout" if failure == "openai_timeout" else "error" if failure == "openai_error" else "response"
    )
    assert result.openai_http_status == (None if failure in {"openai_timeout", "openai_error"} else 401)
    assert "sensitive upstream body" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ("list", "probe", "import", "update", "delete"))
async def test_manager_isp_storage_failure_is_explicit_and_redacted(operation):
    import psycopg
    from account_pool.api import create_router
    from account_pool.proxy_catalog_service import ProxyCatalogService
    from fastapi import FastAPI

    class Repository:
        async def list_isps(self):
            raise psycopg.OperationalError("postgresql://private-user:private-password@database")

        async def get_isp(self, identity):
            raise psycopg.OperationalError("postgresql://private-user:private-password@database")

        async def save_isps(self, profiles):
            raise psycopg.OperationalError("postgresql://private-user:private-password@database")

        async def delete_isp(self, identity):
            raise psycopg.OperationalError("postgresql://private-user:private-password@database")

    identity = uuid4()
    requests = {
        "list": ("GET", "/api/proxy-isps", None),
        "probe": ("POST", f"/api/proxy-isps/{identity}/probe", None),
        "import": ("POST", "/api/proxy-isps/import", {"content": "http://proxy.test:8080"}),
        "update": ("PUT", f"/api/proxy-isps/{identity}", {
            "name": "ISP", "protocol": "http", "host": "proxy.test", "port": 8080, "enabled": True,
        }),
        "delete": ("DELETE", f"/api/proxy-isps/{identity}", None),
    }
    app = FastAPI()
    app.include_router(create_router(object(), "manager-test", proxy_catalog=ProxyCatalogService(Repository())))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
    ) as client:
        method, path, body = requests[operation]
        response = await client.request(method, path, json=body, headers={"Authorization": "Bearer manager-test"})
    assert response.status_code == 503
    assert response.json()["detail"] == "ISP catalog storage unavailable; retry"
    assert "private-" not in response.text


@pytest.mark.asyncio
async def test_probe_save_failure_is_not_reported_as_a_successful_measurement():
    from datetime import datetime, timezone

    import psycopg
    from account_pool.api import create_router
    from account_pool.isp_probe import ISPProbeResult
    from account_pool.proxy_catalog_service import ProxyCatalogService
    from fastapi import FastAPI

    profile = ISPProxyProfile(id=uuid4(), name="ISP", protocol="http", host="proxy.example", port=80)

    class Repository:
        async def get_isp(self, identity):
            return profile

        async def save_isp_probe(self, result):
            raise psycopg.OperationalError("private database connection details")

    class Probe:
        async def probe(self, value):
            return ISPProbeResult(profile_id=value.id, status="ok", checked_at=datetime.now(timezone.utc),
                                  exit_ip="8.8.8.8", delay_ms=12)

    app = FastAPI()
    app.include_router(create_router(object(), "manager-test", proxy_catalog=ProxyCatalogService(Repository(), probe=Probe())))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
    ) as client:
        response = await client.post(f"/api/proxy-isps/{profile.id}/probe", headers={"Authorization": "Bearer manager-test"})
    assert response.status_code == 503
    assert response.json()["detail"] == "ISP catalog storage unavailable; retry"
    assert "private" not in response.text and "8.8.8.8" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ("import", "update"))
async def test_invalid_isp_request_does_not_echo_credentials(operation):
    from account_pool.api import create_router
    from fastapi import FastAPI

    secret = "must-not-echo-private-password"
    path, body = (
        ("/api/proxy-isps/import", {"content": {"password": secret}})
        if operation == "import" else
        (f"/api/proxy-isps/{uuid4()}", {
            "name": "ISP", "protocol": "http", "host": "proxy.test", "port": 80,
            "enabled": True, "password": {"invalid": secret},
        })
    )
    app = FastAPI()
    app.include_router(create_router(object(), "manager-test", proxy_catalog=object()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(
            "POST" if operation == "import" else "PUT", path, json=body,
            headers={"Authorization": "Bearer manager-test"},
        )
    assert response.status_code == 422
    assert secret not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("extra,expected_status", [({}, "ok"), ({"tls": True}, "error"),
    ({"transport": {"type": "ws"}}, "error"), ({"type": "vless", "uuid": "secret"}, "error"),
    ({"type": "http", "tls": True}, "ok"), ({"type": "http", "tls": True, "sni": "custom.example"}, "error"),
    ({"port": "1080"}, "error"), ({"port": 99999}, "error")])
async def test_subscription_probe_supports_unbound_socks5_without_dropping_rich_options(extra, expected_status):
    from account_pool.isp_probe import ISPProbe
    from account_pool.proxy_catalog import ISPSubscriptionNodeProfile
    from account_pool.proxy_catalog_service import ProxyCatalogService

    config = {"name": "subscription", "type": "socks5", "server": "proxy.example", "port": 1080,
              "username": "user@name", "password": "secret:/@", **extra}
    profile = ISPSubscriptionNodeProfile(id=uuid4(), name="subscription", proxy_type=config["type"], config=config)
    proxies = []

    @asynccontextmanager
    async def factory(proxy):
        proxies.append(proxy)
        def handler(request):
            if request.url.host == "api.ipify.org":
                return httpx.Response(200, json={"ip": "8.8.8.8"})
            return httpx.Response(200, json={"success": True, "ip": "8.8.8.8", "country": "United States"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield client

    class Repository:
        def __init__(self):
            self.saved = []

        async def get_isp(self, identity):
            return profile

        async def save_isp_probe(self, result):
            self.saved.append(result)
            return result

        async def list_isps(self):
            return (profile,)

        async def list_isp_bindings(self):
            return ()

        async def list_isp_probes(self):
            return tuple(self.saved)

    repository = Repository()
    service = ProxyCatalogService(repository, probe=ISPProbe(client_factory=factory))
    result = await service.probe_isp(profile.id)
    assert result.status == expected_status
    assert "secret" not in result.model_dump_json()
    assert (await service.list_isps())[0].last_probe == result
    assert profile.config == config
    if expected_status == "ok":
        scheme = "https" if extra.get("type") == "http" and extra.get("tls") else "socks5"
        assert proxies == [f"{scheme}://user%40name:secret%3A%2F%40@proxy.example:1080"]
        assert result.exit_ip == "8.8.8.8" and result.delay_ms is not None
    else:
        assert proxies == []
        assert result.error == "subscription_requires_gateway"
        assert result.exit_ip is None and result.delay_ms is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_host", ["127.0.0.1", "169.254.169.254", "10.0.0.5", "docker-socket-proxy", "localhost"])
async def test_isp_probe_blocks_internal_and_metadata_hosts(bad_host: str) -> None:
    from account_pool.isp_probe import ISPProbe

    called = False

    @asynccontextmanager
    async def factory(_proxy: str):
        nonlocal called
        called = True
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200))) as client:
            yield client

    profile = ISPProxyProfile(id=uuid4(), name="bad", protocol="http", host=bad_host, port=2375)
    result = await ISPProbe(client_factory=factory).probe(profile)
    assert result.status == "error"
    assert not called


@pytest.mark.asyncio
async def test_isp_probe_blocks_private_dns_and_caps_oversized_response() -> None:
    from account_pool.isp_probe import ISPProbe

    profile = ISPProxyProfile(id=uuid4(), name="dns", protocol="http", host="proxy.example", port=8080)

    async def private_resolver(_host: str, _port: int) -> tuple[str, ...]:
        return ("127.0.0.1",)

    async def public_resolver(_host: str, _port: int) -> tuple[str, ...]:
        return ("93.184.216.34",)

    @asynccontextmanager
    async def oversized_factory(_proxy: str):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"x" * 70_000))
        ) as client:
            yield client

    blocked = await ISPProbe(client_factory=oversized_factory, resolver=private_resolver).probe(profile)
    assert blocked.status == "error"

    oversized = await ISPProbe(client_factory=oversized_factory, resolver=public_resolver).probe(profile)
    assert oversized.status == "error"


def test_credential_import_rejects_invalid_embedded_proxy_url() -> None:
    from account_pool.credential_import import normalize_auth_file
    from account_pool.credential_ownership import CredentialConflict

    with pytest.raises(CredentialConflict, match="代理地址无效"):
        normalize_auth_file(b'{"type":"codex","proxy_url":"socks5://user:pass@127.0.0.1:1080"}', "openai_codex")
    with pytest.raises(CredentialConflict, match="代理地址无效"):
        normalize_auth_file(b'{"type":"codex","proxy_url":123}', "openai_codex")
    valid = b'{"type":"codex","proxy_url":"http://proxy.example:8080"}'
    assert normalize_auth_file(valid, "openai_codex") == valid


@pytest.mark.asyncio
async def test_isp_probe_pins_resolved_ip_for_plaintext_proxy_and_keeps_host_for_https() -> None:
    from account_pool.isp_probe import ISPProbe

    seen_proxies: list[str] = []

    async def public_resolver(_host: str, _port: int) -> tuple[str, ...]:
        return ("93.184.216.34",)

    @asynccontextmanager
    async def capture_factory(proxy: str):
        seen_proxies.append(proxy)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ip": "93.184.216.34"}))
        ) as client:
            yield client

    for proto in ("http", "socks5", "https"):
        profile = ISPProxyProfile(id=uuid4(), name=proto, protocol=proto, host="proxy.example", port=8080)
        result = await ISPProbe(client_factory=capture_factory, resolver=public_resolver).probe(profile)
        assert result.status == "ok"

    assert seen_proxies == [
        "http://93.184.216.34:8080",
        "socks5://93.184.216.34:8080",
        "https://proxy.example:8080",
    ]


def test_isp_import_and_subscription_reject_private_hosts() -> None:
    from pydantic import ValidationError

    from account_pool.isp_subscription import parse_isp_subscription
    from account_pool.proxy_catalog import ISPProxyInput

    for bad_host in ("127.0.0.1", "169.254.169.254", "localhost", "postgres", "db.internal"):
        with pytest.raises(ValidationError):
            ISPProxyInput(name="bad", protocol="http", host=bad_host, port=8080)
        with pytest.raises(ValueError, match="blocked"):
            parse_isp_subscription(
                f"proxies:\n  - name: bad\n    type: ss\n    server: {bad_host}\n    port: 443\n"
            )
