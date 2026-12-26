"""从管理员入口验证指纹独占、加密任务与多进程领取；使用专用隔离数据库。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Final
from uuid import uuid4

import httpx
import psycopg
import pytest
from account_pool.credential_ownership import CredentialOwnership
from account_pool.domain import ChannelKind, EnvironmentStatus
from account_pool.oauth_automation.models import JobInput, ProfileInput
from account_pool.oauth_automation.repository import PostgresAutomationRepository
from account_pool.oauth_automation.service import AutomationRegistry
from account_pool.shared.result import Failure, Success
from account_pool.shared.secrets import EnvironmentSecretDeriver
from pydantic import JsonValue
from test_account_pool import (
    FakeChannel,
    FakeCLIProxy,
    MemoryRepository,
    StaticProfiles,
    _record,
    _service,
)

IMAGE: Final = "registry.example/worker@sha256:" + "d" * 64
CREDENTIAL: Final = "one@example.test----test-only-password----GEZDGNBVGY3TQOJQ"


class MemoryAutomationStore:
    def __init__(self):
        from account_pool.oauth_automation.models import AutomationState
        self.snapshot = AutomationState()

    async def read(self):
        return self.snapshot

    async def save(self, state):
        self.snapshot = state.model_copy(update={"version": self.snapshot.version + 1})
        return self.snapshot

    @asynccontextmanager
    async def transaction(self):
        yield self

    @asynccontextmanager
    async def worker_lock(self):
        yield True


@pytest.fixture
def deletion_registry():
    card = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None).model_copy(
        update={"proxy_profile_id": "ordinary-proxy", "credential_fingerprints": (), "oauth_state": None},
    )
    return AutomationRegistry(
        MemoryAutomationStore(), MemoryRepository(card), ProfileWorker(), EnvironmentSecretDeriver("s" * 32),
        CredentialOwnership(), StaticProfiles("http://ordinary-proxy.test:8080"), FixtureLocationProbe(),
    ), card


@pytest.mark.asyncio
async def test_history_limit_keeps_live_cleanup_and_recovery_jobs(deletion_registry):
    service, card = deletion_registry
    await service.create_profile(ProfileInput(name="history"))
    request = JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL)
    await service.submit(request)
    await service.cancel(request.id)
    snapshot = service.repository.snapshot
    original = snapshot.jobs[0]

    def copy(stage, **fields):
        return original.model_copy(update={
            "item": original.item.model_copy(update={"id": uuid4(), "environment_id": uuid4(), "stage": stage}),
            "credential_ciphertext": "", **fields,
        })

    protected = (
        copy("running"), copy("queued"), copy("failed", cleanup_pending=True),
        copy("verification_failed"), copy("completed", email_rebinding_job_id=uuid4()),
        copy("failed", credential_ciphertext="only-recovery-copy"),
    )
    history = tuple(copy("completed") for _ in range(200 - len(protected)))
    await service.repository.save(snapshot.model_copy(update={"jobs": protected + history}))
    fresh = JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL)
    assert isinstance(await service.submit(fresh), Success)
    assert isinstance(await service.submit(fresh), Success)
    jobs = service.repository.snapshot.jobs
    assert jobs[:-1] == protected + history[1:]
    assert jobs[-1].item.id == fresh.id


@pytest.mark.asyncio
async def test_deleted_card_binding_can_be_removed_before_the_same_account_uses_a_new_profile(deletion_registry):
    service, card = deletion_registry
    profile = await service.create_profile(ProfileInput(name="original"))
    assert isinstance(profile, Success)
    submitted = await service.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(submitted, Success)
    await service.cancel(submitted.value.id)
    service.environments.records.pop(card.id)
    replacement = card.model_copy(update={"id": uuid4()})
    service.environments.records[replacement.id] = replacement
    new_profile = await service.create_profile(ProfileInput(name="replacement"))
    assert isinstance(new_profile, Success)
    blocked = await service.submit(JobInput(id=uuid4(), environment_id=replacement.id, credentials=CREDENTIAL))
    assert isinstance(blocked, Failure) and "原卡片已删除" in blocked.message
    removed = await service.delete_profile(profile.value.id)
    assert isinstance(removed, Success)
    assert all(p.id != profile.value.id for p in removed.value.profiles)
    assert len(removed.value.jobs) == 1
    retried = await service.submit(JobInput(id=uuid4(), environment_id=replacement.id, credentials=CREDENTIAL))
    assert isinstance(retried, Success) and retried.value.profile_id == new_profile.value.id


@pytest.mark.asyncio
@pytest.mark.parametrize("stage,cleanup,card_exists", [
    ("queued", False, False), ("running", False, False), ("failed", True, False),
    ("completed", False, True), ("cancelled", False, True),
])
async def test_profile_deletion_preserves_live_bindings_and_unfinished_cleanup(
    deletion_registry, stage, cleanup, card_exists,
):
    service, card = deletion_registry
    profile = await service.create_profile(ProfileInput(name="protected"))
    submitted = await service.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(profile, Success) and isinstance(submitted, Success)
    async with service.repository.transaction() as tx:
        await tx.save(tx.snapshot.model_copy(update={"jobs": tuple(
            row.model_copy(update={"cleanup_pending": cleanup, "item": row.item.model_copy(update={"stage": stage})})
            for row in tx.snapshot.jobs
        )}))
    if not card_exists:
        service.environments.records.pop(card.id)
    assert isinstance(await service.delete_profile(profile.value.id), Failure)
    assert (await service.view()).profiles[0].id == profile.value.id


@pytest.mark.asyncio
async def test_orphaned_fingerprint_migrates_only_to_the_same_account(deletion_registry) -> None:
    service, card = deletion_registry
    profile = await service.create_profile(ProfileInput(name="preserved original"))
    assert isinstance(profile, Success)
    started = await service.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(started, Success)
    bound_digest = (await service.view()).profiles[0].digest
    await service.cancel(started.value.id)
    replacement = card.model_copy(update={"id": uuid4()})
    await service.environments.save(replacement)
    request = JobInput(
        id=uuid4(), environment_id=replacement.id, credentials=CREDENTIAL, reuse_profile_id=profile.value.id,
    )
    assert isinstance(await service.submit(request), Failure)
    await service.environments.delete(card.id)
    assert isinstance(await service.submit(request.model_copy(update={
        "credentials": CREDENTIAL.replace("one@", "other@"),
    })), Failure)
    accepted = await service.submit(request)
    assert isinstance(accepted, Success) and accepted.value.profile_id == profile.value.id
    migrated = (await service.view()).profiles[0]
    assert migrated.digest == bound_digest and migrated.bound_environment_id == replacement.id


@pytest.mark.asyncio
async def test_cancelled_prelogin_reservation_can_be_released_without_deleting_its_card(deletion_registry) -> None:
    service, card = deletion_registry
    profile = await service.create_profile(ProfileInput(name="laboratory"))
    assert isinstance(profile, Success)
    queued = await service.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(queued, Success)
    assert isinstance(await service.release_reservation(profile.value.id), Failure)
    await service.cancel(queued.value.id)
    released = await service.release_reservation(profile.value.id)
    assert isinstance(released, Success) and released.value.profiles[0].bound_environment_id is None
    assert await service.environments.get(card.id) is not None
    retargeted = await service.submit(JobInput(
        id=uuid4(), environment_id=card.id, credentials=CREDENTIAL.replace("one@", "corrected@"),
    ))
    assert isinstance(retargeted, Success) and retargeted.value.profile_id == profile.value.id


@pytest.mark.asyncio
async def test_unused_profile_can_still_be_deleted(deletion_registry):
    service, _ = deletion_registry
    profile = await service.create_profile(ProfileInput(name="unused"))
    assert isinstance(profile, Success)
    result = await service.delete_profile(profile.value.id)
    assert isinstance(result, Success) and result.value.profiles == ()


@pytest.mark.asyncio
async def test_worker_control_hostname_is_a_valid_dns_label(tmp_path: Path) -> None:
    from account_pool.compose_runtime import ComposeRuntime
    from account_pool.oauth_automation.worker import AutomationWorker
    from account_pool.shared.secrets import EnvironmentSecretDeriver
    from test_account_pool import _settings

    def control(request: httpx.Request) -> httpx.Response:
        assert len(request.url.host.encode("idna")) <= 63
        return httpx.Response(200, json={"status": "running", "expires_at": "2099-01-01T00:00:00Z"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(control)) as http:
        worker: Final = AutomationWorker(ComposeRuntime(_settings(tmp_path), EnvironmentSecretDeriver("s" * 32)), http)
        assert (await worker.command(uuid4(), "job-scoped-token-only-" * 2, "status")).status == "running"


class ProfileWorker:
    image: str = IMAGE

    async def generate(self, locale: str, os="linux") -> dict[str, JsonValue]:
        return {"version": "camoufox-0.5.9", "locale": "en-US" if locale == "US" else locale, "os": os, "fingerprint": {"fixture": "external-container-double"}}

    async def self_check(self) -> bool:
        return True


class FixtureLocationProbe:
    async def locate(self, proxy_url):
        from account_pool.isp_probe import ProxyLocation
        return ProxyLocation(
            exit_ip="8.8.8.8", country_code="US", country="United States", timezone="America/Los_Angeles",
        )


@pytest.fixture
async def registry():
    url: Final = os.environ.get("OAUTH_AUTOMATION_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("requires dedicated OAUTH_AUTOMATION_TEST_DATABASE_URL")
    assert url.endswith("/oauth_automation_test"), "refuse to clear a non-test database"
    store: Final = PostgresAutomationRepository(url)
    await store.initialize()
    async with await psycopg.AsyncConnection.connect(url) as connection:
        await connection.execute("DELETE FROM account_pool_oauth_automation")
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None).model_copy(
        update={"proxy_profile_id": "ordinary-proxy", "credential_fingerprints": (), "oauth_state": None},
    )
    environments: Final = MemoryRepository(record)
    registry: Final = AutomationRegistry(
        store, environments, ProfileWorker(), EnvironmentSecretDeriver("s" * 32), CredentialOwnership(),
        StaticProfiles("http://ordinary-proxy.test:8080"), FixtureLocationProbe(),
    )
    return registry, record


@pytest.mark.asyncio
async def test_new_card_intent_is_durable_before_provisioning(memory_execution) -> None:
    from account_pool.oauth_automation.api import create_automation_router
    from fastapi import FastAPI

    registry, _, _, runner, _, _, starts, _, existing = memory_execution
    await registry.cancel(existing.value.id)
    await registry.create_profile(ProfileInput(name="available"))
    app = FastAPI()
    app.include_router(create_automation_router(runner, lambda: None))
    operation = str(uuid4())
    body = {
        "id": operation, "environment_id": operation,
        "credentials": CREDENTIAL.replace("one@", "draft@"),
        "draft": {"name": "queued draft", "proxy_profile_id": "ordinary-proxy"},
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://manager.test") as client:
        first = await client.post("/api/oauth-automation/jobs", json=body)
        assert first.status_code == 202, first.text
        duplicate = await client.post("/api/oauth-automation/jobs", json=body)
        assert first.json() == duplicate.json()
        changed = await client.post("/api/oauth-automation/jobs", json={
            **body, "draft": {**body["draft"], "name": "another intent"},
        })
        assert changed.status_code == 409
    assert first.json()["environment_id"] == operation
    assert first.json()["draft_pending"] is True
    assert len(await registry.environments.list()) == 1 and not starts


@pytest.mark.asyncio
async def test_retries_keep_the_account_fingerprint_and_never_take_another_accounts_environment(registry) -> None:
    service, card = registry
    profile: Final = await service.create_profile(ProfileInput(name="Linux 01", locale="en-US"))
    assert isinstance(profile, Success)
    submitted: Final = await service.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(submitted, Success)
    assert submitted.value.profile_id == profile.value.id
    assert "test-only-password" not in (await service.view()).model_dump_json()
    await service.cancel(submitted.value.id)
    retry: Final = await service.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(retry, Success)
    assert retry.value.profile_id == profile.value.id
    other: Final = card.model_copy(update={"id": uuid4()})
    service.environments.records[other.id] = other
    blocked: Final = await service.submit(JobInput(
        id=uuid4(), environment_id=other.id,
        credentials="two@example.test----test-only-password----GEZDGNBVGY3TQOJQ",
    ))
    assert isinstance(blocked, Failure)
    assert "指纹" in blocked.message
    assert len((await service.view()).jobs) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("country", "locale", "timezone"), [
    ("US", "en-US", "America/Los_Angeles"),
    ("DE", "de-DE", "Europe/Berlin"),
    ("HK", "zh-HK", "Asia/Hong_Kong"),
    ("UA", "uk-UA", "Europe/Kyiv"),
    ("NZ", "NZ", "Pacific/Auckland"),
])
async def test_new_accounts_match_proxy_once_and_keep_the_location_on_retry(registry, country, locale, timezone) -> None:
    from account_pool.isp_probe import ProxyLocation
    from test_account_pool import StaticProfiles

    service, card = registry
    lookups = []

    class LocationProbe:
        async def locate(self, proxy_url):
            lookups.append(proxy_url)
            return ProxyLocation(
                exit_ip="8.8.8.8", country_code=country, country=country, timezone=timezone,
            )

    configured = replace(
        service, proxy_profiles=StaticProfiles("http://selected-proxy.test:8080"), location_probe=LocationProbe(),
    )
    await configured.create_profile(ProfileInput(name="auto"))
    first = await configured.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(first, Success)
    profile = (await configured.view()).profiles[0]
    assert profile.location.country_code == country
    assert profile.location.timezone == timezone
    assert profile.matched_locale == locale
    digest = profile.digest
    await configured.cancel(first.value.id)
    again = await configured.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(again, Success)
    assert (await configured.view()).profiles[0].digest == digest
    assert lookups == ["http://selected-proxy.test:8080"]
    saved = (await configured.repository.read()).profiles[0].data
    assert saved["locale"] == locale
    assert saved["timezone"] == timezone


@pytest.mark.asyncio
async def test_profile_language_presets_and_manual_locale_use_one_contract(deletion_registry) -> None:
    from pydantic import ValidationError

    service, _ = deletion_registry
    presets = (await service.view()).locale_presets
    assert set(presets) == {
        "en-US", "en-GB", "zh-CN", "ja-JP", "pt-BR", "es-AR", "en-AU", "en-CA",
        "zh-TW", "zh-HK", "de-DE", "fr-FR", "ru-RU", "ko-KR", "en-SG", "tr-TR", "uk-UA",
    }
    for locale in (*presets, "it-IT"):
        created = await service.create_profile(ProfileInput(name=locale, locale=locale, auto_match_proxy=False))
        assert isinstance(created, Success) and created.value.locale == locale
    for invalid in ("DE", "uk-ua", "de_DE", "ja-JP/extra"):
        with pytest.raises(ValidationError):
            ProfileInput(name="invalid", locale=invalid, auto_match_proxy=False)


@pytest.mark.asyncio
async def test_location_failure_does_not_bind_profile_save_credentials_or_queue_login(registry) -> None:
    service, card = registry

    class UnavailableLocation:
        async def locate(self, proxy_url):
            raise httpx.ConnectError("private-proxy-user:private-proxy-password")

    configured = replace(service, location_probe=UnavailableLocation())
    await configured.create_profile(ProfileInput(name="auto"))
    before = (await configured.view()).profiles[0]
    result = await configured.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(result, Failure)
    assert "匹配失败" in result.message
    assert "private-proxy" not in result.message
    after = await configured.view()
    assert after.jobs == ()
    assert after.profiles[0] == before
    assert (await configured.repository.read()).profiles[0].account_digest is None


@pytest.mark.asyncio
async def test_manual_and_legacy_profiles_keep_their_original_fingerprint(registry) -> None:
    from account_pool.oauth_automation.models import ProfileView

    service, card = registry

    class ForbiddenLookup:
        async def locate(self, proxy_url):
            pytest.fail("manual or legacy profiles must not perform a location lookup")

    configured = replace(service, location_probe=ForbiddenLookup())
    created = await configured.create_profile(ProfileInput(name="existing", locale="zh-CN", auto_match_proxy=False))
    assert isinstance(created, Success)
    legacy = ProfileView.model_validate(created.value.model_dump(exclude={"auto_match_proxy", "location", "matched_locale"}))
    assert legacy.auto_match_proxy is False
    assert isinstance(await configured.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL)), Success)
    bound = (await configured.view()).profiles[0]
    assert bound.digest == created.value.digest
    assert bound.locale == "zh-CN"
    assert bound.location is None


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ("linux", "windows", "macos"))
async def test_selected_browser_system_is_saved_and_kept_when_matching_proxy(registry, platform) -> None:
    service, card = registry
    created = await service.create_profile(ProfileInput(name="system", os=platform))
    assert isinstance(created, Success)
    assert created.value.os == platform
    submitted = await service.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(submitted, Success)
    saved = (await service.repository.read()).profiles[0]
    assert saved.item.os == platform
    assert saved.data["os"] == platform
    digest = saved.item.digest
    await service.cancel(submitted.value.id)
    assert isinstance(await service.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL)), Success)
    assert (await service.view()).profiles[0].digest == digest


@pytest.mark.asyncio
async def test_worker_ownership_excludes_another_python_process(registry) -> None:
    service, _ = registry
    child: Final = """
import asyncio, os, sys
from account_pool.oauth_automation.repository import PostgresAutomationRepository
async def main():
    store = PostgresAutomationRepository(os.environ['OAUTH_AUTOMATION_TEST_DATABASE_URL'])
    async with store.worker_lock() as acquired:
        print('acquired' if acquired else 'blocked', flush=True)
        await asyncio.to_thread(sys.stdin.readline)
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
asyncio.run(main())
"""
    process: Final = subprocess.Popen(
        [sys.executable, "-c", child], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert process.stdout is not None and process.stdin is not None
    try:
        assert (await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), timeout=15)).strip() == "acquired"
        async with service.repository.worker_lock() as acquired:
            assert not acquired
        process.stdin.write("release\n")
        process.stdin.flush()
        assert await asyncio.wait_for(asyncio.to_thread(process.wait), timeout=10) == 0
        async with service.repository.worker_lock() as acquired:
            assert acquired
    finally:
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.wait)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()


@pytest.mark.asyncio
async def test_duplicate_job_id_does_not_enqueue_or_rebind_twice(registry) -> None:
    service, card = registry
    await service.create_profile(ProfileInput(name="Linux"))
    request: Final = JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL)
    first: Final = await service.submit(request)
    second: Final = await service.submit(request)
    assert isinstance(first, Success) and isinstance(second, Success) and first.value == second.value
    assert len((await service.view()).jobs) == 1
    assert isinstance(await service.submit(request.model_copy(update={"environment_id": uuid4()})), Failure)


@pytest.mark.asyncio
async def test_manual_authorization_cannot_clear_a_card_owned_by_a_running_automation(tmp_path: Path) -> None:
    operation: Final = "automation:00000000000000000000000000000001:1"
    card: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None).model_copy(
        update={"oauth_automation_operation": operation},
    )
    cli: Final = FakeCLIProxy()
    service: Final = _service(card, cli, tmp_path)
    result: Final = await service.authorize_environment(card.id)
    assert isinstance(result, Failure)
    assert "自动化" in result.message
    assert (await service.get_environment(card.id)).value.id == card.id


@pytest.fixture
def authorized_email() -> str:
    return "one@example.test"


@asynccontextmanager
async def _execution(registry_data, tmp_path: Path, authorized_email: str, *, use_staging: bool = False):
    from account_pool.channels.cliproxyapi.channel import CLIProxyAPIChannel
    from account_pool.compose_runtime import ComposeRuntime
    from account_pool.controlled_oauth_browser import ControlledOAuthBrowser
    from account_pool.oauth_automation.runner import AutomationRunner
    from account_pool.oauth_automation.worker import AutomationWorker
    from account_pool.oauth_browser import OAuthBrowserSessionService
    from account_pool.service import EnvironmentService
    from test_account_pool import FakeRuntime, StaticProfiles, _fake_channels, _settings
    from test_oauth_browser_api import MemoryBrowserSessions

    registry_service, card = registry_data
    profiles: Final = StaticProfiles("http://ordinary-proxy.test:8080")
    commands: Final[list[str]] = []

    class CredentialCLI(FakeCLIProxy):
        async def start_authorization(self, record):
            started = await super().start_authorization(record)
            return replace(started, staged=True) if use_staging else started

        async def submit_callback(self, record, callback):
            if use_staging:
                commands.append("oauth-callback")
            await super().submit_callback(record, callback)

        async def read_account(self, record, *, refresh_quota=False):
            observed = await super().read_account(record, refresh_quota=refresh_quota)
            return observed.model_copy(update={
                "credential_email": authorized_email, "credential_fingerprints": ("fixture-credential-owner",),
                "enabled_models": record.enabled_models or observed.enabled_models,
                "model_cooldowns": record.model_cooldowns,
            })

    cli: Final = CredentialCLI()
    class DraftRuntime(FakeRuntime):
        async def provision(self, record):
            if "fail-draft-once" in commands and "draft-provision-failed" not in commands:
                commands.append("draft-provision-failed")
                raise RuntimeError("fixture partial provisioning")
            await super().provision(record)

    runtime: Final = DraftRuntime()
    class StagedChannel(FakeChannel, CLIProxyAPIChannel):
        async def staged_oauth_content(self, record):
            commands.append("read-staged")
            return b"synthetic-stage" if "staged-on-disk" in commands else None

        async def activate_staged_oauth(self, record, content):
            assert content == b"synthetic-stage"
            commands.append("activate-staged")
            if "staged-token-rejected" in commands:
                from account_pool.channels.cliproxyapi.protocol import (
                    StagedOAuthProbeFailure,
                )

                raise StagedOAuthProbeFailure("authentication_failed", "fixture rejected")

        async def authorization_status(self, record, state):
            return "error:fixture-exchange-failed" if use_staging else await super().authorization_status(record, state)

        async def oauth_runtime_matches(self, record):
            commands.append("read-live")
            return "unexpected-live-credential" not in commands

        async def cancel_oauth_session(self, record, state):
            if use_staging:
                commands.append("fence-oauth")
                if "staged-on-disk" in commands:
                    commands.remove("staged-on-disk")
            await super().cancel_oauth_session(record, state)

    channels = _fake_channels(runtime, cli)
    if use_staging:
        channels = replace(channels, implementations={ChannelKind.CLIPROXYAPI: StagedChannel(runtime, cli)})
    manager: Final = EnvironmentService(
        settings=_settings(tmp_path), repository=registry_service.environments, runtime=runtime,
        cli_proxy=cli, proxy_profiles=profiles, secrets=registry_service.secrets,
        channels=channels, ownership=registry_service.ownership,
    )
    starts: Final[list[object]] = []
    removals: Final[list[object]] = []

    class BrowserProcess:
        async def start_oauth_browser(self, session, **kwargs):
            assert kwargs["automation"].fingerprint_json
            starts.append(session.id)

        async def remove_oauth_browser(self, session_id):
            removals.append(session_id)

    browser: Final = ControlledOAuthBrowser(
        registry_service.environments, profiles,
        OAuthBrowserSessionService(MemoryBrowserSessions.create(), fingerprint_key=b"test-only-automation-browser-key"),
        BrowserProcess(), manager, registry_service.ownership,
    )
    async def external_worker(request: httpx.Request) -> httpx.Response:
        import json
        if request.url.path.endswith("/chat/completions"):
            commands.append("chat")
            if "inference-denied" in commands:
                return httpx.Response(401)
            while "hold-chat" in commands:
                await asyncio.sleep(0.02)
            if "inference-down" in commands:
                return httpx.Response(503, json={"error": {"message": "private-upstream-body-must-not-be-shown"}})
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "Hello"}}]})
        if request.url.path.endswith("/responses"):
            commands.append("responses")
            if "inference-down" in commands:
                return httpx.Response(503, json={"error": {"message": "private-upstream-body-must-not-be-shown"}})
            return httpx.Response(200, json={"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}]})
        payload = json.loads(request.content)
        action = payload["action"]
        if action == "start":
            assert payload["credentials"] == CREDENTIAL
        commands.append(action)
        if action == "script_check":
            assert set(payload) == {"action", "sha256"}
            if "reject-script" in commands:
                return httpx.Response(409, json={"error": "unverified"})
            return httpx.Response(200, json={"sha256": payload["sha256"]})
        if action == "status" and "fixture-waiting" in commands:
            assert request.headers["X-OAuth-Diagnostics"] == "1"
            return httpx.Response(200, json={
                "status": "waiting", "reason": "verification_required", "expires_at": "2099-01-01T00:00:00Z",
                "diagnostic": (
                    {"step": "password", "reason": "fixture-secret-not-a-reason"}
                    if "unsafe-diagnostic" in commands
                    else {"step": "password", "reason": reason, "http_status": 200}
                    if (reason := next((entry for entry in commands if entry.startswith("form_")), None))
                    else {"step": "email_verification", "reason": "email_verification", "http_status": 200}
                    if "email-verification" in commands
                    else {"step": "password", "reason": "browser_security_challenge", "http_status": 403}
                ),
            })
        return httpx.Response(200, json={"status": "manual" if action == "takeover" else "running", "reason": None, "expires_at": "2099-01-01T00:00:00Z"})

    await registry_service.create_profile(ProfileInput(name="test Linux"))
    submitted: Final = await registry_service.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(submitted, Success)
    async with httpx.AsyncClient(transport=httpx.MockTransport(external_worker)) as http:
        worker: Final = AutomationWorker(ComposeRuntime(_settings(tmp_path).model_copy(update={"oauth_browser_image": IMAGE}), registry_service.secrets), http)
        runner: Final = AutomationRunner(registry_service, browser, worker)
        yield registry_service, card, manager, runner, browser, commands, starts, removals, submitted


@pytest.fixture
async def execution(registry, tmp_path: Path, authorized_email: str):
    async with _execution(registry, tmp_path, authorized_email) as case:
        yield case


@pytest.fixture
async def memory_execution(deletion_registry, tmp_path: Path, authorized_email: str):
    async with _execution(deletion_registry, tmp_path, authorized_email) as case:
        yield case


@pytest.mark.asyncio
async def test_failed_draft_provisioning_retries_the_same_card(memory_execution) -> None:
    from account_pool.oauth_automation.models import AutomationDraft, AutomationSettings

    registry, _, _, runner, _, commands, starts, _, old = memory_execution
    await registry.cancel(old.value.id)
    assert isinstance(await registry.release_reservation(old.value.profile_id), Success)
    operation_id = uuid4()
    queued = await registry.submit(JobInput(
        id=operation_id, environment_id=operation_id, credentials=CREDENTIAL,
        draft=AutomationDraft(name="Recoverable draft", proxy_profile_id="ordinary-proxy"),
    ))
    assert isinstance(queued, Success) and queued.value.draft_pending
    checked = await registry.self_check()
    assert isinstance(checked, Success)
    await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)
    commands.append("fail-draft-once")
    await runner.run_once()
    assert "draft-provision-failed" in commands and not starts
    assert (await registry.environments.get(operation_id)).status is EnvironmentStatus.ERROR
    assert isinstance(await runner.action(operation_id, "retry"), Success)
    await runner.run_once()
    assert starts and commands.count("start") == 1
    assert len(await registry.environments.list()) == 2
    job = next(job for job in (await registry.view()).jobs if job.id == operation_id)
    assert job.stage == "running" and job.environment_id == operation_id and not job.draft_pending


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ("missing", "saved", "rejected"))
async def test_consumed_callback_recovers_original_card_without_replaying_code(
    deletion_registry, tmp_path, outcome,
) -> None:
    from account_pool.domain import OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings

    async with _execution(deletion_registry, tmp_path, "one@example.test", use_staging=True) as case:
        registry, card, manager, runner, _, commands, starts, _, submitted = case
        checked = await registry.self_check()
        assert isinstance(checked, Success)
        await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)
        await runner.run_once()
        first = await registry.environments.get(card.id)
        assert first.oauth_state and first.oauth_staged
        callback = OAuthCallback(state=first.oauth_state, code="fixture-once")
        assert isinstance(await manager.submit_oauth_callback(callback, card.id), Success)
        if outcome == "rejected":
            commands.extend(("staged-on-disk", "staged-token-rejected"))
        await runner.run_once()
        terminal = (await registry.view()).jobs[0]
        assert terminal.stage == "verification_failed" and terminal.callback_consumed and not terminal.credentials_saved
        assert isinstance(await manager.submit_oauth_callback(callback, card.id), Failure)
        if outcome == "saved":
            commands.append("staged-on-disk")
        elif outcome == "missing":
            commands.append("unexpected-live-credential")
            assert isinstance(await runner.action(submitted.value.id, "retry"), Failure)
            assert len(starts) == 1
            commands.remove("unexpected-live-credential")
        else:
            assert "fence-oauth" in commands and "staged-on-disk" not in commands
            assert (await registry.environments.get(card.id)).oauth_provider_state is None
        recovery = await runner.action(submitted.value.id, "retry")
        assert isinstance(recovery, Success)
        assert recovery.value.environment_id == card.id
        if outcome == "saved":
            assert recovery.value.stage == "validating" and recovery.value.credentials_saved
            assert commands.count("activate-staged") == 1 and len(starts) == 1
        else:
            assert recovery.value.stage == "queued" and not recovery.value.callback_consumed
            assert commands.count("read-live") == 3 and "fence-oauth" in commands
            await runner.run_once()
            second = await registry.environments.get(card.id)
            assert second.oauth_state and second.oauth_state != first.oauth_state and len(starts) == 2
        assert commands.count("oauth-callback") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("fixture", "expected", "hint"), [
    ("email-verification", ("email_verification", "email_verification", 200), "邮箱验证码"),
    ("security-challenge", ("password", "browser_security_challenge", 403), "人机验证"),
    ("unsafe-diagnostic", ("login", "verification_required", None), "查看画面"),
    ("form_fill_timeout", ("password", "form_fill_timeout", 200), "填写表单超时"),
    ("form_fill_failed", ("password", "form_fill_failed", 200), "填写表单失败"),
    ("form_submit_timeout", ("password", "form_submit_timeout", 200), "提交表单超时"),
    ("form_submit_failed", ("password", "form_submit_failed", 200), "提交表单失败"),
])
async def test_runner_records_waiting_phase_once_without_raw_worker_text(memory_execution, fixture, expected, hint) -> None:
    from account_pool.error_logs import ErrorLogRecord
    from account_pool.manager_logs import ManagerLogQuery, ManagerLogs
    from account_pool.oauth_automation.models import AutomationSettings

    registry, card, _, runner, _, commands, starts, _, _ = memory_execution
    class LogStore:
        events: tuple[ErrorLogRecord, ...] = ()

        async def append(self, event: ErrorLogRecord) -> None:
            self.events += (event,)

        async def query_browser_logs(self, query: ManagerLogQuery) -> tuple[ErrorLogRecord, ...]:
            return tuple(
                event for event in reversed(self.events)
                if event.session_id == str(query.session_id) and event.card_id == query.card_id
            )[: query.limit + 1]

        async def delete_browser_logs(self, before: datetime) -> int:
            raise AssertionError("recording should not prune events")

    logs: Final = ManagerLogs(LogStore(), registry.environments)
    checked: Final = await registry.self_check()
    assert isinstance(checked, Success)
    saved: Final = await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)
    assert isinstance(saved, Success)
    observer: Final = replace(runner, record_diagnostic=logs.record)
    await observer.run_once()
    commands.extend(("fixture-waiting", fixture))
    await observer.run_once()
    await observer.run_once()
    job = (await registry.view()).jobs[0]
    assert job.stage == "waiting" and hint in job.message and "fixture-secret" not in job.message
    assert not job.credentials_saved and not job.callback_consumed and not {"chat", "responses"}.intersection(commands)
    result: Final = await logs.list(ManagerLogQuery(card_id=card.id, session_id=starts[0]))
    waiting: Final = [(item.step, item.reason, item.http_status) for item in result.items if item.state == "waiting"]
    assert waiting == [expected]
    assert commands.count("start") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("verified_worker", [False, True])
async def test_publish_login_folder_and_attest_before_sending_login(memory_execution, tmp_path, verified_worker):
    from base64 import b64encode

    from account_pool.oauth_automation.api import create_automation_router
    from account_pool.oauth_automation.login_scripts import LoginScriptStore
    from account_pool.oauth_automation.models import AutomationSettings
    from fastapi import FastAPI, Header, HTTPException

    registry, _, _, runner, _, commands, _, _, _ = memory_execution
    key = "fixture-operator-only-" * 2
    store = LoginScriptStore(tmp_path / "scripts.json", key)
    registry = replace(registry, login_scripts=store)
    runner = replace(runner, registry=registry)
    app = FastAPI()

    def authorize(authorization: str = Header(default="")):
        if authorization != "Bearer local-admin":
            raise HTTPException(403)

    app.include_router(create_automation_router(runner, authorize))
    url = "/api/oauth-automation/login-script"
    headers = {"Authorization": "Bearer local-admin"}
    bundle = {
        "entrypoint": "nested/entry.mjs",
        "files": [
            {"path": "nested/entry.mjs", "data": b64encode(b"export function automateLogin() {}").decode()},
            {"path": "nested/new_helper.mjs", "data": b64encode(b"export const value = 1;").decode()},
            {"path": "extra.json", "data": "e30="},
        ],
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://manager.test") as client:
        unauthorized = await client.put(url, json={"publisher_key": key, "package": bundle})
        assert unauthorized.status_code == 403
        rejected = await client.put(url, headers=headers, json={"publisher_key": "x" * 40, "package": bundle})
        assert rejected.status_code == 409 and not store.path.exists()
        uploaded = await client.put(url, headers=headers, json={"publisher_key": key, "package": bundle})
        assert uploaded.status_code == 200 and uploaded.headers["cache-control"] == "no-store"
        active = uploaded.json()["active"]
        assert active["entrypoint"] == "nested/entry.mjs" and active["file_count"] == 3
        assert key not in uploaded.text and "extra.json" not in uploaded.text and "data" not in uploaded.text
        traversal = dict(bundle, files=[*bundle["files"], {"path": "../escape", "data": "e30="}])
        malformed = await client.put(url, headers=headers, json={"publisher_key": key, "package": traversal})
        assert malformed.status_code == 422
        assert (await client.get(url, headers=headers)).json()["active"] == active

        await registry.self_check()
        await registry.save_settings(AutomationSettings(enabled=True), (await registry.view()).version)
        if not verified_worker:
            commands.append("reject-script")
        await runner.run_once()
        job = (await registry.view()).jobs[0]
        assert "script_check" in commands
        if verified_worker:
            assert commands.index("script_check") < commands.index("start") and job.stage == "running"
        else:
            assert "start" not in commands and not job.credentials_saved and job.stage == "failed"
        reset = await client.put(url, headers=headers, json={"publisher_key": key, "package": None})
        assert reset.status_code == 200 and reset.json()["active"] is None and not store.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ("cancel", "callback"))
async def test_runner_is_disabled_by_default_and_restarts_without_resubmitting_login(execution, finish: str) -> None:
    from account_pool.domain import OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings
    from account_pool.oauth_automation.runner import AutomationRunner
    registry_service, card, manager, runner, browser, commands, starts, removals, submitted = execution
    await runner.run_once()
    assert starts == []
    await registry_service.self_check()
    view: Final = await registry_service.view()
    assert isinstance(await registry_service.save_settings(AutomationSettings(enabled=True), view.version), Success)
    await asyncio.gather(runner.run_once(), runner.run_once())
    assert len(starts) == 1
    assert commands.count("start") == 1


    assert (await registry_service.view()).jobs[0].stage == "running"
    await AutomationRunner(registry_service, browser, runner.worker).run_once()
    assert commands.count("start") == 1
    if finish == "callback":
        pending: Final = await registry_service.environments.get(card.id)
        assert isinstance(await manager.submit_oauth_callback(OAuthCallback(state=pending.oauth_state, code="one-use-fixture-code"), card.id), Success)
        await runner.run_once()
        completed: Final = (await registry_service.view()).jobs[0]
        assert completed.stage == "completed"
        assert completed.callback_consumed and completed.credentials_saved
        assert completed.chat_verified and completed.responses_verified
        assert commands.count("start") == commands.count("chat") == commands.count("responses") == 1
        assert (await registry_service.environments.get(card.id)).oauth_automation_operation is None
        return
    await registry_service.cancel(submitted.value.id)
    await runner.run_once()
    assert (await registry_service.view()).jobs[0].stage == "cancelled"
    assert starts[0] in removals
    assert (await registry_service.environments.get(card.id)).oauth_automation_operation is None


@pytest.mark.asyncio
async def test_cancel_during_inference_aborts_without_starting_responses(execution) -> None:
    from account_pool.domain import OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings
    service, card, manager, runner, browser, commands, starts, removals, submitted = execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    pending: Final = await service.environments.get(card.id)
    await manager.submit_oauth_callback(OAuthCallback(state=pending.oauth_state, code="one-use-test-code"), card.id)
    commands.append("hold-chat")
    advancing: Final = asyncio.create_task(runner.run_once())
    async with asyncio.timeout(2):
        while "chat" not in commands:
            await asyncio.sleep(0.02)
    await service.cancel(submitted.value.id)
    await asyncio.wait_for(advancing, timeout=2)
    assert (await service.view()).jobs[0].stage == "cancelled"
    assert "responses" not in commands
    assert (await service.environments.get(card.id)).oauth_automation_operation is None


@pytest.mark.asyncio
@pytest.mark.parametrize("deadline", ("total", "human"))
async def test_expired_run_cleans_up_without_replaying_login(execution, deadline: str) -> None:
    from account_pool.oauth_automation.models import AutomationSettings
    from account_pool.oauth_automation.runner import AutomationRunner

    service, card, manager, runner, browser, commands, starts, removals, submitted = execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    running: Final = (await service.view()).jobs[0]
    assert running.expires_at is not None
    if deadline == "human":
        await runner.action(running.id, "takeover")
        waiting: Final = (await service.view()).jobs[0]
        assert waiting.human_expires_at is not None
        expiry: Final = waiting.human_expires_at
    else:
        expiry = running.expires_at
    after: Final = AutomationRunner(service, browser, runner.worker, clock=lambda: expiry + timedelta(seconds=1))
    await after.run_once()
    assert (await service.view()).jobs[0].stage == "expired"
    assert commands.count("start") == len(starts) == 1 and starts[0] in removals
    assert (await service.environments.get(card.id)).oauth_automation_operation is None


@pytest.mark.asyncio
async def test_restart_with_unknown_inference_result_requires_explicit_verification_retry(execution) -> None:
    from account_pool.domain import OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings
    from account_pool.oauth_automation.runner import AutomationRunner

    service, card, manager, runner, browser, commands, starts, removals, submitted = execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    pending: Final = await service.environments.get(card.id)
    await manager.submit_oauth_callback(OAuthCallback(state=pending.oauth_state, code="one-use-test-code"), card.id)
    async with service.repository.transaction() as tx:
        row: Final = tx.snapshot.jobs[0]
        interrupted: Final = row.model_copy(update={"verification_started": True, "item": row.item.model_copy(update={"stage": "verifying"})})
        await tx.save(tx.snapshot.model_copy(update={"jobs": (interrupted,)}))
    await AutomationRunner(service, browser, runner.worker).run_once()
    failed: Final = (await service.view()).jobs[0]
    assert failed.stage == "verification_failed" and failed.credentials_saved
    assert commands.count("start") == len(starts) == 1
    assert "chat" not in commands and "responses" not in commands


@pytest.mark.asyncio
@pytest.mark.parametrize("authorized_email", ("other@example.test",))
async def test_mismatched_callback_account_disables_card_before_finishing(execution, tmp_path: Path) -> None:
    from account_pool.channels.cliproxyapi.channel import CLIProxyAPIChannel
    from account_pool.domain import OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings
    from test_account_pool import _settings

    service, card, manager, runner, browser, commands, starts, removals, submitted = execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    pending: Final = await service.environments.get(card.id)
    assert isinstance(
        await manager.submit_oauth_callback(OAuthCallback(state=pending.oauth_state, code="one-use-test-code"), card.id),
        Success,
    )
    native: Final = CLIProxyAPIChannel(_settings(tmp_path), service.secrets, ownership=service.ownership)
    try:
        awaiting_identity: Final = await service.environments.get(card.id)
        assert awaiting_identity.oauth_automation_operation is not None
        assert not native.gateway(awaiting_identity).routable
    finally:
        await native.close()
    await runner.run_once()
    failed: Final = (await service.view()).jobs[0]
    blocked: Final = await service.environments.get(card.id)
    assert failed.stage == "verification_failed" and failed.credentials_saved
    assert blocked.credential_email == "other@example.test"
    assert blocked.credential_fingerprints and blocked.auth_file_name
    assert blocked.oauth_automation_operation is None
    assert not blocked.enabled and blocked.status is EnvironmentStatus.DISABLED
    native_after: Final = CLIProxyAPIChannel(_settings(tmp_path), service.secrets, ownership=service.ownership)
    try:
        assert not native_after.gateway(blocked).routable
    finally:
        await native_after.close()
    await manager.get_environment(card.id)
    assert not (await service.environments.get(card.id)).enabled
    assert "chat" not in commands and "responses" not in commands


@pytest.mark.asyncio
async def test_admin_api_is_default_off_authenticated_and_never_echoes_credentials(execution) -> None:
    from account_pool.oauth_automation.api import create_automation_router
    from fastapi import FastAPI, Header, HTTPException

    registry_service, card, manager, runner, browser, commands, starts, removals, submitted = execution

    def authorize(authorization: str = Header(default="")) -> None:
        if authorization != "Bearer isolated-admin-only":
            raise HTTPException(401, "unauthorized")

    app: Final = FastAPI()
    app.include_router(create_automation_router(runner, authorize))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://manager.test") as client:
        assert (await client.get("/api/oauth-automation")).status_code == 401
        headers: Final = {"Authorization": "Bearer isolated-admin-only"}
        view: Final = await client.get("/api/oauth-automation", headers=headers)
        assert view.status_code == 200 and view.json()["settings"]["enabled"] is False
        assert view.headers["cache-control"] == "no-store"
        assert "test-only-password" not in view.text and "account_digest" not in view.text
        invalid: Final = await client.post("/api/oauth-automation/jobs", headers=headers, json={"id": "invalid", "credentials": CREDENTIAL})
        assert invalid.status_code == 422 and "test-only-password" not in invalid.text
        blocked: Final = await client.put("/api/oauth-automation/settings", headers=headers, json={"version": view.json()["version"], "settings": {"enabled": True}})
        assert blocked.status_code == 409
        checked: Final = await client.post("/api/oauth-automation/self-check", headers=headers)
        assert checked.status_code == 200 and checked.json()["image_checked"] is True
        enabled: Final = await client.put("/api/oauth-automation/settings", headers=headers, json={"version": checked.json()["version"], "settings": {"enabled": True}})
        assert enabled.status_code == 200 and enabled.json()["settings"]["enabled"] is True


@pytest.mark.asyncio
async def test_saved_login_can_be_reauthorized_without_resending_credentials(memory_execution) -> None:
    from account_pool.domain import CredentialRefreshStatus, OAuthCallback
    from account_pool.oauth_automation.api import create_automation_router
    from account_pool.oauth_automation.models import AutomationSettings
    from fastapi import FastAPI

    service, card, manager, runner, _, commands, starts, _, submitted = memory_execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    pending = await service.environments.get(card.id)
    assert pending.oauth_state is not None, (await service.view()).jobs[0].message
    assert isinstance(await manager.submit_oauth_callback(
        OAuthCallback(state=pending.oauth_state, code="first-fixture-code"), card.id,
    ), Success)
    await runner.run_once()
    first = (await service.view()).jobs[0]
    assert first.stage == "completed"

    app = FastAPI()
    app.include_router(create_automation_router(runner, lambda: None))
    path = f"/api/oauth-automation/environments/{card.id}/reauthorize"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://manager.test") as client:
        ready = await service.environments.get(card.id)
        other = ready.model_copy(update={"id": uuid4()})
        await service.environments.save(other)
        empty = await client.post(f"/api/oauth-automation/environments/{other.id}/reauthorize")
        assert empty.status_code == 202 and empty.json() is None
        assert len((await service.view()).jobs) == 1
        await service.environments.save(ready.model_copy(update={
            "status": EnvironmentStatus.ERROR,
            "credential_email": "another@example.test",
            "credential_refresh": CredentialRefreshStatus(schedule_reason="reauthorization_required"),
        }))
        assert (await client.post(path)).status_code == 409
        await service.environments.save(ready.model_copy(update={"manual_cooldown": True}))
        assert (await client.post(path)).status_code == 409
        await service.environments.save(ready)
        response = await client.post(path)
        duplicate = await client.post(path)
        assert response.status_code == duplicate.status_code == 202
        assert response.json() == duplicate.json()
        assert response.json()["stage"] == "queued"
        assert response.json()["profile_id"] == str(submitted.value.profile_id)
        assert "test-only-password" not in response.text and "credential_ciphertext" not in response.text
        assert (await service.environments.get(card.id)).auth_file_name == ready.auth_file_name

    await runner.run_once()
    second = await service.environments.get(card.id)
    assert second.oauth_state != pending.oauth_state and second.status is EnvironmentStatus.AWAITING_AUTHORIZATION
    assert len(starts) == commands.count("start") == 2
    assert isinstance(await manager.submit_oauth_callback(
        OAuthCallback(state=second.oauth_state, code="second-fixture-code"), card.id,
    ), Success)
    await runner.run_once()
    renewed = (await service.view()).jobs[-1]
    assert renewed.stage == "completed" and renewed.credentials_saved
    assert renewed.chat_verified and renewed.responses_verified


@pytest.mark.asyncio
async def test_history_deletion_does_not_forget_verified_login(memory_execution) -> None:
    from account_pool.domain import CredentialRefreshStatus, OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings

    registry, card, manager, runner, _, commands, _, _, submitted = memory_execution
    checked = await registry.self_check()
    assert isinstance(checked, Success)
    await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)
    await runner.run_once()
    pending = await registry.environments.get(card.id)
    assert pending.oauth_state
    assert isinstance(await manager.submit_oauth_callback(
        OAuthCallback(state=pending.oauth_state, code="fixture-once"), card.id,
    ), Success)
    await runner.run_once()
    assert (await registry.view()).jobs[0].stage == "completed"
    assert isinstance(await registry.delete_job(submitted.value.id), Success)
    assert not (await registry.view()).jobs
    ready = await registry.environments.get(card.id)
    await registry.environments.save(ready.model_copy(update={
        "status": EnvironmentStatus.ERROR,
        "credential_refresh": CredentialRefreshStatus(schedule_reason="reauthorization_required"),
    }))
    reauthorized = await registry.reauthorize(card.id)
    assert isinstance(reauthorized, Success) and reauthorized.value is not None
    assert reauthorized.value.environment_id == card.id
    assert reauthorized.value.profile_id == submitted.value.profile_id
    assert commands.count("start") == 1
    await registry.cancel(reauthorized.value.id)
    erased = await registry.forget_login(reauthorized.value.profile_id)
    assert isinstance(erased, Success) and not erased.value.profiles[0].login_saved
    assert len(erased.value.jobs) == 1
    assert (await registry.environments.get(card.id)).auth_file_name == ready.auth_file_name
    assert (await registry.reauthorize(card.id)).value is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["inference-down", "inference-denied"])
async def test_only_temporary_model_check_failure_is_advisory(memory_execution, failure, tmp_path):
    from account_pool.channels.cliproxyapi.channel import CLIProxyAPIChannel
    from account_pool.domain import OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings
    from test_account_pool import _settings

    service, card, manager, runner, _, commands, *_ = memory_execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    pending = await service.environments.get(card.id)
    await manager.submit_oauth_callback(OAuthCallback(state=pending.oauth_state, code="one-use-test-code"), card.id)
    commands.append(failure)
    await runner.run_once()
    saved = await service.environments.get(card.id)
    assert saved.oauth_verification_pending
    assert (await service.view()).jobs[0].stage == "verification_failed"
    native = CLIProxyAPIChannel(_settings(tmp_path), manager._secrets)
    try:
        assert native.gateway(saved).routable is (failure == "inference-down")
        assert not native.gateway(saved.model_copy(update={"enabled": False})).routable
        assert not native.gateway(saved.model_copy(update={"manual_cooldown": True})).routable
    finally:
        await native.close()


@pytest.mark.asyncio
async def test_saved_credentials_retry_only_inference_and_keep_the_same_fingerprint(execution) -> None:
    from account_pool.domain import OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings
    service, card, manager, runner, browser, commands, starts, removals, submitted = execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    pending: Final = await service.environments.get(card.id)
    await manager.submit_oauth_callback(OAuthCallback(state=pending.oauth_state, code="one-use-test-code"), card.id)
    commands.append("inference-down")
    await runner.run_once()
    failed: Final = (await service.view()).jobs[0]
    assert failed.stage == "verification_failed" and failed.credentials_saved
    assert "Chat: HTTP 503" in failed.message and "Responses: HTTP 503" in failed.message
    assert "private-upstream-body" not in (await service.view()).model_dump_json()
    commands.remove("inference-down")
    assert isinstance(await runner.action(failed.id, "retry", model="not-on-this-card"), Failure)
    assert isinstance(await runner.action(failed.id, "retry", model="gpt-5"), Success)
    await runner.run_once()
    completed: Final = (await service.view()).jobs[0]
    assert completed.stage == "completed" and completed.profile_id == submitted.value.profile_id
    assert commands.count("start") == len(starts) == 1
    assert commands.count("chat") == commands.count("responses") == 2


@pytest.mark.asyncio
async def test_automatic_model_verification_skips_an_active_model_cooldown(execution) -> None:
    from account_pool.domain import ModelCooldown, OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings

    service, card, manager, runner, browser, commands, starts, removals, submitted = execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    pending = await service.environments.get(card.id)
    await manager.submit_oauth_callback(OAuthCallback(state=pending.oauth_state, code="one-use-test-code"), card.id)
    ready = await service.environments.get(card.id)
    service.environments.records[card.id] = ready.model_copy(update={
        "enabled_models": ("gpt-5-cooling", "gpt-5"),
        "model_cooldowns": (ModelCooldown(model="gpt-5-cooling", retry_at=runner.clock() + timedelta(hours=1)),),
    })

    await runner.run_once()

    completed = (await service.view()).jobs[0]
    assert completed.stage == "completed" and completed.model == "gpt-5"
    assert commands.count("start") == commands.count("chat") == commands.count("responses") == 1


@pytest.mark.asyncio
async def test_cooling_model_is_not_probed_and_verification_retry_never_repeats_login(execution) -> None:
    from account_pool.domain import ModelCooldown, OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings

    service, card, manager, runner, browser, commands, starts, removals, submitted = execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    pending = await service.environments.get(card.id)
    await manager.submit_oauth_callback(OAuthCallback(state=pending.oauth_state, code="one-use-test-code"), card.id)
    ready = await service.environments.get(card.id)
    service.environments.records[card.id] = ready.model_copy(update={
        "model_cooldowns": (ModelCooldown(model="gpt-5", retry_at=runner.clock() + timedelta(hours=1)),),
    })

    await runner.run_once()
    failed = (await service.view()).jobs[0]
    assert failed.stage == "verification_failed" and failed.credentials_saved
    assert "冷却" in failed.message
    assert isinstance(await runner.action(failed.id, "retry", model="gpt-5"), Success)
    await runner.run_once()
    assert (await service.view()).jobs[0].stage == "verification_failed"
    assert commands.count("chat") == commands.count("responses") == 0

    latest = await service.environments.get(card.id)
    service.environments.records[card.id] = latest.model_copy(update={
        "model_cooldowns": (ModelCooldown(model="gpt-5", retry_at=runner.clock() - timedelta(seconds=1)),),
    })
    assert isinstance(await runner.action(failed.id, "retry", model="gpt-5"), Success)
    await runner.run_once()
    assert (await service.view()).jobs[0].stage == "completed"
    assert commands.count("start") == len(starts) == 1
    assert commands.count("chat") == commands.count("responses") == 1


@pytest.mark.asyncio
async def test_takeover_waits_for_worker_ack_and_running_credentials_are_immutable(execution) -> None:
    from account_pool.oauth_automation.models import AutomationSettings
    service, card, manager, runner, browser, commands, starts, removals, submitted = execution
    await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), (await service.view()).version)
    await runner.run_once()
    assert isinstance(await runner.action(submitted.value.id, "takeover"), Success)
    taken: Final = (await service.view()).jobs[0]
    assert taken.stage == "manual" and taken.human_expires_at <= taken.expires_at
    assert taken.human_expires_at <= runner.clock() + timedelta(seconds=300)
    assert commands[-1] == "takeover"
    assert isinstance(await manager.delete_auth_file(card.id), Failure)
    assert isinstance(await runner.action(submitted.value.id, "resume"), Success)
    assert (await service.view()).jobs[0].stage == "running"
    assert commands.count("start") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stage,cleanup,can_delete", [
    ("completed", False, True), ("cancelled", False, True), ("failed", False, True),
    ("queued", False, False), ("running", False, False), ("failed", True, False),
])
async def test_delete_automation_job_removes_only_finished_clean_record(deletion_registry, stage, cleanup, can_delete):
    from types import SimpleNamespace

    from account_pool.oauth_automation.api import create_automation_router
    from fastapi import FastAPI

    registry, card = deletion_registry
    profile = await registry.create_profile(ProfileInput(name="keep"))
    job = await registry.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(profile, Success) and isinstance(job, Success)
    async with registry.repository.transaction() as tx:
        (row,) = tx.snapshot.jobs
        await tx.save(tx.snapshot.model_copy(update={"jobs": (row.model_copy(update={
            "cleanup_pending": cleanup, "item": row.item.model_copy(update={"stage": stage}),
        }),)}))
    app = FastAPI()
    app.include_router(create_automation_router(SimpleNamespace(registry=registry), lambda: None))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        result = await client.delete(f"/api/oauth-automation/jobs/{job.value.id}")
        assert result.status_code == (200 if can_delete else 409)
        if can_delete:
            assert result.json()["jobs"] == []
            assert (await client.delete(f"/api/oauth-automation/jobs/{job.value.id}")).status_code == 404
    view = await registry.view()
    assert len(view.jobs) == (0 if can_delete else 1)
    assert view.profiles[0].bound_environment_id == card.id
    assert await registry.environments.get(card.id) == card


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,expected", [
    ("Codex-套餐待识别-one@example.test", "Codex-plus-one@example.test"),
    ("我的备卡", "我的备卡"),
])
async def test_completed_browser_job_uses_shared_card_naming_without_overwriting_custom_names(
    deletion_registry, initial, expected,
):
    from types import SimpleNamespace

    from account_pool.oauth_automation.runner import AutomationRunner, operation

    registry, card = deletion_registry
    await registry.create_profile(ProfileInput(name="keep"))
    job = await registry.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(job, Success)
    async with registry.repository.transaction() as tx:
        (row,) = tx.snapshot.jobs
        finished = row.model_copy(update={
            "cleanup_pending": True, "item": row.item.model_copy(update={"stage": "completed"}),
        })
        await tx.save(tx.snapshot.model_copy(update={"jobs": (finished,)}))
    await registry.environments.save(card.model_copy(update={
        "name": initial, "status": EnvironmentStatus.READY, "credential_email": "one@example.test",
        "quota": card.quota.model_copy(update={"plan_type": "plus"}),
        "oauth_automation_operation": operation(finished),
    }))
    await AutomationRunner(registry, SimpleNamespace(), registry.worker).run_once()
    saved = await registry.environments.get(card.id)
    assert saved.name == expected
    assert saved.oauth_automation_operation is None
    assert saved.proxy_profile_id == card.proxy_profile_id


@pytest.mark.asyncio
async def test_fenced_browser_does_not_block_a_different_queued_card(deletion_registry) -> None:
    from types import SimpleNamespace

    from account_pool.oauth_automation.models import AutomationSettings
    from account_pool.oauth_automation.runner import AutomationRunner, operation
    from account_pool.shared.result import FailureCode

    registry, first = deletion_registry
    await registry.create_profile(ProfileInput(name="first"))
    await registry.create_profile(ProfileInput(name="second"))
    second = first.model_copy(update={"id": uuid4()})
    await registry.environments.save(second)
    one = await registry.submit(JobInput(id=uuid4(), environment_id=first.id, credentials=CREDENTIAL))
    two = await registry.submit(JobInput(
        id=uuid4(), environment_id=second.id, credentials=CREDENTIAL.replace("one@", "two@"),
    ))
    assert isinstance(one, Success) and isinstance(two, Success)
    checked = await registry.self_check()
    assert isinstance(checked, Success)
    await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)
    async with registry.repository.transaction() as tx:
        old, new = tx.snapshot.jobs
        finished = old.model_copy(update={"cleanup_pending": True, "item": old.item.model_copy(update={
            "stage": "failed", "attempt": 1, "browser_session_id": uuid4(),
        })})
        await tx.save(tx.snapshot.model_copy(update={"jobs": (finished, new)}))

    class Repository(MemoryRepository):
        async def save_if_version(self, record, version):
            return None if record.id == first.id else await super().save_if_version(record, version)

    environments = Repository(first.model_copy(update={"oauth_automation_operation": operation(finished)}))
    await environments.save(second)
    registry = replace(registry, environments=environments)
    removed = []
    started = []

    async def remove_session(session_id):
        removed.append(session_id)

    async def nothing(*args):
        return None

    async def no_sessions(environment_id):
        return ()

    async def start(environment_id, **kwargs):
        started.append(environment_id)
        return Failure(FailureCode.UPSTREAM, "stop the fixture before supplying credentials")

    @asynccontextmanager
    async def proxy_lock(_):
        yield

    browser = SimpleNamespace(
        sessions=SimpleNamespace(
            get=nothing, transition=nothing, mark_cleaned=nothing, list_for_environment=no_sessions,
        ),
        runtime=SimpleNamespace(remove_oauth_browser=remove_session),
        service=SimpleNamespace(proxy_profile_operation=proxy_lock),
        start=start,
    )
    runner = AutomationRunner(registry, browser, registry.worker)
    await runner.run_once()
    assert removed == [finished.item.browser_session_id]
    assert started == [second.id]
    assert (await registry.view()).jobs[0].cleanup_pending
    assert (await environments.get(first.id)).oauth_automation_operation == operation(finished)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["browser", "cancel", "conflict"])
async def test_cleanup_failure_is_visible_redacted_and_retried_before_next_job(deletion_registry, caplog, failure):
    from types import SimpleNamespace

    from account_pool.oauth_automation.runner import AutomationRunner, operation
    from account_pool.shared.result import FailureCode

    registry, card = deletion_registry
    await registry.create_profile(ProfileInput(name="cleanup"))
    submitted = await registry.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
    assert isinstance(submitted, Success)
    faults = [failure]
    removals = []

    class Environments(MemoryRepository):
        async def save_if_version(self, record, version):
            if "conflict" in faults:
                return None
            return await super().save_if_version(record, version)

    async def cancel_oauth_session(environment_id, *, operation_id):
        if "cancel" in faults:
            return Failure(FailureCode.UPSTREAM, "private-refresh-token-do-not-log")
        return Success(None)

    async def remove_oauth_browser(session_id):
        if "browser" in faults:
            raise RuntimeError("private-refresh-token-do-not-log")
        removals.append(session_id)

    async def get_session(session_id):
        return None

    async def update_session(*args):
        return None

    async with registry.repository.transaction() as tx:
        (row,) = tx.snapshot.jobs
        finished = row.model_copy(update={
            "cleanup_pending": True,
            "session_ciphertext": "encrypted-session",
            "item": row.item.model_copy(update={
                "stage": "failed", "message": "登录未完成", "browser_session_id": uuid4(),
            }),
        })
        queued = row.model_copy(update={"item": row.item.model_copy(update={"id": uuid4()})})
        await tx.save(tx.snapshot.model_copy(update={"jobs": (finished, queued)}))
    environments = Environments(card.model_copy(update={
        "oauth_automation_operation": operation(finished),
        "oauth_state": "fixture-oauth-state" if failure == "cancel" else None,
        "oauth_state_consumed_at": None,
    }))
    registry = replace(registry, environments=environments)
    browser = SimpleNamespace(
        sessions=SimpleNamespace(get=get_session, transition=update_session, mark_cleaned=update_session),
        runtime=SimpleNamespace(remove_oauth_browser=remove_oauth_browser),
        service=SimpleNamespace(cancel_oauth_session=cancel_oauth_session),
    )
    runner = AutomationRunner(registry, browser, registry.worker)
    await runner.run_once()
    blocked = (await registry.view()).jobs
    assert blocked[0].stage == "failed"
    assert "登录未完成" in blocked[0].message
    assert "清理" in blocked[0].message and "自动重试" in blocked[0].message
    assert blocked[1].stage == "queued"
    assert "OAuth automation cleanup pending" in caplog.text
    assert "private-refresh-token-do-not-log" not in caplog.text + blocked[0].message
    assert (await environments.get(card.id)).oauth_automation_operation == operation(finished)
    assert isinstance(await registry.delete_job(finished.item.id), Failure)
    assert isinstance(await runner.action(finished.item.id, "retry"), Failure)
    assert (await registry.repository.read()).jobs[0].session_ciphertext == "encrypted-session"
    assert blocked[0].cleanup_pending
    assert "encrypted-session" not in (await registry.view()).model_dump_json()
    before_retry = caplog.text
    await runner.run_once()
    assert (await registry.view()).jobs[0].message == blocked[0].message
    assert caplog.text == before_retry

    faults.clear()
    if failure == "conflict":
        async def unavailable_session_store(_):
            raise RuntimeError("old browser has already been removed")

        browser.sessions.get = unavailable_session_store
    assert isinstance(await runner.action(finished.item.id, "cleanup"), Success)
    recovered = (await registry.view()).jobs
    assert recovered[0].stage == "failed" and recovered[0].message == "登录未完成"
    assert recovered[1].stage == "queued"
    assert (await environments.get(card.id)).oauth_automation_operation is None
    assert (await registry.repository.read()).jobs[0].session_ciphertext is None
    assert finished.item.browser_session_id in removals
    assert isinstance(await registry.delete_job(finished.item.id), Success)



@pytest.mark.asyncio
async def test_settings_snapshot_ignores_job_ticks_but_rejects_admin_overwrite(deletion_registry):
    from account_pool.oauth_automation.models import AutomationSettings
    service, _ = deletion_registry
    original = await service.view()
    await service.create_profile(ProfileInput(name="queue changes must not invalidate settings"))
    settings = AutomationSettings(total_timeout_seconds=500)
    saved = await service.save_settings(settings, original.version, expected_settings=original.settings)
    assert isinstance(saved, Success)
    conflict = await service.save_settings(
        AutomationSettings(total_timeout_seconds=550), saved.value.version, expected_settings=original.settings,
    )
    assert isinstance(conflict, Failure)
    assert (await service.view()).settings == settings
    assert isinstance(await service.save_settings(settings, original.version), Failure)


@pytest.mark.asyncio
async def test_disabled_automation_preserves_queue_until_explicit_enable(memory_execution):
    from account_pool.oauth_automation.models import AutomationSettings
    service, _, _, runner, _, commands, starts, _, submitted = memory_execution
    await runner.run_once()
    assert (await service.view()).jobs[0].stage == "queued" and not starts
    checked = await service.self_check()
    assert isinstance(await service.save_settings(AutomationSettings(enabled=True), checked.value.version), Success)
    await runner.run_once()
    assert (await service.view()).jobs[0].stage == "running" and commands.count("start") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["timeout", "503", "401", "invalid", "oversized"])
@pytest.mark.parametrize("action", ["status", "start"])
async def test_only_readonly_worker_status_retries_transient_failures(memory_execution, outcome, action):
    import json
    _, _, _, runner, _, _, _, _, _ = memory_execution
    seen = []
    async def handler(request):
        seen.append(json.loads(request.content))
        if len(seen) == 1:
            if outcome == "timeout":
                raise httpx.ReadTimeout("fixture-private-error", request=request)
            if outcome in {"503", "401"}:
                return httpx.Response(int(outcome), json={"private": "not-public"})
            return httpx.Response(200, content=b"x" * 4097 if outcome == "oversized" else b"not-json")
        return httpx.Response(200, json={"status": "running", "reason": None, "expires_at": "2099-01-01T00:00:00Z"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        worker = replace(runner.worker, http=http)
        if action == "status" and outcome in {"timeout", "503"}:
            assert (await worker.command(uuid4(), "private-token", action)).status == "running"
            assert len(seen) == 2 and all(item == {"action": "status"} for item in seen)
        else:
            with pytest.raises((httpx.HTTPError, ValueError)):
                await worker.command(uuid4(), "private-token", action, credentials=CREDENTIAL)
            assert len(seen) == 1


@pytest.mark.asyncio
async def test_status_retry_exhaustion_is_bounded_without_replaying_login(memory_execution):
    _, _, _, runner, _, _, _, _, _ = memory_execution
    seen = []
    async def unavailable(request):
        seen.append(request)
        return httpx.Response(503)
    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as http:
        with pytest.raises(httpx.HTTPStatusError):
            await replace(runner.worker, http=http).command(uuid4(), "fixture-token", "status")
    assert len(seen) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["cancelled", "expired"])
async def test_worker_terminal_status_preserves_cancel_and_expiry(memory_execution, terminal):
    from account_pool.oauth_automation.models import AutomationSettings
    service, _, _, runner, _, commands, starts, _, _ = memory_execution
    checked = await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), checked.value.version)
    await runner.run_once()
    async def ended(request):
        return httpx.Response(200, json={"status": terminal, "reason": None, "expires_at": "2099-01-01T00:00:00Z"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(ended)) as http:
        await replace(runner, worker=replace(runner.worker, http=http)).run_once()
    job = (await service.view()).jobs[0]
    assert job.stage == terminal
    assert ("过期" if terminal == "expired" else "取消") in job.message
    assert commands.count("start") == len(starts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "responses"])
@pytest.mark.parametrize("result", ["complete", "truncated", "401", "timeout"])
async def test_model_budget_retry_requires_explicit_truncation_and_complete_text(memory_execution, mode, result):
    import json

    from account_pool.domain import GatewayEnvironment
    _, card, _, runner, _, _, _, _, _ = memory_execution
    endpoint = GatewayEnvironment(id=card.id, routable=True, concurrency_limit=1,
        enabled_models=("fixture-model",), api_base=f"http://cliproxy-{card.id.hex}:8317/v1", api_key="fixture-key")
    budgets = []
    async def handler(request):
        payload = json.loads(request.content)
        budgets.append(payload["max_completion_tokens" if mode == "chat" else "max_output_tokens"])
        if result == "timeout":
            raise httpx.ReadTimeout("private-network-error", request=request)
        if result == "401":
            return httpx.Response(401, json={"error": "private-token"})
        if len(budgets) == 1 or result == "truncated":
            return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}
                if mode == "chat" else {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "Hello"}}]}
            if mode == "chat" else {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        accepted, detail = await replace(runner.worker, http=http)._infer(endpoint, "fixture-model", mode)
    assert accepted is (result == "complete")
    assert budgets == ([256] if result in {"401", "timeout"} else [256, 2048])
    assert "private" not in detail
    if result == "truncated":
        assert "预算不足" in detail


@pytest.mark.asyncio
async def test_verification_progress_returns_actionable_screen_error_without_waiting_or_login_replay(memory_execution):
    from account_pool.domain import OAuthCallback
    from account_pool.oauth_automation.models import AutomationSettings
    service, card, manager, runner, _, commands, starts, _, submitted = memory_execution
    checked = await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), checked.value.version)
    await runner.run_once()
    record = await service.environments.get(card.id)
    assert isinstance(await manager.submit_oauth_callback(OAuthCallback(state=record.oauth_state, code="fixture-code"), card.id), Success)
    commands.append("hold-chat")
    advancing = asyncio.create_task(runner.run_once())
    try:
        async with asyncio.timeout(2):
            while "chat" not in commands:
                await asyncio.sleep(0.01)
        for result in [await asyncio.wait_for(runner.screen(submitted.value.id), 0.5),
                       await asyncio.wait_for(runner.action(submitted.value.id, "takeover"), 0.5)]:
            assert isinstance(result, Failure) and "正在验收" in result.message
        assert len(starts) == commands.count("start") == 1
    finally:
        commands.remove("hold-chat")
        await asyncio.wait_for(advancing, 2)
    assert (await service.view()).jobs[0].stage == "completed"
    assert not (await service.environments.get(card.id)).oauth_verification_pending


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_manual_auth_replacement_recovers_pending_only_after_credential_validation(tmp_path, failed):
    from account_pool.channels.cliproxyapi.channel import CLIProxyAPIChannel
    from account_pool.domain import to_view
    from test_account_pool import _settings
    record = _record(status=EnvironmentStatus.READY).model_copy(update={"oauth_verification_pending": True})
    cli = FakeCLIProxy(read_error=RuntimeError("invalid credential") if failed else None)
    service = _service(record, cli, tmp_path)
    assert to_view(record).oauth_verification_pending
    native = CLIProxyAPIChannel(_settings(tmp_path), service._secrets)
    try:
        assert not native.gateway(record).routable
    finally:
        await native.close()
    result = await service.upload_auth_file(record.id, "replacement.json", b'{"refresh_token":"test-replacement"}',
        "application/json", replace=True)
    saved = await service._repository.get(record.id)
    assert saved is not None and saved.auth_file_name == "replacement.json"
    assert saved.oauth_verification_pending is failed
    native_after = CLIProxyAPIChannel(_settings(tmp_path), service._secrets)
    try:
        assert native_after.gateway(saved).routable is (not failed)
    finally:
        await native_after.close()
    assert isinstance(result, Failure if failed else Success)


@pytest.mark.asyncio
async def test_submit_matches_profile_outside_transaction_and_reports_readiness_error() -> None:
    from contextlib import asynccontextmanager

    from account_pool.oauth_automation.models import AutomationDraft, AutomationSettings, JobInput, ProfileInput

    card = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    environments = MemoryRepository(card)
    inner_repo = MemoryAutomationStore()
    tx_active = False

    class TrackingRepo:
        @asynccontextmanager
        async def worker_lock(self):
            async with inner_repo.worker_lock() as acquired:
                yield acquired

        async def read(self):
            return await inner_repo.read()

        @asynccontextmanager
        async def transaction(self):
            nonlocal tx_active
            async with inner_repo.transaction() as tx:
                tx_active = True
                try:
                    yield tx
                finally:
                    tx_active = False

    observed_tx_during_match: list[bool] = []

    class TrackingWorker(ProfileWorker):
        async def generate(self, locale: str, operating_system: str):
            observed_tx_during_match.append(tx_active)
            return await super().generate(locale, operating_system)

    class TrackingProbe(FixtureLocationProbe):
        async def locate(self, proxy_url: str):
            observed_tx_during_match.append(tx_active)
            return await super().locate(proxy_url)

    registry = AutomationRegistry(
        TrackingRepo(),
        environments,
        TrackingWorker(),
        EnvironmentSecretDeriver("s" * 32),
        CredentialOwnership(),
        StaticProfiles("http://proxy.example:8080"),
        location_probe=TrackingProbe(),
    )
    assert "自检" in (await registry.readiness_error() or "")
    checked = await registry.self_check()
    assert isinstance(checked, Success)
    assert "开启自动化" in (await registry.readiness_error() or "")
    enabled = await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)
    assert isinstance(enabled, Success)
    assert await registry.readiness_error() is None

    created = await registry.create_profile(ProfileInput(name="auto-match", auto_match_proxy=True, locale="en-US"))
    assert isinstance(created, Success)
    observed_tx_during_match.clear()
    draft_id = uuid4()
    submitted = await registry.submit(
        JobInput(
            id=draft_id,
            environment_id=draft_id,
            credentials="lockfree@example.test----pass1234----JBSWY3DPEHPK3PXP",
            draft=AutomationDraft(name="Draft Card", proxy_profile_id="proxy-1"),
        )
    )
    assert isinstance(submitted, Success)
    # 关键防回归断言：location_probe.locate 与 worker.generate 均不得在 DB 事务锁内执行。
    assert observed_tx_during_match == [False, False]


@pytest.mark.asyncio
async def test_transient_status_poll_failures_do_not_kill_active_job_until_threshold(memory_execution) -> None:
    from account_pool.oauth_automation.models import AutomationSettings

    service, _, _, runner, _, commands, starts, _, _ = memory_execution
    checked: Final = await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), checked.value.version)
    await runner.run_once()

    poll_step = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_step
        poll_step += 1
        if poll_step <= 6:
            raise httpx.ReadTimeout("transient worker delay", request=request)
        if poll_step == 7:
            return httpx.Response(200, json={"status": "manual", "reason": "manual_takeover", "expires_at": "2099-01-01T00:00:00Z"})
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        resilient_runner: Final = replace(runner, worker=replace(runner.worker, http=http))
        await resilient_runner.run_once()
        assert (await service.view()).jobs[0].stage == "running"
        await resilient_runner.run_once()
        assert (await service.view()).jobs[0].stage == "running"
        await resilient_runner.run_once()
        assert (await service.view()).jobs[0].stage == "manual"
        await resilient_runner.run_once()
        assert (await service.view()).jobs[0].stage == "manual"
        await resilient_runner.run_once()
        assert (await service.view()).jobs[0].stage == "manual"
        await resilient_runner.run_once()
        failed: Final = (await service.view()).jobs[0]
        assert failed.stage == "failed"
        assert "不可达" in failed.message
    assert commands.count("start") == len(starts) == 1


@pytest.mark.asyncio
async def test_resume_accepts_callback_received_from_worker(memory_execution) -> None:
    from account_pool.oauth_automation.models import AutomationSettings

    service, _, _, runner, _, _, _, _, submitted = memory_execution
    checked: Final = await service.self_check()
    await service.save_settings(AutomationSettings(enabled=True), checked.value.version)
    await runner.run_once()
    assert isinstance(await runner.action(submitted.value.id, "takeover"), Success)

    async def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if '"action":"status"' in body or '"action": "status"' in body:
            return httpx.Response(200, json={"status": "manual", "reason": "manual_takeover", "expires_at": "2099-01-01T00:00:00Z"})
        return httpx.Response(200, json={"status": "callback_received", "reason": None, "expires_at": "2099-01-01T00:00:00Z"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        resilient_runner: Final = replace(runner, worker=replace(runner.worker, http=http))
        result: Final = await resilient_runner.action(submitted.value.id, "resume")
        assert isinstance(result, Success)
        assert result.value.stage == "callback_pending"


def _make_runtime(tmp_path: Path, starts: list[object], removals: list[object]):
    import json

    from account_pool.compose_runtime import ComposeRuntime
    from test_account_pool import _settings

    class FakeAutomationComposeRuntime(ComposeRuntime):
        async def oauth_worker_check(self, args: tuple[str, ...], *, stdin: str | None = None) -> str:
            if args[0] == "self-check":
                return json.dumps({"healthy": True, "sdk": "0.5.9", "browser": "firefox", "elapsed_ms": 12})
            locale = "en-US" if args[1] == "US" else args[1]
            return json.dumps({
                "version": "camoufox-0.5.9",
                "locale": locale,
                "fingerprint": json.dumps({"ua": "fixture-agent"}),
                "os": args[2],
            })

        async def start_oauth_browser(self, session, **kwargs):
            starts.append(session.id)

        async def remove_oauth_browser(self, session_id):
            removals.append(session_id)

    settings = _settings(tmp_path).model_copy(update={"oauth_browser_image": IMAGE})
    return FakeAutomationComposeRuntime(settings, EnvironmentSecretDeriver("s" * 32))


async def _async_fenced(store: MemoryAutomationStore, fn) -> frozenset[str]:
    return fn((await store.read()).jobs)


async def _make_envs(first, *rest) -> MemoryRepository:
    envs: Final = MemoryRepository(first)
    for item in rest:
        await envs.save(item)
    return envs


def _test_card(**updates):
    return _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None).model_copy(
        update={"proxy_profile_id": "ordinary-proxy", **updates}
    )


@pytest.mark.asyncio
async def test_fenced_cleanup_failure_does_not_block_other_card_auto_or_manual_login(tmp_path: Path) -> None:
    from account_pool.controlled_oauth_browser import ControlledOAuthBrowser
    from account_pool.domain import utc_now
    from account_pool.oauth_automation.models import AutomationSettings
    from account_pool.oauth_automation.runner import AutomationRunner, fenced_operations, operation
    from account_pool.oauth_automation.worker import AutomationWorker
    from account_pool.oauth_browser import OAuthBrowserSessionService, OAuthBrowserSessionStatus
    from account_pool.service import EnvironmentService
    from account_pool.shared.result import FailureCode
    from test_account_pool import FakeRuntime, _fake_channels, _settings
    from test_oauth_browser_api import MemoryBrowserSessions

    now: Final = utc_now()
    card_a: Final = _test_card(name="Card A", updated_at=now)
    card_b: Final = _test_card(id=uuid4(), name="Card B", updated_at=now)
    card_c: Final = _test_card(id=uuid4(), name="Card C", updated_at=now)
    envs: Final = await _make_envs(card_a, card_b, card_c)
    profiles: Final = StaticProfiles("http://ordinary-proxy.test:8080")
    sessions: Final = OAuthBrowserSessionService(
        MemoryBrowserSessions.create(), fingerprint_key=b"test-only-automation-browser-key", clock=lambda: now
    )
    starts: Final[list[object]] = []
    removals: Final[list[object]] = []
    browser_runtime: Final = _make_runtime(tmp_path, starts, removals)

    cli: Final = FakeCLIProxy()
    fake_runtime: Final = FakeRuntime()
    ownership: Final = CredentialOwnership()
    manager: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=envs,
        runtime=fake_runtime,
        cli_proxy=cli,
        proxy_profiles=profiles,
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(fake_runtime, cli),
        ownership=ownership,
    )

    async def failing_cancel(environment_id, *, operation_id=None):
        if environment_id == card_a.id:
            return Failure(FailureCode.UPSTREAM, "upstream cancel failure")
        return Success(None)

    setattr(manager, "cancel_oauth_session", failing_cancel)

    worker_http: Final = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"status": "running", "reason": None, "expires_at": (now + timedelta(minutes=5)).isoformat()}
            )
        )
    )
    try:
        store: Final = MemoryAutomationStore()
        worker: Final = AutomationWorker(browser_runtime, worker_http, retry_delay_seconds=0)
        registry: Final = AutomationRegistry(
            store, envs, worker, manager._secrets, ownership, profiles, FixtureLocationProbe()
        )
        await registry.create_profile(ProfileInput(name="profile-a"))
        await registry.create_profile(ProfileInput(name="profile-b"))
        checked: Final = await registry.self_check()
        await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)

        started_a: Final = await sessions.start(card_a.id, card_a.proxy_profile_id, "http://ordinary-proxy.test:8080")
        assert isinstance(started_a, Success)
        session_a_id: Final = started_a.value.session.id
        sub_a: Final = await registry.submit(JobInput(id=uuid4(), environment_id=card_a.id, credentials=CREDENTIAL))
        sub_b: Final = await registry.submit(
            JobInput(
                id=uuid4(),
                environment_id=card_b.id,
                credentials="two@example.test----test-only-password----GEZDGNBVGY3TQOJQ",
            )
        )
        assert isinstance(sub_a, Success) and isinstance(sub_b, Success)
        async with registry.repository.transaction() as tx:
            job_a, job_b = tx.snapshot.jobs
            finished_a: Final = job_a.model_copy(
                update={
                    "cleanup_pending": True,
                    "session_ciphertext": "enc",
                    "item": job_a.item.model_copy(
                        update={"stage": "failed", "message": "登录失败", "browser_session_id": session_a_id}
                    ),
                }
            )
            queued_a2: Final = job_a.model_copy(
                update={"item": job_a.item.model_copy(update={"id": uuid4()})}
            )
            await tx.save(tx.snapshot.model_copy(update={"jobs": (finished_a, queued_a2, job_b)}))
        current_a: Final = await envs.get(card_a.id)
        assert current_a is not None
        locked_a: Final = await envs.save_if_version(
            current_a.model_copy(
                update={
                    "version": current_a.version + 1,
                    "oauth_automation_operation": operation(finished_a),
                    "oauth_state": "oauth-state-a",
                    "oauth_state_consumed_at": None,
                }
            ),
            current_a.version,
        )
        assert locked_a is not None

        browser: Final = ControlledOAuthBrowser(
            envs,
            profiles,
            sessions,
            browser_runtime,
            manager,
            ownership,
            fenced_operations=lambda: _async_fenced(store, fenced_operations),
        )
        runner: Final = AutomationRunner(registry, browser, worker, clock=lambda: now)
        await runner.run_once()

        jobs_after: Final = (await registry.repository.read()).jobs
        assert jobs_after[0].browser_fenced is True
        assert jobs_after[0].cleanup_pending is True
        assert "旧浏览器已停止，不影响其他卡排队" in jobs_after[0].item.message
        assert session_a_id in removals
        cleaned_a: Final = await sessions.get(session_a_id)
        assert cleaned_a is not None and cleaned_a.status is OAuthBrowserSessionStatus.CANCELLED
        # Queued job on card_a keeps explicit same-card wait reason instead of head-of-line blocking card_b.
        assert jobs_after[1].item.stage == "queued"
        assert "锁释放" in jobs_after[1].item.message
        assert jobs_after[2].item.stage == "running"

        manual_other_while_running: Final = await browser.start(card_c.id, automation=None)
        assert isinstance(manual_other_while_running, Failure)
        await runner.action(jobs_after[2].item.id, "cancel")
        await runner.run_once()
        manual_other_while_fenced_only: Final = await browser.start(card_c.id, automation=None)
        assert isinstance(manual_other_while_fenced_only, Success)
        manual_same: Final = await browser.start(card_a.id, automation=None)
        assert isinstance(manual_same, Failure) and "自动化" in manual_same.message
    finally:
        await worker_http.aclose()


@pytest.mark.asyncio
async def test_reclaims_orphan_automation_lock_and_expired_browser_session(tmp_path: Path) -> None:
    from account_pool.controlled_oauth_browser import ControlledOAuthBrowser
    from account_pool.domain import utc_now
    from account_pool.oauth_automation.models import AutomationSettings
    from account_pool.oauth_automation.runner import AutomationRunner
    from account_pool.oauth_automation.worker import AutomationWorker
    from account_pool.oauth_browser import OAuthBrowserSessionService, OAuthBrowserSessionStatus
    from account_pool.service import EnvironmentService
    from test_account_pool import FakeRuntime, _fake_channels, _settings
    from test_oauth_browser_api import MemoryBrowserSessions

    now: Final = utc_now()
    card_orphan: Final = _test_card(
        oauth_automation_operation="automation:deadbeef000000000000000000000001:1"
    )
    card_manual: Final = _test_card(
        id=uuid4(), oauth_automation_operation="manual:keep-lock"
    )
    card_target: Final = _test_card(id=uuid4())
    envs: Final = await _make_envs(card_orphan, card_manual, card_target)
    profiles: Final = StaticProfiles("http://ordinary-proxy.test:8080")
    sessions_repo: Final = MemoryBrowserSessions.create()
    sessions: Final = OAuthBrowserSessionService(
        sessions_repo, fingerprint_key=b"test-only-automation-browser-key", clock=lambda: now
    )
    started_old: Final = await sessions.start(card_orphan.id, card_orphan.proxy_profile_id, "http://ordinary-proxy.test:8080")
    assert isinstance(started_old, Success)
    expired_session: Final = started_old.value.session.model_copy(update={"expires_at": now - timedelta(seconds=5)})
    sessions_repo.sessions[expired_session.id] = expired_session

    starts: Final[list[object]] = []
    removals: Final[list[object]] = []
    browser_runtime: Final = _make_runtime(tmp_path, starts, removals)

    cli: Final = FakeCLIProxy()
    fake_runtime: Final = FakeRuntime()
    ownership: Final = CredentialOwnership()
    manager: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=envs,
        runtime=fake_runtime,
        cli_proxy=cli,
        proxy_profiles=profiles,
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(fake_runtime, cli),
        ownership=ownership,
    )
    worker_http: Final = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"status": "running", "reason": None, "expires_at": (now + timedelta(minutes=5)).isoformat()}
            )
        )
    )
    try:
        store: Final = MemoryAutomationStore()
        worker: Final = AutomationWorker(browser_runtime, worker_http, retry_delay_seconds=0)
        registry: Final = AutomationRegistry(
            store, envs, worker, manager._secrets, ownership, profiles, FixtureLocationProbe()
        )
        await registry.create_profile(ProfileInput(name="profile-target"))
        checked: Final = await registry.self_check()
        await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)
        submitted: Final = await registry.submit(
            JobInput(id=uuid4(), environment_id=card_target.id, credentials=CREDENTIAL)
        )
        assert isinstance(submitted, Success)

        browser: Final = ControlledOAuthBrowser(
            envs, profiles, sessions, browser_runtime, manager, ownership
        )
        runner: Final = AutomationRunner(registry, browser, worker, clock=lambda: now)
        await runner.run_once()

        assert (await envs.get(card_orphan.id)).oauth_automation_operation is None
        assert (await envs.get(card_manual.id)).oauth_automation_operation == "manual:keep-lock"
        expired_after: Final = await sessions.get(expired_session.id)
        assert expired_after is not None and expired_after.status is OAuthBrowserSessionStatus.EXPIRED
        assert expired_session.id in removals
        # card_manual still holds a non-automation lock, so queued job updates its message instead of silently stalling.
        queued_view: Final = (await registry.view()).jobs[0]
        assert queued_view.stage == "queued"
        assert "释放授权锁" in queued_view.message
    finally:
        await worker_http.aclose()


@pytest.mark.asyncio
async def test_queued_job_surfaces_live_session_wait_reason_and_unblocks_after_expiry(tmp_path: Path) -> None:
    from account_pool.controlled_oauth_browser import ControlledOAuthBrowser
    from account_pool.domain import utc_now
    from account_pool.oauth_automation.models import AutomationSettings
    from account_pool.oauth_automation.runner import AutomationRunner
    from account_pool.oauth_automation.worker import AutomationWorker
    from account_pool.oauth_browser import OAuthBrowserSessionService, OAuthBrowserSessionStatus
    from account_pool.service import EnvironmentService
    from test_account_pool import FakeRuntime, _fake_channels, _settings
    from test_oauth_browser_api import MemoryBrowserSessions

    current_time = utc_now()
    card_a: Final = _test_card()
    card_b: Final = _test_card(id=uuid4())
    envs: Final = await _make_envs(card_a, card_b)
    profiles: Final = StaticProfiles("http://ordinary-proxy.test:8080")
    sessions_repo: Final = MemoryBrowserSessions.create()
    sessions: Final = OAuthBrowserSessionService(
        sessions_repo, fingerprint_key=b"test-only-automation-browser-key", clock=lambda: current_time
    )
    live_grant: Final = await sessions.start(card_a.id, card_a.proxy_profile_id, "http://ordinary-proxy.test:8080")
    assert isinstance(live_grant, Success)
    await sessions.transition(live_grant.value.session.id, OAuthBrowserSessionStatus.ACTIVE)

    starts: Final[list[object]] = []
    removals: Final[list[object]] = []
    browser_runtime: Final = _make_runtime(tmp_path, starts, removals)

    cli: Final = FakeCLIProxy()
    fake_runtime: Final = FakeRuntime()
    ownership: Final = CredentialOwnership()
    manager: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=envs,
        runtime=fake_runtime,
        cli_proxy=cli,
        proxy_profiles=profiles,
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(fake_runtime, cli),
        ownership=ownership,
    )
    worker_http: Final = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"status": "running", "reason": None, "expires_at": (current_time + timedelta(minutes=5)).isoformat()},
            )
        )
    )
    try:
        store: Final = MemoryAutomationStore()
        worker: Final = AutomationWorker(browser_runtime, worker_http, retry_delay_seconds=0)
        registry: Final = AutomationRegistry(
            store, envs, worker, manager._secrets, ownership, profiles, FixtureLocationProbe()
        )
        await registry.create_profile(ProfileInput(name="profile-b"))
        checked: Final = await registry.self_check()
        await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)
        await registry.submit(JobInput(id=uuid4(), environment_id=card_b.id, credentials=CREDENTIAL))

        browser: Final = ControlledOAuthBrowser(
            envs, profiles, sessions, browser_runtime, manager, ownership
        )
        runner: Final = AutomationRunner(registry, browser, worker, clock=lambda: current_time)
        await runner.run_once()
        waiting_active: Final = (await registry.view()).jobs[0]
        assert waiting_active.stage == "queued"
        assert "starting" in waiting_active.message and "600 秒" in waiting_active.message

        await sessions.transition(live_grant.value.session.id, OAuthBrowserSessionStatus.CALLBACK_PENDING)
        await runner.run_once()
        waiting: Final = (await registry.view()).jobs[0]
        assert waiting.stage == "queued"
        assert "回调完成" in waiting.message and "秒" in waiting.message

        current_time = live_grant.value.session.expires_at + timedelta(seconds=1)
        await runner.run_once()
        assert (await registry.view()).jobs[0].stage == "running"
    finally:
        await worker_http.aclose()


@pytest.mark.asyncio
async def test_validate_surfaces_redacted_credential_error_summary(tmp_path: Path, caplog) -> None:
    from account_pool.controlled_oauth_browser import ControlledOAuthBrowser
    from account_pool.domain import utc_now
    from account_pool.oauth_automation.models import AutomationSettings
    from account_pool.oauth_automation.runner import AutomationRunner, operation
    from account_pool.oauth_automation.worker import AutomationWorker
    from account_pool.oauth_browser import OAuthBrowserSessionService
    from account_pool.service import EnvironmentService
    from test_account_pool import FakeRuntime, _fake_channels, _settings
    from test_oauth_browser_api import MemoryBrowserSessions

    now: Final = utc_now()
    card: Final = _test_card()
    envs: Final = MemoryRepository(card)
    profiles: Final = StaticProfiles("http://ordinary-proxy.test:8080")
    sessions: Final = OAuthBrowserSessionService(
        MemoryBrowserSessions.create(), fingerprint_key=b"test-only-automation-browser-key"
    )
    starts: Final[list[object]] = []
    removals: Final[list[object]] = []
    browser_runtime: Final = _make_runtime(tmp_path, starts, removals)

    cli: Final = FakeCLIProxy()
    fake_runtime: Final = FakeRuntime()
    ownership: Final = CredentialOwnership()
    manager: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=envs,
        runtime=fake_runtime,
        cli_proxy=cli,
        proxy_profiles=profiles,
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(fake_runtime, cli),
        ownership=ownership,
    )
    worker_http: Final = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"status": "running", "reason": None}))
    )
    try:
        store: Final = MemoryAutomationStore()
        worker: Final = AutomationWorker(browser_runtime, worker_http, retry_delay_seconds=0)
        registry: Final = AutomationRegistry(
            store, envs, worker, manager._secrets, ownership, profiles, FixtureLocationProbe()
        )
        await registry.create_profile(ProfileInput(name="profile-v"))
        checked: Final = await registry.self_check()
        await registry.save_settings(AutomationSettings(enabled=True), checked.value.version)
        submitted: Final = await registry.submit(JobInput(id=uuid4(), environment_id=card.id, credentials=CREDENTIAL))
        assert isinstance(submitted, Success)
        async with registry.repository.transaction() as tx:
            (row,) = tx.snapshot.jobs
            await tx.save(
                tx.snapshot.model_copy(
                    update={
                        "jobs": (
                            row.model_copy(
                                update={
                                    "item": row.item.model_copy(
                                        update={"stage": "validating", "expires_at": now + timedelta(minutes=5)}
                                    )
                                }
                            ),
                        )
                    }
                )
            )
        op: Final = operation(row)
        errored: Final = await envs.save_if_version(
            card.model_copy(
                update={
                    "version": card.version + 1,
                    "status": EnvironmentStatus.ERROR,
                    "last_error": "Account channel startup validation timed out: secret-raw-token",
                    "oauth_automation_operation": op,
                    "oauth_state_consumed_at": now,
                }
            ),
            card.version,
        )
        assert errored is not None

        browser: Final = ControlledOAuthBrowser(
            envs, profiles, sessions, browser_runtime, manager, ownership
        )
        runner: Final = AutomationRunner(registry, browser, worker)
        await runner.run_once()

        failed: Final = (await registry.view()).jobs[0]
        assert failed.stage == "verification_failed"
        assert "通道启动超时" in failed.message
        assert "secret-raw-token" not in failed.message + caplog.text
    finally:
        await worker_http.aclose()


def test_select_verification_model_prefers_enabled_non_cooling_lightweight_model() -> None:
    from account_pool.oauth_automation.runner import _select_verification_model

    assert (
        _select_verification_model(("gpt-5.4-pro", "gpt-5.4", "gpt-5.4-mini", "gemini-2.5-flash"), frozenset())
        == "gpt-5.4-mini"
    )
    assert (
        _select_verification_model(
            ("gpt-5.4-pro", "gpt-5.4", "gpt-5.4-mini", "gemini-2.5-flash"),
            frozenset({"gpt-5.4-mini"}),
        )
        == "gemini-2.5-flash"
    )
    assert (
        _select_verification_model(
            ("gpt-5.4-pro", "gpt-5.4", "gpt-5.4-mini"),
            frozenset({"gpt-5.4-mini"}),
        )
        == "gpt-5.4"
    )
    assert (
        _select_verification_model(("gpt-5.4-mini", "gpt-5.4"), frozenset({"gpt-5.4-mini", "gpt-5.4"})) is None
    )


@pytest.mark.asyncio
async def test_worker_infer_uses_60s_timeout_and_retries_once_on_transient_reload(tmp_path: Path) -> None:
    from account_pool.domain import GatewayEnvironment
    from account_pool.oauth_automation.worker import AutomationWorker

    endpoint: Final = GatewayEnvironment(
        id=uuid4(),
        routable=True,
        concurrency_limit=1,
        enabled_models=("gpt-5.4-mini",),
        api_base="http://gateway.test/v1",
        api_key="test-key",
    )
    runtime: Final = _make_runtime(tmp_path, [], [])

    observed_timeouts: Final[list[object]] = []
    connect_calls = 0

    def connect_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal connect_calls
        connect_calls += 1
        observed_timeouts.append(request.extensions.get("timeout"))
        if connect_calls == 1:
            raise httpx.ConnectError("reloading", request=request)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "Hello"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(connect_then_ok)) as http:
        worker: Final = AutomationWorker(runtime, http, retry_delay_seconds=0)
        ok, detail = await worker._infer(endpoint, "gpt-5.4-mini", "chat")
        assert ok is True and detail == "通过"
        assert connect_calls == 2
        assert observed_timeouts[0]["read"] == 60

    retry_503_calls = 0

    def bad_gateway_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal retry_503_calls
        retry_503_calls += 1
        if retry_503_calls == 1:
            return httpx.Response(503, json={"error": "reloading"})
        return httpx.Response(
            200,
            json={"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_gateway_then_ok)) as http:
        worker = AutomationWorker(runtime, http, retry_delay_seconds=0)
        ok, detail = await worker._infer(endpoint, "gpt-5.4-mini", "responses")
        assert ok is True and detail == "通过"
        assert retry_503_calls == 2

    always_502_calls = 0

    def always_502(request: httpx.Request) -> httpx.Response:
        nonlocal always_502_calls
        always_502_calls += 1
        return httpx.Response(502, json={"error": "down"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(always_502)) as http:
        worker = AutomationWorker(runtime, http, retry_delay_seconds=0)
        ok, detail = await worker._infer(endpoint, "gpt-5.4-mini", "chat")
        assert ok is False and detail == "HTTP 502"
        assert always_502_calls == 2

    read_timeout_calls = 0

    def read_timeout(request: httpx.Request) -> httpx.Response:
        nonlocal read_timeout_calls
        read_timeout_calls += 1
        raise httpx.ReadTimeout("slow", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(read_timeout)) as http:
        worker = AutomationWorker(runtime, http, retry_delay_seconds=0)
        ok, detail = await worker._infer(endpoint, "gpt-5.4-mini", "chat")
        assert ok is False
        assert read_timeout_calls == 1

    unauthorized_calls = 0

    def unauthorized(request: httpx.Request) -> httpx.Response:
        nonlocal unauthorized_calls
        unauthorized_calls += 1
        return httpx.Response(401, json={"error": "unauthorized"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(unauthorized)) as http:
        worker = AutomationWorker(runtime, http, retry_delay_seconds=0)
        ok, detail = await worker._infer(endpoint, "gpt-5.4-mini", "chat")
        assert ok is False and detail == "HTTP 401"
        assert unauthorized_calls == 1


def test_safe_credential_error_summary_preserves_staged_probe_categories() -> None:
    from account_pool.oauth_automation.runner import _safe_credential_error_summary

    base: Final = _test_card(status=EnvironmentStatus.ERROR)
    assert (
        _safe_credential_error_summary(
            base.model_copy(
                update={
                    "last_error": "候选凭据的模型请求失败（模型 gpt-5.4-mini，上游拒绝(HTTP 403) secret-leak），可更换验收模型"
                }
            )
        )
        == "候选凭据的模型请求失败（HTTP 403），可更换验收模型"
    )
    assert (
        _safe_credential_error_summary(base.model_copy(update={"last_error": "候选凭据的模型请求失败，可更换验收模型"}))
        == "候选凭据的模型请求失败，可更换验收模型"
    )
    assert (
        _safe_credential_error_summary(base.model_copy(update={"last_error": "候选模型验收超时"}))
        == "候选模型验收超时"
    )
    assert (
        _safe_credential_error_summary(base.model_copy(update={"last_error": "未找到可验收的模型"}))
        == "未找到可验收的模型"
    )
    assert (
        _safe_credential_error_summary(
            base.model_copy(update={"last_error": "候选模型响应超出长度限制，可更换验收模型"})
        )
        == "候选模型响应超出长度限制，可更换验收模型"
    )
    assert (
        _safe_credential_error_summary(
            base.model_copy(update={"last_error": "Account channel startup validation timed out: CPA 暂存凭据确认超时"})
        )
        == "CPA 暂存凭据确认超时"
    )
    assert (
        _safe_credential_error_summary(
            base.model_copy(update={"last_error": "Account channel startup validation timed out: CPA 返回 HTTP 503"})
        )
        == "CPA 暂存凭据确认失败（HTTP 503）"
    )
    assert (
        _safe_credential_error_summary(
            base.model_copy(update={"last_error": "CPA 尚未确认暂存凭据验收和切换（CPA 通信异常），请在原卡核对后重试"})
        )
        == "CPA 通信异常"
    )
    assert (
        _safe_credential_error_summary(
            base.model_copy(update={"last_error": "该账号或凭证已绑定其他卡片，一张凭证只能由一张卡片使用"})
        )
        == "该账号或凭证已绑定其他卡片"
    )
    assert (
        _safe_credential_error_summary(base.model_copy(update={"last_error": "原凭据已改变或新凭据未确认落盘"}))
        == "原凭据已改变或新凭据未确认落盘"
    )
    assert (
        _safe_credential_error_summary(base.model_copy(update={"last_error": "Could not stage Codex OAuth credential"}))
        == "CPA 暂存凭据保存失败"
    )
    assert (
        _safe_credential_error_summary(
            base.model_copy(update={"last_error": "Post https://auth.openai.com: context deadline exceeded"})
        )
        == "通道启动超时"
    )
    assert (
        _safe_credential_error_summary(base.model_copy(update={"last_error": "TLS handshake EOF"}))
        == "代理或网络异常"
    )
    assert (
        _safe_credential_error_summary(base.model_copy(update={"last_error": "access_denied"}))
        == "上游校验或账户状态异常"
    )


@pytest.mark.asyncio
async def test_recover_oauth_for_retry_clears_sticky_requested_model_when_omitted(tmp_path: Path) -> None:
    from account_pool.channels.cliproxyapi.channel import CLIProxyAPIChannel
    from account_pool.service import EnvironmentService
    from test_account_pool import FakeRuntime, _fake_channels, _settings

    seen_requested_models: list[str | None] = []

    class ProbeChannel(FakeChannel, CLIProxyAPIChannel):
        async def staged_oauth_content(self, record):
            return b'{"type":"codex","email":"retry@example.test","access_token":"a","refresh_token":"r"}'

        async def activate_staged_oauth(self, record, content):
            seen_requested_models.append(record.oauth_requested_model)
            from account_pool.channels.cliproxyapi.protocol import StagedOAuthProbeFailure

            raise StagedOAuthProbeFailure("inference_failed", "候选凭据的模型请求失败，可更换验收模型")

    card: Final = _test_card(
        status=EnvironmentStatus.ERROR,
        oauth_staged=True,
        oauth_provider_state="state-sticky",
        oauth_requested_model="gpt-6.1-sol",
    )
    envs: Final = MemoryRepository(card)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    channels: Final = replace(_fake_channels(runtime, cli), implementations={ChannelKind.CLIPROXYAPI: ProbeChannel(runtime, cli)})
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=envs,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=StaticProfiles("http://ordinary-proxy.test:8080"),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=channels,
        ownership=CredentialOwnership(),
    )

    first_retry: Final = await service.recover_oauth_for_retry(card, model=None)
    assert isinstance(first_retry, Failure)
    assert seen_requested_models == [None]
    stored_after_blank: Final = await envs.get(card.id)
    assert stored_after_blank is not None and stored_after_blank.oauth_requested_model is None

    second_retry: Final = await service.recover_oauth_for_retry(stored_after_blank, model="gpt-5.4-mini")
    assert isinstance(second_retry, Failure)
    assert seen_requested_models == [None, "gpt-5.4-mini"]


@pytest.mark.asyncio
async def test_activate_codex_stage_retries_transient_error_within_validation_window(tmp_path: Path) -> None:
    from account_pool.channels.cliproxyapi.channel import CLIProxyAPIChannel
    from account_pool.service import EnvironmentService
    from test_account_pool import FakeRuntime, _fake_channels, _settings

    attempts = 0

    class FlakyStageChannel(FakeChannel, CLIProxyAPIChannel):
        async def staged_oauth_content(self, record):
            return b'{"type":"codex","email":"retry@example.test","access_token":"a","refresh_token":"r"}'

        async def activate_staged_oauth(self, record, content):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ReadTimeout("transient cpa timeout")

        async def read_account(self, record, *, refresh_quota: bool = False):
            return record.model_copy(
                update={
                    "status": EnvironmentStatus.READY,
                    "auth_file_name": "codex-pool.json",
                    "credential_email": "retry@example.test",
                    "credential_fingerprints": ("fp-retry",),
                    "enabled_models": ("gpt-5.4-mini",),
                }
            )

    now: Final = datetime.now(timezone.utc)
    card: Final = _test_card(
        status=EnvironmentStatus.VALIDATING,
        oauth_staged=True,
        oauth_provider_state="stage-retry-1",
        oauth_state_consumed_at=now,
    )
    envs: Final = MemoryRepository(card)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    channels: Final = replace(
        _fake_channels(runtime, cli),
        implementations={ChannelKind.CLIPROXYAPI: FlakyStageChannel(runtime, cli)},
    )
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=envs,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=StaticProfiles("http://ordinary-proxy.test:8080"),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=channels,
        ownership=CredentialOwnership(),
    )

    first: Final = await service.get_environment(card.id)
    assert isinstance(first, Success)
    assert first.value.status is EnvironmentStatus.VALIDATING
    assert attempts == 1
    waiting: Final = await envs.get(card.id)
    assert waiting is not None and "CPA 暂存凭据确认超时" in (waiting.last_error or "")

    second: Final = await service.get_environment(card.id)
    assert isinstance(second, Success)
    assert second.value.status is EnvironmentStatus.READY
    assert attempts == 2
    ready: Final = await envs.get(card.id)
    assert ready is not None and not ready.oauth_staged and ready.auth_file_name == "codex-pool.json"


@pytest.mark.asyncio
async def test_validate_marks_credentials_saved_when_configuration_pending_on_error(
    deletion_registry, tmp_path: Path,
) -> None:
    from account_pool.oauth_automation.runner import operation

    async with _execution(deletion_registry, tmp_path, "one@example.test") as case:
        registry, card, _, runner, _, _, _, _, _ = case
        now: Final = datetime.now(timezone.utc)
        async with registry.repository.transaction() as tx:
            (row,) = tx.snapshot.jobs
            await tx.save(
                tx.snapshot.model_copy(
                    update={
                        "jobs": (
                            row.model_copy(
                                update={
                                    "item": row.item.model_copy(
                                        update={"stage": "validating", "expires_at": now + timedelta(minutes=5)}
                                    )
                                }
                            ),
                        )
                    }
                )
            )
        saved_card: Final = await registry.environments.save_if_version(
            card.model_copy(
                update={
                    "version": card.version + 1,
                    "status": EnvironmentStatus.ERROR,
                    "configuration_pending": True,
                    "auth_file_name": "codex-pool.json",
                    "credential_email": "one@example.test",
                    "credential_fingerprints": ("fp-saved",),
                    "oauth_staged": False,
                    "oauth_automation_operation": operation(row),
                    "oauth_state_consumed_at": now,
                }
            ),
            card.version,
        )
        assert saved_card is not None
        await runner.run_once()
        failed: Final = (await registry.view()).jobs[0]
        assert failed.stage == "verification_failed"
        assert failed.credentials_saved is True
        assert "配置尚未同步" in failed.message


def test_saved_login_can_replace_allows_active_at_fallback_and_refresh_failures_while_keeping_guards() -> None:
    from account_pool.application.authorization import saved_login_can_replace
    from account_pool.domain import (
        AccessTokenFallbackStatus,
        CredentialRefreshStatus,
        SupplierKind,
        utc_now,
    )

    now: Final = utc_now()
    base: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "supplier": SupplierKind.OPENAI_CODEX,
            "enabled": True,
            "manual_cooldown": False,
            "auth_file_disabled": False,
            "configuration_pending": False,
            "desired_configuration_version": 1,
            "observed_configuration_version": 1,
            "enabled_models": ("gpt-5",),
            "credential_email": "user@example.test",
            "auth_file_name": "codex.json",
            "auth_index": "idx-1",
        }
    )
    assert saved_login_can_replace(base, "USER@example.test", now)
    assert not saved_login_can_replace(base, "other@example.test", now)

    active_fallback: Final = AccessTokenFallbackStatus(
        enabled=True,
        active=True,
        reason="temporary_access",
        failure_source="refresh",
        expires_at=now + timedelta(hours=2),
        verified_models=("gpt-5",),
    )
    assert active_fallback.usable_for("gpt-5", now)
    fallback_ready: Final = base.model_copy(update={"access_token_fallback": active_fallback})
    assert saved_login_can_replace(fallback_ready, "USER@example.test", now)
    assert not saved_login_can_replace(fallback_ready, "other@example.test", now)

    for schedule_reason in ("reauthorization_required", "refresh_outcome_unknown"):
        scheduled: Final = base.model_copy(
            update={"credential_refresh": CredentialRefreshStatus(schedule_reason=schedule_reason)}
        )
        assert saved_login_can_replace(scheduled, "user@example.test", now)

    for blocked_updates in (
        {"enabled": False},
        {"manual_cooldown": True},
        {"auth_file_disabled": True},
        {"configuration_pending": True},
        {"credential_refresh": CredentialRefreshStatus(save_pending=True, schedule_reason="reauthorization_required")},
    ):
        assert not saved_login_can_replace(fallback_ready.model_copy(update=blocked_updates), "user@example.test", now)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["microsoft", "imap"])
async def test_reauth_auto_polls_bound_mailbox_code_once_and_persists_rotated_secret(memory_execution, method) -> None:
    from account_pool.email_rebinding.models import MailboxSecret, MailboxView
    from account_pool.oauth_automation.models import AutomationSettings

    registry, card, _, runner, _, commands, _, _, _ = memory_execution
    checked: Final = await registry.self_check()
    assert isinstance(checked, Success)
    assert isinstance(await registry.save_settings(AutomationSettings(enabled=True), checked.value.version), Success)

    mailbox_id: Final = uuid4()
    saved_secrets: list[MailboxSecret] = []
    poll_calls: list[datetime] = []
    sent_codes: list[str] = []

    class FakeBoundMailboxes:
        def __init__(self, target_email: str, env_id):
            self.target_email = target_email
            self.env_id = env_id

        async def bound_mailbox_for_environment(self, environment_id, email):
            if environment_id == self.env_id and email.casefold() == self.target_email.casefold():
                return MailboxView(
                    id=mailbox_id, email=self.target_email, method=method, status="bound", environment_id=self.env_id
                )
            return None

        async def mail_secret(self, mid):
            assert mid == mailbox_id
            return MailboxSecret(email=self.target_email, method=method, refresh_token="old-rt")

        async def save_mail_secret(self, mid, secret):
            assert mid == mailbox_id
            saved_secrets.append(secret)

    class FakeMailboxReader:
        async def poll(self, secret, since, persist, *, supplier):
            poll_calls.append(since)
            await persist(secret.model_copy(update={"refresh_token": "rotated-rt"}))
            return "654321"

    async def code_worker(request: httpx.Request) -> httpx.Response:
        import json

        payload = json.loads(request.content)
        action = payload["action"]
        commands.append(action)
        if action == "code":
            sent_codes.append(payload["code"])
            return httpx.Response(200, json={"status": "running", "reason": None, "expires_at": "2099-01-01T00:00:00Z"})
        if action == "status" and "fixture-waiting" in commands:
            return httpx.Response(200, json={
                "status": "waiting", "reason": "verification_required", "expires_at": "2099-01-01T00:00:00Z",
                "diagnostic": {"step": "email_verification", "reason": "email_verification", "http_status": 200},
            })
        return httpx.Response(200, json={"status": "running", "reason": None, "expires_at": "2099-01-01T00:00:00Z"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(code_worker)) as http:
        auto_runner: Final = replace(
            runner,
            worker=replace(runner.worker, http=http),
            bound_mailboxes=FakeBoundMailboxes("one@example.test", card.id),
            mailbox_reader=FakeMailboxReader(),
        )
        await auto_runner.run_once()
        commands.append("fixture-waiting")
        await auto_runner.run_once()
        assert sent_codes == ["654321"]
        assert len(saved_secrets) == 1 and saved_secrets[0].refresh_token == "rotated-rt"
        job_after = (await registry.view()).jobs[0]
        assert job_after.stage == "running" and not job_after.awaiting_email_code
        assert "654321" not in job_after.message

        # Re-entering email verification after one auto-submit must NOT poll or submit again.
        await auto_runner.run_once()
        assert len(poll_calls) == 1
        assert sent_codes == ["654321"]
        fallback_job = (await registry.view()).jobs[0]
        assert fallback_job.stage == "waiting" and fallback_job.awaiting_email_code
        assert "未通过或已失效" in fallback_job.message
        assert poll_calls[0] >= fallback_job.created_at


@pytest.mark.asyncio
async def test_reauth_email_code_degrades_on_unavailable_timeout_unmatched_and_allows_manual_submit(
    memory_execution,
) -> None:
    from account_pool.email_rebinding.mailbox import MailboxUnavailable
    from account_pool.email_rebinding.models import MailboxSecret, MailboxView
    from account_pool.oauth_automation.models import AutomationSettings

    registry, card, _, runner, _, commands, _, _, _ = memory_execution
    checked: Final = await registry.self_check()
    assert isinstance(checked, Success)
    assert isinstance(await registry.save_settings(AutomationSettings(enabled=True), checked.value.version), Success)

    sent_codes: list[str] = []
    mailbox_id: Final = uuid4()
    poll_mode = "unavailable"
    current_time = datetime.now(timezone.utc) + timedelta(seconds=1)

    class FakeBoundMailboxes:
        async def bound_mailbox_for_environment(self, environment_id, email):
            if poll_mode == "unbound":
                return None
            return MailboxView(
                id=mailbox_id, email=email, method="microsoft", status="bound", environment_id=environment_id
            )

        async def mail_secret(self, mid):
            return MailboxSecret(email="one@example.test", method="microsoft", refresh_token="rt")

        async def save_mail_secret(self, mid, secret):
            return None

    class FakeMailboxReader:
        async def poll(self, secret, since, persist, *, supplier):
            if poll_mode == "unavailable":
                raise MailboxUnavailable("down")
            return None

    async def code_worker(request: httpx.Request) -> httpx.Response:
        import json

        payload = json.loads(request.content)
        action = payload["action"]
        commands.append(action)
        if action == "code":
            sent_codes.append(payload["code"])
            return httpx.Response(200, json={"status": "running", "reason": None, "expires_at": "2099-01-01T00:00:00Z"})
        if action == "status" and "fixture-waiting" in commands:
            return httpx.Response(200, json={
                "status": "waiting", "reason": "verification_required", "expires_at": "2099-01-01T00:00:00Z",
                "diagnostic": {"step": "email_verification", "reason": "email_verification", "http_status": 200},
            })
        return httpx.Response(200, json={"status": "running", "reason": None, "expires_at": "2099-01-01T00:00:00Z"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(code_worker)) as http:
        manual_runner: Final = replace(
            runner,
            worker=replace(runner.worker, http=http),
            clock=lambda: current_time,
            bound_mailboxes=FakeBoundMailboxes(),
            mailbox_reader=FakeMailboxReader(),
            email_code_timeout_seconds=30,
        )
        await manual_runner.run_once()
        commands.append("fixture-waiting")
        await manual_runner.run_once()
        unavailable_job = (await registry.view()).jobs[0]
        assert unavailable_job.stage == "waiting" and unavailable_job.awaiting_email_code
        assert "自动收信失败" in unavailable_job.message
        assert sent_codes == []

        # Manual 6-digit code submission succeeds and clears awaiting_email_code.
        submitted_code: Final = await manual_runner.submit_email_code(unavailable_job.id, "112233")
        assert isinstance(submitted_code, Success)
        assert submitted_code.value.stage == "running" and not submitted_code.value.awaiting_email_code
        assert sent_codes == ["112233"]

        # Non-waiting job must reject manual code submission.
        rejected: Final = await manual_runner.submit_email_code(unavailable_job.id, "445566")
        assert isinstance(rejected, Failure)

        # Retry resets email_code_* state cleanly.
        assert isinstance(await registry.cancel(unavailable_job.id), Success)
        await manual_runner.run_once()
        assert isinstance(await manual_runner.action(unavailable_job.id, "retry"), Success)
        stored = (await registry.repository.read()).jobs[0]
        assert stored.email_code_requested_at is None
        assert stored.email_code_submitted is False
        assert stored.email_code_poll_failed is False

        # Unbound mailbox never polls or submits, and timeout marks poll_failed.
        poll_mode = "unbound"
        await manual_runner.run_once()
        commands.append("fixture-waiting")
        await manual_runner.run_once()
        unbound_job = (await registry.view()).jobs[0]
        assert unbound_job.awaiting_email_code and "上游要求邮箱验证" in unbound_job.message
        assert sent_codes == ["112233"]

        poll_mode = "timeout"
        await manual_runner.run_once()
        current_time = current_time + timedelta(seconds=31)
        await manual_runner.run_once()
        timed_out_job = (await registry.view()).jobs[0]
        assert timed_out_job.awaiting_email_code and "超时" in timed_out_job.message
        assert (await registry.repository.read()).jobs[0].email_code_poll_failed is True


@pytest.mark.asyncio
async def test_reauth_email_code_anchors_challenge_time_with_narrow_jitter(memory_execution) -> None:
    from account_pool.email_rebinding.models import MailboxSecret, MailboxView
    from account_pool.oauth_automation.models import AutomationSettings

    registry, card, _, runner, _, commands, _, _, _ = memory_execution
    checked: Final = await registry.self_check()
    assert isinstance(checked, Success)
    assert isinstance(await registry.save_settings(AutomationSettings(enabled=True), checked.value.version), Success)

    mailbox_id: Final = uuid4()
    start_time: Final = datetime.now(timezone.utc)
    current_time = start_time + timedelta(seconds=40)
    stale_mail_time: Final = current_time - timedelta(seconds=15)
    seen_since: list[datetime] = []

    class FakeBoundMailboxes:
        async def bound_mailbox_for_environment(self, environment_id, email):
            return MailboxView(
                id=mailbox_id, email=email, method="microsoft", status="bound", environment_id=environment_id
            )

        async def mail_secret(self, mid):
            return MailboxSecret(email="one@example.test", method="microsoft", refresh_token="rt")

        async def save_mail_secret(self, mid, secret):
            return None

    class FakeMailboxReader:
        async def poll(self, secret, since, persist, *, supplier):
            seen_since.append(since)
            if stale_mail_time >= since:
                return "999999"
            return None

    async def code_worker(request: httpx.Request) -> httpx.Response:
        import json

        action = json.loads(request.content)["action"]
        commands.append(action)
        if action == "status" and "fixture-waiting" in commands:
            return httpx.Response(200, json={
                "status": "waiting", "reason": "verification_required", "expires_at": "2099-01-01T00:00:00Z",
                "diagnostic": {"step": "email_verification", "reason": "email_verification", "http_status": 200},
            })
        return httpx.Response(200, json={"status": "running", "reason": None, "expires_at": "2099-01-01T00:00:00Z"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(code_worker)) as http:
        auto_runner: Final = replace(
            runner,
            worker=replace(runner.worker, http=http),
            clock=lambda: current_time,
            bound_mailboxes=FakeBoundMailboxes(),
            mailbox_reader=FakeMailboxReader(),
        )
        await auto_runner.run_once()
        commands.append("fixture-waiting")
        await auto_runner.run_once()

    assert len(seen_since) == 1
    # 锚点仅保留 5s 抖动，不会误取 15s 前落箱的旧验证码。
    assert seen_since[0] > stale_mail_time
    assert (current_time - seen_since[0]) <= timedelta(seconds=5)
