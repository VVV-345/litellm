"""本模块管理卡片绑定、租约及请求事件，真实请求由 LiteLLM 网关直接发送到账号容器。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Final, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response

from account_pool.application.effective_policy import effective_policy
from account_pool.application.quota_state import routing_quota, routing_quota_state
from account_pool.card_keys import CardKeyService
from account_pool.credential_ownership import CredentialOwnership
from account_pool.domain import (
    ChannelKind,
    EnvironmentRecord,
    EnvironmentStatus,
    GatewayEnvironment,
    ModelCooldown,
    utc_now,
)
from account_pool.error_logs import MODEL_REQUEST_OPERATION, ErrorLogRecord, ErrorLogService
from account_pool.gateway_contracts import (
    AcquireRejected,
    AcquireRequest,
    Candidate,
    CandidateModelCooldown,
    CandidateModelQuota,
    CandidateQuotaWindow,
    FinishRequest,
    Lease,
    LogStatusRequest,
    Resolution,
    ResolveRequest,
)
from account_pool.gateway_repository import LeaseRepository
from account_pool.policies import CodexPolicy, PolicyRepository, PolicyView
from account_pool.ports import EnvironmentRepository
from account_pool.settings import (
    AccountPoolSettings,
    AccountPoolSettingsRepository,
    settings_for_card,
    streaming_mode_for_card,
)


class GatewayService:
    def __init__(
        self,
        keys: CardKeyService,
        environments: EnvironmentRepository,
        policies: PolicyRepository,
        leases: LeaseRepository,
        logs: ErrorLogService,
        gateway: Callable[[EnvironmentRecord], GatewayEnvironment],
        settings: AccountPoolSettingsRepository | None = None,
        ownership: CredentialOwnership | None = None,
        model_cooldowns: Callable[[EnvironmentRecord], Awaitable[tuple[ModelCooldown, ...]]] | None = None,
        on_quota_exhausted: Callable[[UUID], None] | None = None,
        on_api_completed: Callable[[Lease, FinishRequest], Awaitable[None]] | None = None,
    ) -> None:
        self.keys: Final = keys
        self.environments: Final = environments
        self.policies: Final = policies
        self.leases: Final = leases
        self.logs: Final = logs
        self.gateway: Final = gateway
        self.settings: Final = settings
        self.ownership: Final = ownership
        self.model_cooldowns: Final = model_cooldowns
        self.on_quota_exhausted: Final = on_quota_exhausted
        self.on_api_completed: Final = on_api_completed

    async def _authenticate_card(
        self,
        *,
        card_key: str | None,
        trusted_card_id: UUID | None,
        trusted_key_id: UUID | None,
        binding_id: UUID | None,
    ) -> tuple[UUID, UUID, bool]:
        key: Final = await self.keys.authenticate(card_key) if card_key else None
        trusted: Final = trusted_card_id is not None and trusted_key_id is not None
        if key is None and not trusted:
            raise HTTPException(401, "Invalid or revoked account pool key")
        card_id: Final = key.card_id if key is not None else trusted_card_id
        key_id: Final = key.key_id if key is not None else trusted_key_id
        if card_id is None or key_id is None:
            raise HTTPException(401, "Missing account pool identity")
        if trusted and binding_id is not None:
            key_status: Final = await self.keys.status(card_id)
            if key_status is None or key_status.key_id != binding_id or key_status.revoked_at is not None:
                raise HTTPException(401, "Card key binding was revoked")
        return card_id, key_id, trusted

    async def resolve(self, request: ResolveRequest) -> Resolution:
        card_id, key_id, trusted = await self._authenticate_card(
            card_key=request.card_key,
            trusted_card_id=request.trusted_card_id,
            trusted_key_id=request.trusted_key_id,
            binding_id=request.binding_id,
        )
        card: Final = await self.environments.get(card_id)
        if (
            card is None
            or not card.enabled
            or card.manual_cooldown
            or card.status.value == "deleting"
            or card.configuration_pending
        ):
            raise HTTPException(403, "Account pool card is disabled or unavailable")
        policy: Final = await self.policies.get(card.id)
        global_settings: Final = None if self.settings is None else (await self.settings.get()).values
        effective_settings: Final = None if global_settings is None else settings_for_card(global_settings, card.id)
        effective_card_policy: Final = effective_policy(
            policy.policy,
            effective_settings,
            inherit=policy.version == 0,
        )
        cooling: Final = await self.leases.cooling()
        scope: Final = (
            await self.environments.list()
            if effective_card_policy.routing.fallback_enabled and not trusted
            else (card,)
        )
        eligible: Final = tuple(
            member
            for member in scope
            if member.channel == card.channel
            and member.supplier == card.supplier
            and member.enabled
            and not member.manual_cooldown
            and not member.configuration_pending
            and member.id not in cooling
            and self.gateway(member).routable
        )
        owned: Final = (
            await self.ownership.owns_many({member.id: member.credential_fingerprints for member in eligible})
            if self.ownership is not None
            else frozenset(member.id for member in eligible)
        )
        members: Final = tuple(member for member in eligible if member.id in owned)
        other_card_ids: Final = tuple(member.id for member in members if member.id != card.id)
        other_policies: Final = await self.policies.get_many(other_card_ids) if other_card_ids else ()
        candidate_policies: Final = {
            view.card_id: view
            for view in (policy, *other_policies)
        }
        candidates: Final = tuple(
            [await self.candidate(member, global_settings, candidate_policies[member.id]) for member in members]
        )
        binding: Final = binding_hash(key_id, request.session_hash) if policy.policy.routing.session_affinity else None
        streaming_mode: Final = (
            "inherit" if global_settings is None else streaming_mode_for_card(global_settings, card.id)
        )
        websocket_enabled: Final = _websocket_enabled(
            policy.policy.transport.websocket,
            effective_settings.websocket_enabled if effective_settings is not None else False,
        )
        return Resolution(
            card_id=card.id,
            key_id=key_id,
            card_version=card.version,
            policy_version=policy.version,
            policy=effective_card_policy,
            candidates=candidates,
            full_logging_enabled=global_settings.full_logging_enabled if global_settings else False,
            full_log_skip_failed=global_settings.full_log_skip_failed if global_settings else False,
            full_log_success_enabled=global_settings.full_log_success_enabled if global_settings else True,
            full_log_sample_percent=global_settings.full_log_sample_percent if global_settings else 100,
            full_log_max_body_kb=global_settings.full_log_max_body_kb if global_settings else 16384,
            full_log_max_storage_mb=global_settings.full_log_max_storage_mb if global_settings else 0,
            log_redact_fields=global_settings.log_redact_fields if global_settings else (),
            full_log_retention_days=global_settings.full_log_retention_days if global_settings else 30,
            sticky_account_id=await self.leases.sticky(binding),
            streaming_mode=streaming_mode,
            sse_heartbeat_interval_seconds=global_settings.sse_heartbeat_interval_seconds if global_settings else None,
            websocket_enabled=websocket_enabled,
            enabled_models=self.gateway(card).enabled_models,
        )

    async def candidate(
        self,
        record: EnvironmentRecord,
        global_settings: AccountPoolSettings | None = None,
        policy_view: PolicyView | None = None,
    ) -> Candidate:
        endpoint: Final = self.gateway(record)
        policy: Final = policy_view if policy_view is not None else await self.policies.get(record.id)
        effective_settings: Final = (
            settings_for_card(global_settings, record.id) if global_settings is not None else None
        )
        configured_policy: Final = effective_policy(
            policy.policy,
            effective_settings,
            inherit=policy.version == 0,
        )
        candidate_policy: Final = (
            configured_policy.model_copy(
                update={
                    "routing": configured_policy.routing.model_copy(
                        update={"priority": record.openai_compatible.priority}
                    )
                }
            )
            if policy.version == 0 and record.openai_compatible is not None
            else configured_policy
        )
        now: Final = utc_now()
        quota: Final = routing_quota(record)
        remaining, observed = routing_quota_state(quota, now)
        return Candidate(
            id=record.id,
            channel=record.channel,
            supplier=record.supplier,
            environment_version=record.version,
            policy_version=policy.version,
            enabled_models=(
                endpoint.enabled_models
                if record.access_token_fallback.failure_source != "refresh"
                or (
                    (candidate_policy.codex or CodexPolicy()).allow_valid_access_after_refresh_failure
                    and (policy.version == 0 or policy.runtime_status == "synced")
                )
                else ()
            ),
            proxy_endpoint=record.proxy_profile_id or "default",
            api_base=endpoint.api_base,
            api_key=endpoint.api_key,
            credentials=endpoint.credentials,
            headers=endpoint.headers,
            model_prefix=endpoint.model_prefix,
            concurrency_limit=endpoint.concurrency_limit,
            policy=candidate_policy,
            remaining_percent=remaining,
            quota_observed_at=observed,
            quota_windows=tuple(CandidateQuotaWindow.model_validate(w.model_dump()) for w in quota.windows),
            quota_refresh_status=quota.refresh_status,
            extra_usage_enabled=quota.extra_usage_enabled,
            model_quotas=tuple(
                CandidateModelQuota(
                    model=item.model,
                    remaining_percent=remaining,
                    observed_at=observed,
                    refresh_status=item.quota.refresh_status,
                    extra_usage_enabled=item.quota.extra_usage_enabled,
                    windows=tuple(CandidateQuotaWindow.model_validate(w.model_dump()) for w in item.quota.windows),
                )
                for item in record.model_quotas
                if item.quota.windows
                for remaining, observed in (routing_quota_state(item.quota, now),)
            ),
            model_cooldowns=tuple(
                CandidateModelCooldown.model_validate(item.model_dump()) for item in record.model_cooldowns
            ),
            plan_type=quota.plan_type,
            auth_file_plan_type=quota.auth_file_plan_type,
            subscription_active_until=quota.subscription_active_until,
            websocket_enabled=_websocket_enabled(
                policy.policy.transport.websocket,
                effective_settings.websocket_enabled if effective_settings is not None else False,
            ),
        )

    async def acquire(self, request: AcquireRequest) -> Lease:
        # 仅加载源卡与目标卡，避免高并发 acquire 阶段重复扫描全池卡片与所有策略。
        card_id, key_id, trusted = await self._authenticate_card(
            card_key=request.card_key,
            trusted_card_id=request.trusted_card_id,
            trusted_key_id=request.trusted_key_id,
            binding_id=request.binding_id,
        )
        card: Final = await self.environments.get(card_id)
        if (
            card is None
            or not card.enabled
            or card.manual_cooldown
            or card.status.value == "deleting"
            or card.configuration_pending
        ):
            raise HTTPException(403, "Account pool card is disabled or unavailable")
        card_policy_view: Final = await self.policies.get(card.id)
        global_settings: Final = None if self.settings is None else (await self.settings.get()).values
        effective_settings: Final = None if global_settings is None else settings_for_card(global_settings, card.id)
        effective_card_policy: Final = effective_policy(
            card_policy_view.policy,
            effective_settings,
            inherit=card_policy_view.version == 0,
        )
        same_card: Final = request.account_id == card.id
        target: Final = card if same_card else await self.environments.get(request.account_id)
        in_scope: Final = (
            target is not None
            and (
                same_card
                or (
                    effective_card_policy.routing.fallback_enabled
                    and not trusted
                    and target.channel == card.channel
                    and target.supplier == card.supplier
                )
            )
            and target.enabled
            and not target.manual_cooldown
            and not target.configuration_pending
            and self.gateway(target).routable
        )
        owned: Final = (
            in_scope
            and target is not None
            and (
                self.ownership is None
                or await self.ownership.owns(target.id, target.credential_fingerprints)
            )
        )
        if not in_scope or not owned or target is None:
            if same_card:
                raise HTTPException(409, detail=AcquireRejected(reason="cooldown").model_dump(exclude_defaults=True))
            raise HTTPException(403, "Account is outside the card scope or unavailable")
        target_policy_view: Final = card_policy_view if same_card else await self.policies.get(target.id)
        candidate: Final = await self.candidate(target, global_settings, target_policy_view)
        card_enabled_models: Final = self.gateway(card).enabled_models
        if request.model not in candidate.enabled_models:
            raise HTTPException(403, "Account is outside the card scope or unavailable")
        if request.model not in card_enabled_models:
            raise HTTPException(403, "Model is outside the originating card scope")
        if request.model in effective_card_policy.excluded_models or request.model in candidate.policy.excluded_models:
            raise HTTPException(403, "Model is excluded")
        if card.version != request.card_version or card_policy_view.version != request.policy_version:
            raise HTTPException(409, "Card configuration changed")
        if (
            candidate.environment_version != request.account_version
            or candidate.policy_version != request.account_policy_version
        ):
            raise HTTPException(409, "Account configuration changed")
        resolution: Final = Resolution(
            card_id=card.id,
            key_id=key_id,
            card_version=card.version,
            policy_version=card_policy_view.version,
            policy=effective_card_policy,
            candidates=(candidate,),
            enabled_models=card_enabled_models,
        )
        binding: Final = (
            binding_hash(resolution.key_id, request.session_hash)
            if resolution.policy.routing.session_affinity
            else None
        )
        lease: Final = await self.leases.acquire(request, resolution, candidate, binding)
        if isinstance(lease, AcquireRejected):
            raise HTTPException(409, detail=lease.model_dump(mode="json", exclude_defaults=True))
        return lease

    async def finish(self, request: FinishRequest) -> None:
        lease: Final = await self.leases.get(request.lease_id)
        if lease is None:
            return
        # 瞬时失败的同卡预算由网关持有，不能用持久冷却提前阻断下一次已获准的重试。
        request_scoped: Final = _request_scoped_failure(request)
        observed_delay: Final = (
            await self.cooldown_delay(lease) if request.http_status >= 400 and not request_scoped else 0
        )
        failed: Final = request.http_status >= 400
        category: Final = (
            "authentication"
            if request.http_status == 401
            else "authorization"
            if request.http_status == 403
            else "rate_limit"
            if request.http_status == 429
            else "timeout"
            if request.http_status == 504
            else "connection"
            if request.stage == "connection"
            else "upstream"
            if failed
            else None
        )
        now: Final = utc_now()
        input_total: Final = (
            (request.input_tokens or 0)
            + (request.cache_read_input_tokens or 0)
            + (request.cache_creation_input_tokens or 0)
            if request.endpoint.endswith("/messages")
            else request.input_tokens
        )
        event: Final = ErrorLogRecord(
            event_id=lease.lease_id,
            occurred_at=lease.started_at,
            finished_at=now,
            channel=lease.channel,
            supplier=lease.supplier,
            card_id=lease.card_id,
            environment_id=lease.account_id,
            account_id=lease.account_id,
            card_key_id=lease.key_id,
            request_id=lease.request_id,
            attempt=lease.attempt,
            operation=MODEL_REQUEST_OPERATION,
            stage=request.stage,
            model=lease.model,
            reasoning_effort=request.reasoning_effort,
            reasoning_budget_tokens=request.reasoning_budget_tokens,
            endpoint=request.endpoint,
            method=request.method,
            error_category=category,
            severity="error" if failed else "info",
            http_status=request.http_status,
            upstream_code=request.upstream_code,
            retryable=request.retryable,
            retry_count=lease.attempt - 1,
            switched_account=request.switched_account,
            next_account_id=request.next_account_id,
            message=request.message,
            detail=request.detail,
            duration_ms=max(0, int((now - lease.started_at).total_seconds() * 1000)),
            final_status="retrying" if request.retryable else "failed" if failed else "succeeded",
            input_tokens=request.input_tokens,
            output_tokens=request.output_tokens,
            cache_read_input_tokens=request.cache_read_input_tokens,
            cache_creation_input_tokens=request.cache_creation_input_tokens,
            # 原生 Messages 的输入不含缓存，OpenAI-compatible 的输入已经包含缓存。
            cache_rate=(
                None
                if failed
                or request.retryable
                or request.input_tokens is None
                or not input_total
                or request.cache_read_input_tokens is None
                or request.cache_read_input_tokens > input_total
                else request.cache_read_input_tokens / input_total
            ),
            routing_reason=lease.routing_reason,
            cost_usd=request.cost_usd,
            session_id=request.session_id,
            proxy_endpoint=request.proxy_endpoint,
            cost_source=request.cost_source,
            cost_details=request.cost_details,
            full_log_state=request.full_log_state,
            spend_sync_state=request.spend_sync_state,
        )
        # 仅无明确权限码的偶发 403 缩短等待。认证、计费和明确拒绝保持原冷却。
        cooldown: Final = (
            max(request.retry_after_seconds, 60 if request.http_status == 403 and not request.upstream_code else 300)
            if request.http_status in (401, 402, 403) and not request_scoped else 0
        )
        budget_input_tokens: Final = (
            input_total
            if request.input_tokens is not None
            or request.cache_read_input_tokens is not None
            or request.cache_creation_input_tokens is not None
            else None
        )
        actual_tokens: Final = (
            0
            if failed
            else budget_input_tokens + request.output_tokens
            if budget_input_tokens is not None and request.output_tokens is not None
            else lease.reserved_tokens
            if lease.budget_enabled
            else None
        )
        # 先原子结算预算和冷却再写日志，慢日志也不能占住并发租约。
        await self.leases.release(
            lease,
            cooldown,
            actual_tokens,
            model_cooldown_seconds=0
            if request_scoped
            else max(
                observed_delay,
                request.model_cooldown_seconds,
                request.retry_after_seconds,
                60
                if request.http_status == 429 and request.failure_reason is None
                else 60
                if request.failure_reason == "model_unavailable"
                else 15
                if request.failure_reason == "upstream_unavailable"
                else 15
                if request.failure_reason == "rate_limit"
                else 0,
            ),
            model_succeeded=not failed,
            timeout_failure=request.http_status == 504,
            clear_sessions=request.failure_reason in ("quota_exhausted", "account_unavailable", "subscription_expired"),
            failure_reason=request.failure_reason or ("rate_limit" if request.http_status == 429 else None),
        )
        if request.failure_reason == "quota_exhausted" and self.on_quota_exhausted is not None:
            try:
                self.on_quota_exhausted(lease.account_id)
            except Exception as error:
                logging.getLogger(__name__).warning("Quota refresh enqueue failed: %s", type(error).__name__)
        # 日志写入失败不能阻断卡片状态恢复和成功完成回调；日志异常在业务恢复后再抛出。
        try:
            await self.logs.repository.append(event)
        except Exception:
            await self._settle_post_release(lease, request, cooldown, request_scoped)
            raise
        await self._settle_post_release(lease, request, cooldown, request_scoped)

    async def _settle_post_release(
        self,
        lease: Lease,
        request: FinishRequest,
        cooldown: int,
        request_scoped: bool,
    ) -> None:
        if lease.recovery_version is not None and not request_scoped:
            try:
                await self._settle_recovery(lease, request, cooldown)
            except Exception as error:
                logging.getLogger(__name__).warning("Card recovery persistence failed: %s", type(error).__name__)
        if request.completed_successfully and self.on_api_completed is not None:
            try:
                await self.on_api_completed(lease, request)
            except Exception as error:
                logging.getLogger(__name__).warning("Quota call verification persistence failed: %s", type(error).__name__)

    async def _settle_recovery(self, lease: Lease, request: FinishRequest, cooldown: int) -> None:
        record: Final = await self.environments.get(lease.account_id)
        if (
            record is None or record.version != lease.recovery_version or not record.enabled
            or record.manual_cooldown or record.configuration_pending or record.oauth_automation_operation
            or record.email_rebinding_job_id or lease.model not in record.enabled_models
        ):
            return
        now: Final = utc_now()
        if (
            record.channel is ChannelKind.OPENAI_COMPATIBLE and record.status is EnvironmentStatus.COOLING_DOWN
            and record.automatic_cooldown and record.cooldown_until is not None and record.cooldown_until <= lease.started_at
        ):
            if not request.completed_successfully and request.http_status < 400:
                return
            status: Final = EnvironmentStatus.READY if request.completed_successfully else EnvironmentStatus.COOLING_DOWN
            delay: Final = max(15, cooldown, request.model_cooldown_seconds, request.retry_after_seconds)
            updated = record.model_copy(update={
                "status": status, "automatic_cooldown": not request.completed_successfully,
                "cooldown_until": None if request.completed_successfully else now + timedelta(seconds=delay),
            })
        elif (
            request.completed_successfully and record.status is EnvironmentStatus.READY
            and record.oauth_verification_pending and record.oauth_model_check_deferred
        ):
            updated = record.model_copy(update={"oauth_verification_pending": False, "oauth_model_check_deferred": False})
        else:
            return
        await self.environments.save_if_version(
            updated.model_copy(update={"version": record.version + 1, "updated_at": now}), record.version
        )

    async def log_status(self, request: LogStatusRequest) -> None:
        if not await self.logs.repository.update_persistence(request):
            raise HTTPException(404, "Completion event was not recorded")

    async def cooldown_delay(self, lease: Lease) -> int:
        if self.model_cooldowns is None or lease.channel != ChannelKind.CLIPROXYAPI:
            return 0
        try:
            async with asyncio.timeout(3):
                record: Final = await self.environments.get(lease.account_id)
                if record is None:
                    return 0
                observed: Final = await self.model_cooldowns(record)
            return min(
                86400,
                max(
                    0,
                    max(
                        (
                            math.ceil((item.retry_at - utc_now()).total_seconds())
                            for item in observed
                            if item.model == lease.model
                        ),
                        default=0,
                    ),
                ),
            )
        except Exception:
            # 状态同步失败不能阻止租约释放，仍使用转发层报告的保守冷却。
            return 0


_CAPACITY_UPSTREAM_CODES: Final = frozenset(("server_is_overloaded", "overloaded_error", "overloaded"))
_CLOUDFLARE_BOT_BLOCK_CODE: Final = "cloudflare_1010"


def _request_scoped_failure(request: FinishRequest) -> bool:
    if (
        request.http_status == 403
        and request.failure_reason == "upstream_unavailable"
        and request.upstream_code == _CLOUDFLARE_BOT_BLOCK_CODE
    ):
        return True
    if request.failure_reason in ("request_rejected", "policy_rejected"):
        return True
    if (
        request.failure_reason in ("rate_limit", "upstream_unavailable")
        and request.retryable
        and not request.switched_account
    ):
        return True
    return request.failure_reason == "upstream_unavailable" and request.upstream_code in _CAPACITY_UPSTREAM_CODES


def binding_hash(key_id: UUID, session_hash: str | None) -> str | None:
    if session_hash is None:
        return None
    return hashlib.sha256(f"{key_id}:{session_hash}".encode()).hexdigest()


def _websocket_enabled(mode: Literal["inherit", "enabled", "disabled"], inherited: bool) -> bool:
    return inherited if mode == "inherit" else mode == "enabled"


def create_gateway_router(service: GatewayService, authorize: Callable[..., None]) -> APIRouter:
    router: Final = APIRouter(
        prefix="/api/internal/gateway", dependencies=[Depends(authorize)], include_in_schema=False
    )

    async def resolve(request: ResolveRequest, response: Response) -> Resolution:
        response.headers["Cache-Control"] = "no-store"
        return await service.resolve(request)

    async def acquire(request: AcquireRequest) -> Lease:
        return await service.acquire(request)

    async def finish(request: FinishRequest) -> None:
        await service.finish(request)

    async def log_status(request: LogStatusRequest) -> None:
        await service.log_status(request)

    router.add_api_route("/resolve", resolve, methods=["POST"])
    router.add_api_route("/acquire", acquire, methods=["POST"])
    router.add_api_route("/finish", finish, methods=["POST"], status_code=204)
    router.add_api_route(
        "/log-status", log_status,
        methods=["POST"],  # mutable-ok: LIT002 FastAPI 的 methods 参数要求 list[str]，不共享业务状态。
        status_code=204,
    )
    return router
