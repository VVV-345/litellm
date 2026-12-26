"""本模块组装号池服务依赖，并提供生产 ASGI 应用入口。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import date
from typing import Final
from uuid import UUID

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from account_pool.access_token_fallback import AccessTokenFallbackService
from account_pool.api import create_router
from account_pool.batch.repository import PostgresBatchRepository
from account_pool.batch.service import BatchService
from account_pool.card_keys import CardKeyService
from account_pool.channels.base import UnsupportedChannelError
from account_pool.channels.cliproxyapi.client import HttpCLIProxyClient
from account_pool.channels.cliproxyapi.quota_reset import CodexResetClient
from account_pool.channels.registry import ChannelRegistry
from account_pool.clash import ClashController
from account_pool.compose_runtime import ComposeRuntime
from account_pool.config import Settings
from account_pool.controlled_oauth_browser import ControlledOAuthBrowser
from account_pool.credential_ownership import CredentialOwnership
from account_pool.credential_refresh import CredentialRefreshService
from account_pool.domain import ChannelKind, EnvironmentRecord, EnvironmentStatus
from account_pool.email_rebinding.mailbox import MailboxReader
from account_pool.email_rebinding.repository import PostgresBindingRepository
from account_pool.email_rebinding.runner import EmailBindingRunner
from account_pool.email_rebinding.service import BindingService
from account_pool.error_logs import ErrorLogService
from account_pool.feedback import FeedbackService
from account_pool.feedback.repository import PostgresFeedbackRepository
from account_pool.gateway_repository import PostgresLeaseRepository
from account_pool.gateway_service import GatewayService
from account_pool.management_repository import (
    PostgresCardKeyRepository,
    PostgresErrorLogRepository,
    initialize_management_schema,
)
from account_pool.manager_logs import ManagerLogs
from account_pool.oauth_automation.login_scripts import LoginScriptStore
from account_pool.oauth_automation.repository import PostgresAutomationRepository
from account_pool.oauth_automation.runner import AutomationRunner, fenced_operations
from account_pool.oauth_automation.service import AutomationRegistry
from account_pool.oauth_automation.worker import AutomationWorker
from account_pool.oauth_browser import OAuthBrowserSessionService, cleanup_oauth_browser_sessions
from account_pool.onboarding.repository import PostgresOnboardingRepository
from account_pool.onboarding.service import OnboardingService
from account_pool.plugins import PluginService, PostgresPluginRepository, parse_plugin_registry
from account_pool.policies import PostgresPolicyRepository
from account_pool.ports import EnvironmentRepository
from account_pool.providers.glm_quota_reset import GLMResetClient
from account_pool.proxy_catalog_repository import PostgresProxyCatalogRepository, ProxyCatalogCipher
from account_pool.proxy_catalog_service import ProxyCatalogService
from account_pool.proxy_expiry import ISPExpiryScheduler
from account_pool.proxy_gateways import ProxyGatewayService
from account_pool.quota_recovery_scheduler import QuotaRecoveryScheduler
from account_pool.quota_refresh_trigger import (  # pyright: ignore[reportMissingTypeStubs]  # The local Manager package does not publish PEP 561 stubs.
    QuotaRefreshTrigger,
)
from account_pool.quota_reset import QuotaResetService
from account_pool.quota_reset_clients import ProviderResetClient
from account_pool.quota_reset_repository import PostgresResetStore
from account_pool.quota_scheduler import QuotaRefreshScheduler, RefreshScheduler
from account_pool.reference_prices import BaseLLMReferencePriceStore
from account_pool.repository import (
    PostgresEnvironmentRepository,
    PostgresOAuthBrowserSessionRepository,
    PostgresProxyProfileRepository,
    database_pool,
)
from account_pool.service import EnvironmentService
from account_pool.settings import AccountPoolSettings, PostgresAccountPoolSettingsRepository
from account_pool.shared.secrets import EnvironmentSecretDeriver
from account_pool.storage_usage import (
    ManagerStorageCollector,
    read_active_rollout_release_ids,
    read_postgres_database_bytes,
)

_LOGGER: Final = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved: Final = settings or Settings()  # pyright: ignore[reportCallIssue]  # values come from environment
    environments: Final = PostgresEnvironmentRepository(resolved.database_url)
    profiles: Final = PostgresProxyProfileRepository(resolved.database_url)
    browser_session_repository: Final = PostgresOAuthBrowserSessionRepository(resolved.database_url)
    browser_sessions: Final = OAuthBrowserSessionService(
        browser_session_repository,
        fingerprint_key=resolved.secret_seed.encode("utf-8"),
    )
    keys: Final = CardKeyService(PostgresCardKeyRepository(resolved.database_url))
    policies: Final = PostgresPolicyRepository(resolved.database_url)
    feedback_repository: Final = PostgresFeedbackRepository(resolved.database_url)
    feedback: Final = FeedbackService(feedback_repository)
    leases: Final = PostgresLeaseRepository(resolved.database_url)
    batches: Final = PostgresBatchRepository(resolved.database_url)
    settings_repository: Final = PostgresAccountPoolSettingsRepository(resolved.database_url)
    plugin_repository: Final = PostgresPluginRepository(resolved.database_url)
    plugin_service: Final = PluginService(plugin_repository, parse_plugin_registry(resolved.plugin_registry_json))
    log_repository: Final = PostgresErrorLogRepository(resolved.database_url)
    logs: Final = ErrorLogService(log_repository, resolved.log_retention_days, settings_repository)
    manager_logs: Final = ManagerLogs(log_repository, environments)
    secrets: Final = EnvironmentSecretDeriver(resolved.secret_seed)
    proxy_catalog_repository: Final = PostgresProxyCatalogRepository(
        resolved.database_url, ProxyCatalogCipher(secrets)
    )
    cooldown_client: Final = HttpCLIProxyClient(secrets)
    ownership: Final = CredentialOwnership(resolved.database_url)
    reset_http: Final = httpx.AsyncClient(timeout=55.0, trust_env=False, transport=httpx.AsyncHTTPTransport(retries=0))
    reset_store: Final = PostgresResetStore(resolved.database_url)
    quota_reset: Final = QuotaResetService(reset_store, environments, ProviderResetClient(CodexResetClient(reset_http, secrets), GLMResetClient(reset_http, secrets)), ownership)
    quota_recovery: Final = QuotaRecoveryScheduler(environments.list, quota_reset.recover_due, resolved.quota_refresh_max_concurrency)
    channels: Final = ChannelRegistry.default(resolved, secrets, ownership, policies=policies)
    channel: Final = channels.channel(ChannelKind.CLIPROXYAPI)
    cli_proxy: Final = channel
    runtime: Final = channel
    browser_runtime: Final = ComposeRuntime(resolved, secrets, record_diagnostic=manager_logs.record)
    controller: Final = (
        ClashController(resolved.clash_controller_url, resolved.clash_secret) if resolved.clash_controller_url else None
    )
    proxy_gateways: Final = (
        ProxyGatewayService(resolved, profiles, controller, catalog=proxy_catalog_repository, ownership=ownership)
        if controller is not None
        else ProxyGatewayService.disabled(resolved, profiles, catalog=proxy_catalog_repository, ownership=ownership)
    )
    proxy_catalog: Final = ProxyCatalogService(
        proxy_catalog_repository,
        proxy_gateways.reconcile_isp_bindings,
        fetch_subscription=proxy_gateways.fetch_isp_subscription,
    )
    proxy_expiry_scheduler: Final = ISPExpiryScheduler(proxy_catalog, proxy_gateways)
    async def cleanup_browser(environment_id: UUID) -> None:
        await browser_sessions.cleanup_environment(environment_id, browser_runtime)

    service: Final = EnvironmentService(
        settings=resolved,
        repository=environments,
        runtime=runtime,
        cli_proxy=cli_proxy,
        proxy_profiles=profiles,
        secrets=secrets,
        channels=channels,
        proxy_gateways=proxy_gateways,
        error_logs=logs,
        global_settings=settings_repository,
        policies=policies,
        ownership=ownership,
        cleanup_browser=cleanup_browser,
        runtime_cooldowns=leases.cooling,
        runtime_in_flight=leases.in_flight_counts,
    )
    batch_service: Final = BatchService(
        batches,
        environments,
        service,
        policies,
        logs,
        leases,
        sync_policy=service.sync_policy,
    )
    automation_repository: Final = PostgresAutomationRepository(resolved.database_url)
    automation_http: Final = httpx.AsyncClient(timeout=60, trust_env=False, transport=httpx.AsyncHTTPTransport(retries=0))
    automation_worker: Final = AutomationWorker(browser_runtime, automation_http)

    async def _fenced_automation_operations() -> frozenset[str]:
        return fenced_operations((await automation_repository.read()).jobs)

    browser_controller: Final = ControlledOAuthBrowser(
        environments,
        profiles,
        browser_sessions,
        browser_runtime,
        service,
        ownership,
        fenced_operations=_fenced_automation_operations,
    )
    automation_registry: Final = AutomationRegistry(
        automation_repository, environments, automation_worker, secrets, ownership, profiles,
        login_scripts=LoginScriptStore(
            resolved.data_root / ".oauth-login-package.json", resolved.oauth_login_script_publish_key,
        ),
    )
    binding_repository: Final = PostgresBindingRepository(resolved.database_url)
    binding_service: Final = BindingService(binding_repository, automation_registry)
    binding_reader: Final = MailboxReader(automation_http)
    automation: Final = AutomationRunner(
        automation_registry,
        browser_controller,
        automation_worker,
        record_diagnostic=manager_logs.record,
        bound_mailboxes=binding_service,
        mailbox_reader=binding_reader,
    )
    onboarding_repository: Final = PostgresOnboardingRepository(resolved.database_url)
    onboarding_service: Final = OnboardingService(
        onboarding_repository,
        environments,
        service,
        secrets,
        automation=automation.registry,
        retry_automation_job=lambda job_id: automation.act(job_id, "retry"),
    )
    email_rebinding: Final = EmailBindingRunner(
        binding_service, automation, binding_reader,
        LoginScriptStore(resolved.data_root / ".email-rebinding-package.json", resolved.oauth_login_script_publish_key),
    )
    quota_scheduler: Final = QuotaRefreshScheduler(
        settings_repository,
        lambda: service.refresh_ready_quotas(resolved.quota_refresh_max_concurrency),
    )
    quota_trigger: Final = QuotaRefreshTrigger(service.refresh_quota_after_failure, resolved.quota_refresh_max_concurrency)
    auth_refresh_scheduler: Final = RefreshScheduler(
        settings_repository,
        service.refresh_auth_files,
        interval=lambda values: values.auth_refresh_interval_minutes,
    )
    access_fallback: Final = AccessTokenFallbackService(
        environments, policies, CodexResetClient(reset_http, secrets), ownership, leases,
    )
    reference_prices: Final = BaseLLMReferencePriceStore(resolved.data_root / ".basellm-reference-prices.json")

    async def discover_access_models() -> tuple[object, ...]:
        await service.refresh_auth_files()
        return await access_fallback.discover()

    access_discovery_scheduler: Final = RefreshScheduler(
        settings_repository, discover_access_models, interval=lambda _: 5,
    )

    async def discover_access_until_cancelled(stopped: asyncio.Event) -> None:
        try:
            await access_discovery_scheduler.track(discover_access_models, len)
        except Exception as error:
            _LOGGER.warning("Access model discovery failed: %s", error.__class__.__name__)
        await access_discovery_scheduler.run_until_cancelled(stopped)

    async def sync_global_settings(
        values: AccountPoolSettings,
        *,
        rollback_on_failure: bool = True,
    ) -> tuple[UUID, ...]:
        failed: Final = await service.sync_global_settings(values, rollback_on_failure=rollback_on_failure)
        if not failed:
            _notify_refresh_schedulers_after_settings_sync(quota_scheduler, auth_refresh_scheduler)
        return failed

    @asynccontextmanager
    async def manager_lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        resolved.data_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        await environments.initialize()
        await reset_store.initialize()
        await ownership.initialize()
        await initialize_management_schema(resolved.database_url)
        await feedback_repository.initialize()
        await proxy_catalog_repository.initialize()
        await proxy_gateways.initialize_saved_configuration()
        await policies.initialize()
        await leases.initialize()
        await batches.initialize()
        await onboarding_repository.initialize()
        await automation_repository.initialize()
        await binding_repository.initialize()
        await settings_repository.initialize()
        await plugin_repository.initialize()
        if resolved.clash_controller_url and resolved.clash_gateway_ports:
            await proxy_gateways.sync_profiles()
        try:
            await proxy_expiry_scheduler.run_once(date.today())
        except Exception as error:
            _LOGGER.warning("ISP startup reconciliation failed; periodic retry pending: %s", error.__class__.__name__)
        await cleanup_oauth_browser_sessions(browser_sessions, browser_runtime)
        records: Final = await environments.list()
        await _restore_control_plane_connections(channels, records)
        await service.refresh_auth_files()
        # 旧卡片可能在新增运行配置前已创建，启动时补一次同步以迁移插件目录等持久配置。
        try:
            failed_settings_cards: Final = await sync_global_settings(
                (await settings_repository.get()).values,
                rollback_on_failure=False,
            )
            if failed_settings_cards:
                _LOGGER.warning("Account pool startup settings sync failed for %d cards", len(failed_settings_cards))
        except Exception as error:
            _LOGGER.warning("Account pool startup settings sync failed: %s", error.__class__.__name__)
        # 启动后持续重试，Docker 或 CLIProxyAPI 短暂不可用时由后续轮次补偿。
        retry_stopped: Final = asyncio.Event()
        log_retention_task: Final = asyncio.create_task(logs.maintain(retry_stopped))
        onboarding_task: Final = asyncio.create_task(onboarding_service.run_until_cancelled(retry_stopped))
        automation_task: Final = asyncio.create_task(automation.run_until_cancelled(retry_stopped))
        binding_task: Final = asyncio.create_task(email_rebinding.run_until_cancelled(retry_stopped))
        batch_task: Final = asyncio.create_task(batch_service.run_until_cancelled(retry_stopped))
        retry_task: Final = asyncio.create_task(
            _reconcile_pending_configurations_until_cancelled(service, retry_stopped)
        )
        network_retry_task: Final = asyncio.create_task(
            _restore_control_plane_connections_until_cancelled(channels, environments, retry_stopped)
        )
        quota_refresh_task: Final = asyncio.create_task(quota_scheduler.run_until_cancelled(retry_stopped))
        quota_event_task: Final = asyncio.create_task(quota_trigger.run_until_cancelled(retry_stopped))
        quota_recovery_task: Final = asyncio.create_task(quota_recovery.run_until_cancelled(retry_stopped))
        auth_refresh_task: Final = asyncio.create_task(auth_refresh_scheduler.run_until_cancelled(retry_stopped))
        access_discovery_task: Final = asyncio.create_task(discover_access_until_cancelled(retry_stopped))
        browser_cleanup_task: Final = asyncio.create_task(
            _reap_oauth_browser_sessions_until_cancelled(browser_sessions, browser_runtime, retry_stopped)
        )
        proxy_expiry_task: Final = asyncio.create_task(proxy_expiry_scheduler.run_until_cancelled(retry_stopped))
        reference_prices_task: Final = asyncio.create_task(reference_prices.run_until_cancelled(retry_stopped))
        try:
            yield
        finally:
            retry_stopped.set()
            retry_task.cancel()
            network_retry_task.cancel()
            log_retention_task.cancel()
            batch_task.cancel()
            onboarding_task.cancel()
            automation_task.cancel()
            binding_task.cancel()
            quota_refresh_task.cancel()
            quota_event_task.cancel()
            quota_recovery_task.cancel()
            auth_refresh_task.cancel()
            access_discovery_task.cancel()
            browser_cleanup_task.cancel()
            proxy_expiry_task.cancel()
            reference_prices_task.cancel()
            await asyncio.gather(log_retention_task, return_exceptions=True)
            await asyncio.gather(batch_task, return_exceptions=True)
            await asyncio.gather(onboarding_task, return_exceptions=True)
            await asyncio.gather(automation_task, return_exceptions=True)
            await asyncio.gather(binding_task, return_exceptions=True)
            binding_reader.close()
            await asyncio.gather(quota_refresh_task, return_exceptions=True)
            await asyncio.gather(quota_event_task, return_exceptions=True)
            await asyncio.gather(quota_recovery_task, return_exceptions=True)
            await asyncio.gather(auth_refresh_task, return_exceptions=True)
            await asyncio.gather(access_discovery_task, return_exceptions=True)
            await asyncio.gather(browser_cleanup_task, return_exceptions=True)
            await asyncio.gather(proxy_expiry_task, return_exceptions=True)
            await asyncio.gather(reference_prices_task, return_exceptions=True)
            try:
                await retry_task
            except asyncio.CancelledError:
                pass
            try:
                await network_retry_task
            except asyncio.CancelledError:
                pass
            for kind in (ChannelKind.OPENAI_COMPATIBLE, ChannelKind.CLIPROXYAPI):
                try:
                    await channels.channel(kind).close()
                except UnsupportedChannelError:
                    continue
            if controller is not None:
                await controller.aclose()
            await cooldown_client.close()
            await reset_http.aclose()
            await automation_http.aclose()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        async with database_pool(
            resolved.database_url,
            max_size=resolved.database_pool_max_size,
            operation_max_size=resolved.database_operation_pool_max_size,
        ), manager_lifespan(application):
            yield

    app: Final = FastAPI(title="LiteLLM Account Pool Manager", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(PoolTimeout)
    async def database_busy(_: Request, _error: PoolTimeout) -> JSONResponse:
        return JSONResponse(
            {"detail": "Account pool database is busy; retry later"}, status_code=503, headers={"Retry-After": "1"}
        )

    app.include_router(
        create_router(
            service,
            resolved.manager_token,
            keys=keys,
            logs=logs,
            environments=environments,
            policies=policies,
            gateway_service=GatewayService(
                keys,
                environments,
                policies,
                leases,
                logs,
                service.gateway_environment,
                settings_repository,
                ownership,
                model_cooldowns=cooldown_client.read_model_cooldowns,
                on_quota_exhausted=quota_trigger.submit,
                on_api_completed=reset_store.confirm_api_call,
            ),
            batch_service=batch_service,
            onboarding_service=onboarding_service,
            settings=settings_repository,
            plugins=plugin_service,
            sync_settings=sync_global_settings,
            sync_policy=service.sync_policy,
            quota_scheduler=quota_scheduler,
            auth_refresh_scheduler=auth_refresh_scheduler,
            proxy_profiles=profiles,
            proxy_catalog=proxy_catalog,
            browser_sessions=browser_sessions,
            browser_runtime=browser_runtime,
            browser_controller=browser_controller,
            automation=automation,
            email_rebinding=email_rebinding,
            manager_logs=manager_logs,
            feedback=feedback,
            quota_reset=quota_reset,
            access_token_fallback=access_fallback,
            ownership=ownership,
            credential_refresh=CredentialRefreshService(environments, ownership, CodexResetClient(reset_http, secrets)),
            reference_prices=reference_prices,
            storage_usage=ManagerStorageCollector(
                resolved.data_root,
                database_size_reader=lambda: read_postgres_database_bytes(resolved.database_url),
                environment_reader=environments.list,
                active_rollout_release_ids_reader=lambda: read_active_rollout_release_ids(resolved.database_url),
            ),
        )
    )
    return app


def main() -> None:
    uvicorn.run(create_app(), host="0.0.0.0", port=8091)


def _notify_refresh_schedulers_after_settings_sync(
    quota_scheduler: QuotaRefreshScheduler,
    auth_refresh_scheduler: RefreshScheduler,
) -> None:
    quota_scheduler.settings_changed()
    auth_refresh_scheduler.settings_changed()


async def _reconcile_pending_configurations_until_cancelled(
    service: EnvironmentService,
    stopped: asyncio.Event,
    retry_seconds: float = 5.0,
) -> None:
    while not stopped.is_set():
        try:
            await service.reconcile_pending_configurations()
            await service.reconcile_pending_authorizations()
            await service.reconcile_pending_deletions()
        except Exception as error:
            _LOGGER.warning("Account pool configuration reconcile failed: %s", error.__class__.__name__)
        try:
            await asyncio.wait_for(stopped.wait(), timeout=retry_seconds)
        except TimeoutError:
            continue


async def _restore_control_plane_connections_until_cancelled(
    channels: ChannelRegistry,
    repository: EnvironmentRepository,
    stopped: asyncio.Event,
    retry_seconds: float = 60.0,
) -> None:
    while not stopped.is_set():
        try:
            await asyncio.wait_for(stopped.wait(), timeout=retry_seconds)
            continue
        except TimeoutError:
            pass
        try:
            records: Final = await repository.list()
            await _restore_control_plane_connections(channels, records)
        except Exception as error:
            _LOGGER.warning("Account pool network reconcile failed: %s", error.__class__.__name__)


async def _reap_oauth_browser_sessions_until_cancelled(
    sessions: OAuthBrowserSessionService,
    runtime: ComposeRuntime,
    stopped: asyncio.Event,
    retry_seconds: float = 5.0,
) -> None:
    while not stopped.is_set():
        try:
            await cleanup_oauth_browser_sessions(sessions, runtime)
        except Exception as error:
            _LOGGER.warning("OAuth browser cleanup failed: %s", error.__class__.__name__)
        try:
            await asyncio.wait_for(stopped.wait(), timeout=retry_seconds)
        except TimeoutError:
            continue


async def _restore_control_plane_connections(
    channels: ChannelRegistry,
    records: tuple[EnvironmentRecord, ...],
) -> None:
    targets: Final = tuple(
        record
        for record in records
        if record.status is not EnvironmentStatus.DELETING and record.channel is ChannelKind.CLIPROXYAPI
    )
    if not targets:
        return
    try:
        channel: Final = channels.channel(ChannelKind.CLIPROXYAPI)
    except UnsupportedChannelError:
        return
    missing_lookup: Final = getattr(channel, "missing_control_plane_connections", None)
    target_ids: Final = tuple(record.id for record in targets)
    missing_ids = (
        frozenset(await missing_lookup(target_ids))
        if callable(missing_lookup)
        else frozenset(target_ids)
    )
    if not missing_ids:
        return
    ensure_shared: Final = getattr(channel, "ensure_runtime_network_connected", None)
    restore_one = channel.ensure_control_plane_connections
    if callable(ensure_shared):
        try:
            await ensure_shared()
        except Exception as error:
            _LOGGER.warning("Failed to restore shared account pool runtime network: %s", error.__class__.__name__)
            if not callable(getattr(channel, "ensure_legacy_control_plane_connections", None)):
                return
        else:
            if callable(missing_lookup):
                missing_ids = frozenset(await missing_lookup(target_ids))
                if not missing_ids:
                    return
        restore_one = getattr(channel, "ensure_legacy_control_plane_connections", restore_one)
    semaphore: Final = asyncio.Semaphore(2)

    async def restore(record: EnvironmentRecord) -> None:
        async with semaphore:
            try:
                await restore_one(record.id)
            except UnsupportedChannelError:
                return
            except Exception as error:
                _LOGGER.warning("Failed to restore account pool network for %s: %s", record.id, error.__class__.__name__)

    await asyncio.gather(*(restore(record) for record in targets if record.id in missing_ids))
