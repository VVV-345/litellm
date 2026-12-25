"""本模块编排环境创建、授权、配置更新和状态恢复，不直接处理 HTTP 细节。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Final, Literal
from uuid import UUID
from weakref import WeakValueDictionary

from account_pool.application.effective_policy import effective_policy
from account_pool.application.environment_state import (
    _AutomaticCooldownState,
    _cooldown_active,
    _cooldown_elapsed,
)
from account_pool.application.environments.auth_files import EnvironmentAuthFiles
from account_pool.application.environments.authorization import EnvironmentAuthorization
from account_pool.application.environments.configuration import EnvironmentConfigurationOperations
from account_pool.application.environments.contracts import (
    DIRECT_CREDENTIAL_VALIDATION_INTERVAL_SECONDS as _DIRECT_CREDENTIAL_VALIDATION_INTERVAL_SECONDS,
)
from account_pool.application.environments.contracts import (
    DIRECT_CREDENTIAL_VALIDATION_TIMEOUT_SECONDS as _DIRECT_CREDENTIAL_VALIDATION_TIMEOUT_SECONDS,
)
from account_pool.application.environments.contracts import AuthorizationConflict as _AuthorizationConflict
from account_pool.application.environments.contracts import T as T
from account_pool.application.environments.deletion import EnvironmentDeletion
from account_pool.application.environments.plugins import EnvironmentPlugins
from account_pool.application.environments.provisioning import EnvironmentProvisioning
from account_pool.application.environments.settings_sync import EnvironmentSettingsSync
from account_pool.application.plugin_validation import (
    _plugin_store_approves as _plugin_store_approves,
)
from account_pool.application.profile_updates import (
    _ExplicitProfileUpdate,
)
from account_pool.application.quota_state import routing_quota
from account_pool.channels.registry import ChannelRegistry, UnsupportedChannelError
from account_pool.clash import ClashError, ClashProxyNode
from account_pool.config import Settings, validate_proxy_profile_url
from account_pool.credential_ownership import OAUTH_AUTOMATION_LOCK, CredentialConflict, CredentialOwnership
from account_pool.domain import (
    AuthorizationFlow,
    AuthorizationInstructionFlow,
    AuthorizationView,
    ChannelKind,
    CleanupProgress,
    CreateDirectCredentialEnvironmentRequest,
    CreateEnvironmentRequest,
    CreateVertexEnvironmentRequest,
    EnvironmentConfiguration,
    EnvironmentRecord,
    EnvironmentStatus,
    EnvironmentView,
    GatewayEnvironment,
    OAuthCallback,
    OpenAICompatibleCredentialDeleteRequest,
    OpenAICompatibleCredentialRequest,
    OpenAICompatibleModelDiscoveryRequest,
    ProxyMode,
    ProxyProfile,
    SettingsProfileBaselines,
    SupplierKind,
    UpdateEnvironmentRequest,
    configuration_from_record,
    to_view,
    utc_now,
)
from account_pool.error_logs import ErrorLogService, LogStage
from account_pool.isp_probe import GatewayISPProbeResult
from account_pool.policies import AccountPolicy, PolicyRepository, PolicyView
from account_pool.ports import (
    CLIProxyClient,
    EnvironmentChannel,
    EnvironmentRepository,
    EnvironmentRuntime,
    ProxyProfileRepository,
)
from account_pool.provider_families import catalog_providers, provider_family_kind
from account_pool.providers.usage.contracts import ProviderQuotaError
from account_pool.proxy_catalog import ProxyConfigurationProfileView
from account_pool.proxy_gateways import GatewayConfigurationView, GatewayDelayView, GatewayView, ProxyGatewayService
from account_pool.settings import AccountPoolSettings, AccountPoolSettingsRepository, settings_for_card
from account_pool.shared.error_safety import safe_error
from account_pool.shared.result import Failure, FailureCode, Result, Success
from account_pool.shared.secrets import EnvironmentSecretDeriver

_safe_error: Final = safe_error
_LOGGER: Final = logging.getLogger(__name__)


class EnvironmentService:
    def __init__(
        self,
        settings: Settings,
        repository: EnvironmentRepository,
        runtime: EnvironmentRuntime,
        cli_proxy: CLIProxyClient,
        proxy_profiles: ProxyProfileRepository,
        secrets: EnvironmentSecretDeriver,
        channels: ChannelRegistry | None = None,
        proxy_gateways: ProxyGatewayService | None = None,
        error_logs: ErrorLogService | None = None,
        global_settings: AccountPoolSettingsRepository | None = None,
        policies: PolicyRepository | None = None,
        ownership: CredentialOwnership | None = None,
        cleanup_browser: Callable[[UUID], Awaitable[None]] | None = None,
        runtime_cooldowns: Callable[[], Awaitable[tuple[UUID, ...]]] | None = None,
        runtime_in_flight: Callable[..., Awaitable[Mapping[UUID, int]]] | None = None,
        direct_credential_validation_timeout_seconds: float = _DIRECT_CREDENTIAL_VALIDATION_TIMEOUT_SECONDS,
        direct_credential_validation_interval_seconds: float = _DIRECT_CREDENTIAL_VALIDATION_INTERVAL_SECONDS,
    ) -> None:
        self._ownership: Final = ownership or CredentialOwnership()
        self._settings: Final = settings
        self._repository: Final = repository
        self._runtime: Final = runtime
        self._cli_proxy: Final = cli_proxy
        self._proxy_profiles: Final = proxy_profiles
        self._secrets: Final = secrets
        self._channels: Final = channels or ChannelRegistry.default(self._settings, self._secrets)
        self._proxy_gateways: Final = proxy_gateways or ProxyGatewayService.disabled(self._settings, proxy_profiles, ownership=self._ownership)
        self._locks: Final[WeakValueDictionary[UUID, asyncio.Lock]] = WeakValueDictionary()
        self._locks_guard: Final = asyncio.Lock()
        self._quota_refresh_slots: Final = asyncio.Semaphore(max(1, settings.quota_refresh_max_concurrency))
        self._operation_fanout_slots: Final = asyncio.Semaphore(
            max(1, min(4, settings.database_operation_pool_max_size // 2))
        )
        self._error_logs: Final = error_logs
        self._global_settings: Final = global_settings
        self._policies: Final = policies
        self._runtime_cooldowns: Final = runtime_cooldowns
        self._runtime_in_flight: Final = runtime_in_flight
        self._direct_credential_validation_timeout_seconds: Final = direct_credential_validation_timeout_seconds
        self._direct_credential_validation_interval_seconds: Final = direct_credential_validation_interval_seconds

        self._settings_sync_operations: Final = EnvironmentSettingsSync(
            _apply_and_persist_configuration=self._apply_and_persist_configuration,
            _cli_proxy=self._cli_proxy,
            _lock_for=self._lock_for,
            _ownership=self._ownership,
            _policies=self._policies,
            _proxy_profiles=self._proxy_profiles,
            _repository=self._repository,
            update_environment=self.update_environment,
            _fanout_slots=self._operation_fanout_slots,
        )
        self._plugins_operations: Final = EnvironmentPlugins(
            _cli_proxy=self._cli_proxy,
            _log_event=self._log_event,
            _repository=self._repository,
        )
        self._auth_files_operations: Final = EnvironmentAuthFiles(
            _apply_and_persist_configuration=self._apply_and_persist_configuration,
            _channel=self._channel,
            _cli_proxy=self._cli_proxy,
            _gateway_environment=self._gateway_environment,
            _lock_for=self._lock_for,
            _log_event=self._log_event,
            _ownership=self._ownership,
            _refresh_if_needed=self._refresh_if_needed,
            _repository=self._repository,
            _proxy_profiles=self._proxy_profiles,
            _secrets=self._secrets,
            _wait_for_direct_credential=self._wait_for_direct_credential,
        )
        self._provisioning_operations: Final = EnvironmentProvisioning(
            _account_pool_settings=self._account_pool_settings,
            _apply_and_persist_configuration=self._apply_and_persist_configuration,
            _authorization_view=self._authorization_view,
            _callback_state=self._callback_state,
            _channel=self._channel,
            _channels=self._channels,
            _cli_proxy=self._cli_proxy,
            _default_proxy=self._default_proxy,
            _direct_credential_validation_interval_seconds=self._direct_credential_validation_interval_seconds,
            _direct_credential_validation_timeout_seconds=self._direct_credential_validation_timeout_seconds,
            _find_by_operation_id=self._find_by_operation_id,
            _lock_for=self._lock_for,
            _log_event=self._log_event,
            _ownership=self._ownership,
            _proxy_profiles=self._proxy_profiles,
            _proxy_operation=self._proxy_gateways.profile_operation,
            _repository=self._repository,
            _secrets=self._secrets,
            _settings=self._settings,
            authorize_environment=self.authorize_environment,
            upload_auth_file=self.upload_auth_file,
        )
        self._authorization_operations: Final = EnvironmentAuthorization(
            _apply_and_persist_configuration=self._apply_and_persist_configuration,
            _channel=self._channel,
            _channels=self._channels,
            _gateway_environment=self._gateway_environment,
            _lock_for=self._lock_for,
            _log_event=self._log_event,
            _ownership=self._ownership,
            _proxy_operation=self._proxy_gateways.profile_operation,
            _repository=self._repository,
            _secrets=self._secrets,
            _settings=self._settings,
            _start_authorization=self._start_authorization,
        )
        self._configuration_operations: Final = EnvironmentConfigurationOperations(
            _account_pool_settings=self._account_pool_settings,
            _channel=self._channel,
            _lock_for=self._lock_for,
            _log_event=self._log_event,
            _ownership=self._ownership,
            _proxy_profiles=self._proxy_profiles,
            _refresh_if_needed=self._refresh_if_needed,
            _repository=self._repository,
            delete_environment=self.delete_environment,
            _fanout_slots=self._operation_fanout_slots,
        )
        self._deletion_operations: Final = EnvironmentDeletion(
            _cleanup_browser=cleanup_browser,
            _channel=self._channel,
            _lock_for=self._lock_for,
            _log_event=self._log_event,
            _ownership=self._ownership,
            _persist_cleanup_progress=self._persist_cleanup_progress,
            _repository=self._repository,
        )

    async def _account_pool_settings(self) -> AccountPoolSettings:
        if self._global_settings is None:
            return AccountPoolSettings()
        return (await self._global_settings.get()).values

    async def _default_proxy(self, settings: AccountPoolSettings) -> Result[tuple[ProxyMode, str | None, str]]:
        if settings.default_proxy_profile_id is None:
            return Success((ProxyMode.DEFAULT_GATEWAY, None, ""))
        proxy_url: Final = await self._proxy_profiles.get_url(settings.default_proxy_profile_id)
        if proxy_url is None:
            return Failure(FailureCode.INVALID, "default proxy profile is unavailable")
        try:
            validated_url: Final = validate_proxy_profile_url(proxy_url)
        except ValueError:
            return Failure(FailureCode.INVALID, "default proxy profile URL is invalid")
        return Success((ProxyMode.PROFILE, settings.default_proxy_profile_id, validated_url))

    async def default_proxy_profile_id(self) -> str | None:
        settings: Final = await self._account_pool_settings()
        default_proxy: Final = await self._default_proxy(settings)
        return default_proxy.value[1] if isinstance(default_proxy, Success) else None

    async def _log_event(
        self,
        record: EnvironmentRecord,
        stage: LogStage,
        error: Exception | None,
        *,
        retryable: bool = False,
    ) -> None:
        if self._error_logs is not None:
            await self._error_logs.record(record, stage, error, retryable=retryable)

    async def _spend_by_environment(self, environment_id: UUID | None = None) -> dict[UUID, float]:
        if self._error_logs is None:
            return {}
        try:
            if environment_id is None:
                return await self._error_logs.spend_by_environment()
            try:
                return await self._error_logs.spend_by_environment(environment_id)
            except TypeError:
                return await self._error_logs.spend_by_environment()
        except Exception as error:
            _LOGGER.warning("Failed to aggregate card spend metrics: %s", error.__class__.__name__)
            return {}

    async def _in_flight_by_environment(self, environment_id: UUID | None = None) -> dict[UUID, int]:
        if self._runtime_in_flight is None:
            return {}
        try:
            if environment_id is None:
                return dict(await self._runtime_in_flight())
            try:
                return dict(await self._runtime_in_flight(environment_id))
            except TypeError:
                return dict(await self._runtime_in_flight())
        except Exception as error:
            _LOGGER.warning("Failed to aggregate card in_flight concurrency: %s", error.__class__.__name__)
            return {}

    def _view_with_metrics(
        self,
        record: EnvironmentRecord,
        spends: Mapping[UUID, float],
        in_flight: Mapping[UUID, int],
    ) -> EnvironmentView:
        return to_view(record).model_copy(
            update={
                "spend_usd": spends.get(record.id, 0.0),
                "in_flight": max(0, int(in_flight.get(record.id, 0))),
            }
        )

    async def list_environment_provider_families(self) -> tuple[str, ...]:
        return tuple(provider_family_kind(record) for record in await self._repository.list())

    async def list_environments(self) -> tuple[EnvironmentView, ...]:
        records: Final = await self._repository.list()
        spends: Final = await self._spend_by_environment()
        in_flight: Final = await self._in_flight_by_environment()
        return tuple(self._view_with_metrics(record, spends, in_flight) for record in records)

    def _channel(self, record: EnvironmentRecord) -> EnvironmentChannel:
        try:
            definition: Final = self._channels.get(record.channel)
            definition.supplier(record.supplier)
            return self._channels.channel(record.channel)
        except (KeyError, UnsupportedChannelError) as error:
            raise UnsupportedChannelError(str(error)) from error

    async def get_environment(self, environment_id: UUID) -> Result[EnvironmentView]:
        record: Final = await self._repository.get(environment_id)
        if record is None:
            return Failure(FailureCode.NOT_FOUND, "environment not found")
        refreshed: Final = await self._refresh_if_needed(record)
        spends: Final = await self._spend_by_environment(environment_id)
        in_flight: Final = await self._in_flight_by_environment(environment_id)
        return Success(self._view_with_metrics(refreshed, spends, in_flight))

    async def refresh_environment(self, environment_id: UUID) -> Result[EnvironmentView]:
        record: Final = await self._repository.get(environment_id)
        if record is None:
            return Failure(FailureCode.NOT_FOUND, "environment not found")
        try:
            async with self._quota_refresh_slots:
                refreshed: Final = await self._refresh_if_needed(record, refresh_quota=True)
        except Exception:
            return Failure(FailureCode.UPSTREAM, "environment quota refresh failed")
        spends: Final = await self._spend_by_environment(environment_id)
        in_flight: Final = await self._in_flight_by_environment(environment_id)
        return Success(self._view_with_metrics(refreshed, spends, in_flight))

    async def refresh_quota_after_failure(self, environment_id: UUID) -> bool:
        record: Final = await self._repository.get(environment_id)
        supports_cliproxy_quota: Final = (
            record is not None
            and record.channel is ChannelKind.CLIPROXYAPI
            and record.supplier in (
                SupplierKind.OPENAI_CODEX, SupplierKind.ANTHROPIC_CLAUDE, SupplierKind.XAI, SupplierKind.GOOGLE_ANTIGRAVITY,
            )
        )
        supports_plan_quota: Final = (
            record is not None
            and record.channel is ChannelKind.OPENAI_COMPATIBLE
            and provider_family_kind(record) in ("glm", "opencode")
        )
        if record is None or (not supports_cliproxy_quota and not supports_plan_quota):
            return True
        try:
            async with self._quota_refresh_slots:
                refreshed: Final = await self._refresh_if_needed(
                    record, refresh_quota=True, wait_for_lock=True, event_refresh=True,
                )
            return refreshed.quota_event_refresh_failures == 0
        except Exception:
            return False

    async def refresh_ready_quotas(self, max_concurrency: int = 3) -> tuple[UUID, ...]:
        records: Final = await self._repository.list()
        ready: Final = tuple(
            record for record in records
            if record.status is EnvironmentStatus.READY
            or (record.status is EnvironmentStatus.COOLING_DOWN and record.enabled and not record.manual_cooldown)
        )
        semaphore: Final = asyncio.Semaphore(max(1, max_concurrency))

        async def refresh(record: EnvironmentRecord) -> UUID | None:
            async with semaphore:
                try:
                    async with self._quota_refresh_slots:
                        refreshed: Final = await self._refresh_if_needed(record, refresh_quota=True)
                except Exception:
                    return record.id
                quota: Final = refreshed.display_quota or refreshed.quota
                return record.id if quota.refresh_status == "failed" else None

        failed: Final = await asyncio.gather(*(refresh(record) for record in ready))
        return tuple(card_id for card_id in failed if card_id is not None)

    async def refresh_auth_files(self) -> tuple[UUID, ...]:
        records: Final = await self._repository.list()
        auth_file_records: Final = tuple(record for record in records if record.auth_file_name is not None)

        async def refresh_one(record: EnvironmentRecord) -> EnvironmentRecord:
            async with self._operation_fanout_slots:
                return await self._refresh_if_needed(
                    record,
                    credential_state_changed=True,
                    raise_on_error=True,
                    wait_for_lock=True,
                )

        results: Final = await asyncio.gather(
            *(refresh_one(record) for record in auth_file_records),
            return_exceptions=True,
        )
        return tuple(
            record.id
            for record, result in zip(auth_file_records, results)
            if isinstance(result, BaseException) or result.status is EnvironmentStatus.ERROR
        )

    async def list_proxy_profiles(self) -> tuple[ProxyProfile, ...]:
        return await self._proxy_profiles.list()

    async def sync_global_settings(
        self, settings: AccountPoolSettings, *, rollback_on_failure: bool = True
    ) -> tuple[UUID, ...]:
        return await self._settings_sync_operations.sync_global_settings(
            settings, rollback_on_failure=rollback_on_failure
        )

    async def _sync_global_settings_for_record(
        self,
        record: EnvironmentRecord,
        settings: AccountPoolSettings,
        update: _ExplicitProfileUpdate | None,
        policy: PolicyView | None,
    ) -> None:
        return await self._settings_sync_operations.sync_global_settings_for_record(record, settings, update, policy)

    def _explicit_profile_update(
        self, record: EnvironmentRecord, settings: AccountPoolSettings
    ) -> _ExplicitProfileUpdate | None:
        return self._settings_sync_operations.explicit_profile_update(record, settings)

    async def _apply_explicit_profile_configuration(
        self, record: EnvironmentRecord, update: _ExplicitProfileUpdate | None
    ) -> EnvironmentRecord:
        return await self._settings_sync_operations.apply_explicit_profile_configuration(record, update)

    async def _restore_settings_configuration(self, snapshot: EnvironmentRecord, operation_id: str) -> None:
        return await self._settings_sync_operations.restore_settings_configuration(snapshot, operation_id)

    async def _configuration_for_snapshot(self, snapshot: EnvironmentRecord) -> EnvironmentConfiguration:
        return await self._settings_sync_operations.configuration_for_snapshot(snapshot)

    async def _proxy_url_for_snapshot(self, snapshot: EnvironmentRecord) -> str:
        return await self._settings_sync_operations.proxy_url_for_snapshot(snapshot)

    async def _set_policy_runtime_status(
        self,
        policy: PolicyView,
        status: Literal["synced", "failed"],
        error: str | None = None,
        *,
        require_current: bool = True,
    ) -> None:
        return await self._settings_sync_operations.set_policy_runtime_status(
            policy, status, error, require_current=require_current
        )

    async def sync_policy(self, record: EnvironmentRecord, policy: AccountPolicy) -> None:
        return await self._settings_sync_operations.sync_policy(record, policy)

    async def list_card_plugins(self, environment_id: UUID) -> Result[Mapping[str, object]]:
        return await self._plugins_operations.list_card_plugins(environment_id)

    async def list_card_plugin_store(self, environment_id: UUID) -> Result[Mapping[str, object]]:
        return await self._plugins_operations.list_card_plugin_store(environment_id)

    async def install_card_plugin(
        self, environment_id: UUID, plugin_id: str, version: str, source: str | None
    ) -> Result[Mapping[str, object]]:
        return await self._plugins_operations.install_card_plugin(environment_id, plugin_id, version, source)

    async def set_card_plugin_enabled(
        self, environment_id: UUID, plugin_id: str, enabled: bool
    ) -> Result[Mapping[str, object]]:
        return await self._plugins_operations.set_card_plugin_enabled(environment_id, plugin_id, enabled)

    async def uninstall_card_plugin(self, environment_id: UUID, plugin_id: str) -> Result[Mapping[str, object]]:
        return await self._plugins_operations.uninstall_card_plugin(environment_id, plugin_id)

    async def get_card_plugin_config(self, environment_id: UUID, plugin_id: str) -> Result[Mapping[str, object]]:
        return await self._plugins_operations.get_card_plugin_config(environment_id, plugin_id)

    async def put_card_plugin_config(
        self, environment_id: UUID, plugin_id: str, config: Mapping[str, object]
    ) -> Result[Mapping[str, object]]:
        return await self._plugins_operations.put_card_plugin_config(environment_id, plugin_id, config)

    async def _plugin_call(
        self, environment_id: UUID, operation: Callable[[EnvironmentRecord], Awaitable[Mapping[str, object]]]
    ) -> Result[Mapping[str, object]]:
        return await self._plugins_operations.plugin_call(environment_id, operation)

    async def upload_auth_file(
        self, environment_id: UUID, filename: str, content: bytes, content_type: str | None, *, replace: bool = False
    ) -> Result[EnvironmentView]:
        return await self._auth_files_operations.upload_auth_file(
            environment_id, filename, content, content_type, replace=replace
        )

    async def _upload_auth_file_locked(
        self,
        record: EnvironmentRecord,
        filename: str,
        content: bytes,
        content_type: str | None,
        pending_state: str | None,
    ) -> Result[EnvironmentView]:
        return await self._auth_files_operations.upload_auth_file_locked(
            record, filename, content, content_type, pending_state
        )

    async def download_auth_file(self, environment_id: UUID) -> Result[tuple[bytes, str, str]]:
        return await self._auth_files_operations.download_auth_file(environment_id)

    async def delete_auth_file(self, environment_id: UUID) -> Result[EnvironmentView]:
        return await self._auth_files_operations.delete_auth_file(environment_id)

    async def patch_auth_file_status(self, environment_id: UUID, disabled: bool) -> Result[EnvironmentView]:
        return await self._auth_files_operations.patch_auth_file_status(environment_id, disabled)

    async def patch_auth_file_fields(
        self, environment_id: UUID, fields: Mapping[str, object]
    ) -> Result[EnvironmentView]:
        return await self._auth_files_operations.patch_auth_file_fields(environment_id, fields)

    async def get_auth_file_models(self, environment_id: UUID) -> Result[tuple[str, ...]]:
        return await self._auth_files_operations.get_auth_file_models(environment_id)

    async def discover_model_catalog(self, environment_id: UUID) -> Result[tuple[str, ...]]:
        return await self._auth_files_operations.discover_model_catalog(environment_id)

    async def list_proxy_gateways(self) -> tuple[GatewayView, ...]:
        return await self._proxy_gateways.list_gateways()

    async def measure_proxy_gateway_delays(self) -> tuple[GatewayDelayView, ...]:
        return await self._proxy_gateways.measure_delays()

    def proxy_gateway_configuration(self) -> GatewayConfigurationView:
        return self._proxy_gateways.configuration()

    async def update_proxy_gateway_configuration(
        self, *, content: str | None = None, url: str | None = None, name: str | None = None
    ) -> GatewayConfigurationView:
        async with self._ownership.operation(OAUTH_AUTOMATION_LOCK):
            if any(record.oauth_automation_operation is not None for record in await self._repository.list()):
                raise ValueError("授权自动化运行期间不能替换出口代理配置")
            return await self._proxy_gateways.update_configuration(content=content, url=url, name=name)

    async def list_proxy_gateway_configurations(self) -> tuple[ProxyConfigurationProfileView, ...]:
        return await self._proxy_gateways.list_configuration_profiles()

    async def save_proxy_gateway_configuration(
        self, name: str, *, content: str | None = None, url: str | None = None
    ) -> ProxyConfigurationProfileView:
        return await self._proxy_gateways.save_configuration_profile(name, content=content, url=url)

    async def activate_proxy_gateway_configuration(self, profile_id: UUID) -> ProxyConfigurationProfileView:
        async with self._ownership.operation(OAUTH_AUTOMATION_LOCK):
            if any(record.oauth_automation_operation is not None for record in await self._repository.list()):
                raise ValueError("授权自动化运行期间不能切换出口代理配置")
            return await self._proxy_gateways.activate_configuration_profile(profile_id)

    @asynccontextmanager
    async def proxy_profile_operation(self, profile_id: str | None) -> AsyncGenerator[None, None]:
        async with self._proxy_gateways.profile_operation(profile_id):
            yield

    async def delete_proxy_gateway_configuration(self, profile_id: UUID) -> None:
        await self._proxy_gateways.delete_configuration_profile(profile_id)

    async def list_clash_nodes(self) -> tuple[ClashProxyNode, ...]:
        return await self._proxy_gateways.list_nodes()

    async def switch_proxy_gateway(self, port: int, node_name: str) -> GatewayView:
        profile_id: Final = self._proxy_gateways.gateway_profile_id(port)
        async with self._proxy_gateways.profile_operation(profile_id):
            records: Final = await self._repository.list()
            now: Final = utc_now()
            if any(record.proxy_profile_id == profile_id and _oauth_proxy_in_use(record, now) for record in records):
                raise ClashError("gateway cannot be changed during OAuth authorization")
            view: Final = await self._proxy_gateways.switch_gateway(port, node_name)
            await self._proxy_gateways.sync_profiles()
            return view

    async def bind_proxy_gateway_isp(self, port: int, profile_id: UUID) -> GatewayView:
        gateway_profile_id: Final = self._proxy_gateways.gateway_profile_id(port)
        async with self._proxy_gateways.profile_operation(gateway_profile_id):
            records: Final = await self._repository.list()
            now: Final = utc_now()
            if any(
                record.proxy_profile_id == gateway_profile_id and _oauth_proxy_in_use(record, now)
                for record in records
            ):
                raise ClashError("gateway cannot be changed during OAuth authorization")
            view: Final = await self._proxy_gateways.bind_isp_gateway(port, profile_id)
            await self._proxy_gateways.sync_profiles()
            return view

    async def bind_proxy_gateway_front(self, port: int, node_name: str | None) -> GatewayView:
        gateway_profile_id: Final = self._proxy_gateways.gateway_profile_id(port)
        async with self._proxy_gateways.profile_operation(gateway_profile_id):
            records: Final = await self._repository.list()
            now: Final = utc_now()
            if any(
                record.proxy_profile_id == gateway_profile_id and _oauth_proxy_in_use(record, now)
                for record in records
            ):
                raise ClashError("gateway cannot be changed during OAuth authorization")
            view: Final = await self._proxy_gateways.bind_front_node(port, node_name)
            await self._proxy_gateways.sync_profiles()
            return view

    async def probe_proxy_gateway_isp(self, port: int) -> GatewayISPProbeResult:
        gateway_profile_id: Final = self._proxy_gateways.gateway_profile_id(port)
        async with self._proxy_gateways.profile_operation(gateway_profile_id):
            return await self._proxy_gateways.probe_gateway(port)

    async def add_proxy_gateway(self) -> GatewayView:
        return await self._proxy_gateways.add_gateway()

    async def remove_proxy_gateway(self, port: int) -> None:
        gateway_profile_id: Final = self._proxy_gateways.gateway_profile_id(port)
        async with self._proxy_gateways.profile_operation(gateway_profile_id):
            records: Final = await self._repository.list()
            referenced: Final = frozenset(
                record.proxy_profile_id for record in records if record.proxy_profile_id is not None
            )
            await self._proxy_gateways.remove_gateway(port, referenced)

    async def list_gateway_environments(self) -> tuple[GatewayEnvironment, ...]:
        records: Final = await self._repository.list()
        settings: Final = await self._account_pool_settings()

        async def refresh_one(record: EnvironmentRecord) -> EnvironmentRecord:
            async with self._operation_fanout_slots:
                return await self._refresh_if_needed(record)

        refreshed: Final = await asyncio.gather(*(refresh_one(record) for record in records))
        policies: Final = () if self._policies is None else await self._policies.list()
        cooling_ids: Final = frozenset() if self._runtime_cooldowns is None else frozenset(await self._runtime_cooldowns())
        by_card: Final = {entry.card_id: entry for entry in policies}
        return tuple(
            endpoint.model_copy(
                update={
                    "routable": endpoint.routable and record.id not in cooling_ids,
                    "catalog_providers": catalog_providers(record),
                    "policy_version": stored.version,
                    "quota": routing_quota(record),
                    "model_quotas": record.model_quotas,
                    "model_cooldowns": record.model_cooldowns,
                    "model_aliases": {alias.alias: alias.target for alias in policy.model_aliases},
                    "quota_reserve_percent": policy.routing.quota_reserve_percent,
                    "quota_reserve_5h_percent": policy.routing.quota_reserve_5h_percent,
                    "quota_reserve_weekly_percent": policy.routing.quota_reserve_weekly_percent,
                    "supported_protocols": policy.transport.supported_protocols,
                    "passthrough_enabled": policy.transport.passthrough_enabled,
                    "quota_snapshot_max_age": policy.routing.quota_snapshot_max_age,
                    "quota_switch_project": effective.quota_switch_project,
                    "sse_heartbeat_interval_seconds": settings.sse_heartbeat_interval_seconds,
                    "quota_switch_preview_model": effective.quota_switch_preview_model,
                    "fallback_enabled": policy.routing.fallback_enabled,
                    "routing_weight": policy.routing.weight,
                    "routing_order": (20001 if policy.routing.is_backup else 0) - policy.routing.priority,
                    "public_models": tuple(
                        dict.fromkeys(
                            model
                            for model in (
                                *endpoint.enabled_models,
                                *(
                                    alias.alias
                                    for alias in policy.model_aliases
                                    if alias.target in endpoint.enabled_models
                                    and alias.target not in policy.excluded_models
                                ),
                            )
                            if model not in policy.excluded_models
                        )
                    ),
                }
            )
            for record in refreshed
            for endpoint in (self._gateway_environment(record),)
            for stored in (by_card.get(record.id) or PolicyView(card_id=record.id),)
            for effective in (settings_for_card(settings, record.id),)
            for policy in (effective_policy(stored.policy, effective, inherit=stored.version == 0),)
        )

    def gateway_environment(self, record: EnvironmentRecord) -> GatewayEnvironment:
        return self._gateway_environment(record)

    async def _start_authorization(
        self, record: EnvironmentRecord
    ) -> tuple[str, str, str, AuthorizationInstructionFlow, str | None, int | None, bool]:
        return await self._provisioning_operations.start_authorization(record)

    async def create_environment(
        self, request: CreateEnvironmentRequest, *, environment_id: UUID | None = None
    ) -> Result[AuthorizationView]:
        return await self._provisioning_operations.create_environment(request, environment_id=environment_id)

    async def prepare_oauth_draft(
        self, request: CreateEnvironmentRequest, environment_id: UUID,
    ) -> Result[EnvironmentRecord]:
        return await self._provisioning_operations.prepare_oauth_draft(request, environment_id)

    async def create_direct_credential_environment(
        self, request: CreateDirectCredentialEnvironmentRequest
    ) -> Result[EnvironmentView]:
        return await self._provisioning_operations.create_direct_credential_environment(request)

    async def create_auth_file_environment(
        self, request: CreateEnvironmentRequest, environment_id: UUID, filename: str, content: bytes
    ) -> Result[EnvironmentView]:
        return await self._provisioning_operations.create_auth_file_environment(
            request, environment_id, filename, content
        )

    async def pending_authorization(self, environment_id: UUID) -> Result[AuthorizationView]:
        return await self._provisioning_operations.pending_authorization(environment_id)

    def oauth_callback_target(self, record: EnvironmentRecord) -> tuple[int, str] | None:
        supplier: Final = self._channel(record).supplier(record.supplier)
        if (
            supplier.authorization_flow is not AuthorizationFlow.BROWSER_OAUTH
            or supplier.callback_port is None
            or supplier.callback_path is None
        ):
            return None
        return supplier.callback_port, supplier.callback_path

    async def resume_onboarding_oauth(self, environment_id: UUID) -> Result[AuthorizationView]:
        return await self._provisioning_operations.resume_onboarding_oauth(environment_id)

    async def create_vertex_environment(
        self, request: CreateVertexEnvironmentRequest, filename: str, content: bytes
    ) -> Result[EnvironmentView]:
        return await self._provisioning_operations.create_vertex_environment(request, filename, content)

    async def _create_direct_credential_environment(
        self,
        *,
        name: str,
        supplier: SupplierKind,
        operation_id: str | None,
        credential_content: bytes,
        write_credential: Callable[[EnvironmentChannel, EnvironmentRecord, str], Awaitable[None]],
        auth_file: bool = False,
        environment_id: UUID | None = None,
    ) -> Result[EnvironmentView]:
        return await self._provisioning_operations.provision_direct_credential_environment(
            name=name,
            supplier=supplier,
            operation_id=operation_id,
            credential_content=credential_content,
            write_credential=write_credential,
            auth_file=auth_file,
            environment_id=environment_id,
        )

    async def _wait_for_direct_credential(
        self, channel: EnvironmentChannel, record: EnvironmentRecord
    ) -> EnvironmentRecord:
        return await self._provisioning_operations.wait_for_direct_credential(channel, record)

    async def discover_openai_compatible_models(self, request: OpenAICompatibleModelDiscoveryRequest) -> Result[tuple[str, ...]]:
        return await self._provisioning_operations.discover_openai_compatible_models(request)

    async def create_openai_compatible(self, request: CreateEnvironmentRequest) -> Result[EnvironmentView]:
        return await self._provisioning_operations.create_openai_compatible(request)

    async def add_openai_compatible_credential(
        self, environment_id: UUID, request: OpenAICompatibleCredentialRequest
    ) -> Result[EnvironmentView]:
        return await self._provisioning_operations.add_openai_compatible_credential(environment_id, request)

    async def delete_openai_compatible_credential(
        self, environment_id: UUID, request: OpenAICompatibleCredentialDeleteRequest
    ) -> Result[EnvironmentView]:
        return await self._provisioning_operations.delete_openai_compatible_credential(environment_id, request)

    async def authorize_environment(
        self, environment_id: UUID, operation_id: str | None = None, *,
        require_empty: bool = False, reauthorize_email: str | None = None,
        expected_account: str | None = None, verification_model: str | None = None,
    ) -> Result[AuthorizationView]:
        return await self._authorization_operations.authorize_environment(
            environment_id, operation_id, require_empty=require_empty, reauthorize_email=reauthorize_email,
            expected_account=expected_account, verification_model=verification_model,
        )

    async def recover_oauth_for_retry(self, record: EnvironmentRecord, model: str | None = None) -> Result[EnvironmentRecord]:
        return await self._authorization_operations.recover_oauth_for_retry(record, model)

    async def _authorize_prepared(
        self, record: EnvironmentRecord, operation_id: str | None
    ) -> Result[AuthorizationView]:
        return await self._authorization_operations.authorize_prepared(record, operation_id)

    async def cancel_oauth_session(self, environment_id: UUID, operation_id: str | None = None) -> Result[EnvironmentView]:
        return await self._authorization_operations.cancel_oauth_session(environment_id, operation_id)

    async def submit_oauth_callback(
        self, callback: OAuthCallback, environment_id: UUID | None = None
    ) -> Result[EnvironmentView]:
        return await self._authorization_operations.submit_oauth_callback(callback, environment_id)

    async def _submit_oauth_callback_locked(
        self, callback: OAuthCallback, environment_id: UUID | None, record: EnvironmentRecord
    ) -> Result[EnvironmentView]:
        return await self._authorization_operations.submit_oauth_callback_locked(callback, environment_id, record)

    async def _find_by_operation_id(self, operation_id: str) -> EnvironmentRecord | None:
        return await self._authorization_operations.find_by_operation_id(operation_id)

    async def _consume_oauth_state(self, state: str, consumed_at: datetime) -> EnvironmentRecord | None:
        return await self._authorization_operations.consume_oauth_state(state, consumed_at)

    async def _persist_authorization_failure(self, record: EnvironmentRecord, message: str) -> EnvironmentRecord:
        return await self._authorization_operations.persist_authorization_failure(record, message)

    def _state_signature(self, environment_id: UUID, state: str) -> str:
        return self._authorization_operations.state_signature(environment_id, state)

    def _callback_state(self, record: EnvironmentRecord) -> str:
        return self._authorization_operations.callback_state(record)

    def _valid_state_signature(self, record: EnvironmentRecord, state: str) -> bool:
        return self._authorization_operations.valid_state_signature(record, state)

    def _authorization_view(self, record: EnvironmentRecord) -> AuthorizationView:
        return self._authorization_operations.authorization_view(record)

    async def _validate_authorized(self, record: EnvironmentRecord) -> EnvironmentRecord:
        return await self._authorization_operations.validate_authorized(record)

    async def _persist_validation_retry(self, record: EnvironmentRecord, message: str) -> EnvironmentRecord:
        return await self._authorization_operations.persist_validation_retry(record, message)

    async def _complete_authorization(self, record: EnvironmentRecord) -> Result[EnvironmentRecord]:
        return await self._authorization_operations.complete_authorization(record)

    async def _persist_cleanup_progress(
        self, record: EnvironmentRecord, progress: CleanupProgress
    ) -> EnvironmentRecord | None:
        return await self._authorization_operations.persist_cleanup_progress(record, progress)

    async def update_environment(
        self,
        environment_id: UUID,
        request: UpdateEnvironmentRequest,
        *,
        settings_profile_baselines: SettingsProfileBaselines | Literal["preserve"] = "preserve",
    ) -> Result[EnvironmentView]:
        return await self._configuration_operations.update_environment(
            environment_id, request, settings_profile_baselines=settings_profile_baselines
        )

    async def reconcile_pending_configurations(self) -> tuple[EnvironmentView, ...]:
        return await self._configuration_operations.reconcile_pending_configurations()

    async def reconcile_pending_authorizations(self) -> None:
        return await self._configuration_operations.reconcile_pending_authorizations()

    async def reconcile_pending_deletions(self) -> None:
        return await self._configuration_operations.reconcile_pending_deletions()

    async def _reconcile_configuration(self, record: EnvironmentRecord) -> Result[EnvironmentView]:
        return await self._configuration_operations.reconcile_configuration(record)

    async def _apply_and_persist_configuration(
        self, record: EnvironmentRecord, desired: EnvironmentConfiguration
    ) -> Result[EnvironmentView]:
        return await self._configuration_operations.apply_and_persist_configuration(record, desired)

    async def delete_environment(self, environment_id: UUID, operation_id: str | None = None) -> Result[None]:
        return await self._deletion_operations.delete_environment(environment_id, operation_id)

    async def _remove_compose_step(self, record: EnvironmentRecord) -> EnvironmentRecord | None:
        return await self._deletion_operations.remove_compose_step(record)

    async def _remove_directory_step(self, record: EnvironmentRecord) -> EnvironmentRecord | None:
        return await self._deletion_operations.remove_directory_step(record)

    async def _automatic_cooldown_before_update(
        self, record: EnvironmentRecord, manual_cooldown: bool
    ) -> _AutomaticCooldownState:
        return await self._configuration_operations.automatic_cooldown_before_update(record, manual_cooldown)

    async def _data_plane_health_check(self, record: EnvironmentRecord) -> bool:
        return await self._configuration_operations.data_plane_health_check(record)

    async def _refresh_if_needed(
        self,
        record: EnvironmentRecord,
        *,
        refresh_quota: bool = False,
        credential_state_changed: bool = False,
        raise_on_error: bool = False,
        wait_for_lock: bool = False,
        event_refresh: bool = False,
    ) -> EnvironmentRecord:
        if record.status not in (
            EnvironmentStatus.AWAITING_AUTHORIZATION,
            EnvironmentStatus.VALIDATING,
            EnvironmentStatus.READY,
            EnvironmentStatus.COOLING_DOWN,
            EnvironmentStatus.DISABLED,
            EnvironmentStatus.ERROR,
        ):
            return record
        if record.status is EnvironmentStatus.ERROR and not credential_state_changed:
            return record
        lock: Final = await self._lock_for(record.id)
        if lock.locked() and not wait_for_lock:
            return record
        async with lock, self._ownership.operation(record.id):
            stored: Final = await self._repository.get(record.id)
            current: Final = await self._claim_event_refresh(stored) if event_refresh else stored
            if event_refresh and current is None:
                return stored or record
            if current is None or current.status is EnvironmentStatus.DELETING:
                return current or record
            if current.email_rebinding_job_id is not None and (
                current.oauth_automation_operation is None or current.oauth_automation_operation.startswith("email-rebind:")
            ):
                return current
            if (
                current.configuration_pending
                or current.desired_configuration_version > current.observed_configuration_version
            ):
                desired: Final = current.desired_configuration or configuration_from_record(current)
                await self._apply_and_persist_configuration(current, desired)
                # 配置写入失败后必须重新读取条件持久化结果，避免旧 ready 快照掩盖不可路由状态。
                durable: Final = await self._repository.get(record.id)
                return durable or current
            if current.status == EnvironmentStatus.AWAITING_AUTHORIZATION:
                return await self._refresh_authorization(current)
            if current.status == EnvironmentStatus.VALIDATING:
                try:
                    completion: Final = await self._complete_authorization(current)
                except _AuthorizationConflict:
                    return await self._repository.get(current.id) or current
                if isinstance(completion, Failure):
                    return await self._repository.get(current.id) or current
                return completion.value
            if current.auth_file_name is None and current.channel is not ChannelKind.OPENAI_COMPATIBLE:
                return current
            channel: Final = self._channel(current)
            if not credential_state_changed and not refresh_quota:
                if _cooldown_active(current):
                    return current
                if (
                    current.channel is not ChannelKind.OPENAI_COMPATIBLE
                    and (current.automatic_cooldown or _cooldown_elapsed(current))
                    and not await channel.data_plane_health_check(current)
                ):
                    return current
            try:
                observed: Final = await channel.read_account(current, refresh_quota=refresh_quota)
            except CredentialConflict as error:
                blocked: Final = current.model_copy(
                    update={
                        "version": current.version + 1,
                        "status": EnvironmentStatus.ERROR,
                        "desired_state": EnvironmentStatus.ERROR,
                        "credential_fingerprints": (),
                        "last_error": str(error),
                        "updated_at": utc_now(),
                    }
                )
                saved_blocked: Final = await self._repository.save_if_version(blocked, current.version)
                return saved_blocked or current
            except Exception as error:
                if isinstance(error, ProviderQuotaError) and error.failures:
                    for failure in error.failures:
                        await self._log_event(
                            current,
                            "quota",
                            ProviderQuotaError((failure,), "Provider quota refresh failed"),
                        )
                else:
                    await self._log_event(current, "quota", error)
                if refresh_quota or raise_on_error:
                    raise
                return current
            # 额度刷新不能被旧冷却时间挡住，但自动恢复仍必须通过数据面探活。
            recovery_blocked: Final = (
                refresh_quota
                and current.channel is not ChannelKind.OPENAI_COMPATIBLE
                and current.enabled
                and not current.manual_cooldown
                and (current.automatic_cooldown or current.status is EnvironmentStatus.COOLING_DOWN)
                and observed.status is EnvironmentStatus.READY
                and not await channel.data_plane_health_check(observed)
            )
            refreshed: Final = observed.model_copy(
                update={
                    **(
                        {
                            "status": current.status,
                            "automatic_cooldown": current.automatic_cooldown,
                            "cooldown_until": current.cooldown_until,
                        }
                        if recovery_blocked
                        else {}
                    ),
                    "version": current.version,
                    "desired_state": current.desired_state,
                    "operation_id": current.operation_id,
                    "desired_configuration_version": current.desired_configuration_version,
                    "observed_configuration_version": current.observed_configuration_version,
                    "desired_configuration": current.desired_configuration,
                    "configuration_pending": current.configuration_pending,
                    "configuration_last_error": None,
                    "updated_at": utc_now(),
                    **(
                        {"quota_event_refresh_failures": 0, "quota_event_refresh_after": utc_now() + timedelta(seconds=60)}
                        if event_refresh and observed.quota.refresh_status not in ("partial", "failed")
                        else {}
                    ),
                }
            )
            quota_result: Final = refreshed.display_quota or refreshed.quota
            refresh_failures: Final = quota_result.refresh_failures
            saved: Final = await self._repository.save(refreshed)
            if refresh_quota and quota_result.refresh_status in ("partial", "failed") and quota_result.refresh_error:
                if refresh_failures:
                    for failure in refresh_failures:
                        await self._log_event(
                            saved,
                            "quota",
                            ProviderQuotaError((failure,), "Provider quota refresh partially failed"),
                        )
                else:
                    await self._log_event(saved, "quota", RuntimeError(quota_result.refresh_error), retryable=True)
            elif refresh_quota and quota_result.refresh_status == "complete":
                await self._log_event(saved, "quota", None)
            return saved

    async def _claim_event_refresh(self, record: EnvironmentRecord | None) -> EnvironmentRecord | None:
        if record is None or not record.enabled or record.manual_cooldown or record.status not in (
            EnvironmentStatus.READY, EnvironmentStatus.COOLING_DOWN,
        ):
            return None
        now: Final = utc_now()
        if record.quota_event_refresh_after is not None and record.quota_event_refresh_after > now:
            return None
        failures: Final = min(record.quota_event_refresh_failures + 1, 4)
        # 在现有账号操作锁内持久化尝试期限，跨 Manager 合并事件，失败也不清空旧额度。
        return await self._repository.save(record.model_copy(update={
            "quota_event_refresh_after": now + timedelta(seconds=(60, 120, 240, 300)[failures - 1]),
            "quota_event_refresh_failures": failures,
        }))

    async def _reloaded_consumed_state(self, record: EnvironmentRecord, state: str) -> EnvironmentRecord | None:
        return await self._authorization_operations.reloaded_consumed_state(record, state)

    async def _update_authorization_error(self, record: EnvironmentRecord, message: str | None) -> EnvironmentRecord:
        return await self._authorization_operations.update_authorization_error(record, message)

    async def _refresh_authorization(self, record: EnvironmentRecord) -> EnvironmentRecord:
        return await self._authorization_operations.refresh_authorization(record)

    async def _resolve_proxy(self, request: UpdateEnvironmentRequest) -> Result[str]:
        return await self._configuration_operations.resolve_proxy(request)

    def _gateway_environment(self, record: EnvironmentRecord) -> GatewayEnvironment:
        return self._channel(record).gateway(record)

    async def _lock_for(self, environment_id: UUID) -> asyncio.Lock:
        async with self._locks_guard:
            existing: Final = self._locks.get(environment_id)
            if existing is not None:
                return existing
            created: Final = asyncio.Lock()
            self._locks[environment_id] = created
            return created


def _oauth_proxy_in_use(record: EnvironmentRecord, now: datetime) -> bool:
    if record.oauth_automation_operation is not None:
        return True
    if record.authorization_flow is AuthorizationFlow.DIRECT_CREDENTIAL:
        return False
    if record.status in (EnvironmentStatus.PROVISIONING, EnvironmentStatus.VALIDATING):
        return True
    return (
        record.status is EnvironmentStatus.AWAITING_AUTHORIZATION
        and record.oauth_state is not None
        and (
            record.oauth_state_consumed_at is not None
            or (record.oauth_expires_at is not None and record.oauth_expires_at > now)
        )
    )
