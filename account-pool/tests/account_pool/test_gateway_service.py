"""本文件验证控制面拒绝越权账号、旧 Key、旧策略和禁用卡片，并持久化请求结果。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Final, Literal
from uuid import UUID, uuid4

import pytest
from account_pool.card_keys import CardKeyService
from account_pool.credential_ownership import CredentialOwnership
from account_pool.domain import (
    AccessTokenFallbackStatus,
    ChannelKind,
    EnvironmentRecord,
    EnvironmentStatus,
    GatewayEnvironment,
    ModelCooldown,
    ModelQuotaSnapshot,
    OpenAICompatibleConfiguration,
    QuotaSnapshot,
    QuotaWindow,
    SupplierKind,
    utc_now,
)
from account_pool.error_logs import ErrorLogRecord, ErrorLogService
from account_pool.gateway_contracts import (
    AcquireRejected,
    AcquireRequest,
    Candidate,
    FinishRequest,
    Lease,
    Resolution,
    ResolveRequest,
)
from account_pool.gateway_service import GatewayService, binding_hash
from account_pool.policies import AccountPolicy, CodexPolicy, PolicyUpdate, PolicyView, RoutingPolicy
from account_pool.result import Success
from account_pool.settings import (
    AccountPoolSettings,
    AccountPoolSettingsHistoryEntry,
    AccountPoolSettingsUpdate,
    AccountPoolSettingsView,
    NetworkSettingsProfile,
    NetworkSettingsValues,
    StreamingSettingsProfile,
    StreamingSettingsValues,
)
from fastapi import HTTPException
from test_account_pool import MemoryRepository, _record, _settings
from test_management import MemoryKeys, MemoryLogs, MemoryPolicies


class MemoryLeases:
    def __init__(self) -> None:
        self.leases: dict[UUID, Lease] = {}
        self.bindings: dict[str, UUID] = {}
        self.cooled: tuple[UUID, ...] = ()
        self.model_cooldowns: dict[tuple[UUID, str], int] = {}
        self.settled_tokens: dict[UUID, int] = {}
        self.timeout_failures: tuple[tuple[UUID, str], ...] = ()
        self.failure_reasons: tuple[str | None, ...] = ()

    async def sticky(self, binding_hash: str | None) -> UUID | None:
        return self.bindings.get(binding_hash) if binding_hash else None

    async def cooling(self) -> tuple[UUID, ...]:
        return self.cooled

    async def clear_cooldown(self, account_id: UUID) -> None:
        self.cooled = tuple(identifier for identifier in self.cooled if identifier != account_id)

    async def acquire(
        self,
        request: AcquireRequest,
        resolution: Resolution,
        candidate: Candidate,
        binding_hash: str | None,
    ) -> Lease | AcquireRejected:
        if (
            binding_hash
            and binding_hash in self.bindings
            and self.bindings[binding_hash] != candidate.id
            and not request.allow_session_rebind
        ):
            return AcquireRejected(reason="session")
        if (
            candidate.concurrency_limit > 0
            and len(tuple(item for item in self.leases.values() if item.account_id == candidate.id))
            >= candidate.concurrency_limit
        ):
            return AcquireRejected(reason="concurrency")
        budget: Final = candidate.policy.routing.token_budget_limit
        reserved: Final = sum(item.reserved_tokens for item in self.leases.values() if item.account_id == candidate.id)
        if (
            budget is not None
            and self.settled_tokens.get(candidate.id, 0) + reserved + request.estimated_tokens > budget
        ):
            return AcquireRejected(reason="token_budget")
        lease: Final = Lease(
            lease_id=uuid4(),
            card_id=resolution.card_id,
            key_id=resolution.key_id,
            account_id=candidate.id,
            request_id=request.request_id,
            channel=candidate.channel,
            supplier=candidate.supplier,
            model=request.model,
            started_at=utc_now(),
            reserved_tokens=request.estimated_tokens if budget is not None else 0,
            budget_enabled=budget is not None,
            budget_window_seconds=candidate.policy.routing.token_budget_window_seconds if budget is not None else None,
            budget_window_started_at=utc_now() if budget is not None else None,
            attempt=request.attempt,
            routing_reason=request.routing_reason,
        )
        self.leases[lease.lease_id] = lease
        if binding_hash:
            self.bindings[binding_hash] = candidate.id
        return lease

    async def get(self, lease_id: UUID) -> Lease | None:
        return self.leases.get(lease_id)

    async def release(
        self,
        lease: Lease,
        cooldown_seconds: int,
        actual_tokens: int | None,
        *,
        model_cooldown_seconds: int = 0,
        model_succeeded: bool = False,
        timeout_failure: bool = False,
        clear_sessions: bool = False,
        failure_reason: str | None = None,
    ) -> None:
        self.leases.pop(lease.lease_id, None)
        self.failure_reasons = (*self.failure_reasons, failure_reason)
        if timeout_failure:
            self.timeout_failures = (*self.timeout_failures, (lease.account_id, lease.model))
        if clear_sessions:
            self.bindings = {
                key: value for key, value in self.bindings.items() if value != lease.account_id
            }
        if lease.budget_window_seconds is not None:
            self.settled_tokens[lease.account_id] = self.settled_tokens.get(lease.account_id, 0) + (actual_tokens or 0)
        self.last_cooldown = cooldown_seconds
        if cooldown_seconds:
            self.cooled = (*self.cooled, lease.account_id)
        if model_cooldown_seconds:
            self.model_cooldowns[(lease.account_id, lease.model)] = model_cooldown_seconds


class FailingLogs(MemoryLogs):
    async def append(self, event: ErrorLogRecord) -> None:
        raise RuntimeError("log storage unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,reason,code,retry_after_seconds,reported,expect_cooled,expect_model",
    [
        (403, "upstream_unavailable", "cloudflare_1010", 8, 30, False, 0),
        (403, "account_unavailable", None, 0, 0, True, 55),
        (401, "account_unavailable", None, 0, 0, True, 55),
        (402, "account_unavailable", None, 0, 0, True, 55),
        (403, "account_unavailable", "permission_denied", 0, 0, True, 55),
        (403, "account_unavailable", None, 180, 0, True, 180),
    ],
)
async def test_cloudflare_1010_finish_does_not_cool_account_or_model(
    status: int,
    reason: Literal["upstream_unavailable", "account_unavailable"],
    code: str | None,
    retry_after_seconds: int,
    reported: int,
    expect_cooled: bool,
    expect_model: int,
) -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    leases: Final = MemoryLeases()

    async def observed(record: EnvironmentRecord) -> tuple[ModelCooldown, ...]:
        return (ModelCooldown(model="gpt-5", retry_at=utc_now() + timedelta(seconds=55)),)

    service: Final = GatewayService(
        keys,
        MemoryRepository(card),
        MemoryPolicies(),
        leases,
        ErrorLogService(MemoryLogs()),
        gateway,
        model_cooldowns=observed,
    )
    resolved: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    account: Final = resolved.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            account_id=card.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolved.card_version,
            policy_version=resolved.policy_version,
            account_version=account.environment_version,
            account_policy_version=account.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )
    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=status,
            message="classified failure",
            endpoint="/v1/responses",
            failure_reason=reason,
            upstream_code=code,
            retryable=False,
            retry_after_seconds=retry_after_seconds,
            model_cooldown_seconds=reported,
        )
    )
    assert leases.cooled == ((card.id,) if expect_cooled else ())
    if expect_cooled:
        assert leases.last_cooldown == (max(60, retry_after_seconds) if status == 403 and not code else 300)
    assert leases.model_cooldowns.get((card.id, "gpt-5"), 0) == expect_model
    assert not leases.leases


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,reason,code,retrying,reported,expected",
    [
        (429, "rate_limit", "rate_limit_exceeded", True, 0, 0),
        (503, "upstream_unavailable", "server_error", True, 1, 0),
        (503, "upstream_unavailable", "server_is_overloaded", False, 0, 0),
        (403, "request_rejected", "content_policy_violation", False, 0, 0),
        (429, "quota_exhausted", "usage_limit_reached", False, 321, 321),
        (429, "rate_limit", "rate_limit_exceeded", False, 0, 55),
        (429, None, None, False, 0, 60),
        (504, "upstream_unavailable", "timeout", False, 0, 55),
    ],
)
async def test_classified_request_failures_do_not_poison_account_cooldown(
    status,
    reason,
    code,
    retrying,
    reported,
    expected,
) -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    leases: Final = MemoryLeases()

    async def observed(record: EnvironmentRecord) -> tuple[ModelCooldown, ...]:
        return (ModelCooldown(model="gpt-5", retry_at=utc_now() + timedelta(seconds=55)),)

    service: Final = GatewayService(
        keys,
        MemoryRepository(card),
        MemoryPolicies(),
        leases,
        ErrorLogService(MemoryLogs()),
        gateway,
        model_cooldowns=observed,
    )
    resolved: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    account: Final = resolved.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            account_id=card.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolved.card_version,
            policy_version=resolved.policy_version,
            account_version=account.environment_version,
            account_policy_version=account.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )
    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=status,
            message="classified failure",
            endpoint="/v1/responses",
            failure_reason=reason,
            upstream_code=code,
            retryable=retrying,
            model_cooldown_seconds=reported,
            retry_after_seconds=2,
        )
    )
    assert leases.model_cooldowns.get((card.id, "gpt-5"), 0) == expected
    assert leases.timeout_failures == (((card.id, "gpt-5"),) if status == 504 else ())
    assert leases.cooled == ()
    assert not leases.leases


class StaticSettings:
    def __init__(self, values: AccountPoolSettings) -> None:
        self.values: Final = values

    async def get(self) -> AccountPoolSettingsView:
        return AccountPoolSettingsView(version=1, values=self.values)

    async def initialize(self) -> None:
        return None

    async def save(self, request: AccountPoolSettingsUpdate) -> AccountPoolSettingsView | None:
        _ = request
        return None

    async def history(self) -> tuple[AccountPoolSettingsHistoryEntry, ...]:
        return ()

    async def rollback(self, expected_version: int, target_version: int) -> AccountPoolSettingsView | None:
        _ = expected_version, target_version
        return None


def gateway(record: EnvironmentRecord) -> GatewayEnvironment:
    return GatewayEnvironment(
        id=record.id,
        routable=record.status == EnvironmentStatus.READY and record.enabled,
        concurrency_limit=record.concurrency_limit,
        enabled_models=record.enabled_models,
        api_base=f"http://cliproxy-{record.id.hex}:8317/v1",
        api_key="internal-only",
    )


@pytest.mark.asyncio
async def test_virtual_key_admission_is_scoped_and_obeys_card_revocation() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    backup: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(card)
    await environments.save(backup)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    policies: Final = MemoryPolicies()
    await policies.save(
        card.id, PolicyUpdate(version=0, policy=AccountPolicy(routing=RoutingPolicy(fallback_enabled=True)))
    )
    service: Final = GatewayService(
        keys, environments, policies, MemoryLeases(), ErrorLogService(MemoryLogs()), gateway
    )
    request: Final = ResolveRequest(
        trusted_card_id=card.id, trusted_key_id=issued.value.status.key_id, binding_id=issued.value.status.key_id
    )
    resolution: Final = await service.resolve(request)
    assert tuple(item.id for item in resolution.candidates) == (card.id,)
    await keys.revoke(card.id, issued.value.status.key_id)
    with pytest.raises(HTTPException) as error:
        await service.resolve(request)
    assert error.value.status_code == 401
    unbound: Final = await service.resolve(ResolveRequest(trusted_card_id=card.id, trusted_key_id=uuid4()))
    assert tuple(item.id for item in unbound.candidates) == (card.id,)


@pytest.mark.asyncio
async def test_auto_cooled_account_is_skipped_for_ready_sibling() -> None:
    cooled: Final = _record(status=EnvironmentStatus.COOLING_DOWN).model_copy(update={"automatic_cooldown": True})
    backup: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(cooled)
    await environments.save(backup)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(cooled.id)
    assert isinstance(issued, Success)
    policies: Final = MemoryPolicies()
    await policies.save(
        cooled.id, PolicyUpdate(version=0, policy=AccountPolicy(routing=RoutingPolicy(fallback_enabled=True)))
    )
    service: Final = GatewayService(
        keys, environments, policies, MemoryLeases(), ErrorLogService(MemoryLogs()), gateway
    )

    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))

    assert tuple(item.id for item in resolution.candidates) == (backup.id,)


@pytest.mark.asyncio
async def test_candidate_preserves_per_model_quota_for_gateway_routing() -> None:
    observed_at: Final = utc_now()
    card: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "model_quotas": (
                ModelQuotaSnapshot(
                    model="gpt-5",
                    quota=QuotaSnapshot(
                        observed_at=observed_at,
                        windows=(
                            QuotaWindow(
                                name="Model",
                                used_percent=75,
                                remaining_percent=25,
                                window_minutes=300,
                                resets_at=observed_at + timedelta(hours=1),
                            ),
                        ),
                    ),
                ),
            )
        }
    )
    service: Final = GatewayService(
        CardKeyService(MemoryKeys()),
        MemoryRepository(card),
        MemoryPolicies(),
        MemoryLeases(),
        ErrorLogService(MemoryLogs()),
        gateway,
    )

    candidate: Final = await service.candidate(card)

    assert len(candidate.model_quotas) == 1
    assert candidate.model_quotas[0].model == "gpt-5"
    assert candidate.model_quotas[0].remaining_percent == 25
    assert candidate.model_quotas[0].observed_at == observed_at


@pytest.mark.asyncio
async def test_failover_scope_preserves_supplier_model_and_origin_key_permissions() -> None:
    card = _record(status=EnvironmentStatus.READY)
    backup = _record(status=EnvironmentStatus.READY).model_copy(update={"enabled_models": ("gpt-5", "private-model")})
    other_supplier = _record(status=EnvironmentStatus.READY).model_copy(update={"supplier": SupplierKind.KIMI})
    disabled = _record(status=EnvironmentStatus.READY).model_copy(update={"enabled": False})
    environments = MemoryRepository(card)
    for member in (backup, other_supplier, disabled):
        await environments.save(member)
    keys = CardKeyService(MemoryKeys())
    issued = await keys.issue(card.id)
    assert isinstance(issued, Success)
    policies = MemoryPolicies()
    await policies.save(
        card.id, PolicyUpdate(version=0, policy=AccountPolicy(routing=RoutingPolicy(fallback_enabled=True)))
    )
    leases = MemoryLeases()
    service = GatewayService(keys, environments, policies, leases, ErrorLogService(MemoryLogs()), gateway)
    resolved = await service.resolve(ResolveRequest(card_key=issued.value.key))
    assert {item.id for item in resolved.candidates} == {card.id, backup.id}
    target = next(item for item in resolved.candidates if item.id == backup.id)
    request = AcquireRequest(
        card_key=issued.value.key,
        account_id=backup.id,
        request_id=uuid4(),
        model="gpt-5",
        card_version=resolved.card_version,
        policy_version=resolved.policy_version,
        account_version=target.environment_version,
        account_policy_version=target.policy_version,
        timeout_seconds=30,
        attempt=6,
    )
    lease = await service.acquire(request)
    assert lease.card_id == card.id and lease.account_id == backup.id
    with pytest.raises(HTTPException, match="originating card"):
        await service.acquire(request.model_copy(update={"model": "private-model"}))
    await keys.revoke(card.id, issued.value.status.key_id)
    with pytest.raises(HTTPException) as revoked:
        await service.acquire(request)
    assert revoked.value.status_code == 401


@pytest.mark.asyncio
async def test_card_becoming_unavailable_during_retry_is_not_an_authentication_error() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(card)
    leases: Final = MemoryLeases()
    service: Final = GatewayService(
        CardKeyService(MemoryKeys()), environments, MemoryPolicies(), leases, ErrorLogService(MemoryLogs()), gateway
    )
    identity: Final = ResolveRequest(trusted_card_id=card.id, trusted_key_id=uuid4())
    resolved: Final = await service.resolve(identity)
    request: Final = AcquireRequest(
        **identity.model_dump(),
        account_id=card.id,
        request_id=uuid4(),
        model="gpt-5",
        card_version=resolved.card_version,
        policy_version=resolved.policy_version,
        account_version=resolved.candidates[0].environment_version,
        account_policy_version=resolved.candidates[0].policy_version,
        timeout_seconds=30,
        attempt=2,
    )
    await environments.save(card.model_copy(update={"status": EnvironmentStatus.COOLING_DOWN}))
    with pytest.raises(HTTPException) as unavailable:
        await service.acquire(request)
    assert unavailable.value.status_code == 409
    assert unavailable.value.detail == {"reason": "cooldown"}
    assert not leases.leases
    with pytest.raises(HTTPException) as outside_scope:
        await service.acquire(request.model_copy(update={"account_id": uuid4()}))
    assert outside_scope.value.status_code == 403
    await environments.save(card.model_copy(update={"enabled": False}))
    with pytest.raises(HTTPException) as disabled:
        await service.acquire(request)
    assert disabled.value.status_code == 403


@pytest.mark.asyncio
async def test_failed_request_syncs_actual_model_cooldown_without_blocking_account() -> None:
    card = _record(status=EnvironmentStatus.READY)
    keys = CardKeyService(MemoryKeys())
    issued = await keys.issue(card.id)
    assert isinstance(issued, Success)
    leases = MemoryLeases()

    async def observed(record: EnvironmentRecord) -> tuple[ModelCooldown, ...]:
        assert record.id == card.id
        return (ModelCooldown(model="gpt-5", retry_at=utc_now() + timedelta(seconds=55)),)

    service = GatewayService(
        keys,
        MemoryRepository(card),
        MemoryPolicies(),
        leases,
        ErrorLogService(MemoryLogs()),
        gateway,
        model_cooldowns=observed,
    )
    resolved = await service.resolve(ResolveRequest(card_key=issued.value.key))
    candidate = resolved.candidates[0]
    lease = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            account_id=card.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolved.card_version,
            policy_version=resolved.policy_version,
            account_version=candidate.environment_version,
            account_policy_version=candidate.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )
    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=502,
            message="stream error",
            endpoint="/v1/responses",
            model_cooldown_seconds=1,
        )
    )
    assert leases.cooled == ()
    assert leases.model_cooldowns[(card.id, "gpt-5")] == 55
    assert not leases.leases


@pytest.mark.asyncio
async def test_named_network_and_streaming_profiles_reach_gateway_resolution() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(card)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    settings: Final = StaticSettings(
        AccountPoolSettings(
            sse_heartbeat_interval_seconds=17,
            max_attempts=2,
            request_timeout_seconds=120,
            network_profiles=(
                NetworkSettingsProfile(
                    id="network",
                    name="慢线路",
                    card_ids=(card.id,),
                    inherit_global=False,
                    values=NetworkSettingsValues(max_attempts=4, request_timeout_seconds=300),
                ),
            ),
            streaming_profiles=(
                StreamingSettingsProfile(
                    id="stream",
                    name="禁用流式",
                    card_ids=(card.id,),
                    inherit_global=False,
                    values=StreamingSettingsValues(enabled=False),
                ),
            ),
        )
    )
    service: Final = GatewayService(
        keys,
        environments,
        MemoryPolicies(),
        MemoryLeases(),
        ErrorLogService(MemoryLogs()),
        gateway,
        settings,
    )

    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))

    assert resolution.streaming_mode == "disabled"
    assert resolution.sse_heartbeat_interval_seconds == 17
    assert resolution.policy.routing.max_attempts == 4
    assert resolution.policy.transport.request_timeout_seconds == 300


@pytest.mark.asyncio
async def test_card_membership_key_revocation_policy_version_and_completion() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    other: Final = _record(status=EnvironmentStatus.READY)
    outsiders: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(card)
    await environments.save(other)
    await environments.save(outsiders)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    policies: Final = MemoryPolicies()
    await policies.save(
        card.id,
        PolicyUpdate(version=0, policy=AccountPolicy(account_ids=(other.id,), routing=RoutingPolicy(fallback_enabled=False))),
    )
    logs: Final = MemoryLogs()
    leases: Final = MemoryLeases()
    service: Final = GatewayService(keys, environments, policies, leases, ErrorLogService(logs), gateway)
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    assert {item.id for item in resolution.candidates} == {card.id}
    request: Final = AcquireRequest(
        card_key=issued.value.key,
        account_id=card.id,
        request_id=uuid4(),
        model="gpt-5",
        card_version=0,
        policy_version=1,
        account_version=0,
        account_policy_version=1,
        timeout_seconds=30,
        attempt=2,
        routing_reason="retry_failover",
    )
    with pytest.raises(HTTPException) as outside:
        await service.acquire(request.model_copy(update={"account_id": outsiders.id}))
    assert outside.value.status_code == 403
    lease: Final = await service.acquire(request)
    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=429,
            message="Bearer private",
            endpoint="/v1/responses",
            retryable=True,
            switched_account=True,
            next_account_id=card.id,
            cost_usd=0.00042,
            reasoning_effort="high",
            reasoning_budget_tokens=2048,
            cache_read_input_tokens=80,
            cache_creation_input_tokens=0,
        )
    )
    assert not leases.leases and card.id not in leases.cooled
    assert leases.model_cooldowns[(card.id, "gpt-5")] == 60
    assert logs.events[0].card_id == card.id and logs.events[0].account_id == card.id
    assert logs.events[0].request_id == request.request_id
    assert logs.events[0].card_key_id == issued.value.status.key_id
    assert logs.events[0].attempt == 2 and logs.events[0].retry_count == 1
    assert logs.events[0].routing_reason == "retry_failover" and logs.events[0].cost_usd == 0.00042
    assert logs.events[0].cache_read_input_tokens == 80
    assert logs.events[0].cache_creation_input_tokens == 0
    assert logs.events[0].reasoning_effort == "high" and logs.events[0].reasoning_budget_tokens == 2048
    assert "private" not in logs.events[0].message
    await policies.save(card.id, PolicyUpdate(version=1, policy=AccountPolicy()))
    with pytest.raises(HTTPException):
        await service.acquire(request)
    await keys.revoke(card.id, issued.value.status.key_id)
    with pytest.raises(HTTPException) as revoked:
        await service.resolve(ResolveRequest(card_key=issued.value.key))
    assert revoked.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cache_read,cache_created,http_status,retryable,expected",
    (
        (80, None, 200, False, 0.8),
        (80, 0, 200, False, 0.8),
        (80, 10, 200, False, 0.8),
        (0, 0, 200, False, 0.0),
        (None, None, 200, False, None),
        (120, 0, 200, False, None),
        (80, 0, 500, False, None),
        (80, 0, 200, True, None),
    ),
)
@pytest.mark.parametrize("endpoint", ("/v1/responses", "/v1/messages"))
async def test_finish_records_per_request_cache_rate(
    endpoint: str,
    cache_read: int | None,
    cache_created: int | None,
    http_status: int,
    retryable: bool,
    expected: float | None,
) -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(card)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    logs: Final = MemoryLogs()
    service: Final = GatewayService(
        keys,
        environments,
        MemoryPolicies(),
        MemoryLeases(),
        ErrorLogService(logs),
        gateway,
    )
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    candidate: Final = resolution.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            account_id=candidate.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolution.card_version,
            policy_version=resolution.policy_version,
            account_version=candidate.environment_version,
            account_policy_version=candidate.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )

    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=http_status,
            retryable=retryable,
            message="Request completed",
            endpoint=endpoint,
            input_tokens=100,
            output_tokens=10,
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_created,
        )
    )

    native_total: Final = 100 + (cache_read or 0) + (cache_created or 0)
    native_expected: Final = (
        None if http_status >= 400 or retryable or cache_read is None else cache_read / native_total
    )
    assert logs.events[0].cache_rate == (native_expected if endpoint.endswith("/messages") else expected)


@pytest.mark.asyncio
async def test_finish_keeps_cache_rate_unknown_without_input_usage() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(card)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    logs: Final = MemoryLogs()
    service: Final = GatewayService(
        keys,
        environments,
        MemoryPolicies(),
        MemoryLeases(),
        ErrorLogService(logs),
        gateway,
    )
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    candidate: Final = resolution.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            account_id=candidate.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolution.card_version,
            policy_version=resolution.policy_version,
            account_version=candidate.environment_version,
            account_policy_version=candidate.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )

    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=200,
            message="Request completed",
            endpoint="/v1/responses",
        )
    )

    assert logs.events[0].cache_rate is None


@pytest.mark.asyncio
async def test_finish_keeps_cache_rate_unknown_for_zero_input_tokens() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(card)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    logs: Final = MemoryLogs()
    service: Final = GatewayService(
        keys,
        environments,
        MemoryPolicies(),
        MemoryLeases(),
        ErrorLogService(logs),
        gateway,
    )
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    candidate: Final = resolution.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            account_id=candidate.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolution.card_version,
            policy_version=resolution.policy_version,
            account_version=candidate.environment_version,
            account_policy_version=candidate.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )

    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=200,
            message="Request completed",
            endpoint="/v1/responses",
            input_tokens=0,
            output_tokens=10,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
    )

    assert logs.events[0].cache_rate is None


@pytest.mark.asyncio
@pytest.mark.parametrize("access_fallback", [False, True])
@pytest.mark.parametrize("virtual_key", [False, True])
async def test_token_budget_reserves_active_requests_and_settles_successful_usage(access_fallback, virtual_key, tmp_path) -> None:
    from account_pool.channels.cliproxyapi.channel import CLIProxyAPIChannel
    from account_pool.shared.secrets import EnvironmentSecretDeriver
    state = AccessTokenFallbackStatus(enabled=True, active=True, failure_source="refresh", reason="temporary_access", verified_models=("gpt-5",), expires_at=utc_now()+timedelta(minutes=5)) if access_fallback else AccessTokenFallbackStatus()
    card: Final = _record(status=EnvironmentStatus.READY).model_copy(update={"access_token_fallback":state})
    environments: Final = MemoryRepository(card)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    policies: Final = MemoryPolicies()
    await policies.save(
        card.id,
        PolicyUpdate(
            version=0,
            policy=AccountPolicy(routing=RoutingPolicy(token_budget_limit=100, token_budget_window_seconds=3600), codex=CodexPolicy(allow_valid_access_after_refresh_failure=access_fallback)),
        ),
    )
    logs: Final = MemoryLogs()
    leases: Final = MemoryLeases()
    await policies.set_runtime_status(card.id, 1, "synced")
    channel = CLIProxyAPIChannel(_settings(tmp_path), EnvironmentSecretDeriver("s"*32))
    service: Final = GatewayService(keys, environments, policies, leases, ErrorLogService(logs), channel.gateway)
    scope = {"trusted_card_id":card.id,"trusted_key_id":uuid4()} if virtual_key else {"card_key":issued.value.key}
    resolution: Final = await service.resolve(ResolveRequest(**scope))
    candidate: Final = resolution.candidates[0]
    request: Final = AcquireRequest(
        **scope,
        account_id=card.id,
        request_id=uuid4(),
        model="gpt-5",
        card_version=resolution.card_version,
        policy_version=resolution.policy_version,
        account_version=candidate.environment_version,
        account_policy_version=candidate.policy_version,
        timeout_seconds=30,
        estimated_tokens=60,
        attempt=1,
    )

    lease: Final = await service.acquire(request)
    with pytest.raises(HTTPException) as exhausted:
        await service.acquire(request.model_copy(update={"request_id": uuid4(), "estimated_tokens": 41}))
    assert exhausted.value.status_code == 409
    assert exhausted.value.detail == {"reason": "token_budget"}

    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=200,
            message="Request completed",
            endpoint="/v1/responses",
            input_tokens=20,
            output_tokens=10,
        )
    )
    assert leases.settled_tokens[card.id] == 30
    assert logs.events[0].input_tokens == 20 and logs.events[0].output_tokens == 10
    assert logs.events[0].account_id == card.id and logs.events[0].final_status == "succeeded"
    assert (
        await service.acquire(request.model_copy(update={"request_id": uuid4(), "estimated_tokens": 70}))
    ).reserved_tokens == 70


@pytest.mark.asyncio
async def test_messages_cache_tokens_count_toward_local_token_budget(tmp_path) -> None:
    from account_pool.channels.cliproxyapi.channel import CLIProxyAPIChannel
    from account_pool.shared.secrets import EnvironmentSecretDeriver

    card: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={"enabled_models": ("claude-sonnet-4-5", "gpt-5")}
    )
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    policies: Final = MemoryPolicies()
    await policies.save(
        card.id,
        PolicyUpdate(version=0, policy=AccountPolicy(routing=RoutingPolicy(token_budget_limit=100, token_budget_window_seconds=3600))),
    )
    await policies.set_runtime_status(card.id, 1, "synced")
    leases: Final = MemoryLeases()
    channel: Final = CLIProxyAPIChannel(_settings(tmp_path), EnvironmentSecretDeriver("s" * 32))
    service: Final = GatewayService(keys, MemoryRepository(card), policies, leases, ErrorLogService(MemoryLogs()), channel.gateway)
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    candidate: Final = resolution.candidates[0]
    request: Final = AcquireRequest(
        card_key=issued.value.key,
        account_id=card.id,
        request_id=uuid4(),
        model="claude-sonnet-4-5",
        card_version=resolution.card_version,
        policy_version=resolution.policy_version,
        account_version=candidate.environment_version,
        account_policy_version=candidate.policy_version,
        timeout_seconds=30,
        estimated_tokens=30,
        attempt=1,
    )

    lease: Final = await service.acquire(request)
    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=200,
            message="Request completed",
            endpoint="/v1/messages",
            input_tokens=10,
            output_tokens=20,
            cache_read_input_tokens=50,
            cache_creation_input_tokens=20,
        )
    )
    assert leases.settled_tokens[card.id] == 100
    with pytest.raises(HTTPException) as exhausted:
        await service.acquire(request.model_copy(update={"request_id": uuid4(), "estimated_tokens": 70}))
    assert exhausted.value.status_code == 409
    assert exhausted.value.detail == {"reason": "token_budget"}

    chat_lease: Final = await service.acquire(
        request.model_copy(update={"request_id": uuid4(), "estimated_tokens": 0})
    )
    await service.finish(
        FinishRequest(
            lease_id=chat_lease.lease_id,
            http_status=200,
            message="Request completed",
            endpoint="/v1/chat/completions",
            input_tokens=80,
            output_tokens=20,
            cache_read_input_tokens=50,
        )
    )
    assert leases.settled_tokens[card.id] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize('block', ['disabled_policy', 'pending_policy', 'expired', 'access_rejected', 'unverified_model', 'disabled_card', 'default_policy'])
async def test_fallback_normal_admission_rechecks_proof_and_policy(block, tmp_path):
    from account_pool.channels.cliproxyapi.channel import CLIProxyAPIChannel
    from account_pool.shared.secrets import EnvironmentSecretDeriver
    state = AccessTokenFallbackStatus(enabled=True, active=True, failure_source='refresh', reason='temporary_access', verified_models=('gpt-5',), expires_at=utc_now()+timedelta(minutes=5))
    if block == 'expired': state = state.model_copy(update={'expires_at':utc_now()-timedelta(seconds=1)})
    if block == 'access_rejected': state = state.model_copy(update={'active':False, 'reason':'access_rejected'})
    if block == 'unverified_model': state = state.model_copy(update={'verified_models':('other-model',)})
    card = _record(status=EnvironmentStatus.READY).model_copy(update={'access_token_fallback':state, 'enabled':block != 'disabled_card'})
    keys = CardKeyService(MemoryKeys()); issued = await keys.issue(card.id)
    policies = MemoryPolicies()
    await policies.save(card.id, PolicyUpdate(version=0,policy=AccountPolicy() if block == 'default_policy' else AccountPolicy(codex=CodexPolicy(allow_valid_access_after_refresh_failure=block != 'disabled_policy'))))
    await policies.set_runtime_status(card.id, 1, 'partial' if block == 'pending_policy' else 'synced')
    channel = CLIProxyAPIChannel(_settings(tmp_path), EnvironmentSecretDeriver('s'*32))
    service = GatewayService(keys,MemoryRepository(card),policies,MemoryLeases(),ErrorLogService(MemoryLogs()),channel.gateway)
    request = AcquireRequest(card_key=issued.value.key,account_id=card.id,request_id=uuid4(),model='gpt-5',card_version=card.version,policy_version=1,account_version=card.version,account_policy_version=1,timeout_seconds=30,attempt=1)
    if block == 'default_policy':
        assert (await service.acquire(request)).account_id == card.id
    else:
        with pytest.raises(HTTPException):
            await service.acquire(request)


@pytest.mark.asyncio
async def test_failed_request_releases_token_reservation() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(card)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    policies: Final = MemoryPolicies()
    await policies.save(
        card.id,
        PolicyUpdate(version=0, policy=AccountPolicy(routing=RoutingPolicy(token_budget_limit=50))),
    )
    leases: Final = MemoryLeases()
    service: Final = GatewayService(keys, environments, policies, leases, ErrorLogService(MemoryLogs()), gateway)
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    candidate: Final = resolution.candidates[0]
    request: Final = AcquireRequest(
        card_key=issued.value.key,
        account_id=card.id,
        request_id=uuid4(),
        model="gpt-5",
        card_version=resolution.card_version,
        policy_version=resolution.policy_version,
        account_version=candidate.environment_version,
        account_policy_version=candidate.policy_version,
        timeout_seconds=30,
        estimated_tokens=50,
        attempt=1,
    )

    lease: Final = await service.acquire(request)
    await service.finish(
        FinishRequest(lease_id=lease.lease_id, http_status=503, message="Unavailable", endpoint="/v1/responses")
    )

    assert leases.settled_tokens[card.id] == 0
    assert (await service.acquire(request.model_copy(update={"request_id": uuid4()}))).reserved_tokens == 50


@pytest.mark.asyncio
async def test_card_disabling_blocks_bound_accounts_and_disabled_member_is_removed() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    disabled: Final = _record(status=EnvironmentStatus.DISABLED)
    environments: Final = MemoryRepository(card)
    await environments.save(disabled)
    policies: Final = MemoryPolicies()
    await policies.save(card.id, PolicyUpdate(version=0, policy=AccountPolicy(account_ids=(disabled.id,))))
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    service: Final = GatewayService(
        keys, environments, policies, MemoryLeases(), ErrorLogService(MemoryLogs()), gateway
    )
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    assert len(resolution.candidates) == 1 and resolution.candidates[0].id == card.id
    await environments.save(card.model_copy(update={"enabled": False}))
    with pytest.raises(HTTPException) as result:
        await service.resolve(ResolveRequest(card_key=issued.value.key))
    assert result.value.status_code == 403


@pytest.mark.asyncio
async def test_full_card_cannot_borrow_a_legacy_bound_account() -> None:
    card: Final = _record(status=EnvironmentStatus.READY).model_copy(update={"concurrency_limit": 1})
    other: Final = _record(status=EnvironmentStatus.READY).model_copy(update={"concurrency_limit": 1})
    environments: Final = MemoryRepository(card)
    await environments.save(other)
    policies: Final = MemoryPolicies()
    await policies.save(
        card.id,
        PolicyUpdate(
            version=0,
            policy=AccountPolicy(
                account_ids=(other.id,),
                routing=RoutingPolicy(session_affinity=True, fallback_enabled=False),
            ),
        ),
    )
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    leases: Final = MemoryLeases()
    service: Final = GatewayService(keys, environments, policies, leases, ErrorLogService(MemoryLogs()), gateway)
    session_hash: Final = "a" * 64
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key, session_hash=session_hash))
    first: Final = next(item for item in resolution.candidates if item.id == card.id)
    assert tuple(item.id for item in resolution.candidates) == (card.id,)
    second: Final = first.model_copy(update={"id": other.id})

    def request(candidate: Candidate, *, allow_session_rebind: bool = False) -> AcquireRequest:
        return AcquireRequest(
            card_key=issued.value.key,
            session_hash=session_hash,
            account_id=candidate.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolution.card_version,
            policy_version=resolution.policy_version,
            account_version=candidate.environment_version,
            account_policy_version=candidate.policy_version,
            timeout_seconds=30,
            attempt=1,
            allow_session_rebind=allow_session_rebind,
        )

    await service.acquire(request(first))
    with pytest.raises(HTTPException) as full:
        await service.acquire(request(first))
    assert full.value.status_code == 409
    with pytest.raises(HTTPException) as bound:
        await service.acquire(request(second))
    assert bound.value.status_code == 403

    with pytest.raises(HTTPException) as rebound:
        await service.acquire(request(second, allow_session_rebind=True))
    assert rebound.value.status_code == 403


@pytest.mark.asyncio
async def test_zero_concurrency_limit_allows_multiple_active_leases() -> None:
    card: Final = _record(status=EnvironmentStatus.READY).model_copy(update={"concurrency_limit": 0})
    environments: Final = MemoryRepository(card)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    leases: Final = MemoryLeases()
    service: Final = GatewayService(
        keys, environments, MemoryPolicies(), leases, ErrorLogService(MemoryLogs()), gateway
    )
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    candidate: Final = resolution.candidates[0]

    async def acquire() -> Lease:
        return await service.acquire(
            AcquireRequest(
                card_key=issued.value.key,
                account_id=candidate.id,
                request_id=uuid4(),
                model="gpt-5",
                card_version=resolution.card_version,
                policy_version=resolution.policy_version,
                account_version=candidate.environment_version,
                account_policy_version=candidate.policy_version,
                timeout_seconds=30,
                attempt=1,
            )
        )

    first: Final = await acquire()
    second: Final = await acquire()

    assert first.account_id == card.id
    assert second.account_id == card.id
    assert len(leases.leases) == 2


@pytest.mark.asyncio
async def test_finish_releases_lease_when_request_log_cannot_be_persisted() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    environments: Final = MemoryRepository(card)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    leases: Final = MemoryLeases()
    service: Final = GatewayService(
        keys,
        environments,
        MemoryPolicies(),
        leases,
        ErrorLogService(FailingLogs()),
        gateway,
    )
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    candidate: Final = resolution.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            account_id=candidate.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolution.card_version,
            policy_version=resolution.policy_version,
            account_version=candidate.environment_version,
            account_policy_version=candidate.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )

    with pytest.raises(RuntimeError, match="log storage unavailable"):
        await service.finish(
            FinishRequest(
                lease_id=lease.lease_id,
                http_status=429,
                message="rate limited",
                endpoint="/v1/responses",
            )
        )

    assert lease.lease_id not in leases.leases
    assert card.id not in leases.cooled
    assert leases.model_cooldowns[(card.id, "gpt-5")] == 60


@pytest.mark.asyncio
async def test_slow_request_log_does_not_hold_lease_or_delay_budget_settlement() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    leases: Final = MemoryLeases()
    entered: Final = asyncio.Event()
    complete: Final = asyncio.Event()

    class SlowLogs(MemoryLogs):
        async def append(self, event: ErrorLogRecord) -> None:
            entered.set()
            await complete.wait()
            await super().append(event)

    logs: Final = SlowLogs()
    service: Final = GatewayService(
        CardKeyService(MemoryKeys()), MemoryRepository(card), MemoryPolicies(), leases,
        ErrorLogService(logs), gateway,
    )
    lease: Final = Lease(
        lease_id=uuid4(), card_id=card.id, key_id=uuid4(), account_id=card.id, request_id=uuid4(),
        channel=card.channel, supplier=card.supplier, model="gpt-5", started_at=utc_now(),
        budget_enabled=True, budget_window_seconds=3600, budget_window_started_at=utc_now(),
    )
    leases.leases[lease.lease_id] = lease
    task: Final = asyncio.create_task(service.finish(FinishRequest(
        lease_id=lease.lease_id, http_status=200, message="completed", endpoint="/v1/responses",
        input_tokens=7, output_tokens=5,
    )))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert not leases.leases
        assert leases.settled_tokens[card.id] == 12
        assert not task.done()
    finally:
        complete.set()
        await task
    assert len(logs.events) == 1


@pytest.mark.asyncio
async def test_resolve_batches_scoped_policies_and_exact_credential_ownership() -> None:
    card: Final = _record(status=EnvironmentStatus.READY).model_copy(update={"credential_fingerprints": ("card",)})
    owned: Final = card.model_copy(update={"id": uuid4(), "credential_fingerprints": ("owned", "second")})
    stolen: Final = card.model_copy(update={"id": uuid4(), "credential_fingerprints": ("owned",)})
    partial: Final = card.model_copy(update={"id": uuid4(), "credential_fingerprints": ("partial", "missing")})
    disabled: Final = card.model_copy(update={"id": uuid4(), "enabled": False})
    foreign: Final = card.model_copy(update={"id": uuid4(), "supplier": SupplierKind.ANTHROPIC_CLAUDE})

    class BatchedPolicies(MemoryPolicies):
        def __init__(self) -> None:
            super().__init__()
            self.single_reads: tuple[UUID, ...] = ()
            self.batch_reads: tuple[tuple[UUID, ...], ...] = ()

        async def get(self, card_id: UUID) -> PolicyView:
            self.single_reads = (*self.single_reads, card_id)
            return await super().get(card_id)

        async def get_many(self, card_ids: tuple[UUID, ...]) -> tuple[PolicyView, ...]:
            self.batch_reads = (*self.batch_reads, card_ids)
            return tuple(self.records.get(identifier, PolicyView(card_id=identifier)) for identifier in card_ids)

    class BatchedOwnership(CredentialOwnership):
        def __init__(self) -> None:
            super().__init__()
            self.batch_reads: tuple[tuple[UUID, ...], ...] = ()

        async def owns(self, owner: UUID, fingerprints: tuple[str, ...]) -> bool:
            raise AssertionError("candidate ownership must be read in one batch")

        async def owns_many(self, owners) -> frozenset[UUID]:
            self.batch_reads = (*self.batch_reads, tuple(owners))
            return await super().owns_many(owners)

    policies: Final = BatchedPolicies()
    policies.records[card.id] = PolicyView(card_id=card.id, version=1,
        policy=AccountPolicy(routing=RoutingPolicy(fallback_enabled=True)))
    ownership: Final = BatchedOwnership()
    await ownership.claim(card.id, card.credential_fingerprints)
    await ownership.claim(owned.id, owned.credential_fingerprints)
    await ownership.claim(partial.id, ("partial",))
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    environments: Final = MemoryRepository(card)
    for record in (owned, stolen, partial, disabled, foreign):
        await environments.save(record)
    service: Final = GatewayService(keys, environments, policies, MemoryLeases(), ErrorLogService(MemoryLogs()),
        gateway, ownership=ownership)
    result: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    assert {item.id for item in result.candidates} == {card.id, owned.id}
    assert policies.single_reads == (card.id,)
    assert policies.batch_reads == ((owned.id,),)
    assert ownership.batch_reads == ((card.id, owned.id, stolen.id, partial.id),)


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url,tool_window", (
    ("https://api.z.ai/api/coding/paas/v4", True),
    ("https://opencode.ai/inference/go/v1", False),
))
async def test_candidate_uses_provider_display_quota_and_preserves_refresh_extra_usage(
    base_url: str, tool_window: bool,
) -> None:
    now: Final = utc_now()
    display: Final = QuotaSnapshot(
        observed_at=now, refresh_status="partial", extra_usage_enabled=True,
        windows=(
            QuotaWindow(name="5h", window_minutes=300, used_percent=23, remaining_percent=77),
            QuotaWindow(name="weekly", window_minutes=10080, used_percent=55, remaining_percent=45),
            QuotaWindow(name="MCP Monthly" if tool_window else "monthly", window_minutes=43200,
                        used_percent=100, remaining_percent=0),
        ),
    )
    record: Final = _record(status=EnvironmentStatus.READY).model_copy(update={
        "channel": ChannelKind.OPENAI_COMPATIBLE,
        "supplier": SupplierKind.OPENAI_COMPATIBLE,
        "openai_compatible": OpenAICompatibleConfiguration(base_url=base_url, test_model="gpt-5", credentials=()),
        "quota": QuotaSnapshot(observed_at=now, windows=(
            QuotaWindow(name="ignored", window_minutes=300, used_percent=90, remaining_percent=10),)),
        "display_quota": display,
        "model_quotas": (ModelQuotaSnapshot(model="gpt-5", quota=display),),
    })
    service: Final = GatewayService(CardKeyService(MemoryKeys()), MemoryRepository(record), MemoryPolicies(),
        MemoryLeases(), ErrorLogService(MemoryLogs()), gateway)
    candidate: Final = await service.candidate(record)
    assert candidate.remaining_percent == (45 if tool_window else 0)
    assert candidate.quota_observed_at == now
    assert tuple(window.name for window in candidate.quota_windows) == (
        ("5h", "weekly") if tool_window else ("5h", "weekly", "monthly")
    )
    assert candidate.quota_refresh_status == "partial" and candidate.extra_usage_enabled is True
    assert candidate.model_quotas[0].refresh_status == "partial"
    assert candidate.model_quotas[0].extra_usage_enabled is True

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,http_status,expected_bindings",
    [
        ("quota_exhausted", 503, 0),
        ("account_unavailable", 403, 0),
        ("upstream_unavailable", 503, 1),
    ],
)
async def test_only_unusable_card_failures_release_session_bindings(
    reason: str, http_status: int, expected_bindings: int
) -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    policies: Final = MemoryPolicies()
    policies.records[card.id] = PolicyView(
        card_id=card.id,
        version=1,
        policy=AccountPolicy(routing=RoutingPolicy(session_affinity=True)),
    )
    leases: Final = MemoryLeases()
    service: Final = GatewayService(
        keys,
        MemoryRepository(card),
        policies,
        leases,
        ErrorLogService(MemoryLogs()),
        gateway,
    )
    session: Final = "ab" * 32
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key, session_hash=session))
    candidate: Final = resolution.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            session_hash=session,
            account_id=candidate.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolution.card_version,
            policy_version=resolution.policy_version,
            account_version=candidate.environment_version,
            account_policy_version=candidate.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )
    assert leases.bindings == {binding_hash(resolution.key_id, session): candidate.id}

    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=http_status,
            message="Upstream rejected the request",
            failure_reason=reason,
            endpoint="/v1/responses",
        )
    )

    assert len(leases.bindings) == expected_bindings


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,http_status,expected_bindings", [
    ("quota_exhausted", 503, 0), ("account_unavailable", 403, 0),
    ("rate_limit", 429, 1), ("upstream_unavailable", 503, 1), ("request_rejected", 400, 1),
])
async def test_only_explicit_quota_failures_enqueue_refresh_after_release(
    reason: str, http_status: int, expected_bindings: int
) -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    policies: Final = MemoryPolicies()
    policies.records[card.id] = PolicyView(
        card_id=card.id,
        version=1,
        policy=AccountPolicy(routing=RoutingPolicy(session_affinity=True)),
    )
    leases: Final = MemoryLeases()
    refreshes: Final[list[UUID]] = []
    def enqueue(card_id: UUID) -> None:
        assert leases.leases == {}
        refreshes.append(card_id)
    service: Final = GatewayService(
        keys,
        MemoryRepository(card),
        policies,
        leases,
        ErrorLogService(MemoryLogs()),
        gateway,
        on_quota_exhausted=enqueue,
    )
    session: Final = "ab" * 32
    resolution: Final = await service.resolve(ResolveRequest(card_key=issued.value.key, session_hash=session))
    candidate: Final = resolution.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            session_hash=session,
            account_id=candidate.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolution.card_version,
            policy_version=resolution.policy_version,
            account_version=candidate.environment_version,
            account_policy_version=candidate.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )
    assert leases.bindings == {binding_hash(resolution.key_id, session): candidate.id}

    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=http_status,
            message="Upstream rejected the request",
            failure_reason=reason,
            endpoint="/v1/responses",
        )
    )

    assert len(leases.bindings) == expected_bindings
    assert refreshes == ([card.id] if reason == "quota_exhausted" else [])

@pytest.mark.asyncio
@pytest.mark.parametrize("changes,expected", [
    ({}, True), ({"response_completed": False}, False), ({"http_status": 502}, False),
    ({"retryable": True}, False), ({"failure_reason": "upstream_unavailable"}, False),
    ({"stage": "upstream"}, False), ({"endpoint": "/v1/models"}, False),
])
async def test_completed_api_hook_uses_actual_lease_and_never_replaces_accounting(changes, expected):
    card = _record(status=EnvironmentStatus.READY)
    leases, logs = MemoryLeases(), MemoryLogs()
    calls = []

    async def completed(lease, request):
        assert not leases.leases and logs.events
        calls.append((lease.account_id, lease.model, lease.request_id))

    service = GatewayService(CardKeyService(MemoryKeys()), MemoryRepository(card), MemoryPolicies(), leases,
                             ErrorLogService(logs), gateway, on_api_completed=completed)
    lease = Lease(lease_id=uuid4(), card_id=uuid4(), key_id=uuid4(), account_id=card.id, request_id=uuid4(),
                  channel=card.channel, supplier=card.supplier, model="gpt-5", started_at=utc_now())
    leases.leases[lease.lease_id] = lease
    request = FinishRequest.model_validate({"lease_id": lease.lease_id, "http_status": 200, "stage": "response",
        "message": "Request completed", "endpoint": "/v1/responses", "response_completed": True, **changes})
    await service.finish(request)
    await service.finish(request)
    assert calls == ([(card.id, "gpt-5", lease.request_id)] if expected else [])
    assert len(logs.events) == 1 and not leases.leases


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["model_check", "compatible"])
@pytest.mark.parametrize("outcome", ["success", "incomplete", "stale", "failure"])
async def test_only_current_completed_requests_confirm_recovery(source, outcome):
    compatible = source == "compatible"
    base = _record(status=EnvironmentStatus.COOLING_DOWN if compatible else EnvironmentStatus.READY)
    card = base.model_copy(update={
        "channel": ChannelKind.OPENAI_COMPATIBLE if compatible else base.channel,
        "version": 4, "automatic_cooldown": compatible,
        "cooldown_until": utc_now() - timedelta(minutes=1) if compatible else None,
        "oauth_verification_pending": not compatible, "oauth_model_check_deferred": not compatible,
    })
    leases = MemoryLeases()
    service = GatewayService(CardKeyService(MemoryKeys()), MemoryRepository(card), MemoryPolicies(), leases,
                             ErrorLogService(MemoryLogs()), gateway)
    lease = Lease(lease_id=uuid4(), card_id=uuid4(), key_id=uuid4(), account_id=card.id, request_id=uuid4(),
                  channel=card.channel, supplier=card.supplier, model="gpt-5", started_at=utc_now(),
                  recovery_version=3 if outcome == "stale" else 4)
    leases.leases[lease.lease_id] = lease
    failed = outcome == "failure"
    await service.finish(FinishRequest(
        lease_id=lease.lease_id, http_status=503 if failed else 200, stage="response", endpoint="/v1/responses",
        response_completed=outcome != "incomplete", failure_reason="upstream_unavailable" if failed else None,
        message="test",
    ))
    stored = await service.environments.get(card.id)
    if outcome == "success":
        assert stored.status is EnvironmentStatus.READY and not stored.automatic_cooldown and stored.cooldown_until is None
        assert not stored.oauth_verification_pending and not stored.oauth_model_check_deferred
    elif compatible and failed:
        assert stored.cooldown_until > utc_now()
    else:
        assert stored == card


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,reason,expected_cooldown",
    [
        (502, "upstream_unavailable", 15),
        (404, "model_unavailable", 60),
    ],
)
async def test_exhausted_unavailable_failure_sets_minimum_model_cooldown(
    status: int, reason: Literal["upstream_unavailable", "model_unavailable"], expected_cooldown: int
) -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    leases: Final = MemoryLeases()
    service: Final = GatewayService(
        keys,
        MemoryRepository(card),
        MemoryPolicies(),
        leases,
        ErrorLogService(MemoryLogs()),
        gateway,
    )
    resolved: Final = await service.resolve(ResolveRequest(card_key=issued.value.key))
    account: Final = resolved.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            account_id=card.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolved.card_version,
            policy_version=resolved.policy_version,
            account_version=account.environment_version,
            account_policy_version=account.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )
    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=status,
            message="upstream failed",
            endpoint="/v1/responses",
            failure_reason=reason,
            retryable=False,
        )
    )
    assert leases.model_cooldowns.get((card.id, "gpt-5"), 0) == expected_cooldown


@pytest.mark.asyncio
async def test_exhausted_rate_limit_sets_15s_cooldown_and_keeps_unrelated_sessions() -> None:
    card: Final = _record(status=EnvironmentStatus.READY)
    keys: Final = CardKeyService(MemoryKeys())
    issued: Final = await keys.issue(card.id)
    assert isinstance(issued, Success)
    policies: Final = MemoryPolicies()
    policies.records[card.id] = PolicyView(
        card_id=card.id,
        version=1,
        policy=AccountPolicy(routing=RoutingPolicy(session_affinity=True)),
    )
    leases: Final = MemoryLeases()
    service: Final = GatewayService(
        keys,
        MemoryRepository(card),
        policies,
        leases,
        ErrorLogService(MemoryLogs()),
        gateway,
    )
    resolved: Final = await service.resolve(ResolveRequest(card_key=issued.value.key, session_hash="ab" * 32))
    account: Final = resolved.candidates[0]
    lease: Final = await service.acquire(
        AcquireRequest(
            card_key=issued.value.key,
            session_hash="ab" * 32,
            account_id=card.id,
            request_id=uuid4(),
            model="gpt-5",
            card_version=resolved.card_version,
            policy_version=resolved.policy_version,
            account_version=account.environment_version,
            account_policy_version=account.policy_version,
            timeout_seconds=30,
            attempt=1,
        )
    )
    await service.finish(
        FinishRequest(
            lease_id=lease.lease_id,
            http_status=429,
            message="Upstream HTTP 429",
            endpoint="/v1/chat/completions",
            failure_reason="rate_limit",
            retryable=False,
        )
    )
    assert leases.model_cooldowns.get((card.id, "gpt-5"), 0) == 15
    assert len(leases.bindings) == 1


@pytest.mark.asyncio
async def test_finish_still_settles_recovery_and_completion_callback_when_log_append_fails() -> None:
    card: Final = _record(status=EnvironmentStatus.READY).model_copy(
        update={
            "version": 4,
            "oauth_verification_pending": True,
            "oauth_model_check_deferred": True,
        }
    )
    environments: Final = MemoryRepository(card)
    leases: Final = MemoryLeases()
    callbacks: list[UUID] = []

    async def on_completed(lease: Lease, _request: FinishRequest) -> None:
        callbacks.append(lease.lease_id)

    service: Final = GatewayService(
        CardKeyService(MemoryKeys()),
        environments,
        MemoryPolicies(),
        leases,
        ErrorLogService(FailingLogs()),
        gateway,
        on_api_completed=on_completed,
    )
    lease: Final = Lease(
        lease_id=uuid4(),
        card_id=card.id,
        key_id=uuid4(),
        account_id=card.id,
        request_id=uuid4(),
        channel=card.channel,
        supplier=card.supplier,
        model="gpt-5",
        started_at=utc_now(),
        recovery_version=card.version,
    )
    leases.leases[lease.lease_id] = lease
    request: Final = FinishRequest(
        lease_id=lease.lease_id,
        http_status=200,
        stage="response",
        endpoint="/v1/responses",
        response_completed=True,
        message="completed",
    )

    with pytest.raises(RuntimeError, match="log storage unavailable"):
        await service.finish(request)

    stored: Final = await environments.get(card.id)
    assert stored is not None
    assert lease.lease_id not in leases.leases
    assert stored.oauth_verification_pending is False
    assert stored.oauth_model_check_deferred is False
    assert callbacks == [lease.lease_id]

    # 重复 finish 保持幂等，不重复触发回调。
    await service.finish(request)
    assert callbacks == [lease.lease_id]
