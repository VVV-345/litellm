"""验证上号隔离、去重、重试、密码保护及等待授权的真实状态。"""

import json
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from account_pool.domain import (
    CreateEnvironmentRequest,
    EnvironmentStatus,
    ModelCooldown,
    ModelQuotaSnapshot,
    ProxyMode,
    QuotaSnapshot,
    QuotaWindow,
    SupplierKind,
    utc_now,
)
from account_pool.onboarding.models import OnboardingAction, OnboardingEntry, OnboardingImport, OnboardingTarget
from account_pool.onboarding.service import OnboardingService, target_view, usable_models
from account_pool.result import Failure, Success
from account_pool.secrets import EnvironmentSecretDeriver
from account_pool.service import EnvironmentService
from test_account_pool import (
    FakeCLIProxy,
    FakeRuntime,
    MemoryRepository,
    StaticProfiles,
    _fake_channels,
    _record,
    _settings,
)


class MemoryOnboarding:
    def __init__(self):
        self.rows = {}
        self.target_rows = {}

    @asynccontextmanager
    async def worker_lock(self):
        yield True

    async def list(self):
        return tuple(self.rows.values())

    async def get(self, item_id):
        return self.rows.get(item_id)

    async def insert(self, row):
        if row.item.id in self.rows or any(
            set(row.fingerprints) & set(other.fingerprints) for other in self.rows.values()
        ):
            return False
        self.rows[row.item.id] = row
        return True

    async def save(self, row):
        self.rows[row.item.id] = row

    async def targets(self):
        return tuple(self.target_rows.values())

    async def save_target(self, target):
        self.target_rows[target.supplier] = target


def setup_service(tmp_path: Path, cli: FakeCLIProxy | None = None, profiles: StaticProfiles | None = None):
    environments = MemoryRepository(_record(status=EnvironmentStatus.READY))
    runtime = FakeRuntime()
    upstream = cli or FakeCLIProxy()
    secrets = EnvironmentSecretDeriver("s" * 32)
    service = EnvironmentService(
        _settings(tmp_path),
        environments,
        runtime,
        upstream,
        profiles or StaticProfiles("http://onboarding-proxy.example:8080"),
        secrets,
        channels=_fake_channels(runtime, upstream),
        direct_credential_validation_timeout_seconds=0.02,
        direct_credential_validation_interval_seconds=0,
    )
    tasks = MemoryOnboarding()
    return OnboardingService(tasks, environments, service, secrets), tasks, environments, runtime, upstream, service


def file_request():
    return OnboardingImport(
        job_id=uuid4(),
        source="auth_file",
        supplier="openai_codex",
        entries=(
            OnboardingEntry(
                label="account.json",
                content='{"type":"codex","email":"test@example.com","refresh_token":"private-refresh"}',
            ),
        ),
    )


def oauth_request(prepare=True):
    return OnboardingImport(
        job_id=uuid4(),
        source="oauth",
        supplier="openai_codex",
        mailbox="gmail",
        prepare_mailbox=prepare,
        proxy_profile_id="onboarding-proxy",
        entries=(
            OnboardingEntry(
                label="test@example.com", mailbox_password="mail-secret", supplier_password="supplier-secret"
            ),
        ),
    )


def test_model_target_excludes_exhausted_quota_and_active_model_cooldowns():
    exhausted = QuotaSnapshot(
        windows=(QuotaWindow(name="usage", used_percent=100, remaining_percent=0, window_minutes=60),)
    )
    record = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "enabled_models": ("available", "exhausted", "cooling"),
            "model_quotas": (ModelQuotaSnapshot(model="exhausted", quota=exhausted),),
            "model_cooldowns": (ModelCooldown(model="cooling", retry_at=utc_now() + timedelta(minutes=1)),),
        }
    )
    assert usable_models(record) == ("available",)
    review = exhausted.windows[0].model_copy(update={"name": "Code review weekly"})
    assert usable_models(record.model_copy(update={"quota": QuotaSnapshot(windows=(review,))})) == ("available",)
    assert usable_models(record.model_copy(update={"quota": exhausted})) == ()


async def test_file_import_creates_one_card_without_oauth_and_survives_resubmission(tmp_path):
    service, tasks, environments, runtime, cli, _ = setup_service(tmp_path)
    request = file_request()
    first = await service.submit(request)
    repeated = await service.submit(request)
    assert first.items == repeated.items
    assert repeated.preview[0].status == "duplicate"
    assert "private-refresh" not in tasks.rows[first.items[0].id].model_dump_json()
    await service.run_once()
    item = (await service.list())[0]
    assert item.state == "ready"
    assert item.source == "auth_file"
    assert item.mailbox is None
    assert item.card_name == "Codex-套餐待识别-test@example.com"
    assert len(runtime.provisioned) == 1
    assert len(cli.upload_calls) == 1
    assert (await environments.get(item.card_id)).oauth_state is None
    assert not cli.submit_calls and not cli.authorization_status_calls
    assert isinstance(await service.reveal(item.id), Failure)
    assert target_view(OnboardingTarget(supplier="openai_codex", count=1), (item,)).ready == 0


def sub2api_fixture():
    return {
        "name": "fixture@example.test",
        "platform": "openai",
        "type": "oauth",
        "credentials": {
            "access_token": "fixture-access",
            "refresh_token": "fixture-refresh",
            "chatgpt_account_id": "fixture-account",
            "email": "fixture@example.test",
            "plan_type": "plus",
        },
        "extra": {"last_refresh": "2026-10-28T04:20:05.764Z"},
        "concurrency": 10,
        "priority": 1,
    }


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("filename", ["sub2.json", "sub2.txt"])
async def test_sub2api_batch_normalizes_tokens_before_ownership_and_upload(tmp_path, wrapped, filename):
    service, _, _, _, cli, _ = setup_service(tmp_path)
    account = sub2api_fixture()
    content = json.dumps({"accounts": [account], "proxies": []} if wrapped else account)
    request = file_request().model_copy(update={"entries": (OnboardingEntry(label=filename, content=content),)})
    result = await service.submit(request)
    assert result.preview[0].status == "valid"
    await service.run_once()
    assert (await service.list())[0].state == "ready"
    uploaded = json.loads(cli.upload_calls[0][2])
    assert uploaded["type"] == "codex"
    assert uploaded["refresh_token"] == "fixture-refresh"
    assert uploaded["account_id"] == "fixture-account"
    assert uploaded["plan_type"] == "plus"
    assert uploaded["last_refresh"] == "2026-10-28T04:20:05.764Z"
    assert "credentials" not in uploaded and "concurrency" not in uploaded
    cpa = request.model_copy(
        update={"job_id": uuid4(), "entries": (OnboardingEntry(label="same.json", content=json.dumps(uploaded)),)}
    )
    assert (await service.preview(cpa))[0].status == "duplicate"


async def test_sub2api_single_upload_uses_the_same_normalization(tmp_path):
    _, _, environments, _, cli, environment_service = setup_service(tmp_path)
    record = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    await environments.save(record)
    result = await environment_service.upload_auth_file(
        record.id, "sub2.json", json.dumps(sub2api_fixture()).encode(), "application/json"
    )
    assert isinstance(result, Success)
    assert json.loads(cli.upload_calls[0][2])["account_id"] == "fixture-account"


@pytest.mark.parametrize("prefix", ["", "卡密导出\n\n", "\ufeff \r\n 卡密导出 \r\n\r\n"])
async def test_two_factor_text_creates_encrypted_oauth_tasks_without_fake_auth_files(tmp_path, prefix):
    service, tasks, _, _, cli, _ = setup_service(tmp_path)
    content = "first@example.test----fixture-password----JBSWY3DPEHPK3PXP\r\nsecond@example.test----other-password----JBSWY3DPEHPK3PXP"
    request = file_request().model_copy(
        update={
            "proxy_profile_id": "onboarding-proxy",
            "entries": (OnboardingEntry(label="accounts.txt", content=prefix + content),),
        }
    )
    result = await service.submit(request)
    assert len(result.items) == 2
    assert all(item.source == "oauth" and item.state == "queued" for item in result.items)
    assert "fixture-password" not in result.model_dump_json()
    assert "JBSWY3DPEHPK3PXP" not in tasks.rows[result.items[0].id].model_dump_json()
    revealed = await service.reveal(result.items[0].id)
    assert revealed.value.mailbox_password == ""
    assert revealed.value.supplier_password == "fixture-password"
    assert revealed.value.totp_secret == "JBSWY3DPEHPK3PXP"
    await service.run_once()
    assert (await service.list())[0].state == "awaiting_authorization"
    assert not cli.upload_calls


@pytest.mark.parametrize(
    "content",
    [
        "fixture@example.test----password----bad!secret",
        "fixture@example.test----password----JBSWY3DPEHPK3PXP----extra",
        "卡密导出\n\nfixture@example.test----password----JBSWY3DPEHPK3PXP\ninvalid-account",
        "fixture@example.test----password----JBSWY3DPEHPK3PXP\n卡密导出",
    ],
)
async def test_invalid_two_factor_text_never_echoes_secret_or_creates_tasks(tmp_path, content):
    service, _, _, runtime, _, _ = setup_service(tmp_path)
    request = file_request().model_copy(
        update={
            "proxy_profile_id": "onboarding-proxy",
            "entries": (OnboardingEntry(label="accounts.txt", content=content),),
        }
    )
    result = await service.submit(request)
    assert result.preview[0].status == "invalid"
    assert not result.items and not runtime.provisioned
    assert "password" not in result.model_dump_json() and "bad!secret" not in result.model_dump_json()


@pytest.mark.parametrize(
    "content,supplier,message",
    [
        ("fixture@example.test----password----bad!secret", "openai_codex", "2FA 密钥必须是有效的 Base32 字符串"),
        ("fixture@example.test----password----JBSWY3DPEHPK3PXP----extra", "openai_codex",
         "2FA 格式应为：邮箱----供应商密码----2FA密钥，每行一个账号"),
        ("fixture@example.test----password----JBSWY3DPEHPK3PXP", "anthropic_claude", "当前 2FA 格式仅支持 Codex 账号"),
        ('{"platform":"openai","type":"oauth","credentials":{}}', "openai_codex",
         "Sub2API 文件缺少 access_token 或 refresh_token，请重新导出 OAuth 凭据"),
        ('{"refresh_token":"fixture-secret",', "openai_codex", "认证文件格式无效，请选择 CPA、Sub2API JSON 或 2FA 文本"),
    ],
)
async def test_import_preserves_safe_format_error_in_preview_and_submit(tmp_path, content, supplier, message):
    service, tasks, _, runtime, _, _ = setup_service(tmp_path)
    request = file_request().model_copy(update={
        "supplier": supplier, "proxy_profile_id": "onboarding-proxy",
        "entries": (OnboardingEntry(label="export.txt", content=content),),
    })
    preview = await service.preview(request)
    result = await service.submit(request)
    assert preview == result.preview
    assert preview[0].status == "invalid" and preview[0].message == message
    assert not result.items and not tasks.rows and not runtime.provisioned
    assert "fixture-secret" not in result.model_dump_json() and "bad!secret" not in result.model_dump_json()


async def test_invalid_file_does_not_shift_expanded_accounts_or_create_a_task(tmp_path):
    service, tasks, _, _, _, _ = setup_service(tmp_path)
    accounts = [{**sub2api_fixture(), "credentials": {"refresh_token": f"fixture-{index}"}} for index in range(2)]
    request = file_request().model_copy(update={"entries": (
        OnboardingEntry(label="invalid.txt", content="fixture@example.test----password----invalid-key"),
        OnboardingEntry(label="package.json", content=json.dumps({"accounts": accounts})),
        OnboardingEntry(label="duplicate.json", content=json.dumps(accounts[0])),
    )})
    result = await service.submit(request)
    assert [row.index for row in result.preview] == [0, 1, 2, 3]
    assert [row.status for row in result.preview] == ["invalid", "valid", "valid", "duplicate"]
    assert result.preview[0].message == "2FA 密钥必须是有效的 Base32 字符串"
    assert [row.label for row in result.items] == ["import-1.json", "import-2.json"]
    assert len(tasks.rows) == 2


@pytest.mark.parametrize("count", [100, 101])
def test_two_factor_export_header_does_not_count_as_an_account(count):
    from account_pool.credential_import import parse_two_factor_text
    from account_pool.credential_ownership import CredentialConflict

    content = "卡密导出\n\n" + "\n".join(
        f"fixture-{index}@example.test----password----JBSWY3DPEHPK3PXP" for index in range(count)
    )
    if count == 100:
        assert len(parse_two_factor_text(content, "openai_codex")) == 100
    else:
        with pytest.raises(CredentialConflict):
            parse_two_factor_text(content, "openai_codex")


async def test_two_factor_import_requires_proxy_and_rejects_wrong_provider(tmp_path):
    service, _, _, _, _, _ = setup_service(tmp_path)
    request = file_request().model_copy(
        update={
            "entries": (
                OnboardingEntry(label="accounts.txt", content="fixture@example.test----password----JBSWY3DPEHPK3PXP"),
            )
        }
    )
    assert (await service.preview(request))[0].status == "invalid"
    wrong = request.model_copy(update={"proxy_profile_id": "onboarding-proxy", "supplier": "anthropic_claude"})
    assert (await service.preview(wrong))[0].status == "invalid"


async def test_sub2api_multi_account_package_expands_and_enforces_batch_limit(tmp_path):
    service, _, _, _, _, _ = setup_service(tmp_path)
    accounts = [{**sub2api_fixture(), "credentials": {"refresh_token": f"fixture-{index}"}} for index in range(2)]
    request = file_request().model_copy(
        update={
            "entries": (
                OnboardingEntry(label="export.json", content=json.dumps({"accounts": accounts, "proxies": []})),
            )
        }
    )
    result = await service.submit(request)
    assert len(result.items) == 2 and result.items[0].card_id != result.items[1].card_id
    oversized = request.model_copy(
        update={
            "entries": tuple(
                OnboardingEntry(label=f"batch-{index}.json", content=json.dumps({"accounts": accounts}))
                for index in range(51)
            )
        }
    )
    assert (await service.preview(oversized))[0].status == "invalid"


@pytest.mark.parametrize("busy", [False, True])
async def test_two_factor_pending_card_does_not_use_credentials_before_authorization_completes(tmp_path, monkeypatch, busy):
    import asyncio

    from account_pool.domain import ProxyMode

    service, repo, environments, _, cli, _ = setup_service(tmp_path)
    if busy:
        first = True

        @asynccontextmanager
        async def busy_after_import():
            nonlocal first
            acquired, first = first, False
            yield acquired

        monkeypatch.setattr(repo, "worker_lock", busy_after_import)
        monkeypatch.setattr("account_pool.onboarding.service._WRITEBACK_LOCK_TIMEOUT", 0.02, raising=False)
    record = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None).model_copy(
        update={"proxy_mode": ProxyMode.PROFILE, "proxy_profile_id": "onboarding-proxy"}
    )
    await environments.save(record)
    result = await asyncio.wait_for(
        service.import_login_file(record.id, "fixture@example.test----password----JBSWY3DPEHPK3PXP"), timeout=1
    )
    if busy:
        assert isinstance(result, Failure) and result.code.value == "conflict" and "回写锁" in result.message
        assert not service._active_item_ids
        return
    assert isinstance(result, Success)
    assert result.value.status is EnvironmentStatus.AWAITING_AUTHORIZATION
    assert not cli.authorization_status_calls


async def test_two_factor_empty_card_guard_preserves_a_concurrently_uploaded_credential(tmp_path):
    _, _, environments, _, cli, environment_service = setup_service(tmp_path)
    record = (await environments.list())[0]
    result = await environment_service.authorize_environment(record.id, require_empty=True)
    assert isinstance(result, Failure)
    assert (await environments.get(record.id)).auth_file_name == record.auth_file_name
    assert not cli.events


def test_sub2api_normalization_preserves_real_tokens_and_derives_access_expiration():
    import base64

    from account_pool.credential_import import normalize_auth_file

    claims = base64.urlsafe_b64encode(b'{"exp":1794018581}').decode().rstrip("=")
    account = sub2api_fixture()
    account["credentials"].update({"access_token": f"header.{claims}.signature", "id_token": "real-fixture-id"})
    normalized = json.loads(normalize_auth_file(json.dumps(account).encode(), "openai_codex"))
    assert normalized["expired"] == "2026-11-07T02:29:41+00:00"
    assert normalized["id_token"] == "real-fixture-id"
    assert normalized["access_token"] == f"header.{claims}.signature"


@pytest.mark.parametrize(
    "changes", [{"platform": "anthropic"}, {"type": "api_key"}, {"credentials": {"account_id": "no-token"}}]
)
async def test_unsupported_sub2api_does_not_replace_existing_file(tmp_path, changes):
    _, _, environments, _, cli, environment_service = setup_service(tmp_path)
    record = (await environments.list())[0]
    result = await environment_service.upload_auth_file(
        record.id, "sub2.json", json.dumps({**sub2api_fixture(), **changes}).encode(), "application/json", replace=True
    )
    assert isinstance(result, Failure)
    assert (await environments.get(record.id)).auth_file_name == record.auth_file_name
    assert not cli.upload_calls


async def test_failed_file_validation_reuses_original_card_on_retry(tmp_path):
    cli = FakeCLIProxy(data_plane_healthy=False)
    service, _, _, runtime, _, _ = setup_service(tmp_path, cli)
    first = await service.submit(file_request())
    await service.run_once()
    assert (await service.list())[0].state == "failed"
    cli.data_plane_healthy = True
    await service.action(first.items[0].id, OnboardingAction(action="retry"))
    await service.run_once()
    item = (await service.list())[0]
    assert item.state == "ready"
    assert item.card_id == first.items[0].card_id
    assert {card.id for card in runtime.provisioned} == {item.card_id}


async def test_oauth_onboarding_uses_selected_proxy_for_card(tmp_path):
    service, _, environments, _, cli, _ = setup_service(tmp_path)
    request = OnboardingImport.model_validate(
        {**oauth_request(prepare=False).model_dump(), "proxy_profile_id": "onboarding-proxy"}
    )
    item = (await service.submit(request)).items[0]
    await service.action(item.id, OnboardingAction(action="start"))

    await service.run_once()

    record = await environments.get(item.card_id)
    assert record is not None
    assert record.proxy_profile_id == "onboarding-proxy"
    assert record.desired_configuration is not None
    assert record.desired_configuration.proxy_url == "http://onboarding-proxy.example:8080"
    assert cli.events[:2] == ["proxy:http://onboarding-proxy.example:8080", "oauth"]


async def test_preview_rejects_provider_mismatch_and_deduplicates_rotated_credentials(tmp_path):
    service, _, _, _, _, _ = setup_service(tmp_path)
    original = file_request()
    request = original.model_copy(
        update={
            "entries": (
                original.entries[0],
                original.entries[0].model_copy(
                    update={"content": '{"type":"codex","email":"test@example.com","refresh_token":"rotated"}'}
                ),
                original.entries[0].model_copy(update={"content": '{"type":"claude","refresh_token":"other"}'}),
                original.entries[0].model_copy(update={"content": "[]"}),
            )
        }
    )
    assert [item.status for item in await service.preview(request)] == ["valid", "duplicate", "invalid", "invalid"]


async def test_mailbox_secrets_are_separate_and_generated_password_requires_confirmation(tmp_path):
    service, tasks, _, runtime, _, _ = setup_service(tmp_path)
    item = (await service.submit(oauth_request())).items[0]
    assert item.state == "awaiting_mailbox"
    assert "mail-secret" not in tasks.rows[item.id].model_dump_json()
    assert "supplier-secret" not in item.model_dump_json()
    assert isinstance(await service.action(item.id, OnboardingAction(action="start")), Failure)
    await service.action(item.id, OnboardingAction(action="generate_password"))
    secrets = await service.reveal(item.id)
    assert isinstance(secrets, Success)
    assert secrets.value.mailbox_password == "mail-secret"
    assert secrets.value.supplier_password == "supplier-secret"
    assert secrets.value.proposed_password
    assert (await service.list())[0].state == "awaiting_mailbox"
    await service.action(item.id, OnboardingAction(action="mailbox_ready"))
    confirmed = await service.reveal(item.id)
    assert confirmed.value.mailbox_password == secrets.value.proposed_password
    assert confirmed.value.supplier_password == "supplier-secret"
    assert (await service.list())[0].state == "standby"
    assert not runtime.provisioned


async def test_target_counts_pending_and_restart_does_not_create_another_card(tmp_path):
    service, tasks, environments, runtime, _, environment_service = setup_service(tmp_path)
    request = oauth_request(prepare=False)
    second = request.entries[0].model_copy(update={"label": "other@example.com"})
    await service.submit(request.model_copy(update={"entries": (*request.entries, second)}))
    await tasks.save_target(OnboardingTarget(supplier="openai_codex", count=1, enabled=True))
    await service.run_once()
    items = await service.list()
    assert [item.state for item in items] == ["awaiting_authorization", "standby"]
    assert len(runtime.provisioned) == 1
    assert isinstance(await service.authorization(items[0].id), Success)
    restarted = OnboardingService(tasks, environments, environment_service, EnvironmentSecretDeriver("s" * 32))
    await restarted.run_once()
    assert len(runtime.provisioned) == 1
    target = (await restarted.targets())[0]
    assert target.ready == 0 and target.in_progress == 1 and target.shortage == 0


async def test_manual_disable_is_respected(tmp_path):
    service, tasks, environments, _, _, _ = setup_service(tmp_path)
    item = (await service.submit(oauth_request(prepare=False))).items[0]
    await service.action(item.id, OnboardingAction(action="start"))
    await service.run_once()
    record = await environments.get(item.card_id)
    await environments.save(record.model_copy(update={"enabled": False}))
    row = tasks.rows[item.id]
    tasks.rows[item.id] = row.model_copy(
        update={"item": row.item.model_copy(update={"updated_at": utc_now() - timedelta(minutes=1)})}
    )
    await service.run_once()
    assert (await service.list())[0].state == "disabled"
    assert (await environments.get(item.card_id)).enabled is False


async def test_expired_oauth_stops_for_manual_retry(tmp_path):
    service, tasks, environments, runtime, _, _ = setup_service(tmp_path)
    item = (await service.submit(oauth_request(prepare=False))).items[0]
    await service.action(item.id, OnboardingAction(action="start"))
    await service.run_once()
    record = await environments.get(item.card_id)
    await environments.save(record.model_copy(update={"oauth_expires_at": utc_now() - timedelta(minutes=1)}))
    row = tasks.rows[item.id]
    tasks.rows[item.id] = row.model_copy(
        update={"item": row.item.model_copy(update={"updated_at": utc_now() - timedelta(minutes=1)})}
    )
    await service.run_once()
    assert (await service.list())[0].state == "failed"
    assert isinstance(await service.authorization(item.id), Failure)
    assert len(runtime.provisioned) == 1


async def test_running_file_job_recovers_after_restart(tmp_path):
    service, tasks, environments, runtime, _, environment_service = setup_service(tmp_path)
    item = (await service.submit(file_request())).items[0]
    row = tasks.rows[item.id]
    tasks.rows[item.id] = row.model_copy(
        update={"item": row.item.model_copy(update={"state": "running", "attempts": 1})}
    )
    restarted = OnboardingService(tasks, environments, environment_service, EnvironmentSecretDeriver("s" * 32))
    await restarted.run_once()
    assert (await restarted.list())[0].state == "ready"
    assert len(runtime.provisioned) == 1


async def test_oauth_identity_mismatch_disables_wrong_account(tmp_path):
    service, tasks, environments, _, _, _ = setup_service(tmp_path)
    item = (await service.submit(oauth_request(prepare=False))).items[0]
    await service.action(item.id, OnboardingAction(action="start"))
    await service.run_once()
    record = await environments.get(item.card_id)
    ready = record.model_copy(
        update={
            "status": EnvironmentStatus.READY,
            "credential_email": "wrong@example.com",
            "auth_file_name": "codex.json",
            "oauth_state": None,
            "oauth_expires_at": None,
            "available_models": ("example-model",),
            "enabled_models": ("example-model",),
        }
    )
    await environments.save(ready)
    await service._complete(tasks.rows[item.id], ready)
    assert (await service.list())[0].state == "failed"
    assert (await environments.get(item.card_id)).enabled is False


async def test_file_creation_keeps_observed_cooldown_instead_of_forcing_ready(tmp_path):
    _, _, environments, _, _, service = setup_service(
        tmp_path, FakeCLIProxy(observed_status=EnvironmentStatus.COOLING_DOWN)
    )
    item_id = uuid4()
    result = await service.create_auth_file_environment(
        CreateEnvironmentRequest(name="import", supplier=SupplierKind.OPENAI_CODEX),
        item_id,
        "account.json",
        file_request().entries[0].content.encode(),
    )
    assert isinstance(result, Success)
    assert result.value.status == EnvironmentStatus.COOLING_DOWN
    assert (await environments.get(item_id)).oauth_state is None


async def test_file_import_selected_proxy_overrides_embedded_proxy_without_changing_credentials(tmp_path):
    service, _, environments, _, cli, _ = setup_service(tmp_path)
    original = file_request()
    request = original.model_copy(
        update={
            "proxy_profile_id": "onboarding-proxy",
            "entries": (
                original.entries[0].model_copy(
                    update={
                        "content": json.dumps(
                            {
                                "type": "codex",
                                "email": "test@example.com",
                                "refresh_token": "private-refresh",
                                "proxy_url": "http://embedded-user:embedded-secret@embedded.example:8080",
                                "priority": 17,
                            }
                        )
                    }
                ),
            ),
        }
    )
    item = (await service.submit(request)).items[0]

    await service.run_once()

    record = await environments.get(item.card_id)
    assert record.proxy_profile_id == "onboarding-proxy"
    assert record.desired_configuration.proxy_url == "http://onboarding-proxy.example:8080"
    assert json.loads(cli.upload_calls[0][2]) == {
        "type": "codex",
        "email": "test@example.com",
        "refresh_token": "private-refresh",
        "proxy_url": "http://onboarding-proxy.example:8080",
        "priority": 17,
    }
    assert "embedded-secret" not in (await service.list())[0].model_dump_json()
    assert not cli.submit_calls and not cli.authorization_status_calls


async def test_completion_time_survives_later_observations(tmp_path):
    service, tasks, environments, _, _, _ = setup_service(tmp_path)
    item = (await service.submit(file_request())).items[0]
    await service.run_once()
    row = tasks.rows[item.id]
    assert row.item.completed_at is not None
    completed = utc_now() - timedelta(hours=1)
    tasks.rows[item.id] = row.model_copy(
        update={"item": row.item.model_copy(update={"completed_at": completed, "updated_at": completed})}
    )

    await service._complete(tasks.rows[item.id], await environments.get(item.card_id))

    assert tasks.rows[item.id].item.completed_at == completed
    assert tasks.rows[item.id].item.updated_at > completed


async def test_cleanup_hides_completed_history_and_preserves_cards_and_fingerprints(tmp_path):
    from account_pool.onboarding.models import OnboardingCleanup

    service, tasks, environments, runtime, cli, environment_service = setup_service(tmp_path)
    request = file_request()
    item = (await service.submit(request)).items[0]
    await service.run_once()
    card_before = await environments.get(item.card_id)
    fingerprints = tasks.rows[item.id].fingerprints

    result = await service.cleanup(OnboardingCleanup(source="auth_file"))

    assert isinstance(result, Success) and result.value.cleared == 1
    assert await service.list() == ()
    assert (await environments.get(item.card_id)) == card_before
    assert tasks.rows[item.id].fingerprints == fingerprints
    assert tasks.rows[item.id].ciphertext == ""
    assert (await service.preview(request))[0].status == "duplicate"
    assert (await service.submit(request)).items == ()
    assert isinstance(await service.action(item.id, OnboardingAction(action="retry")), Failure)
    restarted = OnboardingService(tasks, environments, environment_service, EnvironmentSecretDeriver("s" * 32))
    assert await restarted.list() == ()
    assert (await restarted.preview(request))[0].status == "duplicate"
    again = await restarted.cleanup(OnboardingCleanup())
    assert isinstance(again, Success) and again.value.cleared == 0
    assert len(runtime.provisioned) == len(cli.upload_calls) == 1


@pytest.mark.parametrize("state", ("ready", "cooling_down", "disabled"))
async def test_cleanup_uses_completion_cutoff_and_source_not_last_poll_time(tmp_path, state):
    from account_pool.onboarding.models import OnboardingCleanup

    service, tasks, _, _, _, _ = setup_service(tmp_path)
    item = (await service.submit(file_request())).items[0]
    await service.run_once()
    cutoff = utc_now() - timedelta(hours=1)
    row = tasks.rows[item.id]
    tasks.rows[item.id] = row.model_copy(
        update={
            "item": row.item.model_copy(
                update={"state": state, "completed_at": cutoff - timedelta(seconds=1), "updated_at": utc_now()}
            )
        }
    )
    wrong_source = await service.cleanup(OnboardingCleanup(source="oauth", completed_before=cutoff))
    assert isinstance(wrong_source, Success) and wrong_source.value.cleared == 0
    too_early = await service.cleanup(OnboardingCleanup(completed_before=cutoff - timedelta(seconds=1)))
    assert isinstance(too_early, Success) and too_early.value.cleared == 0
    result = await service.cleanup(OnboardingCleanup(source="auth_file", completed_before=cutoff))
    assert isinstance(result, Success) and result.value.cleared == 1


@pytest.mark.parametrize(
    "state", ("awaiting_mailbox", "standby", "queued", "running", "awaiting_authorization", "failed")
)
async def test_cleanup_preserves_unfinished_or_failed_tasks(tmp_path, state):
    from account_pool.onboarding.models import OnboardingCleanup

    service, tasks, _, _, _, _ = setup_service(tmp_path)
    item = (await service.submit(oauth_request())).items[0]
    row = tasks.rows[item.id]
    tasks.rows[item.id] = row.model_copy(update={"item": row.item.model_copy(update={"state": state})})
    result = await service.cleanup(OnboardingCleanup())
    assert isinstance(result, Success) and result.value.cleared == 0
    assert len(await service.list()) == 1
    assert tasks.rows[item.id].ciphertext == row.ciphertext


async def test_cleanup_preserves_explicitly_paused_completed_task(tmp_path):
    from account_pool.onboarding.models import OnboardingCleanup

    service, _, _, _, _, _ = setup_service(tmp_path)
    item = (await service.submit(file_request())).items[0]
    await service.run_once()
    await service.action(item.id, OnboardingAction(action="pause"))

    result = await service.cleanup(OnboardingCleanup())

    assert isinstance(result, Success) and result.value.cleared == 0
    assert (await service.list())[0].state == "disabled"


async def test_cleanup_keeps_oauth_target_accounting_after_restart(tmp_path):
    from account_pool.onboarding.models import OnboardingCleanup

    service, tasks, environments, runtime, _, environment_service = setup_service(tmp_path)
    item = (await service.submit(oauth_request(prepare=False))).items[0]
    await service.action(item.id, OnboardingAction(action="start"))
    await service.run_once()
    record = (await environments.get(item.card_id)).model_copy(
        update={
            "status": EnvironmentStatus.READY,
            "auth_file_name": "account.json",
            "oauth_state": None,
            "oauth_expires_at": None,
            "available_models": ("example-model",),
            "enabled_models": ("example-model",),
        }
    )
    await environments.save(record)
    await service._complete(tasks.rows[item.id], record)
    await tasks.save_target(OnboardingTarget(supplier="openai_codex", enabled=True, count=1))
    ciphertext = tasks.rows[item.id].ciphertext
    result = await service.cleanup(OnboardingCleanup(source="oauth"))
    assert isinstance(result, Success) and result.value.cleared == 1
    assert tasks.rows[item.id].ciphertext == ciphertext

    restarted = OnboardingService(tasks, environments, environment_service, EnvironmentSecretDeriver("s" * 32))

    assert await restarted.list() == ()
    target = (await restarted.targets())[0]
    assert target.ready == 1 and target.shortage == 0
    assert isinstance(await restarted.reveal(item.id), Failure)
    await restarted.submit(
        oauth_request(prepare=False).model_copy(
            update={"entries": (oauth_request().entries[0].model_copy(update={"label": "standby@example.com"}),)}
        )
    )
    await restarted.run_once()
    assert len(runtime.provisioned) == 1
    assert (await restarted.list())[0].state == "standby"


async def test_cleanup_metadata_round_trip_and_legacy_pause_compatibility(tmp_path):
    from account_pool.onboarding.models import OnboardingCleanup
    from account_pool.onboarding.repository import PostgresOnboardingRepository, persisted_item

    service, tasks, _, _, _, _ = setup_service(tmp_path)
    item = (await service.submit(file_request())).items[0]
    await service.run_once()
    await service.cleanup(OnboardingCleanup())
    row = tasks.rows[item.id]
    stored = {
        "payload": persisted_item(row).model_dump(mode="json"),
        "ciphertext": row.ciphertext,
        "fingerprints": list(row.fingerprints),
    }

    decoded = PostgresOnboardingRepository._decode(stored)

    assert decoded.history_cleared and decoded.ciphertext == ""
    assert decoded.fingerprints == row.fingerprints
    assert decoded.item.completed_at == row.item.completed_at
    assert "history_cleared" not in decoded.item.model_dump()
    legacy = PostgresOnboardingRepository._decode(
        {**stored, "payload": {**row.item.model_dump(mode="json"), "state": "disabled"}}
    )
    assert legacy.paused
    assert not legacy.history_cleared


def test_sub2api_access_only_import_keeps_access_without_inventing_a_refresh_token():
    from account_pool.credential_import import normalize_auth_file
    from account_pool.credential_ownership import credential_identity
    from account_pool.shared.secrets import EnvironmentSecretDeriver

    source = {
        "platform": "openai", "type": "oauth",
        "credentials": {"access_token": "access-only", "account_id": "account-test", "expires_at": 1794018581},
    }
    normalized = normalize_auth_file(json.dumps(source).encode(), "openai_codex")
    payload = json.loads(normalized)
    assert payload["access_token"] == "access-only"
    assert payload["expired"] == "2026-11-07T02:29:41+00:00"
    assert "refresh_token" not in payload
    assert credential_identity(normalized, "openai_codex", EnvironmentSecretDeriver("s"*32)).fingerprints


async def test_each_import_keeps_its_proxy_after_restart_and_retry(tmp_path):
    cli = FakeCLIProxy(data_plane_healthy=False)
    class PerProfileURLs(StaticProfiles):
        async def get_url(self, profile_id: str):
            return f"http://{profile_id}.example:8080"

    service, tasks, environments, runtime, _, environment_service = setup_service(
        tmp_path, cli, PerProfileURLs("")
    )
    entries = tuple(
        OnboardingEntry(
            label=f"account-{index}.json",
            content=json.dumps({"type": "codex", "refresh_token": f"fixture-{index}"}),
            proxy_profile_id=profile,
        )
        for index, profile in enumerate(("proxy-a", "proxy-b", "proxy-a"))
    )
    request = OnboardingImport(
        job_id=uuid4(), source="auth_file", supplier="openai_codex",
        proxy_profile_id="legacy-default", entries=entries,
    )
    result = await service.submit(request)
    assert len(result.items) == 3
    for _ in result.items:
        await service.run_once()
    assert [item.state for item in await service.list()] == ["failed", "failed", "failed"]
    assert [(await environments.get(item.card_id)).proxy_profile_id for item in result.items] == [
        "proxy-a", "proxy-b", "proxy-a",
    ]
    restarted = OnboardingService(tasks, environments, environment_service, EnvironmentSecretDeriver("s" * 32))
    cli.data_plane_healthy = True
    for item in result.items:
        await restarted.action(item.id, OnboardingAction(action="retry"))
        await restarted.run_once()
    assert [item.state for item in await restarted.list()] == ["ready", "ready", "ready"]
    assert [(await environments.get(item.card_id)).proxy_profile_id for item in result.items] == [
        "proxy-a", "proxy-b", "proxy-a",
    ]
    assert [(await environments.get(item.card_id)).desired_configuration.proxy_url for item in result.items] == [
        "http://proxy-a.example:8080", "http://proxy-b.example:8080", "http://proxy-a.example:8080",
    ]
    assert {card.id for card in runtime.provisioned} == {item.card_id for item in result.items}


async def test_expanded_package_and_two_factor_file_keep_their_assigned_proxies(tmp_path):
    service, _, environments, _, _, _ = setup_service(tmp_path)
    accounts = [{**sub2api_fixture(), "credentials": {"refresh_token": f"fixture-{index}"}} for index in range(2)]
    request = file_request().model_copy(update={"entries": (
        OnboardingEntry(label="package.json", content=json.dumps({"accounts": accounts}), proxy_profile_id="proxy-a"),
        OnboardingEntry(
            label="accounts.txt", content="fixture@example.test----password----JBSWY3DPEHPK3PXP",
            proxy_profile_id="proxy-b",
        ),
    )})
    result = await service.submit(request)
    assert [row.status for row in result.preview] == ["valid", "valid", "valid"]
    for _ in result.items:
        await service.run_once()
    assert [(await environments.get(item.card_id)).proxy_profile_id for item in result.items] == [
        "proxy-a", "proxy-a", "proxy-b",
    ]


class _FakeAutomationRegistry:
    def __init__(self) -> None:
        from account_pool.oauth_automation.models import JobView

        self._job_view_cls = JobView
        self.jobs: dict[object, object] = {}
        self.submitted: list[object] = []
        self.deleted: list[object] = []
        self.cancelled: list[object] = []
        self.readiness_problem: str | None = None
        self.delete_error: Failure | None = None

    async def readiness_error(self) -> str | None:
        return self.readiness_problem

    async def get_job(self, job_id):
        return self.jobs.get(job_id)

    async def cancel(self, job_id):
        self.cancelled.append(job_id)
        job = self.jobs.get(job_id)
        if job is None:
            from account_pool.shared.result import FailureCode

            return Failure(FailureCode.NOT_FOUND, "任务不存在")
        updated = job.model_copy(update={"stage": "cancelled", "cancel_requested": True})
        self.jobs[job_id] = updated
        return Success(updated)

    async def delete_job(self, job_id):
        self.deleted.append(job_id)
        if self.delete_error is not None:
            return self.delete_error
        self.jobs.pop(job_id, None)
        return Success(None)

    async def submit(self, request):
        self.submitted.append(request)
        now = utc_now()
        view = self._job_view_cls(
            id=request.id,
            environment_id=request.environment_id,
            profile_id=uuid4(),
            stage="queued",
            message="等待开启自动化后串行执行",
            proxy_profile_id=request.draft.proxy_profile_id if request.draft is not None else "proxy-existing",
            configuration_version=0,
            draft_pending=request.draft is not None,
            created_at=now,
            updated_at=now,
        )
        self.jobs[request.id] = view
        return Success(view)


async def test_two_factor_onboarding_auto_enqueues_oauth_automation_and_tracks_lifecycle(tmp_path):
    _, tasks, environments, _, _, environment_service = setup_service(tmp_path)
    automation = _FakeAutomationRegistry()
    service = OnboardingService(
        tasks,
        environments,
        environment_service,
        EnvironmentSecretDeriver("s" * 32),
        automation=automation,
    )
    request = OnboardingImport(
        job_id=uuid4(),
        source="auth_file",
        supplier="openai_codex",
        proxy_profile_id="proxy-auto",
        entries=(
            OnboardingEntry(
                label="accounts.txt",
                content="auto@example.test----secret-pass----JBSWY3DPEHPK3PXP",
            ),
        ),
    )
    submitted = await service.submit(request)
    assert len(submitted.items) == 1
    item = submitted.items[0]

    await service.run_once()
    current = (await service.list())[0]
    assert current.state == "awaiting_authorization"
    assert "自动队列" in current.message
    assert await environments.get(item.card_id) is None
    assert len(automation.submitted) == 1
    job_request = automation.submitted[0]
    assert job_request.id == item.card_id
    assert job_request.environment_id == item.card_id
    assert job_request.credentials == "auto@example.test----secret-pass----JBSWY3DPEHPK3PXP"
    assert job_request.draft is not None
    assert job_request.draft.proxy_profile_id == "proxy-auto"

    # Draft card does not exist yet while queued/manual in automation; _observe must not fail with missing card.
    automation.jobs[item.card_id] = automation.jobs[item.card_id].model_copy(
        update={"stage": "manual", "message": "等待验证码"}
    )
    stored = await tasks.get(item.id)
    await tasks.save(
        stored.model_copy(update={"item": stored.item.model_copy(update={"updated_at": utc_now() - timedelta(minutes=1)})})
    )
    await service.run_once()
    manual_view = (await service.list())[0]
    assert manual_view.state == "awaiting_authorization"
    assert "人工接管" in manual_view.message

    # Terminal failure in automation propagates to onboarding item and retry cleans up stale draft job.
    automation.jobs[item.card_id] = automation.jobs[item.card_id].model_copy(
        update={"stage": "failed", "message": "登录脚本超时"}
    )
    stored = await tasks.get(item.id)
    await tasks.save(
        stored.model_copy(update={"item": stored.item.model_copy(update={"updated_at": utc_now() - timedelta(minutes=1)})})
    )
    await service.run_once()
    failed_view = (await service.list())[0]
    assert failed_view.state == "failed"
    assert "登录脚本超时" in failed_view.message

    retried = await service.action(item.id, OnboardingAction(action="retry"))
    assert isinstance(retried, Success)
    await service.run_once()
    assert automation.deleted == [item.card_id]
    assert len(automation.submitted) == 2

    # Once automation completes and provisions the ready card, onboarding item transitions to ready.
    ready_card = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "id": item.card_id,
            "credential_email": "auto@example.test",
            "proxy_mode": "profile",
            "proxy_profile_id": "proxy-auto",
        }
    )
    await environments.save(ready_card)
    automation.jobs[item.card_id] = automation.jobs[item.card_id].model_copy(
        update={"stage": "completed", "message": "已完成"}
    )
    stored = await tasks.get(item.id)
    await tasks.save(
        stored.model_copy(update={"item": stored.item.model_copy(update={"updated_at": utc_now() - timedelta(minutes=1)})})
    )
    await service.run_once()
    completed_view = (await service.list())[0]
    assert completed_view.state == "ready"


async def test_two_factor_onboarding_requires_proxy_when_enqueuing_automation(tmp_path):
    from account_pool.onboarding.repository import StoredOnboarding
    from account_pool.onboarding.service import OnboardingPayload

    _, tasks, environments, _, _, environment_service = setup_service(tmp_path)
    automation = _FakeAutomationRegistry()
    service = OnboardingService(
        tasks,
        environments,
        environment_service,
        EnvironmentSecretDeriver("s" * 32),
        automation=automation,
    )
    request = OnboardingImport(
        job_id=uuid4(),
        source="auth_file",
        supplier="openai_codex",
        proxy_profile_id="proxy-auto",
        entries=(
            OnboardingEntry(
                label="accounts.txt",
                content="noproxy@example.test----secret-pass----JBSWY3DPEHPK3PXP",
            ),
        ),
    )
    submitted = await service.submit(request)
    item = submitted.items[0]
    stored = await tasks.get(item.id)
    without_proxy = OnboardingPayload(
        entry=service._payload(stored).entry.model_copy(update={"proxy_profile_id": None}),
        mailbox_ready=True,
        proxy_profile_id=None,
    )
    await tasks.save(
        StoredOnboarding(
            item=stored.item,
            ciphertext=service._cipher.seal(item.id, without_proxy.model_dump_json()),
            fingerprints=stored.fingerprints,
        )
    )
    await service.run_once()
    failed_view = (await service.list())[0]
    assert failed_view.state == "failed"
    assert "代理配置" in failed_view.message
    assert not automation.submitted


async def test_two_factor_onboarding_blocks_when_automation_not_ready_and_guides_authorization(tmp_path):
    from account_pool.shared.result import FailureCode

    _, tasks, environments, _, _, environment_service = setup_service(tmp_path)
    automation = _FakeAutomationRegistry()
    automation.readiness_problem = "请先在浏览器 OAuth 自动化面板开启自动化后再执行批量 2FA 自动上号"
    service = OnboardingService(
        tasks,
        environments,
        environment_service,
        EnvironmentSecretDeriver("s" * 32),
        automation=automation,
    )
    request = OnboardingImport(
        job_id=uuid4(),
        source="auth_file",
        supplier="openai_codex",
        proxy_profile_id="proxy-auto",
        entries=(
            OnboardingEntry(
                label="accounts.txt",
                content="disabled@example.test----secret-pass----JBSWY3DPEHPK3PXP",
            ),
        ),
    )
    item = (await service.submit(request)).items[0]
    await service.run_once()
    failed = (await service.list())[0]
    assert failed.state == "failed"
    assert "开启自动化" in failed.message
    assert not automation.submitted

    # Once ready and enqueued, authorization() guides admin to automation panel and pause() cancels automation job.
    automation.readiness_problem = None
    assert isinstance(await service.action(item.id, OnboardingAction(action="retry")), Success)
    await service.run_once()
    auth_result = await service.authorization(item.id)
    assert isinstance(auth_result, Failure) and auth_result.code is FailureCode.CONFLICT
    assert "自动化面板" in auth_result.message

    paused = await service.action(item.id, OnboardingAction(action="pause"))
    assert isinstance(paused, Success) and paused.value.state == "disabled"
    assert automation.cancelled == [item.card_id]


async def test_two_factor_retry_requeues_on_delete_conflict_and_marks_verification_failed_as_failed(tmp_path):
    from account_pool.shared.result import FailureCode

    _, tasks, environments, _, _, environment_service = setup_service(tmp_path)
    automation = _FakeAutomationRegistry()
    service = OnboardingService(
        tasks,
        environments,
        environment_service,
        EnvironmentSecretDeriver("s" * 32),
        automation=automation,
    )
    request = OnboardingImport(
        job_id=uuid4(),
        source="auth_file",
        supplier="openai_codex",
        proxy_profile_id="proxy-auto",
        entries=(
            OnboardingEntry(
                label="accounts.txt",
                content="verify@example.test----secret-pass----JBSWY3DPEHPK3PXP",
            ),
        ),
    )
    item = (await service.submit(request)).items[0]
    await service.run_once()

    # Simulate verification_failed with READY + oauth_verification_pending=True: must become failed, NOT cooling_down.
    unverified_card = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "id": item.card_id,
            "oauth_verification_pending": True,
            "proxy_mode": "profile",
            "proxy_profile_id": "proxy-auto",
        }
    )
    await environments.save(unverified_card)
    automation.jobs[item.card_id] = automation.jobs[item.card_id].model_copy(
        update={"stage": "verification_failed", "message": "模型响应校验失败"}
    )
    stored = await tasks.get(item.id)
    await tasks.save(
        stored.model_copy(update={"item": stored.item.model_copy(update={"updated_at": utc_now() - timedelta(minutes=1)})})
    )
    await service.run_once()
    failed_view = (await service.list())[0]
    assert failed_view.state == "failed"
    assert "模型验收失败" in failed_view.message

    # Remove unverified draft card and simulate delete_job CONFLICT on retry: must requeue cleanly without calling submit.
    await environments.delete(item.card_id)
    assert isinstance(await service.action(item.id, OnboardingAction(action="retry")), Success)
    automation.delete_error = Failure(FailureCode.CONFLICT, "任务正在推进，请稍后刷新再删除")
    await service.run_once()
    requeued = (await service.list())[0]
    assert requeued.state == "queued"
    assert len(automation.submitted) == 1


async def test_single_card_import_login_file_enqueues_automation_when_ready(tmp_path):
    from account_pool.domain import ProxyMode

    _, tasks, environments, _, _, environment_service = setup_service(tmp_path)
    blank = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None).model_copy(
        update={"proxy_mode": ProxyMode.PROFILE, "proxy_profile_id": "proxy-auto"}
    )
    await environments.save(blank)
    automation = _FakeAutomationRegistry()
    service = OnboardingService(
        tasks,
        environments,
        environment_service,
        EnvironmentSecretDeriver("s" * 32),
        automation=automation,
    )
    imported = await service.import_login_file(blank.id, "single@example.test----secret-pass----JBSWY3DPEHPK3PXP")
    assert isinstance(imported, Success)
    assert len(automation.submitted) == 1
    assert automation.submitted[0].environment_id == blank.id
    assert automation.submitted[0].draft is None
    assert (await service.list())[0].state == "awaiting_authorization"


@pytest.mark.parametrize("pause_during_retry", [False, True])
async def test_verification_failed_retry_with_preserved_card_invokes_retry_automation_job(tmp_path, pause_during_retry):
    _, tasks, environments, _, _, environment_service = setup_service(tmp_path)
    automation = _FakeAutomationRegistry()
    retried_ids: list[object] = []

    async def retry_job(job_id):
        retried_ids.append(job_id)
        if pause_during_retry:
            assert isinstance(await service.action(item.id, OnboardingAction(action="pause")), Success)
        updated = automation.jobs[job_id].model_copy(
            update={"stage": "verifying", "message": "重新触发同卡模型验收"}
        )
        automation.jobs[job_id] = updated
        return Success(updated)

    service = OnboardingService(
        tasks,
        environments,
        environment_service,
        EnvironmentSecretDeriver("s" * 32),
        automation=automation,
        retry_automation_job=retry_job,
    )
    request = OnboardingImport(
        job_id=uuid4(),
        source="auth_file",
        supplier="openai_codex",
        proxy_profile_id="proxy-auto",
        entries=(
            OnboardingEntry(
                label="accounts.txt",
                content="retry-card@example.test----secret-pass----JBSWY3DPEHPK3PXP",
            ),
        ),
    )
    item = (await service.submit(request)).items[0]
    await service.run_once()
    assert (await service.list())[0].state == "awaiting_authorization"

    # Preserve the existing card AND its saved credentials when verification fails (#2).
    preserved_card = _record(status=EnvironmentStatus.READY, auth_file_name="saved-codex.json").model_copy(
        update={
            "id": item.card_id,
            "oauth_verification_pending": True,
            "proxy_mode": ProxyMode.PROFILE,
            "proxy_profile_id": "proxy-auto",
        }
    )
    await environments.save(preserved_card)
    automation.jobs[item.card_id] = automation.jobs[item.card_id].model_copy(
        update={"stage": "verification_failed", "message": "模型响应校验失败"}
    )
    stored = await tasks.get(item.id)
    await tasks.save(
        stored.model_copy(update={"item": stored.item.model_copy(update={"updated_at": utc_now() - timedelta(minutes=1)})})
    )
    await service.run_once()
    assert (await service.list())[0].state == "failed"

    # Clicking retry while preserving the card must trigger retry_automation_job and re-enter awaiting_authorization.
    assert isinstance(await service.action(item.id, OnboardingAction(action="retry")), Success)
    assert (await service.list())[0].state == "queued"
    await service.run_once()
    retriggered = (await service.list())[0]
    assert retried_ids == [item.card_id]
    if pause_during_retry:
        assert retriggered.state == "disabled"
        assert automation.jobs[item.card_id].stage == "cancelled"
        return
    assert retriggered.state == "awaiting_authorization"
    assert "重新触发同卡模型验收" in retriggered.message
    assert len(automation.submitted) == 1


async def test_queued_onboarding_item_stops_and_surfaces_readiness_error_when_automation_disabled(tmp_path):
    _, tasks, environments, _, _, environment_service = setup_service(tmp_path)
    automation = _FakeAutomationRegistry()
    service = OnboardingService(
        tasks,
        environments,
        environment_service,
        EnvironmentSecretDeriver("s" * 32),
        automation=automation,
    )
    request = OnboardingImport(
        job_id=uuid4(),
        source="auth_file",
        supplier="openai_codex",
        proxy_profile_id="proxy-auto",
        entries=(
            OnboardingEntry(
                label="accounts.txt",
                content="disabled-after-queue@example.test----secret-pass----JBSWY3DPEHPK3PXP",
            ),
        ),
    )
    item = (await service.submit(request)).items[0]
    await service.run_once()
    assert (await service.list())[0].state == "awaiting_authorization"

    automation.readiness_problem = "请先通过当前镜像自检并开启自动化"
    auth_result = await service.authorization(item.id)
    assert isinstance(auth_result, Failure)
    assert "镜像自检" in auth_result.message

    stored = await tasks.get(item.id)
    await tasks.save(
        stored.model_copy(update={"item": stored.item.model_copy(update={"updated_at": utc_now() - timedelta(minutes=1)})})
    )
    await service.run_once()
    stopped = (await service.list())[0]
    assert stopped.state == "failed"
    assert "未就绪" in stopped.message and "镜像自检" in stopped.message
    assert automation.jobs[item.card_id].stage == "cancelled"


@pytest.mark.parametrize("contention", ["released", "timeout", "shutdown"])
async def test_onboarding_worker_lock_not_held_during_slow_submit_and_cancels_on_pause(tmp_path, monkeypatch, contention):
    import asyncio

    _, tasks, environments, _, _, environment_service = setup_service(tmp_path)
    lock_held = False
    denied = 0
    waiting = asyncio.Event()

    class TrackedOnboarding(MemoryOnboarding):
        @asynccontextmanager
        async def worker_lock(self):
            nonlocal lock_held, denied
            if denied:
                waiting.set()
                denied -= 1
                yield False
                return
            if lock_held:
                yield False
                return
            lock_held = True
            try:
                yield True
            finally:
                lock_held = False

    tracked_tasks = TrackedOnboarding()
    submit_started = asyncio.Event()
    allow_submit_finish = asyncio.Event()

    class SlowAutomation(_FakeAutomationRegistry):
        async def submit(self, request):
            submit_started.set()
            await allow_submit_finish.wait()
            return await super().submit(request)

    automation = SlowAutomation()
    service = OnboardingService(
        tracked_tasks,
        environments,
        environment_service,
        EnvironmentSecretDeriver("s" * 32),
        automation=automation,
    )
    request = OnboardingImport(
        job_id=uuid4(),
        source="auth_file",
        supplier="openai_codex",
        proxy_profile_id="proxy-auto",
        entries=(
            OnboardingEntry(
                label="accounts.txt",
                content="slow-submit@example.test----secret-pass----JBSWY3DPEHPK3PXP",
            ),
        ),
    )
    submitted = await service.submit(request)
    item = submitted.items[0]

    worker_task = asyncio.create_task(service.run_once())
    await submit_started.wait()
    assert not lock_held

    paused = await service.action(item.id, OnboardingAction(action="pause"))
    assert isinstance(paused, Success)
    assert paused.value.state == "disabled"

    denied = 26
    if contention == "timeout":
        monkeypatch.setattr("account_pool.onboarding.service._WRITEBACK_LOCK_TIMEOUT", 0.02, raising=False)
    allow_submit_finish.set()
    if contention == "shutdown":
        await asyncio.wait_for(waiting.wait(), timeout=1)
        worker_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker_task
        assert not service._processing_batch
    elif contention == "timeout":
        with pytest.raises(TimeoutError, match="回写锁"):
            await asyncio.wait_for(worker_task, timeout=1)
        assert not service._processing_batch
    else:
        await worker_task
        assert denied == 0

    final_item = (await service.list())[0]
    assert final_item.state == "disabled"
    assert automation.cancelled == [item.card_id]


async def test_onboarding_run_once_releases_worker_lock_during_observe(tmp_path, monkeypatch) -> None:
    _, _, environments, _, _, environment_service = setup_service(tmp_path)
    lock_held = False
    observed_while_unlocked: list[bool] = []

    class TrackedOnboarding(MemoryOnboarding):
        @asynccontextmanager
        async def worker_lock(self):
            nonlocal lock_held
            if lock_held:
                yield False
                return
            lock_held = True
            try:
                yield True
            finally:
                lock_held = False

    tracked_tasks = TrackedOnboarding()
    service = OnboardingService(
        tracked_tasks,
        environments,
        environment_service,
        EnvironmentSecretDeriver("s" * 32),
    )
    from account_pool.onboarding.models import OnboardingItem
    from account_pool.onboarding.repository import StoredOnboarding

    stale_at = utc_now() - timedelta(minutes=2)
    stale = OnboardingItem(
        id=uuid4(),
        job_id=uuid4(),
        card_id=uuid4(),
        source="oauth",
        supplier="openai_codex",
        label="fixture@example.com",
        state="awaiting_authorization",
        message="waiting",
        created_at=stale_at,
        updated_at=stale_at,
    )
    await tracked_tasks.insert(StoredOnboarding(item=stale, ciphertext="", fingerprints=()))

    async def fake_observe(_row):
        observed_while_unlocked.append(not lock_held)

    monkeypatch.setattr(service, "_observe", fake_observe)
    await service.run_once()
    assert observed_while_unlocked == [True]
