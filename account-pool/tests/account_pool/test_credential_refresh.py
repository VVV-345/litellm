"""单卡刷新使用合成凭据验证版本、归属和删除边界，不连接真实供应商。"""

import asyncio
import importlib
from typing import Final

import pytest
from account_pool.credential_ownership import CredentialOwnership
from account_pool.credential_refresh import CredentialRefreshResult, CredentialRefreshService
from account_pool.domain import EnvironmentRecord, EnvironmentStatus
from account_pool.quota_reset_repository import PostgresResetStore
from account_pool.repository import PostgresEnvironmentRepository
from test_access_token_fallback import FallbackEnvironments, FallbackOwnership
from test_cliproxy_supplier_client import _record
from test_quota_reset_postgres import database as database


class Upstream:
    def __init__(self):
        self.calls = 0

    async def read_credential_identity(self, record):
        from account_pool.credential_ownership import CredentialIdentity

        return CredentialIdentity(("rotated-fixture",), "fixture@example.invalid", "fixture-account")

    async def refresh_credentials(self, record):
        self.calls += 1
        from account_pool.credential_refresh import CredentialRefreshResult

        return CredentialRefreshResult(saved=True, reason="saved")


@pytest.mark.asyncio
async def test_refresh_requires_current_version_and_never_revives_deleted_card():
    try:
        module = importlib.import_module("account_pool.credential_refresh")
    except ModuleNotFoundError:
        pytest.fail("credential refresh service missing")
    card = _record().model_copy(
        update={"auth_file_name": "fixture.json", "auth_index": "fixture", "credential_fingerprints": ("fixture",)}
    )
    env, up = FallbackEnvironments(card), Upstream()
    service = module.CredentialRefreshService(env, FallbackOwnership(), up)
    result = await service.refresh(card.id, card.version)
    assert result.saved and up.calls == 1
    assert env.record.version == card.version + 2
    assert env.record.status == card.status
    denied = await service.refresh(card.id, card.version)
    assert not denied.saved and up.calls == 1
    env.record = card.model_copy(update={"status": EnvironmentStatus.DELETING})
    denied = await service.refresh(card.id, card.version)
    assert not denied.saved and up.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("response_lost", [False, True])
async def test_two_managers_cannot_refresh_again_with_version_seen_during_exchange(
    database: tuple[str, PostgresEnvironmentRepository, PostgresResetStore], response_lost: bool,
) -> None:
    url, repository, _ = database
    card: Final = _record().model_copy(update={
        "auth_file_name": "fixture.json", "auth_index": "fixture", "credential_fingerprints": ("fixture",),
    })
    entered: Final = asyncio.Event()
    release: Final = asyncio.Event()

    class BlockingUpstream(Upstream):
        async def refresh_credentials(self, record: EnvironmentRecord) -> CredentialRefreshResult:
            self.calls += 1
            entered.set()
            await release.wait()
            if response_lost:
                raise TimeoutError("synthetic refresh response lost")
            return CredentialRefreshResult(saved=True, reason="saved")

    upstream: Final = BlockingUpstream()
    first_owner: Final = CredentialOwnership(url)
    other_owner: Final = CredentialOwnership(url)
    await first_owner.initialize()
    await first_owner.claim(card.id, card.credential_fingerprints)
    await repository.save(card)
    first: Final = CredentialRefreshService(repository, first_owner, upstream)
    second: Final = CredentialRefreshService(PostgresEnvironmentRepository(url), other_owner, upstream)

    async def refresh(service: CredentialRefreshService, version: int) -> CredentialRefreshResult | None:
        try:
            return await service.refresh(card.id, version)
        except TimeoutError:
            return None

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        initial: Final = tasks.create_task(refresh(first, card.version))
        await entered.wait()
        during: Final = await repository.get(card.id)
        assert during is not None and during.version > card.version
        duplicate: Final = tasks.create_task(refresh(second, during.version))
        release.set()
    result: Final = duplicate.result()
    assert (initial.result() is None) == response_lost
    assert upstream.calls == 1
    assert result is not None and not result.saved and result.reason == "state_changed"
    final: Final = await repository.get(card.id)
    assert final is not None and final.version > during.version
    assert final.credential_fingerprints == (("fixture",) if response_lost else ("rotated-fixture",))


@pytest.mark.asyncio
async def test_refresh_does_not_claim_inference_or_clear_limits():
    module = importlib.import_module("account_pool.credential_refresh")
    card = _record().model_copy(
        update={
            "auth_file_name": "fixture.json",
            "auth_index": "fixture",
            "credential_fingerprints": ("fixture",),
            "status": EnvironmentStatus.COOLING_DOWN,
            "manual_cooldown": True,
            "last_error": "quota",
        }
    )
    env, up = FallbackEnvironments(card), Upstream()
    result = await module.CredentialRefreshService(env, FallbackOwnership(), up).refresh(card.id, card.version)
    assert result.saved
    assert env.record.status == card.status and env.record.manual_cooldown
    assert env.record.last_error == "quota"


@pytest.mark.asyncio
async def test_refresh_commits_rotated_identity_without_reenabling_card():
    card = _record().model_copy(
        update={
            "auth_file_name": "fixture.json",
            "auth_index": "fixture",
            "credential_fingerprints": ("old-fixture",),
            "status": EnvironmentStatus.COOLING_DOWN,
            "manual_cooldown": True,
        }
    )
    env, up, ownership = FallbackEnvironments(card), Upstream(), CredentialOwnership()
    await ownership.claim(card.id, card.credential_fingerprints)
    result = await CredentialRefreshService(env, ownership, up).refresh(card.id, card.version)
    assert result.saved
    assert env.record.credential_fingerprints == ("rotated-fixture",)
    assert await ownership.owns(card.id, env.record.credential_fingerprints)
    assert not await ownership.owns(card.id, card.credential_fingerprints)
    assert env.record.manual_cooldown and env.record.status == card.status


@pytest.mark.asyncio
@pytest.mark.parametrize("rotated_refresh", ["fixture-refresh-new", None, " "])
async def test_refresh_transport_rebinds_only_a_complete_rotated_file(rotated_refresh):
    import json

    import httpx
    from account_pool.channels.cliproxyapi.quota_reset import CodexResetClient
    from account_pool.channels.cliproxyapi.transport import CLIProxyTransport
    from account_pool.credential_ownership import credential_identity
    from account_pool.shared.secrets import EnvironmentSecretDeriver

    secrets = EnvironmentSecretDeriver("s" * 32)
    files = [{"access_token":"fixture-access-old", "refresh_token":"fixture-refresh-old", "email":"fixture@example.invalid"}]
    calls = []
    async def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/auth-files"):
            return httpx.Response(200,json={"files":[{"name":"fixture.json","auth_index":"fixture"}]})
        if request.url.path.endswith("/download"):
            return httpx.Response(200,json=files[-1])
        assert request.method == "POST" and request.url.path.endswith("/credential-refresh")
        files.append({**files[-1], "access_token": "fixture-access-new", "refresh_token": rotated_refresh})
        return httpx.Response(200,json={"saved":True,"reason":"saved","status":{"last_result":"saved"}})
    ownership = CredentialOwnership()
    card = _record().model_copy(update={"auth_file_name":"fixture.json","auth_index":"fixture"})
    identity = credential_identity(json.dumps(files[0]).encode(), card.supplier.value,secrets)
    card = card.model_copy(update={"credential_fingerprints":identity.fingerprints})
    await ownership.claim(card.id, identity.fingerprints)
    env = FallbackEnvironments(card)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        upstream = CodexResetClient(http,secrets)
        result = await CredentialRefreshService(env,ownership,upstream).refresh(card.id,card.version)
        if rotated_refresh == "fixture-refresh-new":
            assert result.saved
            _, credential = await upstream._credential(env.record, CLIProxyTransport(http, secrets))
            assert credential.access_token == "fixture-access-new"
            assert env.record.credential_fingerprints != identity.fingerprints
        else:
            assert not result.saved and result.reason == "binding_unconfirmed"
            assert env.record.credential_refresh.last_result == "binding_unconfirmed"
            assert env.record.credential_fingerprints == identity.fingerprints
            assert await ownership.owns(card.id, identity.fingerprints)
    assert sum(method=="POST" for method,_ in calls)==1


@pytest.mark.asyncio
async def test_refresh_readback_timeout_keeps_current_binding_and_reports_unconfirmed():
    class Unreadable(Upstream):
        async def read_credential_identity(self, record):
            raise TimeoutError("fixture readback timeout")

    card = _record().model_copy(
        update={"auth_file_name": "fixture.json", "auth_index": "fixture", "credential_fingerprints": ("fixture",)}
    )
    env, up, ownership = FallbackEnvironments(card), Unreadable(), CredentialOwnership()
    await ownership.claim(card.id, card.credential_fingerprints)
    result = await CredentialRefreshService(env, ownership, up).refresh(card.id, card.version)
    assert not result.saved and result.reason == "binding_unconfirmed" and up.calls == 1
    assert await ownership.owns(card.id, card.credential_fingerprints)
    assert env.record.credential_fingerprints == card.credential_fingerprints


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [404, 405])
async def test_refresh_transport_reports_runtime_upgrade_required_on_legacy_endpoint(status_code: int) -> None:
    import json

    import httpx
    from account_pool.channels.cliproxyapi.quota_reset import CodexResetClient
    from account_pool.credential_ownership import credential_identity
    from account_pool.domain import CredentialRefreshStatus
    from account_pool.shared.secrets import EnvironmentSecretDeriver

    secrets: Final = EnvironmentSecretDeriver("s" * 32)
    existing_status: Final = CredentialRefreshStatus(schedule_reason="scheduled", last_result="saved")
    credential_payload: Final = {
        "access_token": "fixture-access",
        "refresh_token": "fixture-refresh",
        "email": "fixture@example.invalid",
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth-files"):
            return httpx.Response(200, json={"files": [{"name": "fixture.json", "auth_index": "fixture"}]})
        if request.url.path.endswith("/download"):
            return httpx.Response(200, json=credential_payload)
        assert request.method == "POST" and request.url.path.endswith("/credential-refresh")
        return httpx.Response(status_code, json={"error": "not found"})

    base_card: Final = _record().model_copy(update={"auth_file_name": "fixture.json", "auth_index": "fixture"})
    identity: Final = credential_identity(
        json.dumps(credential_payload).encode(), base_card.supplier.value, secrets
    )
    card: Final = base_card.model_copy(
        update={
            "credential_fingerprints": identity.fingerprints,
            "credential_refresh": existing_status,
        }
    )
    env: Final = FallbackEnvironments(card)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        upstream: Final = CodexResetClient(http, secrets)
        result: Final = await CredentialRefreshService(env, FallbackOwnership(), upstream).refresh(
            card.id, card.version
        )
    assert not result.saved
    assert result.reason == "runtime_upgrade_required"
    assert result.status == existing_status
    assert env.record.credential_refresh == existing_status
