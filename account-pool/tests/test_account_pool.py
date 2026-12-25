"""本文件覆盖号池 Manager 的额度解析、环境状态和 Compose 隔离约束。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Final, Literal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import yaml
from account_pool.api import _credential_views
from account_pool.app import (
    _notify_refresh_schedulers_after_settings_sync,
    _reconcile_pending_configurations_until_cancelled,
    _restore_control_plane_connections_until_cancelled,
)
from account_pool.channels.base import ChannelDefinition
from account_pool.channels.cliproxyapi.client import AuthorizationStart
from account_pool.channels.cliproxyapi.suppliers.base import SupplierDefinition
from account_pool.channels.cliproxyapi.suppliers.registry import SupplierRegistry
from account_pool.channels.registry import ChannelRegistry
from account_pool.cliproxy import HttpCLIProxyClient, _QuotaObservation, parse_quota
from account_pool.compose import ComposeRuntime, _communicate_with_timeout, render_compose
from account_pool.compose_runtime import run_docker
from account_pool.config import Settings, validate_proxy_profile_url
from account_pool.domain import (
    AccessTokenFallbackStatus,
    AuthorizationFlow,
    ChannelKind,
    CreateDirectCredentialEnvironmentRequest,
    CreateEnvironmentRequest,
    CreateVertexEnvironmentRequest,
    DirectAPIKeyCredentialRequest,
    EnvironmentConfiguration,
    EnvironmentRecord,
    EnvironmentStatus,
    GatewayEnvironment,
    OAuthCallback,
    Provider,
    ProviderEndpointFailure,
    ProxyMode,
    ProxyProfile,
    QuotaSnapshot,
    QuotaWindow,
    SupplierKind,
    UpdateEnvironmentRequest,
    configuration_from_record,
    utc_now,
)
from account_pool.error_logs import ErrorLogRecord, ErrorLogService
from account_pool.policies import AccountPolicy, PolicyUpdate, PolicyView, RoutingPolicy
from account_pool.secrets import EnvironmentSecretDeriver
from account_pool.service import EnvironmentService, Failure, FailureCode, Success, _safe_error
from account_pool.settings import (
    AccountPoolSettings,
    CommonSettingsProfile,
    CommonSettingsValues,
    NetworkSettingsProfile,
    NetworkSettingsValues,
)


@pytest.mark.parametrize("supplier", tuple(kind.value for kind in SupplierKind))
def test_create_environment_request_accepts_all_suppliers_for_cliproxyapi(supplier: str) -> None:
    request: Final = CreateEnvironmentRequest.model_validate(
        {"channel": ChannelKind.CLIPROXYAPI.value, "supplier": supplier, "name": "Test environment"}
    )

    assert request.channel is ChannelKind.CLIPROXYAPI
    assert request.supplier.value == supplier


def test_create_environment_request_accepts_selected_proxy_profile() -> None:
    request: Final = CreateEnvironmentRequest.model_validate(
        {"name": "Test environment", "proxy_profile_id": "selected-proxy"}
    )

    assert request.proxy_profile_id == "selected-proxy"


@pytest.mark.parametrize(
    ("field", "value"),
    (("channel", "unknown-channel"), ("supplier", "unknown-supplier")),
)
def test_create_environment_request_rejects_unknown_channel_and_supplier_values(field: str, value: str) -> None:
    with pytest.raises(ValueError):
        CreateEnvironmentRequest.model_validate({"name": "Test environment", field: value})


def test_update_environment_request_has_no_channel_or_supplier_fields() -> None:
    assert "channel" not in UpdateEnvironmentRequest.model_fields
    assert "supplier" not in UpdateEnvironmentRequest.model_fields


class MemoryRepository:
    def __init__(self, record: EnvironmentRecord, *, validate_state_before_consume: bool = True) -> None:
        self.records = {record.id: record}
        self.validate_state_before_consume = validate_state_before_consume

    async def initialize(self) -> None:
        return None

    async def list(self) -> tuple[EnvironmentRecord, ...]:
        return tuple(self.records.values())

    async def get(self, environment_id):
        return self.records.get(environment_id)

    async def find_by_oauth_state(self, state: str):
        return next((record for record in self.records.values() if record.oauth_state == state), None)

    async def find_by_operation_id(self, operation_id: str):
        return next((record for record in self.records.values() if record.operation_id == operation_id), None)

    async def consume_oauth_state(self, state: str, consumed_at):
        record = await self.find_by_oauth_state(state)
        if record is None or record.oauth_state_consumed_at is not None:
            return None
        if (
            self.validate_state_before_consume
            and record.oauth_expires_at is not None
            and record.oauth_expires_at <= consumed_at
        ):
            return None
        consumed = record.model_copy(
            update={
                "version": record.version + 1,
                "oauth_state_consumed_at": consumed_at,
            }
        )
        return await self.save_if_version(consumed, record.version)

    async def save(self, record: EnvironmentRecord) -> EnvironmentRecord:
        self.records[record.id] = record
        return record

    async def save_if_version(
        self,
        record: EnvironmentRecord,
        expected_version: int,
        *,
        clear_model_cooldowns: bool = False,
    ) -> EnvironmentRecord | None:
        current = self.records.get(record.id)
        if current is None or current.version != expected_version:
            return None
        self.last_clear_model_cooldowns = clear_model_cooldowns
        self.records[record.id] = record
        return record

    async def delete(self, environment_id) -> None:
        self.records.pop(environment_id, None)


class RejectingVersionRepository(MemoryRepository):
    async def save_if_version(
        self,
        record: EnvironmentRecord,
        expected_version: int,
    ) -> EnvironmentRecord | None:
        return None


class AuthorizationConflictRepository(MemoryRepository):
    def __init__(
        self,
        record: EnvironmentRecord,
        *,
        reject_ready_save: bool,
        reject_configuration_claim: bool,
    ) -> None:
        super().__init__(record)
        self.reject_ready_save = reject_ready_save
        self.reject_configuration_claim = reject_configuration_claim
        self.ready_save_attempts = 0
        self.configuration_claim_attempts = 0

    async def save_if_version(
        self,
        record: EnvironmentRecord,
        expected_version: int,
    ) -> EnvironmentRecord | None:
        if record.status is EnvironmentStatus.READY and not record.configuration_pending:
            self.ready_save_attempts += 1
            if self.reject_ready_save:
                return None
        if record.configuration_pending:
            self.configuration_claim_attempts += 1
            if self.reject_configuration_claim:
                return None
        return await super().save_if_version(record, expected_version)


class MissingConsumedSignatureRepository(MemoryRepository):
    async def consume_oauth_state(self, state: str, consumed_at):
        consumed = await super().consume_oauth_state(state, consumed_at)
        return None if consumed is None else consumed.model_copy(update={"oauth_state_signature": None})


class AuthorizationRecoveryRepository(MemoryRepository):
    def __init__(self, record: EnvironmentRecord) -> None:
        super().__init__(record)
        self.conflicted = False

    async def save_if_version(
        self,
        record: EnvironmentRecord,
        expected_version: int,
    ) -> EnvironmentRecord | None:
        is_initial_configuration_claim = record.status is EnvironmentStatus.READY and record.configuration_pending
        if is_initial_configuration_claim and not self.conflicted:
            self.conflicted = True
            current = await self.get(record.id)
            assert current is not None
            concurrent = current.model_copy(update={"version": current.version + 1, "updated_at": utc_now()})
            await self.save(concurrent)
            return None
        return await super().save_if_version(record, expected_version)


class FinalConfigurationSaveConflictRepository(MemoryRepository):
    def __init__(self, record: EnvironmentRecord) -> None:
        super().__init__(record)
        self.conflicted = False

    async def save_if_version(
        self,
        record: EnvironmentRecord,
        expected_version: int,
    ) -> EnvironmentRecord | None:
        is_final_configuration_save = not record.configuration_pending and record.status is EnvironmentStatus.READY
        if is_final_configuration_save and not self.conflicted:
            self.conflicted = True
            current = await self.get(record.id)
            assert current is not None
            concurrent = current.model_copy(update={"version": current.version + 1, "updated_at": utc_now()})
            await self.save(concurrent)
            return None
        return await super().save_if_version(record, expected_version)


class FailFinalConfigurationSaveOnceRepository(MemoryRepository):
    def __init__(self, record: EnvironmentRecord) -> None:
        super().__init__(record)
        self.failed = False

    async def save_if_version(
        self,
        record: EnvironmentRecord,
        expected_version: int,
    ) -> EnvironmentRecord | None:
        if not self.failed and not record.configuration_pending:
            self.failed = True
            return None
        return await super().save_if_version(record, expected_version)


class AuthorizationFailureRaceRepository(MemoryRepository):
    def __init__(self, record: EnvironmentRecord, replacement: EnvironmentRecord) -> None:
        super().__init__(record)
        self.replacement = replacement
        self.raced = False

    async def save_if_version(
        self,
        record: EnvironmentRecord,
        expected_version: int,
    ) -> EnvironmentRecord | None:
        if record.status is EnvironmentStatus.ERROR and not self.raced:
            self.raced = True
            await self.save(self.replacement)
            return None
        return await super().save_if_version(record, expected_version)


class FakeRuntime:
    def __init__(self) -> None:
        self.provisioned: list[EnvironmentRecord] = []
        self.removed: list[EnvironmentRecord] = []
        self.running_changes: list[tuple[UUID, bool]] = []

    def environment_dir(self, environment_id):
        return Path("/tmp") / environment_id.hex

    async def provision(self, record: EnvironmentRecord) -> None:
        self.provisioned.append(record)

    async def ensure_control_plane_connections(self, environment_id) -> None:
        _ = environment_id

    async def set_running(self, record: EnvironmentRecord, running: bool) -> None:
        self.running_changes.append((record.id, running))

    async def remove(self, record: EnvironmentRecord) -> None:
        self.removed.append(record)


class FakeChannel:
    """渠道协议的测试替身：runtime 转发给 FakeRuntime，CLIProxy 操作转发给 FakeCLIProxy。"""

    def __init__(self, runtime: FakeRuntime, cli: FakeCLIProxy) -> None:
        self._runtime: Final = runtime
        self._cli: Final = cli

    def supplier(self, kind: SupplierKind) -> SupplierDefinition:
        return SupplierRegistry.default().get(kind)

    async def close(self) -> None:
        return None

    async def start_authorization(self, record: EnvironmentRecord) -> AuthorizationStart:
        return await self._cli.start_authorization(record)

    async def authorization_status(self, record: EnvironmentRecord, state: str) -> str:
        _ = record
        return await self._cli.authorization_status(record, state)

    async def submit_callback(self, record: EnvironmentRecord, callback: OAuthCallback) -> None:
        await self._cli.submit_callback(record, callback)

    async def cancel_oauth_session(self, record: EnvironmentRecord, state: str) -> None:
        await self._cli.cancel_oauth_session(record, state)

    async def read_account(self, record: EnvironmentRecord, *, refresh_quota: bool = False) -> EnvironmentRecord:
        return await self._cli.read_account(record, refresh_quota=refresh_quota)

    async def write_direct_api_key(
        self, record: EnvironmentRecord, credential: DirectAPIKeyCredentialRequest, proxy_url: str
    ) -> None:
        await self._cli.write_direct_api_key(record, credential, proxy_url)

    async def import_vertex_credential(
        self, record: EnvironmentRecord, filename: str, content: bytes, location: str
    ) -> None:
        await self._cli.import_vertex_credential(record, filename, content, location)

    async def data_plane_health_check(self, record: EnvironmentRecord) -> bool:
        return await self._cli.data_plane_health_check(record)

    async def apply_configuration(self, record: EnvironmentRecord, configuration: EnvironmentConfiguration) -> None:
        await self._cli.apply_configuration(record, configuration)

    def gateway(self, record: EnvironmentRecord) -> GatewayEnvironment:
        routable: Final = (
            record.status == EnvironmentStatus.READY
            and record.oauth_automation_operation is None
            and record.enabled
            and not record.manual_cooldown
            and record.cooldown_until is None
            and not record.configuration_pending
            and record.desired_configuration_version <= record.observed_configuration_version
        )
        return GatewayEnvironment(
            id=record.id,
            routable=routable,
            concurrency_limit=record.concurrency_limit,
            enabled_models=record.enabled_models,
            api_base=f"http://cliproxy-{record.id.hex}:8317/v1",
            api_key="gateway-key-for-test",
        )

    async def provision(self, record: EnvironmentRecord) -> None:
        await self._runtime.provision(record)

    async def ensure_control_plane_connections(self, environment_id) -> None:
        await self._runtime.ensure_control_plane_connections(environment_id)

    async def set_running(self, record: EnvironmentRecord, running: bool) -> None:
        await self._runtime.set_running(record, running)

    async def remove(self, record: EnvironmentRecord) -> None:
        await self._runtime.remove(record)

    async def remove_compose(self, record: EnvironmentRecord) -> None:
        await self._runtime.remove(record)

    async def remove_directory(self, environment_id) -> None:
        _ = environment_id

    def environment_dir(self, environment_id):
        return self._runtime.environment_dir(environment_id)


class FailingOnceRuntime(FakeRuntime):
    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0

    async def remove(self, record: EnvironmentRecord) -> None:
        self.attempts += 1
        if self.attempts == 1:
            raise RuntimeError("docker unavailable")
        await super().remove(record)


class FailingOnceConnectionRuntime(FakeRuntime):
    def __init__(self) -> None:
        super().__init__()
        self.connection_attempts = 0
        self.connection_succeeded = asyncio.Event()

    async def ensure_control_plane_connections(self, environment_id: UUID) -> None:
        _ = environment_id
        self.connection_attempts += 1
        if self.connection_attempts == 1:
            raise RuntimeError("docker unavailable")
        self.connection_succeeded.set()


class FinalAuthorizationStatusRaceRepository(MemoryRepository):
    def __init__(self, record: EnvironmentRecord, raced_status: EnvironmentStatus) -> None:
        super().__init__(record)
        self.raced_status = raced_status
        self.raced = False

    async def get(self, environment_id):
        current = await super().get(environment_id)
        if (
            current is not None
            and not self.raced
            and current.status is EnvironmentStatus.READY
            and not current.configuration_pending
        ):
            self.raced = True
            raced = current.model_copy(
                update={
                    "version": current.version + 1,
                    "status": self.raced_status,
                    "desired_state": self.raced_status,
                    "updated_at": utc_now(),
                }
            )
            await self.save(raced)
            return raced
        return current


class FakeCLIProxy:
    def __init__(
        self,
        authorization_status: str = "wait",
        data_plane_healthy: bool = True,
        observed_status: EnvironmentStatus = EnvironmentStatus.READY,
        authorization_error: Exception | None = None,
        read_error: Exception | None = None,
        health_error: Exception | None = None,
        read_failures_before_success: int = 0,
        health_failures_before_success: int = 0,
        direct_write_error: Exception | None = None,
        vertex_write_error: Exception | None = None,
    ) -> None:
        self.authorization_status_value = authorization_status
        self.authorization_error = authorization_error
        self.read_error = read_error
        self.health_error = health_error
        self.read_failures_before_success = read_failures_before_success
        self.health_failures_before_success = health_failures_before_success
        self.direct_write_error = direct_write_error
        self.vertex_write_error = vertex_write_error
        self.authorization_status_calls = 0
        self.events: list[str] = []
        self.data_plane_healthy = data_plane_healthy
        self.observed_status = observed_status
        self.read_calls = 0
        self.refresh_quota_calls: list[bool] = []
        self.status_calls: list[bool] = []
        self.auth_file_status_calls: list[bool] = []
        self.auth_file_disabled = False
        self.proxy_calls: list[str] = []
        self.model_calls: list[tuple[str, ...]] = []
        self.concurrency_calls: list[int] = []
        self.health_calls = 0
        self.configuration_completed = asyncio.Event()
        self.submit_calls: list[OAuthCallback] = []
        self.cancel_calls: list[tuple[UUID, str]] = []
        self.fail_proxy_once = False
        self.direct_credentials: list[tuple[UUID, DirectAPIKeyCredentialRequest, str]] = []
        self.vertex_credentials: list[tuple[UUID, str, bytes, str]] = []
        self.global_settings_calls: list[tuple[UUID, AccountPoolSettings]] = []
        self.policy_calls: list[tuple[UUID, AccountPolicy]] = []
        self.configuration_calls: list[tuple[UUID, EnvironmentConfiguration]] = []
        self.runtime_sync_calls: list[tuple[str, UUID]] = []
        self.upload_calls: list[tuple[UUID, str, bytes, str | None]] = []
        self.read_result: EnvironmentRecord | None = None

    async def close(self) -> None:
        return None

    async def start_authorization(self, record: EnvironmentRecord) -> AuthorizationStart:
        _ = record
        self.events.append("oauth")
        return AuthorizationStart(
            authorization_url="https://example.com/oauth",
            provider_state="state-for-test-1234",
            user_code=None,
            expires_in_seconds=None,
        )

    async def authorization_status(self, record: EnvironmentRecord, state: str) -> str:
        self.authorization_status_calls += 1
        if self.authorization_error is not None:
            raise self.authorization_error
        return self.authorization_status_value

    async def submit_callback(self, record: EnvironmentRecord, callback: OAuthCallback) -> None:
        self.submit_calls.append(callback)

    async def cancel_oauth_session(self, record: EnvironmentRecord, state: str) -> None:
        self.cancel_calls.append((record.id, state))

    async def read_account(self, record: EnvironmentRecord, *, refresh_quota: bool = False) -> EnvironmentRecord:
        self.read_calls += 1
        self.refresh_quota_calls.append(refresh_quota)
        if self.read_calls <= self.read_failures_before_success:
            raise RuntimeError("credential is not visible yet")
        if self.read_error is not None:
            raise self.read_error
        if self.read_result is not None:
            return self.read_result
        return record.model_copy(
            update={
                "auth_file_name": record.auth_file_name or "codex.json",
                "auth_file_disabled": self.auth_file_disabled,
                "available_models": () if self.auth_file_disabled else ("gpt-5",),
                "enabled_models": () if self.auth_file_disabled else ("gpt-5",),
                "automatic_cooldown": self.auth_file_disabled,
                "status": EnvironmentStatus.COOLING_DOWN if self.auth_file_disabled else self.observed_status,
            }
        )

    async def data_plane_health_check(self, record: EnvironmentRecord) -> bool:
        self.health_calls += 1
        if self.health_calls <= self.health_failures_before_success:
            return False
        if self.health_error is not None:
            raise self.health_error
        return self.data_plane_healthy

    async def write_direct_api_key(
        self, record: EnvironmentRecord, credential: DirectAPIKeyCredentialRequest, proxy_url: str
    ) -> None:
        if self.direct_write_error is not None:
            raise self.direct_write_error
        self.direct_credentials.append((record.id, credential, proxy_url))

    async def import_vertex_credential(
        self, record: EnvironmentRecord, filename: str, content: bytes, location: str
    ) -> None:
        if self.vertex_write_error is not None:
            raise self.vertex_write_error
        self.vertex_credentials.append((record.id, filename, content, location))

    async def set_credential_enabled(self, record: EnvironmentRecord, enabled: bool) -> None:
        self.status_calls.append(enabled)

    async def set_proxy_url(self, record: EnvironmentRecord, proxy_url: str) -> None:
        if self.fail_proxy_once:
            self.fail_proxy_once = False
            raise RuntimeError("proxy update failed")
        self.proxy_calls.append(proxy_url)
        self.events.append(f"proxy:{proxy_url}")

    async def set_enabled_models(self, record: EnvironmentRecord, enabled_models) -> None:
        self.model_calls.append(tuple(enabled_models))

    async def set_concurrency_limit(self, record: EnvironmentRecord, concurrency_limit: int) -> None:
        self.concurrency_calls.append(concurrency_limit)
        self.configuration_completed.set()

    async def apply_configuration(self, record: EnvironmentRecord, configuration: EnvironmentConfiguration) -> None:
        self.configuration_calls.append((record.id, configuration))
        await self.set_proxy_url(record, configuration.proxy_url)
        await self.set_enabled_models(record, configuration.enabled_models)
        await self.set_credential_enabled(record, configuration.credential_enabled)
        await self.set_concurrency_limit(record, configuration.concurrency_limit)

    async def apply_global_settings(self, record: EnvironmentRecord, settings: AccountPoolSettings) -> None:
        self.global_settings_calls.append((record.id, settings))
        self.runtime_sync_calls.append(("settings", record.id))

    async def apply_policy(self, record: EnvironmentRecord, policy: AccountPolicy) -> None:
        self.policy_calls.append((record.id, policy))
        self.runtime_sync_calls.append(("policy", record.id))

    async def upload_auth_file(
        self, record: EnvironmentRecord, filename: str, content: bytes, content_type: str | None
    ) -> None:
        self.upload_calls.append((record.id, filename, content, content_type))

    async def delete_auth_file(self, record: EnvironmentRecord, filename: str) -> None:
        _ = (record, filename)

    async def patch_auth_file_status(
        self, record: EnvironmentRecord, filename: str, auth_index: str | None, disabled: bool
    ) -> None:
        _ = (record, filename, auth_index)
        self.auth_file_status_calls.append(disabled)
        self.auth_file_disabled = disabled


class FailingGlobalSettingsCLI(FakeCLIProxy):
    def __init__(self, failing_card_id: UUID) -> None:
        super().__init__()
        self._failing_card_id: Final = failing_card_id

    async def apply_global_settings(self, record: EnvironmentRecord, settings: AccountPoolSettings) -> None:
        await super().apply_global_settings(record, settings)
        if record.id == self._failing_card_id:
            raise RuntimeError("settings synchronization failed")


class InvalidAuthorizationURLCLI(FakeCLIProxy):
    def __init__(self, authorization_url: str) -> None:
        super().__init__()
        self.authorization_url = authorization_url

    async def start_authorization(self, record: EnvironmentRecord) -> AuthorizationStart:
        _ = record
        return AuthorizationStart(
            authorization_url=self.authorization_url,
            provider_state="state-for-test-1234",
            user_code=None,
            expires_in_seconds=None,
        )


class BlockingCallbackCLI(FakeCLIProxy):
    def __init__(self) -> None:
        super().__init__()
        self.callback_started = asyncio.Event()
        self.release_callback = asyncio.Event()

    async def submit_callback(self, record: EnvironmentRecord, callback: OAuthCallback) -> None:
        self.submit_calls.append(callback)
        self.callback_started.set()
        await self.release_callback.wait()


class EmptyProfiles:
    async def list(self):
        return ()

    async def get_url(self, profile_id: str):
        return None


class RecordingLogs:
    def __init__(self) -> None:
        self.events: list[ErrorLogRecord] = []

    async def append(self, event: ErrorLogRecord) -> None:
        self.events.append(event)


class RecordingRepository(MemoryRepository):
    def __init__(self, record: EnvironmentRecord) -> None:
        super().__init__(record)
        self.saved_payloads: list[str] = []

    async def save(self, record: EnvironmentRecord) -> EnvironmentRecord:
        self.saved_payloads.append(json.dumps(record.model_dump(mode="json"), sort_keys=True))
        return await super().save(record)

    async def save_if_version(
        self,
        record: EnvironmentRecord,
        expected_version: int,
    ) -> EnvironmentRecord | None:
        self.saved_payloads.append(json.dumps(record.model_dump(mode="json"), sort_keys=True))
        return await super().save_if_version(record, expected_version)


class SerializingRepository(MemoryRepository):
    async def save(self, record: EnvironmentRecord) -> EnvironmentRecord:
        restored: Final = EnvironmentRecord.model_validate_json(record.model_dump_json())
        return await super().save(restored)


class StaticProfiles:
    def __init__(self, proxy_url: str) -> None:
        self.proxy_url: Final = proxy_url

    async def list(self):
        return ()

    async def get_url(self, profile_id: str):
        return self.proxy_url


class RecordingPolicies:
    def __init__(self, policy: PolicyView) -> None:
        self.policy: PolicyView = policy

    async def list(self) -> tuple[PolicyView, ...]:
        return (self.policy,)

    async def get(self, card_id: UUID) -> PolicyView:
        return self.policy if self.policy.card_id == card_id else PolicyView(card_id=card_id)

    async def get_many(self, card_ids: tuple[UUID, ...]) -> tuple[PolicyView, ...]:
        return tuple(self.policy if self.policy.card_id == identifier else PolicyView(card_id=identifier)
                     for identifier in card_ids)

    async def save(self, card_id: UUID, request: PolicyUpdate) -> PolicyView | None:
        current: Final = await self.get(card_id)
        if request.version != current.version:
            return None
        saved: Final = PolicyView(card_id=card_id, version=current.version + 1, policy=request.policy)
        self.policy = saved
        return saved

    async def delete(self, card_id: UUID, expected_version: int) -> PolicyView | None:
        if self.policy.card_id != card_id or self.policy.version != expected_version:
            return None
        previous: Final = self.policy
        self.policy = PolicyView(card_id=card_id)
        return previous

    async def set_runtime_status(
        self,
        card_id: UUID,
        version: int,
        status: Literal["partial", "synced", "failed"],
        error: str | None = None,
    ) -> PolicyView | None:
        if self.policy.card_id != card_id or self.policy.version != version:
            return None
        saved: Final = self.policy.model_copy(
            update={"runtime_status": status, "runtime_error": error, "runtime_updated_at": utc_now()}
        )
        self.policy = saved
        return saved


class RecordingStdin:
    def __init__(self, payloads: list[bytes]) -> None:
        self._payloads: Final = payloads

    def write(self, content: bytes) -> None:
        self._payloads.append(content)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None


class CompletedDockerProcess:
    def __init__(
        self,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        stdin: RecordingStdin | None = None,
    ) -> None:
        self._returncode: Final = returncode
        self._stdout: Final = stdout
        self._stderr: Final = stderr
        self.killed = False
        self._stdin: Final = stdin

    @property
    def returncode(self) -> int:
        return self._returncode

    @property
    def stdin(self):
        return self._stdin

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True


class RecordingDockerRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
        self.stdin_payloads: list[bytes] = []

    async def __call__(self, arguments: tuple[str, ...], environment: dict[str, str]) -> CompletedDockerProcess:
        self.calls.append((arguments, environment))
        stdin: Final = RecordingStdin(self.stdin_payloads) if "--interactive" in arguments else None
        return CompletedDockerProcess(stdin=stdin)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url="postgresql://unused",
        data_root=tmp_path,
        manager_token="m" * 32,
        secret_seed="s" * 32,
        ssh_host="example.com",
        ssh_user="operator",
    )


def _settings_with(tmp_path: Path, **updates: object) -> Settings:
    return Settings.model_validate({**_settings(tmp_path).model_dump(), **updates})


def _record(
    *,
    status: EnvironmentStatus,
    auth_file_name: str | None = "codex.json",
    cooldown_until=None,
) -> EnvironmentRecord:
    now: Final = utc_now()
    return EnvironmentRecord(
        id=uuid4(),
        name="Test environment",
        provider=Provider.OPENAI,
        status=status,
        enabled=True,
        manual_cooldown=False,
        concurrency_limit=2,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        proxy_profile_id=None,
        available_models=("gpt-5",),
        enabled_models=("gpt-5",),
        auth_file_name=auth_file_name,
        auth_index=None,
        quota=QuotaSnapshot(),
        model_quotas=(),
        cooldown_until=cooldown_until,
        oauth_state="state-for-test-1234" if status == EnvironmentStatus.AWAITING_AUTHORIZATION else None,
        oauth_expires_at=now + timedelta(minutes=5) if status == EnvironmentStatus.AWAITING_AUTHORIZATION else None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.parametrize(("base", "expected"), [
    ("https://open.bigmodel.cn/api/paas/v4/", ("bigmodel.cn",)),
    ("https://api.z.ai/api/coding/paas/v4", ("zai",)),
    ("https://api.deepseek.com/v1", ("deepseek",)),
    ("https://api.deepseek.com.example.net/v1", ()),
])
def test_compatible_card_catalog_follows_configured_endpoint(base: str, expected: tuple[str, ...]) -> None:
    from account_pool.domain import OpenAICompatibleConfiguration, SupplierKind, to_view

    record = _record(status=EnvironmentStatus.READY).model_copy(update={
        "supplier": SupplierKind.OPENAI_COMPATIBLE,
        "openai_compatible": OpenAICompatibleConfiguration(base_url=base, test_model="test", credentials=()),
    })
    assert to_view(record).catalog_providers == expected


@pytest.mark.parametrize(("base", "family", "catalog"), [
    ("https://ark.ap-southeast.bytepluses.com/api/coding/v3", "byteplus_coding", "byteplus"),
    ("https://ark.cn-beijing.volces.com/api/coding/v3/", "volcengine_coding", "volcengine"),
    ("https://coding.dashscope.aliyuncs.com/v1", "bailian_coding", "dashscope"),
    ("https://api.kimi.com/coding/v1", "kimi_code", "kimi_code"),
    ("https://api.kimi.ai/coding/v1", "kimi_code", "kimi_code"),
    ("https://ark.cn-beijing.volces.com/api/v3", "openai_compatible", "volcengine"),
    ("https://coding.dashscope.aliyuncs.com.invalid/v1", "openai_compatible", None),
])
def test_existing_coding_plan_card_identity(base: str, family: str, catalog: str | None) -> None:
    from account_pool.domain import OpenAICompatibleConfiguration, SupplierKind, to_view

    record = _record(status=EnvironmentStatus.READY).model_copy(update={
        "supplier": SupplierKind.OPENAI_COMPATIBLE,
        "openai_compatible": OpenAICompatibleConfiguration(base_url=base, test_model="test", credentials=()),
    })
    card = to_view(record)
    assert (card.id, card.provider_family, card.catalog_providers) == (record.id, family, (catalog,) if catalog else ())


@pytest.mark.parametrize(("supplier", "catalogs"), [
    ("openai_codex", ("openai",)), ("anthropic_claude", ("anthropic",)),
    ("google_antigravity", ("gemini", "anthropic")), ("kimi", ("moonshot",)),
    ("xai", ("xai",)), ("gemini", ("gemini",)), ("gemini_interactions", ("gemini",)),
    ("vertex", ("vertex_ai",)), ("openai_compatible", ()),
])
def test_existing_native_card_catalog_does_not_default_to_transport(supplier: str, catalogs: tuple[str, ...]) -> None:
    from account_pool.domain import SupplierKind, to_view

    record = _record(status=EnvironmentStatus.READY).model_copy(update={"supplier": SupplierKind(supplier)})
    assert to_view(record).catalog_providers == catalogs


def _fake_channels(runtime: FakeRuntime, cli: FakeCLIProxy) -> ChannelRegistry:
    channel: Final = FakeChannel(runtime, cli)
    return ChannelRegistry(
        definitions=MappingProxyType({ChannelKind.CLIPROXYAPI: _FAKE_CLIPROXY_DEFINITION}),
        implementations=MappingProxyType({ChannelKind.CLIPROXYAPI: channel}),  # type: ignore[dict-item]  # test double satisfies the channel protocol
    )


@pytest.mark.asyncio
async def test_upload_auth_file_binds_credential_and_clears_pending_oauth_session(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    service: Final = _service(record, FakeCLIProxy(), tmp_path)

    result: Final = await service.upload_auth_file(
        record.id, "account.json", b'{"refresh_token":"test-refresh","email":"test@example.test"}', "application/json"
    )
    durable: Final = await service._repository.get(record.id)

    assert not isinstance(result, Failure)
    assert durable is not None
    assert durable.status is EnvironmentStatus.READY
    assert durable.auth_file_name == "account.json"
    assert durable.enabled_models == ("gpt-5",)
    assert durable.oauth_state is None
    assert durable.oauth_expires_at is None
    assert durable.oauth_state_signature is None
    assert durable.oauth_provider_state is None
    assert durable.oauth_authorization_url is None
    assert durable.authorization_user_code is None
    assert durable.configuration_pending is False
    assert service._cli_proxy.upload_calls == [
        (record.id, "account.json", b'{"refresh_token":"test-refresh","email":"test@example.test"}', "application/json")
    ]
    assert service._cli_proxy.cancel_calls == [(record.id, "state-for-test-1234")]
    assert service._cli_proxy.authorization_status_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", (("gpt-5", "gpt-5-mini"), ()))
@pytest.mark.parametrize("selection_source", ("configuration", "selection", "legacy"))
async def test_upload_auth_file_preserves_configured_models(
    tmp_path: Path, selection: tuple[str, ...], selection_source: str
) -> None:
    original: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "available_models": ("gpt-5", "gpt-5-mini"),
            "model_selection": selection if selection_source != "legacy" else None,
            "enabled_models": selection if selection_source == "legacy" else ("gpt-5",),
        }
    )
    record: Final = original.model_copy(update={
        "desired_configuration": configuration_from_record(original) if selection_source == "configuration" else None,
    })
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service.upload_auth_file(
        record.id, "replacement.json", b'{"refresh_token":"test-replacement"}', "application/json", replace=True
    )

    assert isinstance(result, Success)
    assert result.value.configured_models == selection
    assert cli.configuration_calls[-1][1].enabled_models == selection


@pytest.mark.asyncio
async def test_first_auth_file_upload_initializes_models_after_pre_authorization_settings(tmp_path: Path) -> None:
    original: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None).model_copy(
        update={"available_models": (), "enabled_models": ()}
    )
    record: Final = original.model_copy(update={"desired_configuration": configuration_from_record(original)})
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service.upload_auth_file(
        record.id, "initial.json", b'{"refresh_token":"test-initial"}', "application/json"
    )

    assert isinstance(result, Success)
    assert result.value.configured_models == ("gpt-5",)
    assert cli.configuration_calls[-1][1].enabled_models == ("gpt-5",)


@pytest.mark.asyncio
async def test_upload_auth_file_reports_validation_failure_without_claiming_success(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    cli: Final = FakeCLIProxy(read_error=RuntimeError("invalid access_token=secret-value"))
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service.upload_auth_file(
        record.id, "account.json", b'{"refresh_token":"test-refresh","email":"test@example.test"}', "application/json"
    )
    durable: Final = await service._repository.get(record.id)

    assert isinstance(result, Failure)
    assert result.code is FailureCode.UPSTREAM
    assert "secret-value" not in result.message
    assert durable is not None
    assert durable.status is EnvironmentStatus.ERROR
    assert durable.auth_file_name == "account.json"
    assert durable.credential_fingerprints == ()
    assert not service.gateway_environment(durable).routable
    assert durable.last_error is not None and "secret-value" not in durable.last_error
    assert durable.version > record.version
    assert cli.authorization_status_calls == 0


@pytest.mark.asyncio
async def test_auth_file_status_update_does_not_require_live_quota_refresh(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN).model_copy(
        update={"automatic_cooldown": True, "auth_file_disabled": True}
    )
    cli: Final = FakeCLIProxy(data_plane_healthy=False)
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service.patch_auth_file_status(record.id, disabled=False)
    durable: Final = await service._repository.get(record.id)

    assert isinstance(result, Success)
    assert durable is not None
    assert durable.status is EnvironmentStatus.READY
    assert durable.auth_file_disabled is False
    assert cli.auth_file_status_calls == [False]
    assert cli.refresh_quota_calls == [False]
    assert cli.health_calls == 0
    credential: Final = _credential_views(durable)[0]
    assert credential.enabled is True
    assert credential.status == "ready"


_FAKE_CLIPROXY_DEFINITION: Final = ChannelDefinition(
    kind=ChannelKind.CLIPROXYAPI,
    suppliers=tuple(SupplierRegistry.default().definitions),
    supplier_registry=SupplierRegistry.default(),
)


class _SpendLogs:
    def __init__(self, spend: dict[UUID, float]) -> None:
        self._spend: Final = spend

    async def spend_by_environment(self) -> dict[UUID, float]:
        return self._spend


def _service(
    record: EnvironmentRecord,
    cli: FakeCLIProxy,
    tmp_path: Path,
    error_logs: ErrorLogService | None = None,
) -> EnvironmentService:
    runtime: Final = FakeRuntime()
    return EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
        error_logs=error_logs,
    )


@pytest.mark.asyncio
async def test_environment_listing_includes_card_spend(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    service: Final = _service(
        record, FakeCLIProxy(), tmp_path, error_logs=_SpendLogs({record.id: 1.25})
    )

    views: Final = await service.list_environments()

    assert views[0].spend_usd == 1.25
    assert views[0].in_flight == 0


@pytest.mark.asyncio
async def test_environment_views_include_runtime_in_flight_concurrency(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    other: Final = _record(status=EnvironmentStatus.READY)

    async def in_flight_counts() -> dict[UUID, int]:
        return {record.id: 4}

    runtime: Final = FakeRuntime()
    repository: Final = MemoryRepository(record)
    await repository.save(other)
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=FakeCLIProxy(),
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, FakeCLIProxy()),
        runtime_in_flight=in_flight_counts,
    )

    listed: Final = {item.id: item for item in await service.list_environments()}
    single: Final = await service.get_environment(record.id)

    assert listed[record.id].in_flight == 4
    assert listed[other.id].in_flight == 0
    assert isinstance(single, Success)
    assert single.value.in_flight == 4


@pytest.mark.asyncio
async def test_environment_metrics_scope_single_card_queries_and_degrade_on_db_errors(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    spend_calls: list[UUID | None] = []
    in_flight_calls: list[UUID | None] = []

    class ScopedSpendLogs:
        async def spend_by_environment(self, environment_id: UUID | None = None) -> dict[UUID, float]:
            spend_calls.append(environment_id)
            return {record.id: 2.5}

    async def scoped_in_flight(account_id: UUID | None = None) -> dict[UUID, int]:
        in_flight_calls.append(account_id)
        return {record.id: 3}

    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=FakeCLIProxy(),
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, FakeCLIProxy()),
        error_logs=ScopedSpendLogs(),
        runtime_in_flight=scoped_in_flight,
    )
    single: Final = await service.get_environment(record.id)
    assert isinstance(single, Success)
    assert single.value.spend_usd == 2.5 and single.value.in_flight == 3
    assert spend_calls == [record.id]
    assert in_flight_calls == [record.id]

    class FailingSpendLogs:
        async def spend_by_environment(self, environment_id: UUID | None = None) -> dict[UUID, float]:
            raise RuntimeError("pool timeout")

    async def failing_in_flight(account_id: UUID | None = None) -> dict[UUID, int]:
        raise RuntimeError("pool timeout")

    degraded: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=FakeCLIProxy(),
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, FakeCLIProxy()),
        error_logs=FailingSpendLogs(),
        runtime_in_flight=failing_in_flight,
    )
    views: Final = await degraded.list_environments()
    assert len(views) == 1
    assert views[0].spend_usd == 0.0 and views[0].in_flight == 0


@pytest.mark.asyncio
async def test_discover_model_catalog_does_not_change_configuration_or_routing(tmp_path: Path) -> None:
    class CatalogCLI(FakeCLIProxy):
        async def discover_model_catalog(self, record: EnvironmentRecord, filename: str) -> tuple[str, ...]:
            assert record.auth_file_name == filename == "codex.json"
            return ("gpt-5", "model-recovered")

    record = _record(status=EnvironmentStatus.READY).model_copy(
        update={"available_models": ("gpt-5", "model-removed")}
    )
    cli = CatalogCLI()
    service = _service(record, cli, tmp_path)
    result = await service.discover_model_catalog(record.id)
    assert result == Success(("gpt-5", "model-recovered"))
    durable = await service._repository.get(record.id)
    assert durable == record.model_copy(update={"available_models": result.value})
    assert not cli.configuration_calls and not cli.refresh_quota_calls

    changed = await service.update_environment(record.id, UpdateEnvironmentRequest(
        version=record.version, name=record.name, concurrency_limit=record.concurrency_limit,
        enabled=True, manual_cooldown=False, proxy_mode=record.proxy_mode,
        enabled_models=("gpt-5", "model-recovered"),
    ))
    assert isinstance(changed, Success)
    assert changed.value.configured_models == ("gpt-5", "model-recovered")
    assert changed.value.enabled_models == ("gpt-5",)
    assert cli.model_calls == [("gpt-5", "model-recovered")]


@pytest.mark.asyncio
async def test_explicit_refresh_requests_live_quota_but_environment_listing_does_not(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)

    await service.list_environments()
    refreshed: Final = await service.refresh_environment(record.id)

    assert isinstance(refreshed, Success)
    assert cli.refresh_quota_calls == [True]


@pytest.mark.asyncio
async def test_listing_reads_snapshots_and_background_poll_advances_authorization(tmp_path: Path) -> None:
    ready = _record(status=EnvironmentStatus.READY)
    pending = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    cli = FakeCLIProxy(authorization_status="ok")
    service = _service(ready, cli, tmp_path)
    state = service._callback_state(pending)
    await service._repository.save(pending.model_copy(update={
        "oauth_state": state, "oauth_state_signature": state.rpartition(".")[2],
    }))

    cards = {card.id: card for card in await service.list_environments()}
    assert cli.read_calls == cli.authorization_status_calls == 0
    assert cards[ready.id].auth_file_bound
    assert not cards[pending.id].auth_file_bound
    assert cards[pending.id].status is EnvironmentStatus.AWAITING_AUTHORIZATION

    await service.reconcile_pending_authorizations()
    cards = {card.id: card for card in await service.list_environments()}
    assert cli.authorization_status_calls == 1
    assert cards[pending.id].status is EnvironmentStatus.READY
    assert cards[pending.id].auth_file_bound


@pytest.mark.asyncio
async def test_explicit_quota_refresh_reports_provider_failure(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy(read_error=RuntimeError("provider quota unavailable"))
    service: Final = _service(record, cli, tmp_path)

    refreshed: Final = await service.refresh_environment(record.id)

    assert refreshed == Failure(FailureCode.UPSTREAM, "environment quota refresh failed")
    assert cli.refresh_quota_calls == [True]


class RefreshSchedulerProbe:
    def __init__(self) -> None:
        self.settings_change_count = 0

    def settings_changed(self) -> None:
        self.settings_change_count += 1


def test_global_settings_sync_notifies_both_refresh_schedulers() -> None:
    quota_scheduler: Final = RefreshSchedulerProbe()
    auth_refresh_scheduler: Final = RefreshSchedulerProbe()

    _notify_refresh_schedulers_after_settings_sync(quota_scheduler, auth_refresh_scheduler)

    assert quota_scheduler.settings_change_count == 1
    assert auth_refresh_scheduler.settings_change_count == 1


@pytest.mark.asyncio
async def test_auth_file_refresh_reads_credentials_without_live_quota_refresh(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)

    failed: Final = await service.refresh_auth_files()

    assert failed == ()
    assert cli.read_calls == 1
    assert cli.refresh_quota_calls == [False]


@pytest.mark.asyncio
async def test_auth_file_refresh_waits_for_an_existing_card_operation(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)
    lock: Final = await service._lock_for(record.id)
    await lock.acquire()
    refresh_task: Final = asyncio.create_task(service.refresh_auth_files())
    await asyncio.sleep(0)

    assert not refresh_task.done()
    assert cli.read_calls == 0

    lock.release()
    failed: Final = await refresh_task

    assert failed == ()
    assert cli.read_calls == 1
    assert cli.refresh_quota_calls == [False]


@pytest.mark.asyncio
async def test_auth_file_refresh_reads_automatically_cooled_down_credentials(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN).model_copy(
        update={"automatic_cooldown": True, "auth_file_disabled": True}
    )
    cli: Final = FakeCLIProxy(data_plane_healthy=False)
    service: Final = _service(record, cli, tmp_path)

    failed: Final = await service.refresh_auth_files()

    assert failed == ()
    assert cli.read_calls == 1
    assert cli.refresh_quota_calls == [False]


@pytest.mark.asyncio
async def test_auth_file_refresh_reports_account_read_failures(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy(read_error=RuntimeError("credential read failed"))
    service: Final = _service(record, cli, tmp_path)

    failed: Final = await service.refresh_auth_files()

    assert failed == (record.id,)
    assert cli.refresh_quota_calls == [False]


@pytest.mark.asyncio
async def test_background_quota_refresh_reports_cached_fallback_as_failed_attempt(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy()
    cli.read_result = record.model_copy(
        update={
            "quota": QuotaSnapshot(
                observed_at=utc_now(),
                refresh_attempted_at=utc_now(),
                source="cliproxyapi_cache",
                refresh_status="failed",
                refresh_error="provider quota endpoint rejected the request",
                windows=(
                    QuotaWindow(
                        name="5 hour",
                        used_percent=69,
                        remaining_percent=31,
                        window_minutes=300,
                    ),
                ),
            )
        }
    )
    service: Final = _service(record, cli, tmp_path)

    failed: Final = await service.refresh_ready_quotas(max_concurrency=3)
    durable: Final = await service._repository.get(record.id)

    assert failed == (record.id,)
    assert durable is not None
    assert durable.quota.source == "cliproxyapi_cache"
    assert durable.quota.windows[0].remaining_percent == 31


@pytest.mark.asyncio
async def test_background_quota_refresh_only_reads_ready_cards_and_preserves_last_success(tmp_path: Path) -> None:
    ready: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={"quota": QuotaSnapshot(plan_type="SuperGrok")}
    )
    disabled: Final = _record(status=EnvironmentStatus.DISABLED)
    repository: Final = MemoryRepository(ready)
    repository.records[disabled.id] = disabled
    cli: Final = FakeCLIProxy(read_error=RuntimeError("provider quota unavailable"))
    service: Final = EnvironmentService(
        _settings(tmp_path),
        repository,
        FakeRuntime(),
        cli,
        EmptyProfiles(),
        EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(FakeRuntime(), cli),
    )

    failed: Final = await service.refresh_ready_quotas(max_concurrency=3)
    durable: Final = await repository.get(ready.id)

    assert failed == (ready.id,)
    assert cli.refresh_quota_calls == [True]
    assert durable is not None
    assert durable.quota.plan_type == "SuperGrok"


@pytest.mark.asyncio
@pytest.mark.parametrize("quota_field", ("quota", "display_quota"))
async def test_partial_quota_refresh_logs_transient_failures_after_repository_serialization(
    tmp_path: Path, quota_field: Literal["quota", "display_quota"],
) -> None:
    failure: Final = ProviderEndpointFailure(
        method="GET",
        endpoint="https://api.anthropic.com/api/oauth/profile",
        message="provider quota endpoint rejected the request",
        status_code=503,
        request_id="upstream-request-1",
    )
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = SerializingRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    logs: Final = RecordingLogs()
    cli.read_result = record.model_copy(
        update={
            quota_field: QuotaSnapshot(
                refresh_status="partial",
                refresh_error=failure.summary(),
                refresh_failures=(failure,),
            )
        }
    )
    service: Final = EnvironmentService(
        _settings(tmp_path),
        repository,
        runtime,
        cli,
        EmptyProfiles(),
        EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
        error_logs=ErrorLogService(logs),
    )

    refreshed: Final = await service.refresh_environment(record.id)

    assert isinstance(refreshed, Success)
    displayed: Final = refreshed.value.display_quota or refreshed.value.quota
    assert displayed.refresh_status == "partial"
    assert logs.events[-1].endpoint == failure.endpoint
    assert logs.events[-1].http_status == 503
    assert logs.events[-1].upstream_request_id == "upstream-request-1"

    stored: Final = await repository.get(record.id)
    assert stored is not None
    assert not (stored.display_quota or stored.quota).refresh_failures


@pytest.mark.asyncio
async def test_global_settings_sync_applies_named_common_profile_to_the_bound_card(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)
    settings: Final = AccountPoolSettings(
        default_concurrency_limit=3,
        common_profiles=(
            CommonSettingsProfile(
                id="high-concurrency",
                name="高并发",
                card_ids=(record.id,),
                inherit_global=False,
                values=CommonSettingsValues(default_concurrency_limit=9),
            ),
        ),
    )

    failed: Final = await service.sync_global_settings(settings)

    assert failed == ()
    assert cli.concurrency_calls[-1] == 9
    assert cli.global_settings_calls[0][0] == record.id
    assert cli.global_settings_calls[0][1].default_concurrency_limit == 9


@pytest.mark.asyncio
async def test_global_defaults_do_not_overwrite_existing_card_runtime_configuration(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(update={"concurrency_limit": 7})
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)

    failed: Final = await service.sync_global_settings(AccountPoolSettings(default_concurrency_limit=2))

    assert failed == ()
    assert cli.concurrency_calls == []
    stored: Final = await service._repository.get(record.id)
    assert stored is not None and stored.concurrency_limit == 7


@pytest.mark.asyncio
async def test_named_profiles_restore_the_original_card_configuration_after_unbinding(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(update={"concurrency_limit": 7})
    repository: Final = MemoryRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=StaticProfiles("http://proxy.example:8080"),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    first_binding: Final = AccountPoolSettings(
        common_profiles=(
            CommonSettingsProfile(
                id="first-common",
                name="首个常用配置",
                card_ids=(record.id,),
                inherit_global=False,
                values=CommonSettingsValues(default_concurrency_limit=9),
            ),
        ),
        network_profiles=(
            NetworkSettingsProfile(
                id="named-network",
                name="命名网络配置",
                card_ids=(record.id,),
                inherit_global=False,
                values=NetworkSettingsValues(default_proxy_profile_id="proxy-profile"),
            ),
        ),
    )
    second_binding: Final = first_binding.model_copy(
        update={
            "common_profiles": (
                CommonSettingsProfile(
                    id="second-common",
                    name="第二个常用配置",
                    card_ids=(record.id,),
                    inherit_global=False,
                    values=CommonSettingsValues(default_concurrency_limit=11),
                ),
            )
        }
    )

    assert await service.sync_global_settings(first_binding) == ()
    assert await service.sync_global_settings(second_binding) == ()
    assert await service.sync_global_settings(AccountPoolSettings()) == ()

    restored: Final = await repository.get(record.id)
    assert restored is not None
    assert (restored.concurrency_limit, restored.proxy_mode, restored.proxy_profile_id) == (
        7,
        ProxyMode.DEFAULT_GATEWAY,
        None,
    )
    assert restored.settings_profile_baselines.common is None
    assert restored.settings_profile_baselines.network is None
    assert tuple((item.concurrency_limit, item.proxy_url) for _, item in cli.configuration_calls) == (
        (9, "http://proxy.example:8080"),
        (11, "http://proxy.example:8080"),
        (7, ""),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", (("gpt-5",), ("gpt-5", "gpt-5-mini"), ()))
async def test_global_settings_partial_failure_restores_all_changed_card_configurations(
    tmp_path: Path, selection: tuple[str, ...]
) -> None:
    original: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={"available_models": ("gpt-5", "gpt-5-mini"), "model_selection": selection}
    )
    first: Final = original.model_copy(update={"desired_configuration": configuration_from_record(original)})
    second: Final = _record(status=EnvironmentStatus.READY).model_copy(update={"concurrency_limit": 4})
    repository: Final = MemoryRepository(first)
    await repository.save(second)
    runtime: Final = FakeRuntime()
    cli: Final = FailingGlobalSettingsCLI(second.id)
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=StaticProfiles("http://proxy.example:8080"),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    settings: Final = AccountPoolSettings(
        common_profiles=(
            CommonSettingsProfile(
                id="shared-common",
                name="共享常用配置",
                card_ids=(first.id, second.id),
                inherit_global=False,
                values=CommonSettingsValues(default_concurrency_limit=9),
            ),
        ),
        network_profiles=(
            NetworkSettingsProfile(
                id="shared-network",
                name="共享网络配置",
                card_ids=(first.id, second.id),
                inherit_global=False,
                values=NetworkSettingsValues(default_proxy_profile_id="proxy-profile"),
            ),
        ),
    )

    failed: Final = await service.sync_global_settings(settings)

    assert failed == (second.id,)
    restored_first: Final = await repository.get(first.id)
    restored_second: Final = await repository.get(second.id)
    assert restored_first is not None
    assert restored_second is not None
    assert restored_first.desired_configuration is not None
    assert restored_first.desired_configuration.enabled_models == selection
    assert (restored_first.concurrency_limit, restored_first.proxy_mode, restored_first.proxy_profile_id) == (
        2,
        ProxyMode.DEFAULT_GATEWAY,
        None,
    )
    assert (restored_second.concurrency_limit, restored_second.proxy_mode, restored_second.proxy_profile_id) == (
        4,
        ProxyMode.DEFAULT_GATEWAY,
        None,
    )
    first_configurations: Final = tuple(
        configuration for card_id, configuration in cli.configuration_calls if card_id == first.id
    )
    second_configurations: Final = tuple(
        configuration for card_id, configuration in cli.configuration_calls if card_id == second.id
    )
    assert tuple((item.concurrency_limit, item.proxy_url) for item in first_configurations) == (
        (9, "http://proxy.example:8080"),
        (2, ""),
    )
    assert tuple((item.concurrency_limit, item.proxy_url) for item in second_configurations) == (
        (9, "http://proxy.example:8080"),
        (4, ""),
    )


@pytest.mark.asyncio
async def test_global_settings_reapply_saved_policy_after_cli_runtime_defaults(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    policy: Final = PolicyView(
        card_id=record.id,
        version=3,
        policy=AccountPolicy(routing=RoutingPolicy(strategy="priority", max_attempts=4)),
    )
    policies: Final = RecordingPolicies(policy)
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
        policies=policies,
    )

    failed: Final = await service.sync_global_settings(AccountPoolSettings(default_route="quota", request_retry=2))

    assert failed == ()
    assert cli.runtime_sync_calls == [("settings", record.id), ("policy", record.id)]
    assert cli.policy_calls == [(record.id, policy.policy)]
    assert policies.policy.runtime_status == "synced"
    assert policies.policy.runtime_error is None


@pytest.mark.asyncio
async def test_gateway_exports_quota_and_policy_for_native_selection(tmp_path: Path) -> None:
    from account_pool.application.effective_policy import minimum_snapshot_max_age
    from account_pool.policies import ModelAlias

    quota = QuotaSnapshot(
        observed_at=utc_now(),
        plan_type="plus",
        windows=(QuotaWindow(name="daily", used_percent=40, remaining_percent=60, window_minutes=1440),),
    )
    record = _record(status=EnvironmentStatus.READY).model_copy(update={"quota": quota})
    policy = PolicyView(
        version=1,
        card_id=record.id,
        policy=AccountPolicy(
            routing=RoutingPolicy(quota_reserve_percent=10, quota_snapshot_max_age=120, fallback_enabled=True),
            model_aliases=(ModelAlias(alias="public", target=record.enabled_models[0]),),
        ),
    )
    runtime = FakeRuntime()
    cli = FakeCLIProxy()
    service = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
        policies=RecordingPolicies(policy),
    )
    exported = (await service.list_gateway_environments())[0]
    from account_pool.domain import to_view

    assert exported.catalog_providers == to_view(record).catalog_providers == ("openai",)
    assert exported.quota == quota
    assert exported.quota_reserve_percent == 10
    assert exported.policy_version == 1
    assert exported.quota_snapshot_max_age == minimum_snapshot_max_age(AccountPoolSettings())
    assert exported.fallback_enabled is True
    assert exported.model_aliases == {"public": record.enabled_models[0]}


@pytest.mark.asyncio
async def test_gateway_exports_effective_quota_switches_for_global_and_card_profile(tmp_path: Path) -> None:
    from account_pool.settings import QuotaSettingsProfile, QuotaSettingsValues

    record = _record(status=EnvironmentStatus.READY)
    runtime = FakeRuntime()
    cli = FakeCLIProxy()

    class StoredSettings:
        values = AccountPoolSettings(
            quota_switch_project=True,
            quota_switch_preview_model=False,
            sse_heartbeat_interval_seconds=17,
        )

        async def get(self):
            return SimpleNamespace(values=self.values)

    stored = StoredSettings()
    service = EnvironmentService(
        settings=_settings(tmp_path), repository=MemoryRepository(record), runtime=runtime, cli_proxy=cli,
        proxy_profiles=EmptyProfiles(), secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli), global_settings=stored,
    )
    global_view = (await service.list_gateway_environments())[0]
    assert global_view.quota_switch_project is True
    assert global_view.sse_heartbeat_interval_seconds == 17
    assert global_view.quota_switch_preview_model is False
    stored.values = stored.values.model_copy(update={"quota_profiles": (
        QuotaSettingsProfile(
            id="quota",
            name="quota",
            card_ids=(record.id,),
            inherit_global=False,
            values=QuotaSettingsValues(quota_switch_project=False, quota_switch_preview_model=True),
        ),
    )})
    card_view = (await service.list_gateway_environments())[0]
    assert card_view.quota_switch_project is False
    assert card_view.quota_switch_preview_model is True


@pytest.mark.asyncio
async def test_gateway_projection_inherits_global_quota_thresholds(tmp_path: Path) -> None:
    record = _record(status=EnvironmentStatus.READY)
    runtime = FakeRuntime()
    cli = FakeCLIProxy()

    class StoredSettings:
        values = AccountPoolSettings(
            quota_reserve_percent=75,
            quota_reserve_5h_percent=20,
            quota_reserve_weekly_percent=30,
            quota_snapshot_max_age=1800,
        )

        async def get(self):
            return SimpleNamespace(values=self.values)

    service = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
        global_settings=StoredSettings(),
        policies=RecordingPolicies(PolicyView(card_id=record.id)),
    )
    exported = (await service.list_gateway_environments())[0]

    assert exported.quota_reserve_percent == 75
    assert exported.policy_version == 0
    assert exported.quota_reserve_5h_percent == 20
    assert exported.quota_reserve_weekly_percent == 30
    assert exported.quota_snapshot_max_age == 1800


def test_parse_quota_supports_multiple_windows_and_ignores_invalid_values() -> None:
    observation: Final = _QuotaObservation(
        observed_at=utc_now(),
        signals={
            "x-codex-plan-type": "pro",
            "x-codex-five-hour-used-percent": "25",
            "x-codex-five-hour-window-minutes": "300",
            "x-codex-weekly-used-percent": "bad",
            "x-codex-weekly-window-minutes": "10080",
        },
    )

    snapshot: Final = parse_quota(observation)

    assert snapshot.plan_type == "pro"
    assert len(snapshot.windows) == 1
    assert snapshot.windows[0].name == "Five Hour"
    assert snapshot.windows[0].remaining_percent == 75


def test_proxy_profile_keeps_non_sensitive_protocol_metadata() -> None:
    profile: Final = ProxyProfile(id="office", name="办公代理", protocol="https")

    assert profile.protocol == "https"


@pytest.mark.asyncio
async def test_read_account_persists_automatic_cooldown_marker() -> None:
    record: Final = _record(status=EnvironmentStatus.READY)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/management/auth-files":
            return httpx.Response(
                200,
                json={"files": [{"name": "codex.json", "provider": "codex", "unavailable": True}]},
                request=request,
            )
        if request.url.path == "/v0/management/auth-files/models":
            return httpx.Response(200, json={"models": [{"id": "gpt-5"}]}, request=request)
        return httpx.Response(404, request=request)

    client: Final = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    proxy: Final = HttpCLIProxyClient(EnvironmentSecretDeriver("s" * 32), client=client)
    try:
        observed: Final = await proxy.read_account(record)
    finally:
        await client.aclose()

    assert observed.status is EnvironmentStatus.COOLING_DOWN
    assert observed.automatic_cooldown is True


def test_oauth_callback_accepts_error_description_without_error_code() -> None:
    callback: Final = OAuthCallback(state="state-for-test-1234", error_description="access denied")

    assert callback.error is None
    assert callback.error_description == "access denied"


def test_render_compose_uses_uuid_identity_and_retains_upstream_egress(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.PROVISIONING, auth_file_name=None)
    renamed: Final = record.model_copy(update={"name": "A display name that must not identify Docker resources"})
    settings: Final = _settings(tmp_path)

    rendered: Final = yaml.safe_load(render_compose(record, settings))
    rerendered: Final = yaml.safe_load(render_compose(renamed, settings))
    service: Final = rendered["services"]["cli-proxy-api"]

    assert "ports" not in service
    assert rendered == rerendered
    assert rendered["name"] == f"account-pool-{record.id.hex}"
    assert rendered["networks"]["environment"] == {
        "name": settings.runtime_network,
        "external": True,
    }
    assert service["networks"] == {"environment": {"aliases": [f"cliproxy-{record.id.hex}"]}}
    assert rendered["volumes"] == {"cliproxy-data": {"name": f"account-pool-{record.id.hex}-data"}}
    assert service["volumes"] == ["cliproxy-data:/data:rw"]


def test_render_compose_never_binds_host_paths(tmp_path: Path) -> None:
    rendered: Final = yaml.safe_load(
        render_compose(_record(status=EnvironmentStatus.PROVISIONING), _settings(tmp_path))
    )
    mounts: Final = tuple(
        volume for volume in rendered["services"]["cli-proxy-api"]["volumes"] if "/" in volume.split(":")[0]
    )

    assert mounts == ()


def test_render_compose_hardens_cli_proxy_container(tmp_path: Path) -> None:
    rendered: Final = yaml.safe_load(
        render_compose(_record(status=EnvironmentStatus.PROVISIONING), _settings(tmp_path))
    )
    service: Final = rendered["services"]["cli-proxy-api"]

    assert service["user"] == "65532:65532"
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["mem_limit"] == "512m"
    assert service["cpus"] == "1.0"
    assert service["pids_limit"] == 256
    assert service["logging"] == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}


@pytest.mark.parametrize(
    "docker_host",
    (
        "unix:///var/run/docker.sock",
        "npipe:////./pipe/docker_engine",
        "tcp://user:password@docker-socket-proxy:2375",
        "tcp://docker-socket-proxy:2375/v1.47",
        "tcp://docker-socket-proxy:2375?debug=true",
        "tcp://docker-socket-proxy:2375#fragment",
        "tcp://docker-socket-proxy:not-a-port",
        "http://docker-socket-proxy:2375",
        "https://docker-socket-proxy:2375",
        "tcp://127.0.0.1:2375",
        "tcp://[::ffff:127.0.0.1]:2375",
        "tcp://[0:0:0:0:0:0:0:1]:2375",
        "tcp://localhost.:2375",
        "tcp://unexpected-proxy:2375",
        "tcp://docker-socket-proxy.:2375",
    ),
)
def test_settings_rejects_unsafe_or_unexpected_docker_hosts(tmp_path: Path, docker_host: str) -> None:
    with pytest.raises(ValueError, match="docker_host"):
        _settings_with(tmp_path, docker_host=docker_host)


@pytest.mark.parametrize("ssh_host", ("ssh://host", "host/path", "host?query", "host#fragment", "user@host"))
def test_settings_rejects_invalid_ssh_hosts(tmp_path: Path, ssh_host: str) -> None:
    with pytest.raises(ValueError, match="ssh_host"):
        Settings(
            database_url="postgresql://unused",
            data_root=tmp_path,
            manager_token="m" * 32,
            secret_seed="s" * 32,
            ssh_host=ssh_host,
            ssh_user="operator",
        )


@pytest.mark.parametrize("bind_host", ("0.0.0.0", "192.168.1.10", "example.com"))
def test_settings_rejects_non_loopback_callback_bind_hosts(tmp_path: Path, bind_host: str) -> None:
    with pytest.raises(ValueError, match="callback_bind_host"):
        _settings_with(tmp_path, callback_bind_host=bind_host)


@pytest.mark.parametrize(
    "url",
    (
        "socks5://proxy.example",
        "file:///tmp/proxy",
        "http://user:secret@proxy.example",
        "http://proxy.example:70000",
        "https://proxy.example:bad",
        "https://proxy.example/path",
        "https://proxy.example?token=secret",
        "https://proxy.example#fragment",
    ),
)
def test_proxy_profile_url_rejects_unsafe_protocols_and_credentials(url: str) -> None:
    with pytest.raises(ValueError, match="proxy"):
        validate_proxy_profile_url(url)


def test_manager_compose_uses_socket_proxy_and_hardens_manager() -> None:
    compose_path: Final = Path(__file__).parents[1] / "docker-compose.manager.yml"
    manager_compose: Final = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    proxy: Final = manager_compose["services"]["docker-socket-proxy"]
    manager: Final = manager_compose["services"]["account-pool"]

    dockerfile: Final = (Path(__file__).parents[1] / "Dockerfile").read_text(encoding="utf-8")

    assert "mkdir -p /var/lib/litellm-account-pool/environments" in dockerfile
    assert "chown -R 65532:65532 /var/lib/litellm-account-pool" in dockerfile
    assert "USER 65532:65532" in dockerfile
    assert "FROM docker:29-cli@sha256:" in dockerfile
    assert "FROM ghcr.io/astral-sh/uv:0.11.24@sha256:" in dockerfile
    assert "FROM python:3.13.7-slim-bookworm@sha256:" in dockerfile
    assert "COPY pyproject.toml uv.lock README.md" in dockerfile
    assert "uv sync --frozen --no-dev --no-editable --no-cache" in dockerfile
    assert "COPY --from=docker-cli /usr/local/bin/docker" in dockerfile
    assert "COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins/docker-compose" in dockerfile
    assert proxy["image"].startswith("tecnativa/docker-socket-proxy@sha256:")
    assert proxy["read_only"] is True
    assert any(entry.startswith("/run:rw,noexec,nosuid") for entry in proxy["tmpfs"])
    assert proxy["environment"] == {
        "CONTAINERS": "1",
        "IMAGES": "1",
        "NETWORKS": "1",
        "INFO": "1",
        "POST": "1",
        "VOLUMES": "1",
        "AUTH": "0",
        "BUILD": "0",
        "EXEC": "0",
        "PLUGINS": "0",
        "SECRETS": "0",
        "SERVICES": "0",
        "SESSION": "0",
        "SWARM": "0",
        "SYSTEM": "0",
        "TASKS": "0",
    }
    assert proxy["networks"] == ["account-pool-socket"]
    assert manager["networks"] == {
        "account-pool-public": None,
        "account-pool-socket": None,
        "account-pool-manager-db": None,
        "litellm-control": {"aliases": ["account-pool"]},
    }
    database: Final = manager_compose["services"]["db"]
    assert database["networks"] == ["account-pool-manager-db"]
    assert manager_compose["networks"]["account-pool-manager-db"]["internal"] is True
    assert manager_compose["networks"]["account-pool-public"]["internal"] is False
    assert manager["depends_on"]["docker-cli-check"]["condition"] == "service_completed_successfully"
    assert manager["user"] == "65532:65532"
    assert manager["read_only"] is True
    assert manager["cap_drop"] == ["ALL"]
    assert manager["security_opt"] == ["no-new-privileges:true"]
    assert manager["mem_limit"] == "512m"
    assert "env_file" not in manager
    assert "ACCOUNT_POOL_PROXY_GATEWAY_HOST" in manager["environment"]
    assert "ACCOUNT_POOL_CLASH_CONFIG_PATH" in manager["environment"]
    assert manager["cpus"] == "1.0"
    assert manager["pids_limit"] == 256
    assert manager["logging"] == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}


@pytest.mark.asyncio
async def test_compose_runtime_uses_exact_docker_commands_and_allowlisted_environment(tmp_path: Path) -> None:
    settings: Final = _settings(tmp_path)
    runner: Final = RecordingDockerRunner()
    runtime: Final = ComposeRuntime(settings, EnvironmentSecretDeriver("s" * 32), runner=runner)
    record: Final = _record(status=EnvironmentStatus.READY)
    directory: Final = runtime.environment_dir(record.id)
    directory.mkdir()
    (directory / "compose.yaml").write_text("name: test\n", encoding="utf-8")

    await runtime._compose(record.id, "up", "-d", "--pull", "always", "--remove-orphans")
    await runtime._connect_control_plane(record.id, settings.manager_container)
    await runtime._disconnect_control_plane(record.id, settings.gateway_container)

    network: Final = f"account-pool-{record.id.hex}"
    assert tuple(arguments for arguments, _ in runner.calls) == (
        (
            "docker",
            "compose",
            "--project-name",
            network,
            "--file",
            str(directory / "compose.yaml"),
            "up",
            "-d",
            "--pull",
            "always",
            "--remove-orphans",
        ),
        ("docker", "network", "connect", "--gw-priority=-1", network, settings.manager_container),
        ("docker", "network", "disconnect", network, settings.gateway_container),
    )
    assert tuple(environment for _, environment in runner.calls) == (
        {"DOCKER_HOST": "tcp://docker-socket-proxy:2375", "HOME": "/tmp", "PATH": os.environ["PATH"]},
        {"DOCKER_HOST": "tcp://docker-socket-proxy:2375", "HOME": "/tmp", "PATH": os.environ["PATH"]},
        {"DOCKER_HOST": "tcp://docker-socket-proxy:2375", "HOME": "/tmp", "PATH": os.environ["PATH"]},
    )


@pytest.mark.asyncio
async def test_provision_seeds_named_data_volume_before_compose_up(tmp_path: Path) -> None:
    settings: Final = _settings(tmp_path)
    runner: Final = RecordingDockerRunner()
    runtime: Final = ComposeRuntime(settings, EnvironmentSecretDeriver("s" * 32), runner=runner)
    record: Final = _record(status=EnvironmentStatus.PROVISIONING, auth_file_name=None)

    await runtime.provision(record)

    volume: Final = f"account-pool-{record.id.hex}-data"
    arguments: Final = tuple(arguments for arguments, _ in runner.calls)
    assert arguments[0] == (
        "docker",
        "volume",
        "create",
        "--label",
        f"account-pool-environment={record.id.hex}",
        volume,
    )
    chown: Final = arguments[1]
    assert chown[0] == "docker" and chown[-3:] == ("chown", "65532:65532", "/data")
    seed: Final = arguments[2]
    assert seed[0] == "docker" and seed[:4] == ("docker", "run", "--rm", "--name")
    assert "--user" in seed and seed[seed.index("--user") + 1] == "65532:65532"
    assert "--interactive" in seed
    assert seed[-1].startswith("umask 077 && mkdir -p /data/config /data/auths /data/plugins")
    assert f"{volume}:/data:rw" in seed
    assert "config.yaml" in seed[-1]
    assert not any("secret-key" in argument for argument in seed)
    assert runner.stdin_payloads and b"secret-key" in runner.stdin_payloads[0]
    assert arguments[3][:3] == ("docker", "network", "inspect")
    assert arguments[3][-1] == settings.runtime_network
    assert arguments[4][:6] == (
        "docker",
        "compose",
        "--project-name",
        f"account-pool-{record.id.hex}",
        "--file",
        str(runtime.environment_dir(record.id) / "compose.yaml"),
    )
    assert ("docker", "network", "connect", "--gw-priority=-1", settings.runtime_network, settings.manager_container) in arguments
    assert ("docker", "network", "connect", "--gw-priority=-1", settings.runtime_network, settings.gateway_container) in arguments
    compose_text: Final = (runtime.environment_dir(record.id) / "compose.yaml").read_text(encoding="utf-8")
    assert "./" not in yaml.safe_load(compose_text)["services"]["cli-proxy-api"]["volumes"][0]


@pytest.mark.asyncio
async def test_shared_runtime_network_keeps_legacy_fallback_and_cleans_legacy_network_on_remove(tmp_path: Path) -> None:
    settings: Final = _settings(tmp_path)
    legacy: Final = _record(status=EnvironmentStatus.READY)
    modern: Final = _record(status=EnvironmentStatus.READY)
    runner: Final = RecordingDockerRunner()
    runtime: Final = ComposeRuntime(settings, EnvironmentSecretDeriver("s" * 32), runner=runner)
    legacy_dir: Final = runtime.environment_dir(legacy.id)
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "compose.yaml").write_text(
        yaml.safe_dump({"name": f"account-pool-{legacy.id.hex}", "networks": {"environment": {"name": f"account-pool-{legacy.id.hex}"}}}),
        encoding="utf-8",
    )
    modern_dir: Final = runtime.environment_dir(modern.id)
    modern_dir.mkdir(parents=True)
    (modern_dir / "compose.yaml").write_text(render_compose(modern, settings), encoding="utf-8")

    await runtime.ensure_control_plane_connections(legacy.id)
    await runtime.remove_compose(legacy)

    calls: Final = tuple(arguments for arguments, _ in runner.calls)
    assert ("docker", "network", "connect", "--gw-priority=-1", f"account-pool-{legacy.id.hex}", settings.manager_container) in calls
    assert ("docker", "network", "rm", f"account-pool-{legacy.id.hex}") in calls
    assert ("docker", "network", "rm", settings.runtime_network) not in calls
    assert not any(call[:3] == ("docker", "network", "disconnect") and call[3] == settings.runtime_network for call in calls)

    runner.calls.clear()
    await runtime.ensure_control_plane_connections(modern.id)
    modern_calls: Final = tuple(arguments for arguments, _ in runner.calls)
    assert ("docker", "network", "connect", "--gw-priority=-1", f"account-pool-{modern.id.hex}", settings.manager_container) not in modern_calls


@pytest.mark.asyncio
async def test_ensure_runtime_network_reuses_existing_or_inherits_compose_labels(tmp_path: Path, caplog) -> None:
    settings: Final = _settings(tmp_path)
    seen_calls: list[tuple[str, ...]] = []

    async def missing_with_compose_label(arguments: tuple[str, ...], environment: dict[str, str]) -> CompletedDockerProcess:
        seen_calls.append(arguments)
        if arguments[:3] == ("docker", "network", "inspect"):
            return CompletedDockerProcess(returncode=1, stderr=b"Error: No such network")
        if arguments[:2] == ("docker", "inspect"):
            return CompletedDockerProcess(returncode=0, stdout=b"litellm-prod\n")
        return CompletedDockerProcess(returncode=0)

    runtime: Final = ComposeRuntime(settings, EnvironmentSecretDeriver("s" * 32), runner=missing_with_compose_label)
    await runtime.ensure_runtime_network_connected()
    assert (
        "docker",
        "network",
        "create",
        "--driver",
        "bridge",
        "--label",
        "com.docker.compose.project=litellm-prod",
        "--label",
        "com.docker.compose.network=account-pool-runtime",
        settings.runtime_network,
    ) in seen_calls

    seen_calls.clear()

    async def already_exists_runner(arguments: tuple[str, ...], environment: dict[str, str]) -> CompletedDockerProcess:
        seen_calls.append(arguments)
        return CompletedDockerProcess(returncode=0)

    existing_runtime: Final = ComposeRuntime(settings, EnvironmentSecretDeriver("s" * 32), runner=already_exists_runner)
    await existing_runtime._ensure_runtime_network()
    assert "lacks the expected Compose network label" in caplog.text
    assert not any(call[:3] == ("docker", "network", "create") for call in seen_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_fails", [False, True])
async def test_restore_control_plane_connections_recovers_shared_network_once_for_many_cards(shared_fails: bool) -> None:
    from account_pool.app import _restore_control_plane_connections

    records: Final = tuple(_record(status=EnvironmentStatus.READY) for _ in range(5))
    shared_calls = 0
    per_card_calls: list[UUID] = []
    shared_connected = False

    class FakeChannel:
        async def missing_control_plane_connections(self, environment_ids: tuple[UUID, ...]) -> tuple[UUID, ...]:
            return () if shared_connected else environment_ids

        async def ensure_runtime_network_connected(self) -> None:
            nonlocal shared_calls, shared_connected
            shared_calls += 1
            if shared_fails:
                raise OSError("fixture: shared network unavailable")
            shared_connected = True

        async def ensure_control_plane_connections(self, environment_id: UUID) -> None:
            await self.ensure_runtime_network_connected()
            await self.ensure_legacy_control_plane_connections(environment_id)

        async def ensure_legacy_control_plane_connections(self, environment_id: UUID) -> None:
            per_card_calls.append(environment_id)

    class FakeRegistry:
        def channel(self, kind: ChannelKind):
            return FakeChannel()

        def get(self, kind: ChannelKind):
            return kind

    await _restore_control_plane_connections(FakeRegistry(), records)
    assert shared_calls == 1
    assert set(per_card_calls) == ({r.id for r in records} if shared_fails else set())


@pytest.mark.asyncio
async def test_delete_environment_releases_card_lock_entry(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    service: Final = _service(record, FakeCLIProxy(), tmp_path)
    lock = await service._lock_for(record.id)
    assert await service._lock_for(record.id) is lock

    deleted: Final = await service.delete_environment(record.id)
    assert isinstance(deleted, Success)
    assert await service._lock_for(record.id) is lock
    del lock
    assert record.id not in service._locks


@pytest.mark.asyncio
async def test_remove_data_volume_treats_missing_volume_as_absent(tmp_path: Path) -> None:
    settings: Final = _settings(tmp_path)

    async def missing_volume_runner(arguments: tuple[str, ...], environment: dict[str, str]) -> CompletedDockerProcess:
        return CompletedDockerProcess(returncode=1, stderr=b"Error: no such volume account-pool-x-data")

    runtime: Final = ComposeRuntime(settings, EnvironmentSecretDeriver("s" * 32), runner=missing_volume_runner)
    record: Final = _record(status=EnvironmentStatus.READY)

    await runtime._remove_data_volume(record.id)


@pytest.mark.asyncio
async def test_disconnect_treats_missing_network_as_absent(tmp_path: Path) -> None:
    settings: Final = _settings(tmp_path)

    async def missing_network_runner(arguments: tuple[str, ...], environment: dict[str, str]) -> CompletedDockerProcess:
        return CompletedDockerProcess(
            returncode=1,
            stderr=b"Error response from daemon: network account-pool-x not found",
        )

    runtime: Final = ComposeRuntime(settings, EnvironmentSecretDeriver("s" * 32), runner=missing_network_runner)
    record: Final = _record(status=EnvironmentStatus.READY)

    await runtime._disconnect_control_plane(record.id, settings.manager_container)
    await runtime._disconnect_control_plane(record.id, settings.gateway_container)


@pytest.mark.asyncio
async def test_docker_command_timeout_kills_and_reaps_process() -> None:
    process: Final = await asyncio.create_subprocess_exec(
        "python",
        "-c",
        "import time; time.sleep(30)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    with pytest.raises(RuntimeError, match="timed out"):
        await _communicate_with_timeout(process, 0.01)

    assert process.returncode is not None


@pytest.mark.asyncio
async def test_unsafe_proxy_profile_url_is_rejected_before_cli_proxy_update(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=StaticProfiles("http://user:secret@proxy.example"),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name=record.name,
        concurrency_limit=record.concurrency_limit,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.PROFILE,
        proxy_profile_id="proxy-profile",
        enabled_models=record.enabled_models,
    )

    result: Final = await service.update_environment(record.id, request)

    assert isinstance(result, Failure)
    assert result.code is FailureCode.INVALID
    assert "secret" not in result.message
    assert cli.proxy_calls == []


def test_safe_error_redacts_urls_and_credentials() -> None:
    error: Final = RuntimeError(
        "request failed for https://user:password@example.com/oauth?code=oauth-code&state=oauth-state "
        "Bearer access-token"
    )

    safe: Final = _safe_error(error)

    assert "password" not in safe
    assert "oauth-code" not in safe
    assert "oauth-state" not in safe
    assert "access-token" not in safe
    assert "example.com/oauth" in safe


@pytest.mark.asyncio
async def test_credential_writer_transmits_payload_through_real_subprocess_stdin(tmp_path: Path) -> None:
    payload: Final = '{"accounts":{"default":{"authToken":"test-only-token"}}}'
    destination: Final = tmp_path / "credential.json"

    async def runner(arguments: tuple[str, ...], environment: dict[str, str]):
        assert payload not in " ".join(arguments)
        assert "--interactive" in arguments
        # 使用真实子进程接收凭据，覆盖假进程无法发现的 stdin 管道缺失。
        return await run_docker(
            (
                sys.executable,
                "-c",
                "import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
                str(destination),
                "--interactive",
            ),
            dict(os.environ),
        )

    runtime: Final = ComposeRuntime(_settings(tmp_path), EnvironmentSecretDeriver("s" * 32), runner=runner)
    await runtime.write_volume_files(uuid4(), image="unused", script="unused", stdin_content=payload)

    assert destination.read_text() == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("next_status", ("wait", "ok"))
async def test_authorization_poll_error_is_visible_redacted_and_recovers(tmp_path: Path, next_status: str) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    bootstrap: Final = _service(record, FakeCLIProxy(), tmp_path)
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    repository: Final = MemoryRepository(signed)
    cli: Final = FakeCLIProxy(
        authorization_error=RuntimeError(
            "credential save failed https://user:password@example.com/status?fingerprintHash=private-hash Bearer private-token"
        )
    )
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    failed: Final = await service._refresh_authorization(signed)
    assert failed == await repository.get(record.id)
    assert failed.status is EnvironmentStatus.AWAITING_AUTHORIZATION
    assert failed.oauth_state == state
    assert failed.oauth_state_consumed_at is None
    assert failed.last_error is not None
    assert "credential save failed" in failed.last_error
    assert all(secret not in failed.last_error for secret in ("password", "private-hash", "private-token"))
    repeated: Final = await service._refresh_authorization(failed)
    assert repeated.version == failed.version

    cli.authorization_error = None
    cli.authorization_status_value = next_status
    recovered: Final = await service._refresh_authorization(repeated)
    assert recovered.last_error is None
    assert recovered == await repository.get(record.id)
    expected: Final = EnvironmentStatus.READY if next_status == "ok" else EnvironmentStatus.AWAITING_AUTHORIZATION
    assert recovered.status is expected


@pytest.mark.asyncio
async def test_authorization_poll_error_does_not_overwrite_newer_state(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    bootstrap: Final = _service(record, FakeCLIProxy(), tmp_path)
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    replacement: Final = signed.model_copy(update={"version": signed.version + 1, "oauth_state": "newer-state"})
    repository: Final = MemoryRepository(replacement)
    cli: Final = FakeCLIProxy(authorization_error=RuntimeError("old authorization failed"))
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    assert await service._refresh_authorization(signed) == replacement
    assert await repository.get(record.id) == replacement


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ("poll", "callback"))
@pytest.mark.parametrize("failure", ("models", "health", "health_exception"))
async def test_authorization_waits_for_startup_and_recovers_in_background(
    tmp_path: Path,
    flow: str,
    failure: str,
) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    error: Final = RuntimeError("connecting https://user:password@example.com/?token=private-token")
    cli: Final = FakeCLIProxy(
        authorization_status="ok",
        read_error=error if failure == "models" else None,
        health_error=error if failure == "health_exception" else None,
        data_plane_healthy=failure != "health",
    )
    service: Final = _service(record, cli, tmp_path)
    state: Final = service._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    await service._repository.save(signed)

    if flow == "poll":
        first: Final = await service._refresh_authorization(signed)
        assert first.status is EnvironmentStatus.VALIDATING
    else:
        callback: Final = await service.submit_oauth_callback(OAuthCallback(state=state, code="test-code"))
        assert isinstance(callback, Failure)
        assert callback.code is FailureCode.CONFLICT
        assert "waiting for channel startup" in callback.message

    pending: Final = await service._repository.get(record.id)
    assert pending is not None
    assert pending.status is EnvironmentStatus.VALIDATING
    assert pending.oauth_state_consumed_at is not None
    assert pending.oauth_provider_state is None
    assert pending.last_error is not None
    assert "retrying" in pending.last_error
    assert "private-token" not in pending.last_error
    assert "password" not in pending.last_error
    assert not service._gateway_environment(pending).routable
    assert cli.model_calls == []

    again: Final = await service._refresh_if_needed(pending)
    assert again == await service._repository.get(record.id)
    assert again.status is EnvironmentStatus.VALIDATING
    assert again.oauth_state_consumed_at == pending.oauth_state_consumed_at

    cli.read_error = None
    cli.health_error = None
    cli.data_plane_healthy = True
    # 用新服务实例模拟 Manager 重启，并由实际后台循环推进，不依赖页面刷新。
    runtime: Final = FakeRuntime()
    restarted: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=service._repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    stopped: Final = asyncio.Event()
    task: Final = asyncio.create_task(
        _reconcile_pending_configurations_until_cancelled(restarted, stopped, retry_seconds=0.01)
    )
    try:
        await asyncio.wait_for(cli.configuration_completed.wait(), timeout=2)
    finally:
        stopped.set()
        await task
    recovered: Final = await service._repository.get(record.id)
    assert recovered is not None
    assert recovered.status is EnvironmentStatus.READY
    assert recovered.last_error is None
    assert recovered.auth_file_name is not None
    assert recovered.enabled_models == ("gpt-5",)
    assert restarted._gateway_environment(recovered).routable
    assert cli.authorization_status_calls == (1 if flow == "poll" else 0)
    assert len(cli.submit_calls) == (1 if flow == "callback" else 0)


@pytest.mark.asyncio
async def test_authorization_startup_timeout_is_bounded_and_returns_durable_error(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.VALIDATING, auth_file_name=None).model_copy(
        update={
            "oauth_state_consumed_at": utc_now() - timedelta(minutes=3),
            "updated_at": utc_now(),
        }
    )
    cli: Final = FakeCLIProxy(data_plane_healthy=False)
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service._refresh_if_needed(record)

    assert result == await service._repository.get(record.id)
    assert result.status is EnvironmentStatus.ERROR
    assert result.last_error is not None and "timed out" in result.last_error
    assert not service._gateway_environment(result).routable
    await service.reconcile_pending_authorizations()
    assert cli.health_calls == 0


@pytest.mark.asyncio
async def test_startup_deadline_cancels_a_stuck_model_check(tmp_path: Path) -> None:
    cancelled: Final = asyncio.Event()

    class StuckCLI(FakeCLIProxy):
        async def read_account(
            self,
            record: EnvironmentRecord,
            *,
            refresh_quota: bool = False,
        ) -> EnvironmentRecord:
            _ = refresh_quota
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return record

    record: Final = _record(status=EnvironmentStatus.VALIDATING, auth_file_name=None).model_copy(
        update={
            "oauth_state_consumed_at": utc_now() - timedelta(seconds=119.8),
        }
    )
    service: Final = _service(record, StuckCLI(), tmp_path)

    result: Final = await asyncio.wait_for(service._refresh_if_needed(record), timeout=2)

    assert cancelled.is_set()
    assert result.status is EnvironmentStatus.ERROR
    assert result.last_error is not None and "timed out" in result.last_error
    assert not service._gateway_environment(result).routable


@pytest.mark.asyncio
async def test_startup_failure_cannot_overwrite_a_newer_authorization(tmp_path: Path) -> None:
    stale: Final = _record(status=EnvironmentStatus.VALIDATING, auth_file_name=None).model_copy(
        update={
            "oauth_state_consumed_at": utc_now(),
        }
    )
    newer: Final = stale.model_copy(
        update={
            "version": stale.version + 1,
            "status": EnvironmentStatus.AWAITING_AUTHORIZATION,
            "oauth_state": "new-authorization-state",
            "oauth_state_consumed_at": None,
        }
    )
    service: Final = _service(newer, FakeCLIProxy(data_plane_healthy=False), tmp_path)

    from account_pool.service import _AuthorizationConflict

    with pytest.raises(_AuthorizationConflict):
        await service._complete_authorization(stale)
    assert await service._repository.get(stale.id) == newer


@pytest.mark.asyncio
async def test_unknown_authorization_status_does_not_complete_oauth(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    cli: Final = FakeCLIProxy(authorization_status="unexpected")
    service: Final = _service(record, cli, tmp_path)
    state: Final = service._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})

    result: Final = await service._refresh_authorization(signed)

    assert result.status == EnvironmentStatus.AWAITING_AUTHORIZATION
    assert cli.read_calls == 0


@pytest.mark.asyncio
async def test_refresh_authorization_resumes_after_state_consumed_before_validation(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    repository: Final = MemoryRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy(authorization_status="ok")
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = service._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    await repository.save(signed)
    consumed: Final = await repository.consume_oauth_state(state, utc_now())

    assert consumed is not None
    resumed: Final = await service._refresh_authorization(consumed)
    durable: Final = await repository.get(record.id)

    assert resumed.status is EnvironmentStatus.READY
    assert durable is not None
    assert durable.status is EnvironmentStatus.READY


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", (False, True))
async def test_refresh_authorization_does_not_overwrite_newer_state(
    tmp_path: Path,
    expired: bool,
) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    bootstrap: Final = _service(record, FakeCLIProxy(), tmp_path)
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(
        update={
            "oauth_state": state,
            "oauth_state_signature": state.rpartition(".")[2],
            "oauth_expires_at": utc_now() - timedelta(minutes=1) if expired else record.oauth_expires_at,
        }
    )
    replacement: Final = signed.model_copy(
        update={
            "version": signed.version + 1,
            "status": EnvironmentStatus.READY,
            "desired_state": EnvironmentStatus.READY,
            "auth_file_name": "codex.json",
            "oauth_state": None,
            "oauth_expires_at": None,
            "oauth_state_consumed_at": None,
            "oauth_state_signature": None,
            "oauth_provider_state": None,
            "oauth_authorization_url": None,
        }
    )
    repository: Final = AuthorizationFailureRaceRepository(signed, replacement)
    cli: Final = FakeCLIProxy(
        authorization_status="error:https://user:password@example.com/oauth?code=secret-code&state=secret-state"
    )
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service._refresh_authorization(signed)
    durable: Final = await repository.get(record.id)

    assert result == replacement
    assert durable == replacement


@pytest.mark.asyncio
async def test_refresh_authorization_redacts_upstream_error(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    bootstrap: Final = _service(record, FakeCLIProxy(), tmp_path)
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    repository: Final = MemoryRepository(signed)
    cli: Final = FakeCLIProxy(
        authorization_status="error:https://user:password@example.com/oauth?code=secret-code&state=secret-state Bearer secret-token"
    )
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service._refresh_authorization(signed)
    durable: Final = await repository.get(record.id)

    assert result.status is EnvironmentStatus.ERROR
    assert durable is not None
    assert durable.last_error is not None
    assert "password" not in durable.last_error
    assert "secret-code" not in durable.last_error
    assert "secret-state" not in durable.last_error
    assert "secret-token" not in durable.last_error


@pytest.mark.asyncio
async def test_refresh_authorization_rejects_invalid_persisted_state_signature(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    bootstrap: Final = _service(record, FakeCLIProxy(), tmp_path)
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": "invalid-signature"})
    repository: Final = MemoryRepository(signed)
    cli: Final = FakeCLIProxy(authorization_status="ok")
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    refreshed: Final = await service._refresh_authorization(signed)
    durable: Final = await repository.get(record.id)

    assert refreshed.status is EnvironmentStatus.ERROR
    assert durable is not None
    assert durable.status is EnvironmentStatus.ERROR
    assert durable.oauth_state is None
    assert cli.read_calls == 0


@pytest.mark.asyncio
async def test_refresh_authorization_rejects_missing_signature_after_atomic_consumption(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    bootstrap: Final = _service(record, FakeCLIProxy(), tmp_path)
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    repository: Final = MissingConsumedSignatureRepository(signed)
    cli: Final = FakeCLIProxy(authorization_status="ok")
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    refreshed: Final = await service._refresh_authorization(signed)
    durable: Final = await repository.get(record.id)

    assert refreshed.status is EnvironmentStatus.ERROR
    assert durable is not None
    assert durable.status is EnvironmentStatus.ERROR
    assert durable.oauth_state is None
    assert cli.read_calls == 0


@pytest.mark.asyncio
async def test_oauth_callback_error_marks_authorization_failed_without_forwarding(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    bootstrap: Final = _service(record, FakeCLIProxy(), tmp_path)
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    repository: Final = MemoryRepository(signed)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.submit_oauth_callback(
        OAuthCallback(
            state=state,
            error="access_denied",
            error_description="https://user:password@example.com/oauth?error=secret-error",
        )
    )
    durable: Final = await repository.get(record.id)

    assert isinstance(result, Failure)
    assert result.code is FailureCode.CONFLICT
    assert cli.submit_calls == []
    assert cli.read_calls == 0
    assert durable is not None
    assert durable.status is EnvironmentStatus.ERROR
    assert durable.oauth_state is None
    assert durable.oauth_expires_at is None
    assert durable.last_error is not None
    assert "secret-error" not in durable.last_error
    assert "password" not in durable.last_error


@pytest.mark.asyncio
async def test_read_account_preserves_empty_model_selection_and_clears_stale_error() -> None:
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "available_models": ("gpt-5",),
            "enabled_models": (),
            "last_error": "stale error",
        }
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/management/auth-files":
            return httpx.Response(
                200,
                json={"files": [{"name": "codex.json", "provider": "codex"}]},
                request=request,
            )
        if request.url.path == "/v0/management/auth-files/models":
            return httpx.Response(
                200,
                json={"models": [{"id": "gpt-5"}, {"id": "gpt-4.1"}]},
                request=request,
            )
        return httpx.Response(404, request=request)

    client: Final = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    proxy: Final = HttpCLIProxyClient(EnvironmentSecretDeriver("s" * 32), client=client)
    try:
        observed: Final = await proxy.read_account(record)
    finally:
        await client.aclose()

    assert observed.available_models == ("gpt-5", "gpt-4.1")
    assert observed.enabled_models == ()
    assert observed.last_error is None


@pytest.mark.asyncio
async def test_configuration_update_before_authorization_applies_proxy_and_keeps_awaiting(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Updated",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=(),
    )

    result: Final = await service.update_environment(record.id, request)

    assert isinstance(result, Success)
    assert result.value.status == EnvironmentStatus.AWAITING_AUTHORIZATION
    assert result.value.name == "Updated"
    assert result.value.concurrency_limit == 3
    # 真实 CLIProxyAPI 渠道在无凭据时跳过凭据启停调用；Fake 不模拟该跳过，仅断言更新成功且状态不变。


@pytest.mark.asyncio
async def test_configuration_update_cannot_change_proxy_during_authorization(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None).model_copy(
        update={"proxy_mode": ProxyMode.PROFILE, "proxy_profile_id": "selected-proxy"}
    )
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name=record.name,
        concurrency_limit=record.concurrency_limit,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        proxy_profile_id=None,
        enabled_models=record.enabled_models,
    )

    result: Final = await service.update_environment(record.id, request)

    assert isinstance(result, Failure)
    assert result.code is FailureCode.CONFLICT
    assert cli.proxy_calls == []


@pytest.mark.asyncio
async def test_elapsed_cooldown_requires_data_plane_health_before_refresh(tmp_path: Path) -> None:
    record: Final = _record(
        status=EnvironmentStatus.COOLING_DOWN,
        cooldown_until=utc_now() - timedelta(minutes=1),
    )
    cli: Final = FakeCLIProxy(data_plane_healthy=False)
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service._refresh_if_needed(record)

    assert result.status == EnvironmentStatus.COOLING_DOWN
    assert cli.read_calls == 0


async def test_elapsed_automatic_cooldown_requires_health_before_quota_refresh(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN).model_copy(update={"automatic_cooldown": True})
    cli: Final = FakeCLIProxy(data_plane_healthy=False)
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service._refresh_if_needed(record)

    assert result.status is EnvironmentStatus.COOLING_DOWN
    assert cli.health_calls == 1
    assert cli.read_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("healthy", [True, False])
async def test_quota_refresh_rechecks_cooling_card_before_recovery(tmp_path: Path, healthy: bool) -> None:
    record: Final = _record(
        status=EnvironmentStatus.COOLING_DOWN,
        cooldown_until=utc_now() + timedelta(hours=1),
    ).model_copy(update={"automatic_cooldown": True})
    cli: Final = FakeCLIProxy(data_plane_healthy=healthy)
    cli.read_result = record.model_copy(update={
        "status": EnvironmentStatus.READY, "automatic_cooldown": False, "cooldown_until": None,
    })
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service._refresh_if_needed(record, refresh_quota=True)

    assert result.status is (EnvironmentStatus.READY if healthy else EnvironmentStatus.COOLING_DOWN)
    assert result.automatic_cooldown is not healthy
    assert cli.refresh_quota_calls == [True]
    assert cli.health_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,manual,refreshes", [(True, False, 1), (False, False, 0), (True, True, 0)])
async def test_scheduled_quota_refresh_includes_automatic_cooling_cards(
    tmp_path: Path, enabled: bool, manual: bool, refreshes: int,
) -> None:
    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN).model_copy(update={
        "enabled": enabled, "manual_cooldown": manual, "automatic_cooldown": True,
    })
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)

    assert await service.refresh_ready_quotas() == ()
    assert cli.refresh_quota_calls == [True] * refreshes


@pytest.mark.asyncio
async def test_configuration_update_keeps_active_cooldown(tmp_path: Path) -> None:
    record: Final = _record(
        status=EnvironmentStatus.COOLING_DOWN,
        cooldown_until=utc_now() + timedelta(minutes=5),
    )
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Updated",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )

    result: Final = await service.update_environment(record.id, request)

    assert not isinstance(result, Failure)
    assert result.value.status == EnvironmentStatus.COOLING_DOWN
    assert result.value.cooldown_until is not None
    assert cli.status_calls == [False]


@pytest.mark.asyncio
async def test_configuration_update_recovers_after_healthy_cooldown(tmp_path: Path) -> None:
    record: Final = _record(
        status=EnvironmentStatus.COOLING_DOWN,
        cooldown_until=utc_now() - timedelta(minutes=1),
    )
    cli: Final = FakeCLIProxy(data_plane_healthy=True)
    service: Final = _service(record, cli, tmp_path)
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Recovered",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )

    result: Final = await service.update_environment(record.id, request)

    assert not isinstance(result, Failure)
    assert result.value.status == EnvironmentStatus.READY
    assert result.value.cooldown_until is None
    assert cli.status_calls == [True]
    assert cli.health_calls == 1


@pytest.mark.asyncio
async def test_configuration_update_keeps_cooldown_when_recovery_health_check_fails(tmp_path: Path) -> None:
    cooldown_until: Final = utc_now() - timedelta(minutes=1)
    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN, cooldown_until=cooldown_until)
    cli: Final = FakeCLIProxy(data_plane_healthy=False)
    service: Final = _service(record, cli, tmp_path)
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Still cooling",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )

    result: Final = await service.update_environment(record.id, request)

    assert not isinstance(result, Failure)
    assert result.value.status == EnvironmentStatus.COOLING_DOWN
    assert result.value.cooldown_until == cooldown_until
    assert cli.status_calls == [False]
    assert cli.health_calls == 1


@pytest.mark.asyncio
async def test_disabling_and_reenabling_does_not_bypass_active_cooldown(tmp_path: Path) -> None:
    cooldown_until: Final = utc_now() + timedelta(minutes=5)
    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN, cooldown_until=cooldown_until)
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)
    disabled_request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Disabled",
        concurrency_limit=3,
        enabled=False,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )
    disabled_result: Final = await service.update_environment(record.id, disabled_request)
    assert not isinstance(disabled_result, Failure)
    enabled_request: Final = disabled_request.model_copy(
        update={"version": disabled_result.value.version, "name": "Re-enabled", "enabled": True}
    )

    enabled_result: Final = await service.update_environment(record.id, enabled_request)

    assert not isinstance(enabled_result, Failure)
    assert disabled_result.value.status == EnvironmentStatus.DISABLED
    assert disabled_result.value.cooldown_until == cooldown_until
    assert enabled_result.value.status == EnvironmentStatus.COOLING_DOWN
    assert enabled_result.value.cooldown_until == cooldown_until
    assert cli.status_calls == [False, False]
    assert cli.health_calls == 0


@pytest.mark.asyncio
async def test_manual_cooldown_blocks_automatic_recovery_until_disabled(tmp_path: Path) -> None:
    cooldown_until: Final = utc_now() - timedelta(minutes=1)
    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN, cooldown_until=cooldown_until)
    cli: Final = FakeCLIProxy(data_plane_healthy=True)
    service: Final = _service(record, cli, tmp_path)
    manual_request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Manual pause",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=True,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )
    manual_result: Final = await service.update_environment(record.id, manual_request)
    assert not isinstance(manual_result, Failure)
    resume_request: Final = manual_request.model_copy(
        update={"version": manual_result.value.version, "manual_cooldown": False}
    )
    resumed_result: Final = await service.update_environment(record.id, resume_request)

    assert not isinstance(resumed_result, Failure)
    assert manual_result.value.status == EnvironmentStatus.COOLING_DOWN
    assert manual_result.value.cooldown_until == cooldown_until
    assert resumed_result.value.status == EnvironmentStatus.READY
    assert resumed_result.value.cooldown_until is None
    assert cli.status_calls == [False, True]
    assert cli.health_calls == 1


@pytest.mark.asyncio
async def test_releasing_manual_cooldown_reenables_the_disabled_credential(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy(data_plane_healthy=True)
    service: Final = _service(record, cli, tmp_path)
    manual_request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Manual pause",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=True,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )
    manual_result: Final = await service.update_environment(record.id, manual_request)
    assert not isinstance(manual_result, Failure)
    resume_request: Final = manual_request.model_copy(
        update={"version": manual_result.value.version, "manual_cooldown": False}
    )
    resumed_result: Final = await service.update_environment(record.id, resume_request)

    assert not isinstance(resumed_result, Failure)
    assert resumed_result.value.status == EnvironmentStatus.READY
    assert cli.status_calls == [False, True]
    assert cli.health_calls == 0


@pytest.mark.asyncio
async def test_repository_rejects_second_save_from_same_version() -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(record)
    first: Final = record.model_copy(update={"version": 1, "name": "First update"})
    second: Final = record.model_copy(update={"version": 1, "name": "Second update"})

    first_saved: Final = await repository.save_if_version(first, expected_version=0)
    second_saved: Final = await repository.save_if_version(second, expected_version=0)

    assert first_saved == first
    assert second_saved is None
    assert await repository.get(record.id) == first


@pytest.mark.asyncio
async def test_consuming_oauth_state_advances_version_against_stale_snapshot() -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    repository: Final = MemoryRepository(record)
    consumed_at: Final = utc_now()

    consumed: Final = await repository.consume_oauth_state(record.oauth_state, consumed_at)
    assert consumed is not None
    stale: Final = record.model_copy(update={"oauth_state_consumed_at": None})

    stale_saved: Final = await repository.save_if_version(stale, record.version)
    current: Final = await repository.get(record.id)

    assert consumed.version == record.version + 1
    assert stale_saved is None
    assert current is not None
    assert current.oauth_state_consumed_at == consumed_at


@pytest.mark.asyncio
async def test_late_oauth_callback_after_polling_completion_cannot_change_ready_state(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    bootstrap: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = bootstrap._callback_state(record)
    awaiting: Final = record.model_copy(
        update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]}
    )
    repository: Final = MemoryRepository(awaiting)
    cli: Final = FakeCLIProxy(authorization_status="ok")
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    polled: Final = await service._refresh_authorization(awaiting)
    late_callback: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))
    durable: Final = await repository.get(record.id)

    assert polled.status is EnvironmentStatus.READY
    assert isinstance(late_callback, Failure)
    assert late_callback.code is FailureCode.CONFLICT
    assert durable is not None
    assert durable.status is EnvironmentStatus.READY
    assert cli.submit_calls == []


@pytest.mark.asyncio
async def test_configuration_update_conflict_has_no_cli_proxy_side_effects(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = RejectingVersionRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Updated",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )
    stale: Final = record.model_copy(update={"name": "Concurrent update"})
    await repository.save(stale)

    result: Final = await service.update_environment(record.id, request)

    assert isinstance(result, Failure)
    assert result.code == FailureCode.CONFLICT
    assert (await repository.get(record.id)).name == "Concurrent update"
    assert cli.status_calls == []
    assert cli.proxy_calls == []
    assert cli.model_calls == []


@pytest.mark.asyncio
async def test_oauth_callback_consumes_signed_state_once_and_validates_immediately(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = service._callback_state(record)
    signed_record: Final = record.model_copy(
        update={
            "oauth_state": state,
            "oauth_state_signature": state.rpartition(".")[2],
        }
    )
    await repository.save(signed_record)

    first: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))
    second: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))

    assert not isinstance(first, Failure)
    assert first.value.status == EnvironmentStatus.READY
    assert isinstance(second, Failure)
    assert second.code == FailureCode.CONFLICT
    assert cli.read_calls == 1
    assert (await repository.get(record.id)).oauth_state_consumed_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reject_ready_save", "reject_configuration_claim", "expected_ready_attempts", "expected_claim_attempts"),
    ((False, True, 0, 1),),
)
async def test_oauth_callback_fails_when_ready_or_configuration_claim_conflicts(
    tmp_path: Path,
    reject_ready_save: bool,
    reject_configuration_claim: bool,
    expected_ready_attempts: int,
    expected_claim_attempts: int,
) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    bootstrap: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    repository: Final = AuthorizationConflictRepository(
        signed,
        reject_ready_save=reject_ready_save,
        reject_configuration_claim=reject_configuration_claim,
    )
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))

    assert isinstance(result, Failure)
    assert result.code == FailureCode.CONFLICT
    assert cli.submit_calls != []
    assert cli.proxy_calls == []
    assert repository.ready_save_attempts == expected_ready_attempts
    assert repository.configuration_claim_attempts == expected_claim_attempts


@pytest.mark.asyncio
async def test_oauth_callback_preserves_configuration_failure(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    bootstrap: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    repository: Final = MemoryRepository(signed)
    cli: Final = FakeCLIProxy()
    cli.fail_proxy_once = True
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))

    assert isinstance(result, Failure)
    assert result.code == FailureCode.UPSTREAM
    persisted: Final = await repository.get(record.id)
    assert persisted is not None
    assert persisted.status is EnvironmentStatus.ERROR
    assert persisted.configuration_pending is True
    assert cli.proxy_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_configuration_claim", (False, True))
async def test_refresh_authorization_handles_reconciliation_conflicts(
    tmp_path: Path,
    reject_configuration_claim: bool,
) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    state: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )._callback_state(record)
    awaiting: Final = record.model_copy(
        update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]}
    )
    repository: Final = AuthorizationConflictRepository(
        awaiting,
        reject_ready_save=not reject_configuration_claim,
        reject_configuration_claim=reject_configuration_claim,
    )
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy(authorization_status="ok")
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    refreshed: Final = await service._refresh_authorization(awaiting)

    assert refreshed.status is (EnvironmentStatus.VALIDATING if reject_configuration_claim else EnvironmentStatus.READY)
    persisted: Final = await repository.get(record.id)
    assert persisted is not None
    assert persisted.status is (EnvironmentStatus.VALIDATING if reject_configuration_claim else EnvironmentStatus.READY)
    assert persisted.configuration_pending is not reject_configuration_claim


@pytest.mark.asyncio
@pytest.mark.parametrize("observed_status", (EnvironmentStatus.DISABLED, EnvironmentStatus.COOLING_DOWN))
async def test_oauth_callback_persists_legal_non_ready_authorization_state(
    tmp_path: Path,
    observed_status: EnvironmentStatus,
) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None).model_copy(
        update={
            "enabled": observed_status is not EnvironmentStatus.DISABLED,
            "manual_cooldown": observed_status is EnvironmentStatus.COOLING_DOWN,
        }
    )
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    bootstrap: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = bootstrap._callback_state(record)
    awaiting: Final = record.model_copy(
        update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]}
    )
    repository: Final = MemoryRepository(awaiting)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy(observed_status=observed_status)
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))

    assert not isinstance(result, Failure)
    assert result.value.status is observed_status
    persisted: Final = await repository.get(record.id)
    assert persisted is not None
    assert persisted.status is observed_status
    assert persisted.configuration_pending is False


@pytest.mark.asyncio
async def test_refresh_authorization_recovers_configuration_claim_conflict_before_routing(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    bootstrap: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = bootstrap._callback_state(record)
    awaiting: Final = record.model_copy(
        update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]}
    )
    repository: Final = AuthorizationRecoveryRepository(awaiting)
    cli: Final = FakeCLIProxy(authorization_status="ok")
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    refreshed: Final = await service._refresh_authorization(awaiting)
    conflicted: Final = await repository.get(record.id)
    assert conflicted is not None
    before_recovery: Final = service._gateway_environment(conflicted)
    recovered: Final = await service.get_environment(record.id)
    second_gateway: Final = await service.list_gateway_environments()

    assert refreshed.status is EnvironmentStatus.VALIDATING
    assert before_recovery.routable is False
    assert not isinstance(recovered, Failure)
    assert recovered.value.status is EnvironmentStatus.READY
    assert recovered.value.configuration_pending is False
    assert recovered.value.observed_configuration_version == recovered.value.desired_configuration_version
    assert second_gateway[0].routable is True
    assert cli.proxy_calls == [""]


@pytest.mark.asyncio
async def test_refresh_authorization_reloads_durable_record_after_final_configuration_save_conflict(
    tmp_path: Path,
) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    bootstrap: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = bootstrap._callback_state(record)
    awaiting: Final = record.model_copy(
        update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]}
    )
    repository: Final = FinalConfigurationSaveConflictRepository(awaiting)
    cli: Final = FakeCLIProxy(authorization_status="ok")
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    refreshed: Final = await service._refresh_authorization(awaiting)
    durable: Final = await repository.get(record.id)
    gateway: Final = await service.list_gateway_environments()

    assert durable is not None
    assert refreshed == durable
    assert durable.configuration_pending is True
    assert service._gateway_environment(durable).routable is False
    assert gateway[0].routable is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("observed_status", "enabled", "manual_cooldown"),
    (
        (EnvironmentStatus.DISABLED, False, False),
        (EnvironmentStatus.COOLING_DOWN, True, True),
        (EnvironmentStatus.COOLING_DOWN, True, False),
    ),
)
async def test_non_ready_reauthorization_clears_stale_configuration_work(
    tmp_path: Path,
    observed_status: EnvironmentStatus,
    enabled: bool,
    manual_cooldown: bool,
) -> None:
    record: Final = _record(status=EnvironmentStatus.ERROR).model_copy(
        update={
            "enabled": enabled,
            "manual_cooldown": manual_cooldown,
            "configuration_pending": True,
            "desired_configuration_version": 2,
            "observed_configuration_version": 1,
        }
    )
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    bootstrap: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    authorization: Final = await bootstrap.authorize_environment(record.id)
    assert not isinstance(authorization, Failure)
    state: Final = (await bootstrap._repository.get(record.id)).oauth_state
    assert state is not None
    cli: Final = FakeCLIProxy(observed_status=observed_status)
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=bootstrap._repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))
    fetched: Final = await service.get_environment(record.id)
    gateway: Final = await service.list_gateway_environments()
    persisted: Final = await bootstrap._repository.get(record.id)

    assert not isinstance(result, Failure)
    assert not isinstance(fetched, Failure)
    assert persisted is not None
    assert persisted.status is observed_status
    assert persisted.configuration_pending is False
    assert persisted.desired_configuration_version == persisted.observed_configuration_version
    assert cli.proxy_calls == []
    assert cli.model_calls == []
    assert cli.status_calls == []
    assert cli.concurrency_calls == []
    assert gateway[0].routable is False


@pytest.mark.asyncio
async def test_oauth_callback_rejects_missing_signature_after_atomic_consumption(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    bootstrap: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MissingConsumedSignatureRepository(signed),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))

    assert isinstance(result, Failure)
    assert result.code == FailureCode.CONFLICT
    assert cli.submit_calls == []


@pytest.mark.asyncio
async def test_oauth_callback_rejects_expired_mismatched_and_unknown_states_without_forwarding(tmp_path: Path) -> None:
    expired_record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    expired_repository: Final = MemoryRepository(expired_record)
    expired_cli: Final = FakeCLIProxy()
    expired_runtime: Final = FakeRuntime()
    expired_service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=expired_repository,
        runtime=expired_runtime,
        cli_proxy=expired_cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(expired_runtime, expired_cli),
    )
    expired_state: Final = expired_service._callback_state(expired_record)
    signed_expired_record: Final = expired_record.model_copy(
        update={
            "oauth_state": expired_state,
            "oauth_state_signature": expired_state.rpartition(".")[2],
            "oauth_expires_at": utc_now() - timedelta(minutes=1),
        }
    )
    await expired_repository.save(signed_expired_record)

    mismatched_record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    mismatched_repository: Final = MemoryRepository(mismatched_record)
    mismatched_cli: Final = FakeCLIProxy()
    mismatched_runtime: Final = FakeRuntime()
    mismatched_service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=mismatched_repository,
        runtime=mismatched_runtime,
        cli_proxy=mismatched_cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(mismatched_runtime, mismatched_cli),
    )
    mismatched_state: Final = mismatched_service._callback_state(mismatched_record)
    signed_mismatched_record: Final = mismatched_record.model_copy(
        update={
            "oauth_state": mismatched_state,
            "oauth_state_signature": mismatched_state.rpartition(".")[2],
        }
    )
    await mismatched_repository.save(signed_mismatched_record)

    expired: Final = await expired_service.submit_oauth_callback(OAuthCallback(code="code", state=expired_state))
    mismatched: Final = await mismatched_service.submit_oauth_callback(
        OAuthCallback(code="code", state=mismatched_state),
        uuid4(),
    )
    unknown: Final = await mismatched_service.submit_oauth_callback(
        OAuthCallback(code="code", state="unknown-state-1234")
    )

    assert isinstance(expired, Failure)
    assert expired.code == FailureCode.CONFLICT
    assert isinstance(mismatched, Failure)
    assert mismatched.code == FailureCode.CONFLICT
    assert isinstance(unknown, Failure)
    assert unknown.code == FailureCode.NOT_FOUND
    assert expired_cli.read_calls == 0
    assert expired_cli.submit_calls == []
    assert mismatched_cli.read_calls == 0
    assert mismatched_cli.submit_calls == []


@pytest.mark.asyncio
async def test_oauth_callback_rejects_signature_mismatch_without_forwarding(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    tampered_state: Final = "tampered-state-1234.invalid-signature"
    await repository.save(
        record.model_copy(
            update={
                "oauth_state": tampered_state,
                "oauth_state_signature": "invalid-signature",
            }
        )
    )

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=tampered_state))

    assert isinstance(result, Failure)
    assert result.code == FailureCode.CONFLICT
    assert cli.read_calls == 0
    assert cli.submit_calls == []


@pytest.mark.asyncio
async def test_oauth_callback_does_not_forward_signature_mismatch_during_atomic_consume(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    repository: Final = MemoryRepository(record, validate_state_before_consume=False)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    tampered_state: Final = "tampered-state-1234.invalid-signature"
    await repository.save(
        record.model_copy(
            update={
                "oauth_state": tampered_state,
                "oauth_state_signature": "invalid-signature",
            }
        )
    )

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=tampered_state))

    assert isinstance(result, Failure)
    assert result.code == FailureCode.CONFLICT
    assert cli.submit_calls == []


@pytest.mark.asyncio
async def test_oauth_callback_immediately_reconciles_ready_environment(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=StaticProfiles("http://proxy.example:8080"),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    created: Final = await service.create_environment(
        CreateEnvironmentRequest(name="Test environment", proxy_profile_id="callback-proxy")
    )

    assert not isinstance(created, Failure)
    state: Final = (await repository.list())[-1].oauth_state
    assert state is not None

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))

    assert not isinstance(result, Failure)
    assert result.value.status == EnvironmentStatus.READY
    assert cli.proxy_calls == ["http://proxy.example:8080"] * 2
    assert cli.model_calls == [(), ("gpt-5",)]
    assert cli.status_calls == [True, True]
    assert cli.concurrency_calls == [1, 1]


@pytest.mark.asyncio
async def test_create_environment_requires_proxy_before_starting_oauth(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.create_environment(CreateEnvironmentRequest(name="Unproxied environment"))

    assert isinstance(result, Failure)
    assert result.code is FailureCode.INVALID
    assert runtime.provisioned == []
    assert cli.events == []
    assert await repository.list() == (record,)


@pytest.mark.asyncio
async def test_create_environment_applies_selected_proxy_before_oauth(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()

    class StaticSettings:
        async def get(self):
            return SimpleNamespace(values=AccountPoolSettings(default_proxy_profile_id="proxy-profile"))

    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=StaticProfiles("http://proxy.example:8080"),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
        global_settings=StaticSettings(),
    )

    result: Final = await service.create_environment(CreateEnvironmentRequest(name="Proxied environment"))

    assert not isinstance(result, Failure)
    assert cli.events[:2] == ["proxy:http://proxy.example:8080", "oauth"]


@pytest.mark.asyncio
async def test_create_environment_uses_requested_proxy_profile_before_oauth(tmp_path: Path) -> None:
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    profiles: Final = SimpleNamespace(get_url=AsyncMock(return_value="http://selected.example:8080"))
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(_record(status=EnvironmentStatus.READY)),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=profiles,
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.create_environment(
        CreateEnvironmentRequest(name="Selected proxy", proxy_profile_id="selected-proxy")
    )

    assert not isinstance(result, Failure)
    profiles.get_url.assert_awaited_once_with("selected-proxy")
    assert cli.events[:2] == ["proxy:http://selected.example:8080", "oauth"]


@pytest.mark.asyncio
async def test_create_environment_rejects_unavailable_selected_proxy_before_oauth(tmp_path: Path) -> None:
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    profiles: Final = SimpleNamespace(get_url=AsyncMock(return_value=None))
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(_record(status=EnvironmentStatus.READY)),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=profiles,
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.create_environment(
        CreateEnvironmentRequest(name="Missing proxy", proxy_profile_id="missing-proxy")
    )

    assert isinstance(result, Failure)
    assert result.code == FailureCode.INVALID
    assert runtime.provisioned == []
    assert cli.events == []


@pytest.mark.asyncio
async def test_reauthorization_waits_for_inflight_oauth_callback(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    bootstrap: Final = _service(record, FakeCLIProxy(), tmp_path)
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    repository: Final = MemoryRepository(signed)
    cli: Final = BlockingCallbackCLI()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    callback_task: Final = asyncio.create_task(service.submit_oauth_callback(OAuthCallback(code="code", state=state)))
    await cli.callback_started.wait()
    reauthorize_task: Final = asyncio.create_task(service.authorize_environment(record.id))
    await asyncio.sleep(0)

    assert not reauthorize_task.done()

    cli.release_callback.set()
    callback_result: Final
    reauthorize_result: Final
    callback_result, reauthorize_result = await asyncio.gather(callback_task, reauthorize_task)

    assert not isinstance(callback_result, Failure)
    assert not isinstance(reauthorize_result, Failure)
    assert reauthorize_result.value.environment.status is EnvironmentStatus.AWAITING_AUTHORIZATION
    assert reauthorize_result.value.flow.value == "browser_oauth"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", (EnvironmentStatus.ERROR, EnvironmentStatus.AWAITING_AUTHORIZATION))
async def test_authorize_environment_refreshes_recoverable_environment_without_provisioning(
    tmp_path: Path,
    status: EnvironmentStatus,
) -> None:
    record: Final = _record(status=status, auth_file_name=None)
    repository: Final = MemoryRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.authorize_environment(record.id)

    assert not isinstance(result, Failure)
    assert result.value.environment.status == EnvironmentStatus.AWAITING_AUTHORIZATION
    assert result.value.environment.last_error is None
    assert result.value.flow.value == "browser_oauth"
    assert str(result.value.authorization_url).startswith("https://example.com/oauth?state=")
    assert "state-for-test-1234" not in str(result.value.authorization_url)
    assert runtime.provisioned == []


@pytest.mark.asyncio
async def test_reauthorize_allows_recovery_when_verified_models_are_not_enabled(tmp_path: Path) -> None:
    fallback: Final = AccessTokenFallbackStatus(
        enabled=True,
        active=True,
        reason="temporary_access",
        expires_at=utc_now() + timedelta(minutes=5),
        verified_models=("gpt-5",),
        failure_source="refresh",
    )
    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN).model_copy(
        update={"access_token_fallback": fallback, "enabled_models": ("gpt-5-mini",)}
    )
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service.authorize_environment(record.id, "manual-reauth")

    assert isinstance(result, Success)
    assert result.value.environment.status is EnvironmentStatus.AWAITING_AUTHORIZATION
    assert cli.events.count("oauth") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", (False, True), ids=("verified-fallback", "expired-fallback"))
async def test_reauthorize_preserves_working_access_fallback(tmp_path: Path, expired: bool) -> None:
    from account_pool.domain import CredentialRefreshStatus

    now: Final = utc_now()
    fallback: Final = AccessTokenFallbackStatus(
        enabled=True,
        active=True,
        reason="temporary_access",
        expires_at=now + timedelta(minutes=-5 if expired else 5),
        verified_models=("gpt-5",),
        failure_source="refresh",
    )
    record: Final = _record(
        status=EnvironmentStatus.COOLING_DOWN if expired else EnvironmentStatus.READY
    ).model_copy(update={"access_token_fallback": fallback, "auth_index": "bound-test-index"})
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)

    result: Final = await service.authorize_environment(record.id, "manual-reauth")
    durable: Final = await service._repository.get(record.id)

    assert isinstance(result, Success)
    assert result.value.environment.status == EnvironmentStatus.AWAITING_AUTHORIZATION
    assert str(result.value.authorization_url).startswith("https://example.com/oauth?state=")
    assert cli.events.count("oauth") == 1
    assert durable is not None and durable.auth_index == "bound-test-index"
    assert durable.auth_file_name == record.auth_file_name

    pending_record: Final = record.model_copy(
        update={"credential_refresh": CredentialRefreshStatus(save_pending=True)}
    )
    pending_cli: Final = FakeCLIProxy()
    pending_service: Final = _service(pending_record, pending_cli, tmp_path)
    blocked: Final = await pending_service.authorize_environment(pending_record.id, "manual-reauth-pending")
    assert isinstance(blocked, Failure) and blocked.code is FailureCode.CONFLICT
    assert "oauth" not in pending_cli.events


@pytest.mark.asyncio
async def test_rename_of_synced_card_does_not_reapply_routing_configuration(tmp_path: Path) -> None:
    base = _record(status=EnvironmentStatus.READY)
    card = base.model_copy(update={"desired_configuration": configuration_from_record(base),
                                   "desired_configuration_version": 2, "observed_configuration_version": 2})
    repository = MemoryRepository(card)
    runtime, cli = FakeRuntime(), OrderedFailingCLI(failing_step="models")
    service = EnvironmentService(_settings(tmp_path), repository, runtime, cli, EmptyProfiles(),
                                 EnvironmentSecretDeriver("s" * 32), channels=_fake_channels(runtime, cli))
    request = UpdateEnvironmentRequest(version=card.version, name="Renamed", concurrency_limit=2, enabled=True,
                                      manual_cooldown=False, proxy_mode=card.proxy_mode, enabled_models=card.enabled_models)
    result = await service.update_environment(card.id, request)
    stored = await repository.get(card.id)
    assert not isinstance(result, Failure) and not stored.configuration_pending
    assert stored.desired_configuration.name == stored.name == "Renamed"
    assert stored.desired_configuration_version == stored.observed_configuration_version == 2
    assert stored.version == card.version + 1 and not cli.events


@pytest.mark.asyncio
async def test_update_operation_id_is_idempotent_and_pending_configuration_retries(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    cli.fail_proxy_once = True
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        operation_id="update-1",
        name="Updated",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )

    failed: Final = await service.update_environment(record.id, request)
    pending: Final = await repository.get(record.id)
    retried: Final = await service.reconcile_pending_configurations()
    repeated: Final = await service.update_environment(record.id, request)

    assert isinstance(failed, Failure)
    assert failed.code == FailureCode.UPSTREAM
    assert pending is not None
    assert pending.configuration_pending is True
    assert pending.status == EnvironmentStatus.ERROR
    assert len(retried) == 1
    assert retried[0].configuration_pending is False
    assert retried[0].observed_configuration_version == retried[0].desired_configuration_version
    assert not isinstance(repeated, Failure)
    assert repeated.value.version == retried[0].version
    assert cli.concurrency_calls == [3]


@pytest.mark.asyncio
async def test_delete_environment_rejects_active_automation_or_rebinding(tmp_path: Path) -> None:
    from uuid import uuid4

    for updates in (
        {"oauth_automation_operation": "automation:" + "a" * 32 + ":1"},
        {"email_rebinding_job_id": uuid4()},
    ):
        record: Final = _record(status=EnvironmentStatus.READY).model_copy(update=updates)
        repository: Final = MemoryRepository(record)
        runtime: Final = FakeRuntime()
        cli: Final = FakeCLIProxy()
        service: Final = EnvironmentService(
            settings=_settings(tmp_path),
            repository=repository,
            runtime=runtime,
            cli_proxy=cli,
            proxy_profiles=EmptyProfiles(),
            secrets=EnvironmentSecretDeriver("s" * 32),
            channels=_fake_channels(runtime, cli),
        )
        result: Final = await service.delete_environment(record.id)
        assert isinstance(result, Failure)
        assert result.code == FailureCode.CONFLICT
        assert await repository.get(record.id) is not None
        assert runtime.removed == []


@pytest.mark.asyncio
async def test_delete_environment_is_idempotent_and_removes_resources(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    first_result: Final = await service.delete_environment(record.id)
    second_result: Final = await service.delete_environment(record.id)

    assert not isinstance(first_result, Failure)
    assert not isinstance(second_result, Failure)
    assert await repository.get(record.id) is None
    assert len(runtime.removed) == 1
    assert runtime.removed[0].id == record.id
    assert runtime.removed[0].status == EnvironmentStatus.DELETING
    assert runtime.removed[0].enabled is False


@pytest.mark.asyncio
async def test_delete_environment_can_retry_after_runtime_failure(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(record)
    runtime: Final = FailingOnceRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    failed: Final = await service.delete_environment(record.id)

    assert isinstance(failed, Failure)
    assert failed.code == FailureCode.UPSTREAM
    failed_record: Final = await repository.get(record.id)
    assert failed_record is not None
    assert failed_record.status == EnvironmentStatus.DELETING

    await service.reconcile_pending_deletions()

    assert await repository.get(record.id) is None
    assert runtime.attempts == 2
    assert len(runtime.removed) == 1


@pytest.mark.asyncio
async def test_delete_retains_card_until_owned_browser_cleanup_succeeds(tmp_path: Path) -> None:
    record = _record(status=EnvironmentStatus.READY)
    repository, runtime, cli = MemoryRepository(record), FakeRuntime(), FakeCLIProxy()
    attempts = []

    async def cleanup(environment_id: UUID) -> None:
        attempts.append(environment_id)
        if len(attempts) == 1:
            raise RuntimeError("browser cleanup unavailable")

    service = EnvironmentService(
        settings=_settings(tmp_path), repository=repository, runtime=runtime, cli_proxy=cli,
        proxy_profiles=EmptyProfiles(), secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli), cleanup_browser=cleanup,
    )
    result = await service.delete_environment(record.id)
    assert isinstance(result, Failure)
    pending = await repository.get(record.id)
    assert pending is not None and pending.status is EnvironmentStatus.DELETING
    assert "browser cleanup" in pending.last_error
    await service.reconcile_pending_deletions()
    assert await repository.get(record.id) is None
    assert attempts == [record.id, record.id]


@pytest.mark.asyncio
async def test_cancel_oauth_reports_a_conflict_when_the_state_change_loses_cas(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    repository: Final = RejectingVersionRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.cancel_oauth_session(record.id)

    assert isinstance(result, Failure)
    assert result.code is FailureCode.CONFLICT
    assert cli.cancel_calls == [(record.id, "state-for-test-1234")]
    assert await repository.get(record.id) == record


@pytest.mark.asyncio
async def test_releasing_manual_cooldown_does_not_preflight_the_disabled_credential(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy(data_plane_healthy=False)
    service: Final = _service(record, cli, tmp_path)
    manual_request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Manual pause",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=True,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )
    manual_result: Final = await service.update_environment(record.id, manual_request)
    assert not isinstance(manual_result, Failure)
    resume_request: Final = manual_request.model_copy(
        update={"version": manual_result.value.version, "manual_cooldown": False}
    )
    resumed_result: Final = await service.update_environment(record.id, resume_request)

    assert not isinstance(resumed_result, Failure)
    assert resumed_result.value.status == EnvironmentStatus.READY
    assert cli.status_calls == [False, True]
    assert cli.health_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raced_status",
    (
        EnvironmentStatus.ERROR,
        EnvironmentStatus.DELETING,
        EnvironmentStatus.AWAITING_AUTHORIZATION,
        EnvironmentStatus.VALIDATING,
    ),
)
async def test_oauth_callback_rejects_non_completion_status_after_final_reload(
    tmp_path: Path,
    raced_status: EnvironmentStatus,
) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    bootstrap: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=MemoryRepository(record),
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    state: Final = bootstrap._callback_state(record)
    signed: Final = record.model_copy(update={"oauth_state": state, "oauth_state_signature": state.rpartition(".")[2]})
    repository: Final = FinalAuthorizationStatusRaceRepository(signed, raced_status)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=state))
    durable: Final = await repository.get(record.id)

    assert isinstance(result, Failure)
    assert result.code is FailureCode.CONFLICT
    assert durable is not None
    assert durable.status is raced_status
    assert cli.submit_calls != []


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization_url", ("not-a-url", "/relative", "example.com/oauth"))
async def test_create_rejects_invalid_upstream_authorization_url_without_pending_record(
    tmp_path: Path,
    authorization_url: str,
) -> None:
    cli: Final = InvalidAuthorizationURLCLI(authorization_url)
    repository: Final = MemoryRepository(_record(status=EnvironmentStatus.READY))
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=StaticProfiles("http://proxy.example:8080"),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.create_environment(
        CreateEnvironmentRequest(name="New environment", proxy_profile_id="test-proxy")
    )

    assert isinstance(result, Failure)
    assert result.code is FailureCode.UPSTREAM
    assert all(item.status is not EnvironmentStatus.AWAITING_AUTHORIZATION for item in await repository.list())


@pytest.mark.asyncio
async def test_reauthorize_rejects_invalid_upstream_authorization_url_without_pending_record(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.ERROR)
    repository: Final = MemoryRepository(record)
    cli: Final = InvalidAuthorizationURLCLI("/relative")
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.authorize_environment(record.id)
    durable: Final = await repository.get(record.id)

    assert isinstance(result, Failure)
    assert result.code is FailureCode.UPSTREAM
    assert durable is not None
    assert durable.status is EnvironmentStatus.ERROR
    assert durable.oauth_authorization_url is None
    assert durable.oauth_state is None


@pytest.mark.asyncio
async def test_reauthorize_failure_invalidates_previous_oauth_state(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    bootstrap: Final = _service(record, FakeCLIProxy(), tmp_path)
    old_state: Final = bootstrap._callback_state(record)
    pending: Final = record.model_copy(
        update={
            "oauth_state": old_state,
            "oauth_state_signature": old_state.rpartition(".")[2],
            "oauth_provider_state": "provider-state",
            "oauth_authorization_url": "https://example.com/oauth",
        }
    )
    repository: Final = MemoryRepository(pending)
    cli: Final = InvalidAuthorizationURLCLI("/relative")
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.authorize_environment(record.id)
    durable: Final = await repository.get(record.id)
    stale_callback: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=old_state))

    assert isinstance(result, Failure)
    assert result.code is FailureCode.UPSTREAM
    assert durable is not None
    assert durable.status is EnvironmentStatus.ERROR
    assert durable.version == pending.version + 2
    assert durable.oauth_state is None
    assert durable.oauth_expires_at is None
    assert durable.oauth_state_signature is None
    assert durable.oauth_provider_state is None
    assert durable.oauth_authorization_url is None
    assert isinstance(stale_callback, Failure)
    assert stale_callback.code is FailureCode.NOT_FOUND
    assert cli.submit_calls == []


@pytest.mark.asyncio
async def test_oauth_callback_rejects_state_not_in_authorization_status(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "oauth_state": "state-for-test-1234",
            "oauth_state_signature": "invalid-signature",
            "oauth_expires_at": utc_now() + timedelta(minutes=5),
        }
    )
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.submit_oauth_callback(OAuthCallback(code="code", state=record.oauth_state))

    assert isinstance(result, Failure)
    assert result.code is FailureCode.CONFLICT
    assert cli.submit_calls == []


class OrderedFailingCLI(FakeCLIProxy):
    def __init__(self, failing_step: str | None = None) -> None:
        super().__init__()
        self.failing_step = failing_step
        self.events: list[str] = []

    async def set_proxy_url(self, record: EnvironmentRecord, proxy_url: str) -> None:
        self.events.append("proxy")
        if self.failing_step == "proxy":
            self.failing_step = None
            raise RuntimeError("proxy_url=https://user:password@example.com/ token=secret-token")
        self.proxy_calls.append(proxy_url)

    async def set_enabled_models(self, record: EnvironmentRecord, enabled_models) -> None:
        self.events.append("models")
        if self.failing_step == "models":
            self.failing_step = None
            raise RuntimeError("model configuration failed")
        await super().set_enabled_models(record, enabled_models)

    async def set_credential_enabled(self, record: EnvironmentRecord, enabled: bool) -> None:
        self.events.append("credential")
        if self.failing_step == "credential":
            self.failing_step = None
            raise RuntimeError("credential configuration failed")
        await super().set_credential_enabled(record, enabled)

    async def set_concurrency_limit(self, record: EnvironmentRecord, concurrency_limit: int) -> None:
        self.events.append("concurrency")
        if self.failing_step == "concurrency":
            self.failing_step = None
            raise RuntimeError("concurrency configuration failed")
        await super().set_concurrency_limit(record, concurrency_limit)


@pytest.mark.asyncio
async def test_reconciliation_retries_entire_configuration_in_fixed_order_after_middle_failure(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(record)
    cli: Final = OrderedFailingCLI(failing_step="models")
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        operation_id="configuration-order-1",
        name="Updated",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )

    failed: Final = await service.update_environment(record.id, request)
    pending: Final = await repository.get(record.id)
    reconciled: Final = await service.reconcile_pending_configurations()

    assert isinstance(failed, Failure)
    assert pending is not None
    assert pending.status is EnvironmentStatus.ERROR
    assert pending.configuration_pending is True
    assert pending.configuration_last_error is not None
    assert "password" not in pending.configuration_last_error
    assert "secret-token" not in pending.configuration_last_error
    assert cli.events == ["proxy", "models", "proxy", "models", "credential", "concurrency"]
    assert reconciled[0].status is EnvironmentStatus.READY
    assert reconciled[0].configuration_pending is False


@pytest.mark.asyncio
async def test_configuration_snapshot_preserves_automatic_cooldown_credential_disablement(tmp_path: Path) -> None:
    record: Final = _record(
        status=EnvironmentStatus.COOLING_DOWN,
        cooldown_until=utc_now() + timedelta(minutes=5),
    )
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        name="Cooling",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )

    updated: Final = await service.update_environment(record.id, request)
    durable: Final = await repository.get(record.id)

    assert not isinstance(updated, Failure)
    assert durable is not None
    assert durable.desired_configuration is not None
    assert durable.desired_configuration.credential_enabled is False
    assert cli.status_calls == [False]


@pytest.mark.asyncio
async def test_restarted_service_recovers_pending_configuration_from_repository(tmp_path: Path) -> None:
    configuration: Final = EnvironmentConfiguration(
        name="Recovered",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
        credential_enabled=True,
    )
    record: Final = _record(status=EnvironmentStatus.ERROR).model_copy(
        update={
            "configuration_pending": True,
            "desired_state": EnvironmentStatus.READY,
            "desired_configuration_version": 2,
            "observed_configuration_version": 1,
            "desired_configuration": configuration,
        }
    )
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    restarted: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    reconciled: Final = await restarted.reconcile_pending_configurations()
    durable: Final = await repository.get(record.id)

    assert reconciled[0].status is EnvironmentStatus.READY
    assert durable is not None
    assert durable.configuration_pending is False
    assert durable.observed_configuration_version == durable.desired_configuration_version


@pytest.mark.asyncio
async def test_reconciliation_skips_deleted_or_completed_record_after_waiting_for_lock(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={"configuration_pending": True, "desired_configuration_version": 1}
    )
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    lock: Final = await service._lock_for(record.id)

    async with lock:
        reconciled_task: Final = asyncio.create_task(service._reconcile_configuration(record))
        await asyncio.sleep(0)
        await repository.delete(record.id)

    result: Final = await reconciled_task

    assert isinstance(result, Failure)
    assert result.code is FailureCode.NOT_FOUND
    assert cli.proxy_calls == []


@pytest.mark.asyncio
async def test_reconciliation_skips_completed_record_after_waiting_for_lock(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={"configuration_pending": True, "desired_configuration_version": 1}
    )
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    lock: Final = await service._lock_for(record.id)

    async with lock:
        reconciled_task: Final = asyncio.create_task(service._reconcile_configuration(record))
        await asyncio.sleep(0)
        await repository.save(
            record.model_copy(update={"configuration_pending": False, "observed_configuration_version": 1})
        )

    result: Final = await reconciled_task

    assert not isinstance(result, Failure)
    assert cli.proxy_calls == []


@pytest.mark.asyncio
async def test_reconciliation_recovers_after_final_database_save_conflict(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.ERROR).model_copy(
        update={
            "configuration_pending": True,
            "desired_configuration_version": 1,
        }
    )
    repository: Final = FailFinalConfigurationSaveOnceRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    first: Final = await service.reconcile_pending_configurations()
    durable_after_first: Final = await repository.get(record.id)
    second: Final = await service.reconcile_pending_configurations()

    assert first == ()
    assert durable_after_first is not None
    assert durable_after_first.configuration_pending is True
    assert second[0].configuration_pending is False


@pytest.mark.asyncio
async def test_background_reconciliation_retries_after_startup_failure(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "configuration_pending": True,
            "desired_state": EnvironmentStatus.READY,
            "desired_configuration_version": 1,
        }
    )
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    cli.fail_proxy_once = True
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    stopped: Final = asyncio.Event()
    task: Final = asyncio.create_task(
        _reconcile_pending_configurations_until_cancelled(service, stopped, retry_seconds=0.1)
    )
    await cli.configuration_completed.wait()
    stopped.set()
    await task
    durable: Final = await repository.get(record.id)

    assert durable is not None
    assert durable.configuration_pending is False


@pytest.mark.asyncio
async def test_background_network_reconciliation_retries_after_startup_failure() -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(record)
    runtime: Final = FailingOnceConnectionRuntime()
    channels: Final = _fake_channels(runtime, FakeCLIProxy())
    stopped: Final = asyncio.Event()
    task: Final = asyncio.create_task(
        _restore_control_plane_connections_until_cancelled(channels, repository, stopped, retry_seconds=0.01)
    )
    try:
        await asyncio.wait_for(runtime.connection_succeeded.wait(), timeout=2)
    finally:
        stopped.set()
        await task

    assert runtime.connection_attempts >= 2


@pytest.mark.asyncio
async def test_repeated_operation_id_does_not_create_a_second_configuration_version(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy()
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    request: Final = UpdateEnvironmentRequest(
        version=record.version,
        operation_id="same-operation",
        name="Updated",
        concurrency_limit=3,
        enabled=True,
        manual_cooldown=False,
        proxy_mode=ProxyMode.DEFAULT_GATEWAY,
        enabled_models=("gpt-5",),
    )

    first: Final = await service.update_environment(record.id, request)
    second: Final = await service.update_environment(record.id, request)

    assert not isinstance(first, Failure)
    assert not isinstance(second, Failure)
    assert first.value.desired_configuration_version == 1
    assert second.value.desired_configuration_version == 1


@pytest.mark.asyncio
async def test_direct_credential_creation_retries_without_persisting_or_returning_secret(tmp_path: Path) -> None:
    seed: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = RecordingRepository(seed)
    cli: Final = FakeCLIProxy(read_failures_before_success=1, health_failures_before_success=1)
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        _settings(tmp_path),
        repository,
        runtime,
        cli,
        EmptyProfiles(),
        EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
        direct_credential_validation_timeout_seconds=1,
        direct_credential_validation_interval_seconds=0,
    )
    secret: Final = "gemini-secret-value"

    result: Final = await service.create_direct_credential_environment(
        CreateDirectCredentialEnvironmentRequest(
            name="Gemini account",
            supplier=SupplierKind.GEMINI,
            credential=DirectAPIKeyCredentialRequest(api_key=secret),
        )
    )

    assert isinstance(result, Success)
    assert result.value.status is EnvironmentStatus.READY
    assert cli.read_calls == 3
    assert cli.health_calls == 2
    assert cli.direct_credentials[0][1].api_key == secret
    assert all(secret not in payload for payload in repository.saved_payloads)
    assert secret not in result.value.model_dump_json()


@pytest.mark.asyncio
async def test_vertex_creation_failure_does_not_write_credential_json_to_state_or_logs(tmp_path: Path) -> None:
    seed: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = RecordingRepository(seed)
    content: Final = b'{"project_id":"secret-project","private_key":"private-secret-value"}'
    cli: Final = FakeCLIProxy(vertex_write_error=RuntimeError(content.decode("utf-8")))
    runtime: Final = FakeRuntime()
    logs: Final = RecordingLogs()
    service: Final = EnvironmentService(
        _settings(tmp_path),
        repository,
        runtime,
        cli,
        EmptyProfiles(),
        EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
        error_logs=ErrorLogService(logs),
        direct_credential_validation_timeout_seconds=0.01,
        direct_credential_validation_interval_seconds=0,
    )

    result: Final = await service.create_vertex_environment(
        CreateVertexEnvironmentRequest(name="Vertex account", location="asia-east1"),
        "service-account.json",
        content,
    )

    assert isinstance(result, Failure)
    assert all(
        "secret-project" not in payload and "private-secret-value" not in payload
        for payload in repository.saved_payloads
    )
    assert logs.events
    assert all("secret-project" not in event.model_dump_json() for event in logs.events)
    assert all("private-secret-value" not in event.model_dump_json() for event in logs.events)


@pytest.mark.asyncio
async def test_direct_credential_validation_timeout_persists_generic_failure(tmp_path: Path) -> None:
    seed: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(seed)
    cli: Final = FakeCLIProxy(data_plane_healthy=False)
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        _settings(tmp_path),
        repository,
        runtime,
        cli,
        EmptyProfiles(),
        EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
        direct_credential_validation_timeout_seconds=0.01,
        direct_credential_validation_interval_seconds=0,
    )

    result: Final = await service.create_direct_credential_environment(
        CreateDirectCredentialEnvironmentRequest(
            name="Gemini account",
            supplier=SupplierKind.GEMINI,
            credential=DirectAPIKeyCredentialRequest(api_key="secret-key"),
        )
    )

    assert isinstance(result, Failure)
    failed: Final = next(record for record in repository.records.values() if record.id != seed.id)
    assert failed.status is EnvironmentStatus.ERROR
    assert failed.last_error == "Direct credential validation failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "supplier",
    (SupplierKind.GEMINI, SupplierKind.GEMINI_INTERACTIONS, SupplierKind.VERTEX),
)
async def test_direct_credential_supplier_rejects_oauth_creation_endpoint(
    tmp_path: Path,
    supplier: SupplierKind,
) -> None:
    seed: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = MemoryRepository(seed)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        _settings(tmp_path),
        repository,
        runtime,
        cli,
        EmptyProfiles(),
        EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    result: Final = await service.create_environment(
        CreateEnvironmentRequest(name="Direct credential account", supplier=supplier)
    )

    assert isinstance(result, Failure)
    assert result.code is FailureCode.INVALID
    assert result.message == "direct credential suppliers require the credential creation endpoint"
    assert tuple(repository.records) == (seed.id,)


@pytest.mark.asyncio
async def test_direct_credential_card_rejects_oauth_reauthorization(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={"authorization_flow": AuthorizationFlow.DIRECT_CREDENTIAL, "supplier": SupplierKind.GEMINI}
    )
    result: Final = await _service(record, FakeCLIProxy(), tmp_path).authorize_environment(record.id)

    assert isinstance(result, Failure)
    assert result.code is FailureCode.INVALID
    assert result.message == "direct credential cards do not use OAuth authorization"


@pytest.mark.asyncio
async def test_delete_auth_file_waits_for_refresh_and_clears_binding(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    service: Final = _service(record, FakeCLIProxy(), tmp_path)
    lock: Final = await service._lock_for(record.id)
    await lock.acquire()
    deletion: Final = asyncio.create_task(service.delete_auth_file(record.id))
    await asyncio.sleep(0)
    assert not deletion.done()
    lock.release()
    result: Final = await deletion
    assert isinstance(result, Success)
    current: Final = await service._repository.get(record.id)
    assert current is not None
    assert current.auth_file_name is None and current.auth_index is None
    assert current.status is EnvironmentStatus.AWAITING_AUTHORIZATION
    assert current.enabled_models == () and current.credential_fingerprints == ()


class CredentialDeleteFailure(FakeCLIProxy):
    async def delete_auth_file(self, record: EnvironmentRecord, filename: str) -> None:
        raise RuntimeError("upstream delete unavailable")


@pytest.mark.asyncio
async def test_delete_failure_keeps_card_unroutable_and_ownership_reserved(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    service: Final = _service(record, CredentialDeleteFailure(), tmp_path)
    await service._ownership.claim(record.id, ("identity",))
    result: Final = await service.delete_auth_file(record.id)
    assert isinstance(result, Failure)
    current: Final = await service._repository.get(record.id)
    assert current is not None and current.status is EnvironmentStatus.AWAITING_AUTHORIZATION
    assert not service.gateway_environment(current).routable
    assert await service._ownership.owns(record.id, ("identity",))


@pytest.mark.asyncio
async def test_delete_auth_file_does_not_report_success_after_version_conflict(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = RejectingVersionRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    result: Final = await service.delete_auth_file(record.id)
    assert isinstance(result, Failure)
    assert result.code is FailureCode.CONFLICT
    assert await repository.get(record.id) == record


@pytest.mark.asyncio
async def test_duplicate_upload_rejected_before_touching_second_card(tmp_path: Path) -> None:
    first: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    second: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    cli: Final = FakeCLIProxy()
    service: Final = _service(first, cli, tmp_path)
    await service._repository.save(second)
    content: Final = b'{"refresh_token":"unique-secret","email":"unique@example.test"}'
    first_result: Final = await service.upload_auth_file(first.id, "first.json", content, "application/json")
    assert isinstance(first_result, Success)
    second_result: Final = await service.upload_auth_file(second.id, "renamed.json", content, "application/json")
    assert isinstance(second_result, Failure) and second_result.code is FailureCode.CONFLICT
    assert "已绑定其他卡片" in second_result.message
    assert len(cli.upload_calls) == 1
    assert await service._repository.get(second.id) == second


@pytest.mark.asyncio
async def test_upload_to_occupied_card_requires_explicit_replacement(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)
    content: Final = b'{"refresh_token":"replacement-secret","email":"replacement@example.test"}'

    rejected: Final = await service.upload_auth_file(record.id, "new.json", content, "application/json")

    assert isinstance(rejected, Failure) and rejected.code is FailureCode.CONFLICT
    assert "更换文件" in rejected.message
    assert await service._repository.get(record.id) == record
    assert cli.upload_calls == []
    assert cli.cancel_calls == []
    replaced: Final = await service.upload_auth_file(record.id, "new.json", content, "application/json", replace=True)
    assert isinstance(replaced, Success)
    assert len(cli.upload_calls) == 1


@pytest.mark.asyncio
async def test_concurrent_uploads_to_one_card_keep_the_first_credential(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.AWAITING_AUTHORIZATION, auth_file_name=None)
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)
    results: Final = await asyncio.gather(
        service.upload_auth_file(record.id, "first.json", b'{"refresh_token":"first-secret"}', "application/json"),
        service.upload_auth_file(record.id, "second.json", b'{"refresh_token":"second-secret"}', "application/json"),
    )
    assert isinstance(results[0], Success)
    assert isinstance(results[1], Failure) and results[1].code is FailureCode.CONFLICT
    durable: Final = await service._repository.get(record.id)
    assert durable is not None and durable.auth_file_name == "first.json"
    assert durable.status is EnvironmentStatus.READY
    assert len(cli.upload_calls) == 1


@pytest.mark.asyncio
async def test_existing_card_cannot_append_an_api_key(tmp_path: Path) -> None:
    from account_pool.domain import OpenAICompatibleCredentialRequest

    record: Final = _record(status=EnvironmentStatus.READY)
    service: Final = _service(record, FakeCLIProxy(), tmp_path)
    result: Final = await service.add_openai_compatible_credential(
        record.id, OpenAICompatibleCredentialRequest(version=record.version, api_key="extra-secret")
    )
    assert isinstance(result, Failure) and result.code is FailureCode.INVALID
    assert await service._repository.get(record.id) == record


class RejectCredentialClearRepository(MemoryRepository):
    async def save_if_version(
        self,
        record: EnvironmentRecord,
        expected_version: int,
        *,
        clear_model_cooldowns: bool = False,
    ) -> EnvironmentRecord | None:
        if record.auth_file_name is None:
            return None
        return await super().save_if_version(
            record, expected_version, clear_model_cooldowns=clear_model_cooldowns
        )


@pytest.mark.asyncio
async def test_delete_final_save_conflict_keeps_binding_reserved(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = RejectCredentialClearRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    await service._ownership.claim(record.id, ("reserved",))
    result: Final = await service.delete_auth_file(record.id)
    assert isinstance(result, Failure) and result.code is FailureCode.CONFLICT
    current: Final = await repository.get(record.id)
    assert current is not None and not service.gateway_environment(current).routable
    assert await service._ownership.owns(record.id, ("reserved",))


@pytest.mark.asyncio
async def test_delete_auth_file_clears_model_cooldowns_explicitly(tmp_path: Path) -> None:
    from account_pool.domain import ModelCooldown

    now: Final = utc_now()
    cooldown: Final = ModelCooldown(model="gpt-5", retry_at=now + timedelta(hours=5), reason="rate_limit")
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={"model_cooldowns": (cooldown,)}
    )
    repository: Final = MemoryRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    result: Final = await service.delete_auth_file(record.id)
    assert isinstance(result, Success)
    stored: Final = await repository.get(record.id)
    assert stored is not None
    assert stored.model_cooldowns == ()
    assert repository.last_clear_model_cooldowns is True


@pytest.mark.asyncio
@pytest.mark.parametrize("preferred", [False, True])
async def test_policy_cannot_bind_another_cards_credential(preferred: bool) -> None:
    from account_pool.policies import AccountPolicy, RoutingPolicy, policy_validation_error

    record: Final = _record(status=EnvironmentStatus.READY)
    other: Final = _record(status=EnvironmentStatus.READY)
    policy: Final = AccountPolicy(
        account_ids=() if preferred else (other.id,),
        routing=RoutingPolicy(preferred_account_ids=(other.id,) if preferred else ()),
    )
    assert await policy_validation_error(record, policy, MemoryRepository(record)) is not None


class FailingCredentialCreateRepository(MemoryRepository):
    async def save(self, record: EnvironmentRecord) -> EnvironmentRecord:
        raise RuntimeError("database write failed")


@pytest.mark.asyncio
async def test_failed_card_creation_does_not_leave_an_orphan_credential_claim(tmp_path: Path) -> None:
    from account_pool.credential_ownership import credential_identity

    record: Final = _record(status=EnvironmentStatus.READY)
    repository: Final = FailingCredentialCreateRepository(record)
    runtime: Final = FakeRuntime()
    cli: Final = FakeCLIProxy()
    secrets: Final = EnvironmentSecretDeriver("s" * 32)
    service: Final = EnvironmentService(
        settings=_settings(tmp_path),
        repository=repository,
        runtime=runtime,
        cli_proxy=cli,
        proxy_profiles=EmptyProfiles(),
        secrets=secrets,
        channels=_fake_channels(runtime, cli),
    )
    result: Final = await service.create_direct_credential_environment(
        CreateDirectCredentialEnvironmentRequest(
            name="Gemini account",
            supplier=SupplierKind.GEMINI,
            credential=DirectAPIKeyCredentialRequest(api_key="unclaimed-secret"),
        )
    )
    assert isinstance(result, Failure) and result.code is FailureCode.UPSTREAM
    identity: Final = credential_identity(b'{"api_key":"unclaimed-secret"}', SupplierKind.GEMINI.value, secrets)
    replacement: Final = uuid4()
    await service._ownership.claim(replacement, identity.fingerprints)
    assert await service._ownership.owns(replacement, identity.fingerprints)
    assert cli.direct_credentials == []


@pytest.mark.asyncio
@pytest.mark.parametrize("used,enabled,manual,code,want", [
    (10, True, False, "insufficient_quota", EnvironmentStatus.READY),
    (100, True, False, "insufficient_quota", EnvironmentStatus.COOLING_DOWN),
    (10, False, False, "insufficient_quota", EnvironmentStatus.DISABLED),
    (10, True, True, "insufficient_quota", EnvironmentStatus.COOLING_DOWN),
    (10, True, False, "invalid_api_key", EnvironmentStatus.COOLING_DOWN),
])
async def test_refreshed_quota_releases_expired_quota_cooldown_only(
    used: int, enabled: bool, manual: bool, code: str, want: EnvironmentStatus,
) -> None:
    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN).model_copy(update={
        "enabled": enabled, "manual_cooldown": manual, "automatic_cooldown": True,
        "cooldown_until": utc_now() - timedelta(minutes=1),
    })

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/management/auth-files":
            return httpx.Response(200, json={"files": [{
                "name": "codex.json", "provider": "codex", "auth_index": "test", "unavailable": True,
                "status": "error", "status_message": json.dumps({"error": {"code": code}}),
                "next_retry_after": (utc_now() - timedelta(seconds=5)).isoformat(),
            }]})
        if request.url.path == "/v0/management/auth-files/models":
            return httpx.Response(200, json={"models": [{"id": "gpt-5"}]})
        assert request.url.path == "/v0/management/api-call"
        payload: Final = json.loads(request.content)
        body: Final = (
            {"rate_limit": {"primary_window": {
                "used_percent": used, "limit_window_seconds": 18000, "reset_after_seconds": 3600,
            }}}
            if str(payload["url"]).endswith("/usage") else {}
        )
        return httpx.Response(200, json={"status_code": 200, "header": {}, "body": json.dumps(body)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        proxy: Final = HttpCLIProxyClient(EnvironmentSecretDeriver("s" * 32), client=client)
        observed: Final = await proxy.read_account(record, refresh_quota=True)
        reread: Final = await proxy.read_account(observed)

    assert observed.quota.windows[0].remaining_percent == 100 - used
    assert observed.status is want
    assert observed.enabled is enabled
    assert observed.manual_cooldown is manual
    assert reread.status is want


class FieldsCLI(FakeCLIProxy):
    def __init__(self):
        super().__init__()
        self.fields_calls = []

    async def patch_auth_file_fields(self, record, filename, fields):
        self.fields_calls.append((record.id, filename, dict(fields)))


@pytest.mark.asyncio
async def test_auth_fields_resolve_proxy_profile_and_preserve_explicit_empty_values(tmp_path):
    record = _record(status=EnvironmentStatus.READY)
    cli = FieldsCLI()
    runtime = FakeRuntime()
    service = EnvironmentService(
        _settings(tmp_path), MemoryRepository(record), runtime, cli,
        StaticProfiles("  http://selected-proxy.example:8080  "), EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    result = await service.patch_auth_file_fields(record.id, {"priority": 0, "prefix": "", "proxy_profile_id": "node-a"})
    assert isinstance(result, Success)
    assert cli.fields_calls == [(record.id, record.auth_file_name, {"priority": 0, "prefix": "", "proxy_url": "http://selected-proxy.example:8080"})]
    assert "selected-proxy" not in result.value.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{"priority": True}, {"priority": 1.5}, {"prefix": 12}, {"access_token": "secret"}, {"proxy_profile_id": "missing"}, {"proxy_profile_id": "node", "proxy_url": "http://proxy:80"}])
async def test_auth_fields_reject_invalid_values_before_upstream(tmp_path, fields):
    record = _record(status=EnvironmentStatus.READY)
    cli = FieldsCLI()
    result = await _service(record, cli, tmp_path).patch_auth_file_fields(record.id, fields)
    assert isinstance(result, Failure)
    assert not cli.fields_calls


@pytest.mark.asyncio
async def test_auth_fields_cannot_edit_deleting_card(tmp_path):
    record = _record(status=EnvironmentStatus.DELETING)
    cli = FieldsCLI()
    result = await _service(record, cli, tmp_path).patch_auth_file_fields(record.id, {"prefix": "team"})
    assert isinstance(result, Failure)
    assert not cli.fields_calls



@pytest.mark.asyncio
async def test_failure_quota_refresh_debounces_and_preserves_snapshot_on_error(tmp_path: Path) -> None:
    record: Final = _record(status=EnvironmentStatus.READY)
    cli: Final = FakeCLIProxy(read_error=RuntimeError("provider unavailable"))
    service: Final = _service(record, cli, tmp_path)
    assert await service.refresh_quota_after_failure(record.id) is False
    assert await service.refresh_quota_after_failure(record.id) is False
    assert cli.refresh_quota_calls == [True]
    saved: Final = await service._repository.get(record.id)
    assert saved is not None
    assert saved.quota == record.quota
    assert saved.quota_event_refresh_after > utc_now()


@pytest.mark.asyncio
@pytest.mark.parametrize("supplier", [SupplierKind.OPENAI_COMPATIBLE, SupplierKind.KIMI, SupplierKind.GEMINI, SupplierKind.VERTEX])
async def test_failure_quota_refresh_skips_unsupported_provider(tmp_path: Path, supplier: SupplierKind) -> None:
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(update={"supplier": supplier})
    cli: Final = FakeCLIProxy()
    service: Final = _service(record, cli, tmp_path)
    assert await service.refresh_quota_after_failure(record.id) is True
    assert cli.refresh_quota_calls == []


@pytest.mark.asyncio
async def test_event_quota_refresh_shared_guard_survives_service_restart(tmp_path: Path) -> None:
    from account_pool.credential_ownership import CredentialOwnership
    record = _record(status=EnvironmentStatus.READY)
    repository = MemoryRepository(record)
    ownership = CredentialOwnership()
    cli = FakeCLIProxy()
    runtime = FakeRuntime()
    def service():
        return EnvironmentService(
            _settings(tmp_path), repository, runtime, cli, StaticProfiles(None), EnvironmentSecretDeriver("s" * 32),
            channels=_fake_channels(runtime, cli), ownership=ownership,
        )
    await asyncio.gather(service().refresh_quota_after_failure(record.id), service().refresh_quota_after_failure(record.id))
    assert cli.refresh_quota_calls == [True]
    assert await service().refresh_quota_after_failure(record.id) is True
    assert cli.refresh_quota_calls == [True]


@pytest.mark.asyncio
async def test_event_quota_refresh_waits_for_inflight_refresh(tmp_path: Path) -> None:
    record = _record(status=EnvironmentStatus.READY)
    cli = FakeCLIProxy()
    service = _service(record, cli, tmp_path)
    lock = await service._lock_for(record.id)
    await lock.acquire()
    pending = asyncio.create_task(service.refresh_quota_after_failure(record.id))
    await asyncio.sleep(0)
    assert not pending.done()
    lock.release()
    assert await pending is True
    assert cli.refresh_quota_calls == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("block", [None, "manual", "disabled", "fallback_off", "expired", "cooldown", "unknown_error"])
async def test_configuration_keeps_access_only_probe_available_without_making_card_ready(
    tmp_path: Path, block: str | None,
) -> None:
    from account_pool.domain import AccessTokenFallbackStatus

    record: Final = _record(status=EnvironmentStatus.COOLING_DOWN).model_copy(update={
        "auth_index": "fixture-index", "credential_fingerprints": ("fixture-fingerprint",),
        "access_token_fallback": AccessTokenFallbackStatus(
            enabled=block != "fallback_off", active=False, reason="verification_required", failure_source="refresh",
            expires_at=utc_now() + timedelta(hours=-1 if block == "expired" else 1),
        ),
        "auth_file_disabled": block == "disabled",
        "cooldown_until": utc_now() + timedelta(minutes=5) if block == "cooldown" else None,
        "last_error": "unknown failure" if block == "unknown_error" else None,
    })
    repository: Final = MemoryRepository(record)
    cli: Final = FakeCLIProxy(observed_status=EnvironmentStatus.COOLING_DOWN)
    runtime: Final = FakeRuntime()
    service: Final = EnvironmentService(
        settings=_settings(tmp_path), repository=repository, runtime=runtime, cli_proxy=cli,
        proxy_profiles=EmptyProfiles(), secrets=EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )
    result: Final = await service.update_environment(record.id, UpdateEnvironmentRequest(
        version=record.version, name="Access probe", concurrency_limit=2, enabled=True,
        manual_cooldown=block == "manual", proxy_mode=ProxyMode.DEFAULT_GATEWAY, enabled_models=("gpt-5",),
    ))
    durable: Final = await repository.get(record.id)
    assert not isinstance(result, Failure)
    assert durable is not None and durable.desired_configuration is not None
    assert durable.desired_configuration.credential_enabled is (block is None)
    assert cli.status_calls == [block is None]
    assert durable.status is EnvironmentStatus.COOLING_DOWN
    assert durable.enabled_models == ("gpt-5",)
    assert not durable.access_token_fallback.active


@pytest.mark.asyncio
@pytest.mark.parametrize("base", ("https://open.bigmodel.cn/api/paas/v4", "https://api.z.ai/api/paas/v4"))
async def test_glm_standard_create_reuses_encrypted_credentials_and_manual_models(tmp_path, base):
    from urllib.parse import urlsplit

    from account_pool.channels.openai_compatible import OpenAICompatibleChannel
    from account_pool.domain import OpenAICompatibleCreateRequest
    from account_pool.secrets import StateCipher

    parsed_base = urlsplit(base)

    async def resolver(host, port):
        return ("93.184.216.34",)

    def upstream(request):
        assert request.url.scheme == parsed_base.scheme
        assert request.url.host == "93.184.216.34"
        assert request.url.path == parsed_base.path + "/models"
        assert request.headers["host"] == parsed_base.netloc
        assert request.extensions.get("sni_hostname") == parsed_base.hostname
        return httpx.Response(404, json={"error": "model discovery unavailable"})

    secrets = EnvironmentSecretDeriver("s" * 32)
    repository = RecordingRepository(_record(status=EnvironmentStatus.READY))
    original = await repository.list()
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        channel = OpenAICompatibleChannel(secrets, client=client, resolver=resolver)
        channels = ChannelRegistry(
            definitions=ChannelRegistry.default().definitions,
            implementations=MappingProxyType({ChannelKind.OPENAI_COMPATIBLE: channel}),
        )
        service = EnvironmentService(
            settings=_settings(tmp_path),
            repository=repository,
            runtime=FakeRuntime(),
            cli_proxy=FakeCLIProxy(),
            proxy_profiles=EmptyProfiles(),
            secrets=secrets,
            channels=channels,
        )
        result = await service.create_openai_compatible(
            CreateEnvironmentRequest(
                name="GLM standard",
                channel=ChannelKind.OPENAI_COMPATIBLE,
                supplier=SupplierKind.OPENAI_COMPATIBLE,
                provider_family="openai_compatible",
                openai_compatible=OpenAICompatibleCreateRequest(
                    base_url=base, test_model="glm-5.3", api_keys=({"api_key": "fixture-standard-key"},)
                ),
            )
        )
    assert isinstance(result, Success), result
    assert result.value.enabled_models == ("glm-5.3",)
    saved = await repository.get(result.value.id)
    assert saved is not None and saved.openai_compatible is not None
    assert saved.channel is ChannelKind.OPENAI_COMPATIBLE
    assert saved.oauth_state is None and saved.oauth_authorization_url is None
    assert saved.openai_compatible.custom_models == ("glm-5.3",)
    assert "fixture-standard-key" not in "".join(repository.saved_payloads)
    assert (
        StateCipher(secrets).open(saved.id, saved.openai_compatible.credentials[0].api_key_ciphertext)
        == "fixture-standard-key"
    )
    assert await repository.get(original[0].id) == original[0]


@pytest.fixture(params=("configuration", "network", "update"))
def proxy_model_normalization_case(request):
    from account_pool.domain import NetworkSettingsProfileBaseline

    model = {
        "configuration": EnvironmentConfiguration,
        "network": NetworkSettingsProfileBaseline,
        "update": UpdateEnvironmentRequest,
    }[request.param]
    values = {
        "name": "fixture", "version": 0, "profile_id": "network-default",
        "concurrency_limit": 3, "enabled": True, "manual_cooldown": False,
        "proxy_mode": ProxyMode.DEFAULT_GATEWAY, "proxy_profile_id": "old-profile",
        "proxy_url": "http://previous-proxy.test:8080", "enabled_models": ("model-a",),
    }
    return model, values


@pytest.mark.parametrize("mode", (ProxyMode.DEFAULT_GATEWAY, ProxyMode.PROFILE))
def test_proxy_model_normalization_matches_constructor_and_parsed_input(proxy_model_normalization_case, mode):
    import warnings

    model, values = proxy_model_normalization_case
    payload = {**values, "proxy_mode": mode}
    original = payload.copy()
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        direct = model(**payload)
        parsed = model.model_validate(payload)
        roundtrip = model.model_validate_json(direct.model_dump_json())
    assert direct == parsed == roundtrip
    assert payload == original
    assert not recorded
    assert model.model_validate(direct) is direct
    from pydantic import ValidationError
    with pytest.raises(ValidationError, match="frozen"):
        setattr(direct, "proxy_profile_id", "another-profile")
    assert direct.proxy_profile_id == (None if mode is ProxyMode.DEFAULT_GATEWAY else "old-profile")
    if model is EnvironmentConfiguration:
        assert direct.proxy_url == ("" if mode is ProxyMode.DEFAULT_GATEWAY else values["proxy_url"])


@pytest.mark.parametrize("invalid", ("x" * 121, 123, {}, b"\xff"))
def test_proxy_model_normalization_keeps_invalid_profile_rejection(proxy_model_normalization_case, invalid):
    from pydantic import ValidationError

    model, values = proxy_model_normalization_case
    payload = {**values, "proxy_profile_id": invalid}
    with pytest.raises(ValidationError):
        model(**payload)
    with pytest.raises(ValidationError):
        model.model_validate(payload)


@pytest.mark.parametrize("missing", (True, False))
def test_proxy_model_normalization_keeps_profile_requirement(proxy_model_normalization_case, missing):
    from pydantic import ValidationError

    model, values = proxy_model_normalization_case
    payload = {key: value for key, value in values.items() if key != "proxy_profile_id"}
    payload = {**payload, "proxy_mode": ProxyMode.PROFILE, **({} if missing else {"proxy_profile_id": None})}
    if model is EnvironmentConfiguration:
        assert model(**payload).proxy_profile_id is None
    else:
        with pytest.raises(ValidationError):
            model(**payload)
        with pytest.raises(ValidationError):
            model.model_validate(payload)


@pytest.mark.parametrize("url", ([], b"\xff"))
def test_proxy_model_normalization_rejects_invalid_stale_url(url):
    from pydantic import ValidationError

    values = dict(name="fixture", concurrency_limit=3, enabled=True, manual_cooldown=False,
                  proxy_mode=ProxyMode.DEFAULT_GATEWAY, proxy_profile_id="old-profile", proxy_url=url)
    with pytest.raises(ValidationError):
        EnvironmentConfiguration(**values)
    with pytest.raises(ValidationError):
        EnvironmentConfiguration.model_validate(values)


def test_proxy_model_normalization_preserves_default_gateway_url_without_stale_profile():
    values = dict(name="fixture", concurrency_limit=3, enabled=True, manual_cooldown=False,
                  proxy_mode=ProxyMode.DEFAULT_GATEWAY, proxy_url="http://default-gateway.test:8080")
    assert EnvironmentConfiguration(**values).proxy_url == values["proxy_url"]
    assert EnvironmentConfiguration.model_validate(values).proxy_url == values["proxy_url"]


@pytest.mark.asyncio
async def test_synced_card_concurrency_update_saves_locally_without_locking_card(tmp_path: Path) -> None:
    base = _record(status=EnvironmentStatus.READY).model_copy(
        update={"available_models": ("gpt-5", "gpt-5.1"), "enabled_models": ("gpt-5",)}
    )
    card = base.model_copy(
        update={
            "desired_configuration": configuration_from_record(base),
            "desired_configuration_version": 2,
            "observed_configuration_version": 2,
        }
    )
    repository = MemoryRepository(card)
    runtime, cli = FakeRuntime(), OrderedFailingCLI(failing_step="models")
    service = EnvironmentService(
        _settings(tmp_path),
        repository,
        runtime,
        cli,
        EmptyProfiles(),
        EnvironmentSecretDeriver("s" * 32),
        channels=_fake_channels(runtime, cli),
    )

    # 1. 仅调整并发上限不下发数据面，即使远端不可达也保持 READY 可接单。
    updated = await service.update_environment(
        card.id,
        UpdateEnvironmentRequest(
            version=card.version,
            name=card.name,
            concurrency_limit=3,
            enabled=True,
            manual_cooldown=False,
            proxy_mode=card.proxy_mode,
            enabled_models=card.enabled_models,
        ),
    )
    stored = await repository.get(card.id)
    assert not isinstance(updated, Failure) and stored is not None
    assert stored.status is EnvironmentStatus.READY
    assert stored.configuration_pending is False
    assert stored.concurrency_limit == 3
    assert service._gateway_environment(stored).routable is True
    assert cli.events == []

    # 2. 仅新增模型且同步失败时，返回上游失败但保留已确认的旧配置继续服务。
    expanded = await service.update_environment(
        card.id,
        UpdateEnvironmentRequest(
            version=stored.version,
            name=stored.name,
            concurrency_limit=3,
            enabled=True,
            manual_cooldown=False,
            proxy_mode=stored.proxy_mode,
            enabled_models=("gpt-5", "gpt-5.1"),
        ),
    )
    after_expand = await repository.get(card.id)
    assert isinstance(expanded, Failure) and expanded.code is FailureCode.UPSTREAM
    assert after_expand is not None
    assert after_expand.status is EnvironmentStatus.READY
    assert after_expand.configuration_pending is False
    assert after_expand.enabled_models == ("gpt-5",)
    assert after_expand.configuration_last_error is not None
    assert service._gateway_environment(after_expand).routable is True

    # 3. 停用或收紧策略同步失败时，必须严格进入 ERROR + pending 阻断服务。
    cli.failing_step = "models"
    disabled = await service.update_environment(
        card.id,
        UpdateEnvironmentRequest(
            version=after_expand.version,
            name=after_expand.name,
            concurrency_limit=3,
            enabled=False,
            manual_cooldown=False,
            proxy_mode=after_expand.proxy_mode,
            enabled_models=("gpt-5",),
        ),
    )
    after_disable = await repository.get(card.id)
    assert isinstance(disabled, Failure) and disabled.code is FailureCode.UPSTREAM
    assert after_disable is not None
    assert after_disable.status is EnvironmentStatus.ERROR
    assert after_disable.configuration_pending is True
    assert service._gateway_environment(after_disable).routable is False
