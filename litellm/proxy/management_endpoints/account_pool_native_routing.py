"""将号池额度与套餐快照接入原生 Router 筛选，不发网络请求或扩大密钥范围。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, TypeAlias, TypeVar, cast
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from litellm._logging import verbose_router_logger
from litellm.constants import SESSION_DEPLOYMENT_AFFINITY_TTL_METADATA_KEY
from litellm.proxy.management_endpoints.account_pool_failover import exception_failure, exception_header
from litellm.proxy.management_endpoints.account_pool_integration import pool_identity
from litellm.proxy.management_endpoints.account_pool_management_models import (
    AccountPoolRoutingStatus,
    RoutingGateStatus,
    RoutingQuotaWindowStatus,
    RoutingUnavailableReason,
)
from litellm.proxy.management_endpoints.account_pool_session import has_signed_history, session_identifier
from litellm.responses.utils import ResponsesAPIRequestUtils
from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import EncryptedContentAffinityCheck
from litellm.types.router import AccountPoolRoutingConfig

if TYPE_CHECKING:
    from litellm import Router


class RoutingQuotaWindow(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str | None = None
    window_minutes: int | None = Field(default=None, ge=1)
    remaining_percent: float = Field(ge=0, le=100, allow_inf_nan=False)
    resets_at: AwareDatetime | None = None


class RoutingQuota(BaseModel):
    model_config = ConfigDict(frozen=True)
    remaining_percent: float | None = Field(default=None, ge=0, le=100)
    observed_at: AwareDatetime | None = None
    refresh_status: Literal["complete", "partial", "failed", "unsupported"] | None = None
    extra_usage_enabled: bool | None = None
    windows: tuple[RoutingQuotaWindow, ...] = ()

    def effective(self, now: datetime) -> tuple[float | None, datetime | None]:
        if not self.windows:
            return self.remaining_percent, self.observed_at
        active: Final = tuple(w for w in self.windows if w.resets_at is None or w.resets_at > now)
        return (
            min((w.remaining_percent for w in active), default=None),
            self.observed_at if len(active) == len(self.windows) else None,
        )


class RoutingSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)
    quota: RoutingQuota = Field(default_factory=RoutingQuota)
    model_quotas: dict[str, RoutingQuota] = Field(default_factory=dict)
    model_aliases: dict[str, str] = Field(default_factory=dict)
    model_cooldowns: dict[str, AwareDatetime] = Field(default_factory=dict)
    policy_version: int = Field(default=0, ge=0)
    quota_reserve_percent: float = 0
    quota_reserve_5h_percent: int | None = Field(default=None, ge=0, le=100)
    quota_reserve_weekly_percent: int | None = Field(default=None, ge=0, le=100)
    quota_snapshot_max_age: int = 300
    web_search_history: bool = False
    supported_protocols: tuple[Literal["chat", "responses", "messages", "images"], ...] | None = None
    passthrough_enabled: bool = False
    quota_switch_project: bool = True
    quota_switch_preview_model: bool = True
    fallback_enabled: bool = True
    plan_rank: int | None = None
    subscription_active_until: AwareDatetime | None = None


class RoutingSnapshots:
    def __init__(self) -> None:
        self.values: Mapping[str, RoutingSnapshot] = MappingProxyType({})
        self._local_cooldowns: Mapping[str, Mapping[str, datetime]] = MappingProxyType({})

    def replace(self, values: Mapping[str, RoutingSnapshot]) -> None:
        self.values = MappingProxyType(dict(values))
        self._local_cooldowns = MappingProxyType(
            {env: models for env, models in self._local_cooldowns.items() if env in self.values}
        )

    def record_model_cooldown(self, environment: str, model: str, until: datetime) -> bool:
        current: Final = self.values.get(environment)
        if current is None:
            return False
        existing_local: Final = self._local_cooldowns.get(environment, MappingProxyType({}))
        local_until: Final = max(existing_local[model], until) if model in existing_local else until
        self._local_cooldowns = MappingProxyType(
            {
                **self._local_cooldowns,
                environment: MappingProxyType({**existing_local, model: local_until}),
            }
        )
        existing_snapshot: Final = current.model_cooldowns.get(model)
        effective_until: Final = (
            max(existing_snapshot, local_until) if existing_snapshot is not None else local_until
        )
        updated: Final = current.model_copy(
            update=MappingProxyType({"model_cooldowns": {**current.model_cooldowns, model: effective_until}})
        )
        self.values = MappingProxyType({**self.values, environment: updated})
        return True

    def sync(self, values: Mapping[str, RoutingSnapshot], now: datetime) -> None:
        active_local: Final = MappingProxyType(
            {
                env: active_models
                for env, models in self._local_cooldowns.items()
                if env in values
                and (
                    active_models := MappingProxyType(
                        {model: until for model, until in models.items() if until > now}
                    )
                )
            }
        )
        self._local_cooldowns = active_local
        self.values = MappingProxyType(
            {
                env: (
                    snapshot.model_copy(
                        update=MappingProxyType(
                            {
                                "model_cooldowns": {
                                    model: (
                                        max(local_models[model], snapshot.model_cooldowns[model])
                                        if model in local_models and model in snapshot.model_cooldowns
                                        else local_models[model]
                                        if model in local_models
                                        else snapshot.model_cooldowns[model]
                                    )
                                    for model in (*snapshot.model_cooldowns, *local_models)
                                }
                            }
                        )
                    )
                    if (local_models := active_local.get(env)) is not None
                    else snapshot
                )
                for env, snapshot in values.items()
            }
        )


snapshots: Final = RoutingSnapshots()
Deployment = TypeVar("Deployment", bound=Mapping[str, object])


def exhausted_snapshot(
    error: Exception, deployments: Sequence[Mapping[str, object]], model: str | None = None
) -> RoutingSnapshot | None:
    """只接管已识别卡片的额度耗尽；普通速率限制仍走原生策略。"""
    identity: Final = pool_identity.get()
    if identity is None or exception_header(error, "x-account-pool-rebuild") == "disabled":
        return None
    from litellm.types.router import RouterRateLimitError, RouterRateLimitErrorBasic

    if isinstance(error, (RouterRateLimitError, RouterRateLimitErrorBasic)) and model is not None:
        scoped: Final = tuple(
            item
            for item in deployments
            if isinstance(info := item.get("model_info"), Mapping)
            and (identity.card_id is None or info.get("account_pool_environment_id") == str(identity.card_id))
        )
        known: Final = tuple(snapshot_for(item, snapshots.values) for item in scoped)
        if not known or any(snapshot is None for snapshot in known):
            return None
        depleted: Final = tuple(
            snapshot
            for snapshot in known
            if snapshot is not None
            and quota_depleted(snapshot, model, now_utc())
        )
        if len(depleted) != len(known):
            return None
        # 多卡配置不一致时保守处理：所有耗尽候选都允许，才启用模型替代。
        return RoutingSnapshot(quota_switch_preview_model=all(s.quota_switch_preview_model for s in depleted))
    failure: Final = exception_failure(error)
    if failure != "quota_exhausted" and not (
        failure is None
        and getattr(error, "status_code", None) == 429
        and re.search(r"\b(insufficient_quota|quota_exceeded|usage_limit_reached|quota_exhausted)\b", str(error))
    ):
        return None
    failed: Final = getattr(error, "failed_deployment_id", None)
    for deployment in deployments:
        info: Final = deployment.get("model_info")
        if isinstance(info, Mapping) and info.get("id") == failed and info.get("account_pool_environment_id"):
            return snapshots.values.get(str(info["account_pool_environment_id"]), RoutingSnapshot())
    return None


def unavailable_snapshot(error: Exception, deployments: Sequence[Mapping[str, object]]) -> RoutingSnapshot | None:
    reason: Final = exception_failure(error)
    replay: Final = exception_header(error, "x-account-pool-rebuild")
    if (
        pool_identity.get() is None
        or replay == "disabled"
        or reason
        not in (
            "rate_limit",
            "upstream_unavailable",
            "model_unavailable",
            "account_unavailable",
            "subscription_expired",
        )
    ):
        return None
    if reason in ("rate_limit", "upstream_unavailable") and replay != "retry-exhausted":
        return None
    failed: Final = getattr(error, "failed_deployment_id", None)
    preflight: Final = preflight_rejected(error)
    return next(
        (
            snapshot
            for deployment in deployments
            if isinstance(info := deployment.get("model_info"), Mapping)
            and cast(  # cast-ok: Only the deployment ID is read from the checked model-info mapping.
                Mapping[str, object], info
            ).get("id")
            == failed
            and (snapshot := snapshot_for(deployment, snapshots.values)) is not None
            and (snapshot.fallback_enabled or (preflight and reason == "account_unavailable" and snapshot.quota_switch_project))
        ),
        None,
    )


def deplete_failed_deployment(
    error: Exception, deployments: Sequence[Mapping[str, object]], model: str
) -> bool:
    """网关已判定该卡不可用，立即在本地快照标记，避免后续请求等到下一次对账才绕开它。"""
    failed: Final = getattr(error, "failed_deployment_id", None)
    if not isinstance(failed, str) or not failed:
        return False
    environment: Final = next(
        (
            str(info["account_pool_environment_id"])
            for deployment in deployments
            if isinstance(info := deployment.get("model_info"), Mapping)
            and info.get("id") == failed
            and info.get("account_pool_environment_id")
        ),
        None,
    )
    current: Final = None if environment is None else snapshots.values.get(environment)
    if environment is None or current is None:
        return False
    depleted: Final = RoutingQuota(remaining_percent=0, observed_at=now_utc())
    target_model: Final = current.model_aliases.get(model, model)
    # 卡片发布分模型额度时只标记该模型，否则只能按整卡标记。
    updated: Final = (
        current.model_copy(update={"model_quotas": {**current.model_quotas, target_model: depleted}})
        if target_model in current.model_quotas
        else current.model_copy(update={"quota": depleted})
    )
    snapshots.replace({**snapshots.values, environment: updated})
    return True


def cooldown_failed_deployment(
    error: Exception, deployments: Sequence[Mapping[str, object]], model: str
) -> bool:
    """对多卡池中刚失效的部署写入本地短期模型冷却，避免后续请求仍优先撞在同一张故障卡上。"""
    failed: Final = getattr(error, "failed_deployment_id", None)
    reason: Final = exception_failure(error)
    if (
        not isinstance(failed, str)
        or not failed
        or exception_header(error, "x-account-pool-rebuild") == "disabled"
        or reason
        not in ("account_unavailable", "model_unavailable", "subscription_expired", "rate_limit", "upstream_unavailable")
    ):
        return False
    if reason == "upstream_unavailable" and not (
        preflight_rejected(error) or exception_header(error, "x-account-pool-rebuild") == "retry-exhausted"
    ):
        return False
    environments: Final = {
        str(info["account_pool_environment_id"])
        for deployment in deployments
        if isinstance(info := deployment.get("model_info"), Mapping) and info.get("account_pool_environment_id")
    }
    if len(environments) <= 1:
        return False
    environment: Final = next(
        (
            str(info["account_pool_environment_id"])
            for deployment in deployments
            if isinstance(info := deployment.get("model_info"), Mapping)
            and info.get("id") == failed
            and info.get("account_pool_environment_id")
        ),
        None,
    )
    current: Final = None if environment is None else snapshots.values.get(environment)
    if environment is None or current is None:
        return False
    preflight: Final = preflight_rejected(error)
    preflight_reason: Final = exception_header(error, "x-account-pool-preflight-reason") if preflight else None
    # 短暂并发满属于瞬时槽位竞争，不是模型冷却或账号故障；当前请求已由排重切卡，不应写入整卡冷却。
    if preflight_reason == "concurrency":
        return False
    raw_retry_after: Final = exception_header(error, "retry-after")
    retry_after_seconds: Final = (
        min(3600, max(0, int(raw_retry_after.strip())))
        if raw_retry_after and raw_retry_after.strip().isdecimal()
        else 0
    )
    # 网关执行前已返回明确重试秒数（如模型剩余冷却）时直接遵循，避免把 1 秒/20 秒放大成 60 秒。
    seconds: Final = (
        retry_after_seconds
        if preflight and retry_after_seconds > 0
        else max(
            retry_after_seconds,
            60 if reason in ("account_unavailable", "model_unavailable", "subscription_expired") else 15,
        )
    )
    now: Final = now_utc()
    target_model: Final = current.model_aliases.get(model, model)
    cooldown_until: Final = now + timedelta(seconds=seconds)
    return snapshots.record_model_cooldown(environment, target_model, cooldown_until)


def preflight_rejected(error: Exception) -> bool:
    """网关在执行前拒绝了请求，上游未被调用，因此换卡不会重放任何已产生的副作用。"""
    return exception_header(error, "x-account-pool-preflight") == "rejected"


def quota_failover_exclusions(
    deployments: Sequence[Mapping[str, object]], failed: str, previous: Sequence[str], model: str
) -> tuple[str, ...]:
    """仅保留当前密钥范围内有额度的号池部署，排除本请求已经失败的部署。"""
    identity: Final = pool_identity.get()
    eligible: Final = eligible_deployments(deployments, model, snapshots.values, now_utc())
    return tuple(
        dict.fromkeys(
            (
                *previous,
                failed,
                *(
                    str(info["id"])
                    for deployment in deployments
                    if isinstance(info := deployment.get("model_info"), Mapping)
                    and (
                        not info.get("account_pool_environment_id")
                        or deployment not in eligible
                        or identity is not None
                        and identity.card_id is not None
                        and info.get("account_pool_environment_id") != str(identity.card_id)
                    )
                ),
            )
        )
    )


def snapshot_for(deployment: Mapping[str, object], values: Mapping[str, RoutingSnapshot]) -> RoutingSnapshot | None:
    info: Final = deployment.get("model_info")
    if not isinstance(info, Mapping):
        return None
    card: Final = cast(Mapping[str, object], info).get("account_pool_environment_id")
    return values.get(card) if isinstance(card, str) else None


def window_reserve(snapshot: RoutingSnapshot, minutes: int | None) -> float:
    override: Final = (
        snapshot.quota_reserve_5h_percent if minutes == 300
        else snapshot.quota_reserve_weekly_percent if minutes == 10080 else None
    )
    return snapshot.quota_reserve_percent if override is None else override


def _quota_object_depleted(snapshot: RoutingSnapshot, quota: RoutingQuota, now: datetime) -> bool:
    if quota.windows:
        return any(_window_depleted(snapshot, quota, window, now) for window in quota.windows)
    return (
        quota.extra_usage_enabled is not True
        and quota.remaining_percent is not None
        and quota.remaining_percent <= snapshot.quota_reserve_percent
    )


def quota_depleted(snapshot: RoutingSnapshot, model: str, now: datetime) -> bool:
    target: Final = snapshot.model_aliases.get(model, model)
    model_quota: Final = snapshot.model_quotas.get(target)
    if model_quota is not None and _quota_object_depleted(snapshot, model_quota, now):
        return True
    # 卡片级主窗口或余额归零时同样阻断路由，防止分模型快照掩盖整卡已耗尽状态。
    return _quota_object_depleted(snapshot, snapshot.quota, now)


def _window_depleted(snapshot: RoutingSnapshot, quota: RoutingQuota, window: RoutingQuotaWindow, now: datetime) -> bool:
    return (
        (window.resets_at is None or window.resets_at > now)
        and (quota.extra_usage_enabled is not True or window.name == "Extra usage")
        and window.remaining_percent <= window_reserve(snapshot, window.window_minutes)
    )


QuotaFreshness: TypeAlias = Literal["missing", "fresh", "stale", "expired"]
STALE_GRACE_FACTOR: Final = 3


def quota_freshness(snapshot: RoutingSnapshot, model: str, now: datetime) -> QuotaFreshness:
    target: Final = snapshot.model_aliases.get(model, model)
    quota: Final = snapshot.model_quotas.get(target, snapshot.quota)
    observed: Final = quota.observed_at
    if observed is None:
        return "missing"
    age: Final = (now - observed).total_seconds()
    if age <= snapshot.quota_snapshot_max_age and quota.refresh_status in (None, "complete"):
        return "fresh"
    if age <= snapshot.quota_snapshot_max_age * STALE_GRACE_FACTOR:
        return "stale"
    return "expired"



def unavailable_reason(snapshot: RoutingSnapshot, model: str, now: datetime) -> RoutingUnavailableReason | None:
    target: Final = snapshot.model_aliases.get(model, model)
    cooldown: Final = snapshot.model_cooldowns.get(target)
    if cooldown is not None and cooldown > now:
        return "model_cooldown"
    if snapshot.subscription_active_until is not None and snapshot.subscription_active_until <= now:
        return "subscription_expired"
    if quota_depleted(snapshot, model, now):
        return "quota_exhausted"
    return None


def available(snapshot: RoutingSnapshot, model: str, now: datetime) -> bool:
    return unavailable_reason(snapshot, model, now) is None


def _explain_windows(
    snapshot: RoutingSnapshot, quota: RoutingQuota, now: datetime
) -> tuple[RoutingQuotaWindowStatus, ...]:
    if quota.windows:
        return tuple(
            RoutingQuotaWindowStatus(
                window_minutes=window.window_minutes,
                remaining_percent=window.remaining_percent,
                threshold_percent=window_reserve(snapshot, window.window_minutes),
                resets_at=window.resets_at,
                tripped=_window_depleted(snapshot, quota, window, now),
            )
            for window in quota.windows
        )
    if _quota_object_depleted(snapshot, quota, now) and quota.remaining_percent is not None:
        return (
            RoutingQuotaWindowStatus(
                window_minutes=None,
                remaining_percent=quota.remaining_percent,
                threshold_percent=snapshot.quota_reserve_percent,
                resets_at=None,
                tripped=True,
            ),
        )
    return ()


def explain(card_id: UUID, snapshot: RoutingSnapshot, model: str, now: datetime) -> AccountPoolRoutingStatus:
    target: Final = snapshot.model_aliases.get(model, model)
    model_quota: Final = snapshot.model_quotas.get(target)
    quota: Final = model_quota if model_quota is not None else snapshot.quota
    observed: Final = quota.observed_at
    cooldown: Final = snapshot.model_cooldowns.get(target)
    freshness: Final = quota_freshness(snapshot, model, now)
    model_depleted: Final = model_quota is not None and _quota_object_depleted(snapshot, model_quota, now)
    card_depleted: Final = _quota_object_depleted(snapshot, snapshot.quota, now)
    model_windows: Final = _explain_windows(snapshot, quota, now)
    # 分模型有余额但整卡已耗尽时，补充展示真正触线的整卡窗口，避免诊断面板出现矛盾。
    card_windows: Final = (
        tuple(item for item in _explain_windows(snapshot, snapshot.quota, now) if item.tripped)
        if model_quota is not None and card_depleted
        else ()
    )
    windows: Final = (*model_windows, *card_windows)
    quota_detail: Final = (
        "card quota exhausted" if model_quota is not None and card_depleted and not model_depleted else None
    )
    reason: Final = unavailable_reason(snapshot, model, now)
    return AccountPoolRoutingStatus(
        card_id=card_id,
        model=model,
        resolved_model=target,
        evaluated_at=now,
        eligible=reason is None,
        reason=reason,
        policy_version=snapshot.policy_version,
        inherits_global=snapshot.policy_version == 0,
        observed_at=observed,
        age_seconds=None if observed is None else (now - observed).total_seconds(),
        max_age_seconds=snapshot.quota_snapshot_max_age,
        stale_grace_seconds=snapshot.quota_snapshot_max_age * STALE_GRACE_FACTOR,
        quota_reserve_percent=snapshot.quota_reserve_percent,
        quota_reserve_5h_percent=snapshot.quota_reserve_5h_percent,
        quota_reserve_weekly_percent=snapshot.quota_reserve_weekly_percent,
        windows=windows,
        gates=(
            RoutingGateStatus(
                gate="model_cooldown",
                passed=cooldown is None or cooldown <= now,
                detail=None if cooldown is None else f"cooldown until {cooldown.isoformat()}",
            ),
            RoutingGateStatus(
                gate="subscription",
                passed=snapshot.subscription_active_until is None or snapshot.subscription_active_until > now,
                detail=None
                if snapshot.subscription_active_until is None
                else f"active until {snapshot.subscription_active_until.isoformat()}",
            ),
            RoutingGateStatus(
                gate="quota",
                passed=not quota_depleted(snapshot, model, now),
                detail=quota_detail,
            ),
            RoutingGateStatus(gate="freshness", passed=True, detail=freshness),
        ),
    )


def protocol_available(snapshot: RoutingSnapshot) -> bool:
    identity: Final = pool_identity.get()
    return (snapshot.supported_protocols is None or identity is None or identity.protocol is None
            or identity.protocol in snapshot.supported_protocols)


def deployment_blocked(deployment: Mapping[str, object]) -> bool:
    info: Final = deployment.get("model_info")
    return deployment.get("blocked") is True or (isinstance(info, Mapping) and info.get("blocked") is True)


def exclusion_reason(
    deployment: Deployment, model: str, values: Mapping[str, RoutingSnapshot], now: datetime
) -> str | None:
    if deployment_blocked(deployment):
        return "blocked"
    snapshot: Final = snapshot_for(deployment, values)
    if snapshot is None:
        return None
    if not protocol_available(snapshot):
        return "protocol"
    return unavailable_reason(snapshot, model, now)


def eligible_deployments(
    deployments: Sequence[Deployment], model: str, values: Mapping[str, RoutingSnapshot], now: datetime
) -> list[Deployment]:
    eligible: Final = [
        deployment
        for deployment in deployments
        if exclusion_reason(deployment, model, values, now) is None
    ]
    if deployments and not eligible:
        verbose_router_logger.info(
            "account pool excluded every candidate for model %s: %s",
            model,
            tuple(
                reason
                for deployment in deployments
                if (reason := exclusion_reason(deployment, model, values, now)) is not None
            ),
        )
    return eligible


def rank(snapshot: RoutingSnapshot, model: str, selection: str, now: datetime) -> tuple[float, float]:
    quota: Final = snapshot.model_quotas.get(snapshot.model_aliases.get(model, model), snapshot.quota)
    remaining_percent, observed_at = quota.effective(now)
    fresh: Final = (
        observed_at is not None and quota.refresh_status in (None, "complete")
        and (now - observed_at).total_seconds() <= snapshot.quota_snapshot_max_age
    )
    remaining: Final = -remaining_percent if fresh and remaining_percent is not None else float("inf")
    if selection == "plan":
        return (-float(snapshot.plan_rank) if snapshot.plan_rank is not None else float("inf"), remaining)
    if selection == "expiry":
        return (
            snapshot.subscription_active_until.timestamp() if snapshot.subscription_active_until else float("inf"),
            remaining,
        )
    return remaining, 0.0


def preferred_deployments(
    deployments: Sequence[Deployment],
    model: str,
    config: AccountPoolRoutingConfig,
    values: Mapping[str, RoutingSnapshot],
    now: datetime,
) -> list[Deployment]:
    if config.selection == "native":
        return list(deployments)
    if config.selection == "ordered":
        positions: Final = {card: index for index, card in enumerate(config.preferred_account_ids)}
        preferred: Final = tuple(
            (
                deployment,
                positions.get(str(cast(Mapping[str, object], info).get("account_pool_environment_id")), len(positions)),
            )
            for deployment in deployments
            if isinstance((info := deployment.get("model_info")), Mapping)
            and cast(Mapping[str, object], info).get("account_pool_environment_id") is not None
        )
        best_position: Final = min((position for _, position in preferred), default=len(positions))
        return [
            deployment
            for deployment in deployments
            if not any(item is deployment for item, _ in preferred)
            or any(item is deployment and position == best_position for item, position in preferred)
        ]
    ranked: Final = tuple(
        rank(snapshot, model, config.selection, now)
        for deployment in deployments
        if (snapshot := snapshot_for(deployment, values)) is not None
    )
    best: Final = min(ranked, default=None)
    return [
        deployment
        for deployment in deployments
        if (snapshot := snapshot_for(deployment, values)) is None
        or rank(snapshot, model, config.selection, now) == best
    ]


def effective_config(default: AccountPoolRoutingConfig) -> AccountPoolRoutingConfig:
    identity: Final = pool_identity.get()
    override: Final = identity.router_settings if identity is not None else None
    return (
        override.account_pool_routing if override is not None and override.account_pool_routing is not None else default
    )


def session_metadata(
    config: AccountPoolRoutingConfig, request: Mapping[str, object] | None = None
) -> dict[str, object]:
    identity: Final = pool_identity.get()
    if not config.session_affinity or identity is None:
        return {}
    session: Final = session_identifier(dict(identity.headers), request or {})
    if session is None:
        return {}
    return {
        "session_id": session,
        "user_api_key_hash": identity.key_hash,
        SESSION_DEPLOYMENT_AFFINITY_TTL_METADATA_KEY: config.session_affinity_ttl_seconds,
        "account_pool_signed_continuation": has_signed_history(dict(request or {})),
    }


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def continuation_deployments(
    deployments: Sequence[Deployment], request: Mapping[str, object], router: Router | None = None
) -> list[Deployment]:
    previous: Final = request.get("previous_response_id")
    routed_origin: Final = request.get("_conversation_origin_deployment_id")
    pinned: Final = (
        routed_origin
        if isinstance(routed_origin, str) and routed_origin
        else ResponsesAPIRequestUtils.get_model_id_from_response_id(previous)
        if isinstance(previous, str)
        else EncryptedContentAffinityCheck._extract_model_id_from_input(request.get("input"))  # pyright: ignore[reportPrivateUsage]  # Reuse native encrypted-content decoding to keep protocol markers compatible.
    )
    if pinned is None:
        return list(deployments)
    identity: Final = pool_identity.get()
    if identity is None:
        return list(deployments)
    pool_candidates: Final = tuple(
        item
        for item in deployments
        if isinstance(item.get("model_info"), Mapping)
        and cast(Mapping[str, object], item["model_info"]).get("account_pool_environment_id") is not None
    )
    if not pool_candidates:
        return list(deployments)
    origin: Final = router.get_deployment(model_id=pinned) if router is not None else None
    boundary: Final = (
        EncryptedContentAffinityCheck._encryption_boundary_key(origin.litellm_params)  # pyright: ignore[reportPrivateUsage]  # Reuse native boundary matching across models.
        if origin is not None and not isinstance(previous, str)
        else None
    )
    return [
        item
        for item in deployments
        if isinstance(item.get("model_info"), Mapping)
        and (
            cast(Mapping[str, object], item["model_info"]).get("id") == pinned
            or boundary is not None
            and EncryptedContentAffinityCheck._encryption_boundary_key(item.get("litellm_params")) == boundary  # pyright: ignore[reportPrivateUsage]  # Keep native boundary matching authoritative.
        )
    ]
