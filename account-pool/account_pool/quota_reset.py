"""编排单卡额度兑换，发送前持久化不明确状态，重试只能复用原兑换身份。"""

from dataclasses import dataclass
from typing import Final, Literal, Protocol
from uuid import UUID, uuid4

import httpx

from account_pool.application.quota_state import filter_routing_quota, routing_quota
from account_pool.credential_ownership import CredentialOwnership
from account_pool.domain import (
    ChannelKind,
    EnvironmentRecord,
    EnvironmentStatus,
    ModelQuotaSnapshot,
    QuotaSnapshot,
    QuotaWindow,
    SupplierKind,
    utc_now,
)
from account_pool.provider_families import provider_family_kind
from account_pool.quota_reset_models import (
    ResetCode,
    ResetObservation,
    ResetOperation,
    ResetReply,
    ResetVerification,
    ResetVerificationRecord,
    VerifiedAPICall,
)


class ResetStore(Protocol):
    async def latest(self, environment_id: UUID) -> ResetOperation | None: ...
    async def get(self, environment_id: UUID, request_id: UUID) -> ResetOperation | None: ...
    async def save(self, operation: ResetOperation) -> None: ...
    async def claim_credit(self, operation: ResetOperation) -> bool: ...
    async def release_credit(self, operation: ResetOperation) -> None: ...
    async def save_verification(self, environment_id: UUID, verification: ResetVerificationRecord) -> None: ...
    async def latest_verification(self, environment_id: UUID) -> ResetVerificationRecord | None: ...
    async def latest_api_call(self, environment_id: UUID) -> VerifiedAPICall | None: ...


class ResetEnvironments(Protocol):
    async def get(self, environment_id: UUID) -> EnvironmentRecord | None: ...
    async def restore_verified(
        self,
        record: EnvironmentRecord,
        model: str,
        quota: QuotaSnapshot,
        model_quotas: tuple[ModelQuotaSnapshot, ...],
    ) -> bool: ...


class ResetUpstream(Protocol):
    async def observe(self, record: EnvironmentRecord) -> ResetObservation: ...
    async def consume(self, record: EnvironmentRecord, operation: ResetOperation) -> ResetReply: ...
    async def verify(self, record: EnvironmentRecord, model: str, recover: bool) -> ResetVerification: ...


def _model_windows(model_quotas: tuple[ModelQuotaSnapshot, ...], model: str) -> tuple[QuotaWindow, ...]:
    return tuple(window for item in model_quotas if item.model == model for window in item.quota.windows)


def recovered_record(
    record: EnvironmentRecord,
    model: str,
    quota: QuotaSnapshot | None = None,
    model_quotas: tuple[ModelQuotaSnapshot, ...] = (),
) -> EnvironmentRecord | None:
    previous_quota: Final = routing_quota(record)
    glm: Final = provider_family_kind(record) == "glm"
    quota_deadline = record.cooldown_until is not None and any(
        window.remaining_percent <= 0 and window.resets_at == record.cooldown_until
        and (quota is None or any(fresh.name == window.name and fresh.remaining_percent > 0 for fresh in quota.windows))
        for window in previous_quota.windows
    )
    if (
        not record.enabled
        or record.manual_cooldown
        or record.auth_file_disabled
        or record.status not in (EnvironmentStatus.READY, EnvironmentStatus.COOLING_DOWN)
        or record.configuration_pending
        or (record.cooldown_until is not None and record.cooldown_until > utc_now() and not quota_deadline)
        or record.desired_configuration_version != record.observed_configuration_version
        or record.last_error not in (None, "上游认证失效，请重新认证")
        or any(
            item.model == model and item.reason != "rate_limit" and item.retry_at > utc_now()
            for item in record.model_cooldowns
        )
    ):
        return None
    return record.model_copy(
        update={
            "status": EnvironmentStatus.READY,
            "automatic_cooldown": False,
            "cooldown_until": None,
            "last_error": None,
            "version": record.version + 1,
            "updated_at": utc_now(),
            "display_quota": quota if glm and quota is not None else record.display_quota,
            "quota": record.quota
            if quota is None or glm
            else record.quota.model_copy(
                update={
                    "windows": quota.windows,
                    "observed_at": quota.observed_at,
                    "source": quota.source,
                    "refresh_attempted_at": quota.refresh_attempted_at,
                    "refresh_status": quota.refresh_status,
                    "refresh_error": quota.refresh_error,
                    "refresh_failures": quota.refresh_failures,
                    "reset_credits_available": quota.reset_credits_available,
                }
            ),
            "model_cooldowns": tuple(
                item for item in record.model_cooldowns if item.model != model or item.reason != "rate_limit"
            ),
            # 成功探针只证伪当前模型的旧零额度，其他模型的未知/有效限制必须保留。
            "model_quotas": tuple(
                item for item in record.model_quotas
                if (quota is None or item.model != model) and not any(fresh.model == item.model for fresh in model_quotas)
            ) + model_quotas + (
                (ModelQuotaSnapshot(model=model, quota=QuotaSnapshot(observed_at=utc_now(), source="provider_api")),)
                if quota is not None and not any(item.model == model for item in model_quotas) else ()
            ),
        }
    )


@dataclass(frozen=True, slots=True)
class QuotaResetService:
    store: ResetStore
    environments: ResetEnvironments
    upstream: ResetUpstream
    ownership: CredentialOwnership

    async def recover_due(self, environment_id: UUID) -> bool:
        from account_pool.quota_recovery_scheduler import due_models

        record = await self.record(environment_id)
        models = due_models(record, utc_now())
        if not models:
            return True
        observation = await self.upstream.observe(record)
        observed_quota: Final = filter_routing_quota(provider_family_kind(record), observation.quota)
        if not observed_quota.windows or any(w.remaining_percent <= 0 for w in observed_quota.windows):
            return False
        succeeded = True
        for model in models:
            if any(w.remaining_percent <= 0 for item in observation.model_quotas if item.model == model for w in item.quota.windows):
                succeeded = False
                continue
            result = await self.verify(environment_id, model, True, source="natural")
            succeeded = succeeded and result.restored
        return succeeded

    async def record(self, environment_id: UUID) -> EnvironmentRecord:
        record: Final = await self.environments.get(environment_id)
        if record is None:
            raise ValueError("卡片不存在")
        if record.oauth_automation_operation is not None:
            raise ValueError("卡片正由授权自动化独占，请先取消任务")
        if record.channel is ChannelKind.OPENAI_COMPATIBLE and provider_family_kind(record) == "glm":
            if record.configuration_pending or record.openai_compatible is None or len(record.openai_compatible.credentials) != 1 or not record.credential_fingerprints:
                raise ValueError("GLM 重置需要已确认归属的单个 Coding Plan Key")
            return record
        if record.channel is not ChannelKind.CLIPROXYAPI or record.supplier is not SupplierKind.OPENAI_CODEX:
            raise ValueError("此卡片不支持官方额度重置")
        if not record.auth_file_name or not record.auth_index or not record.credential_fingerprints:
            raise ValueError("卡片缺少已确认归属的认证文件")
        return record

    async def verify(self, environment_id: UUID, model: str, recover: bool, *, source: Literal["manual", "natural"] = "manual") -> ResetVerification:
        async with self.ownership.operation(environment_id):
            result = await self._verify_locked(environment_id, model, recover)
            await self.store.save_verification(environment_id, ResetVerificationRecord(model=model, result=result, source=source))
            operation = await self.store.latest(environment_id)
            if source == "manual" and operation is not None:
                await self.store.save(operation.model_copy(update={
                    "verification": "restored" if result.restored else "passed" if result.passed else "failed",
                    "message": f"{model}: {result.reason}",
                }))
            return result

    async def _verify_locked(self, environment_id: UUID, model: str, recover: bool) -> ResetVerification:
        record: Final = await self.record(environment_id)
        if model not in record.enabled_models:
            raise ValueError("请选择本卡已启用的模型")
        if recovered_record(record, model) is None:
            return ResetVerification(passed=False, restored=False, reason="independent_block")
        result: Final = await self.upstream.verify(record, model, recover)
        if not result.passed or not result.restored or not recover:
            return result.model_copy(update={"restored": False})
        try:
            observation: Final = await self.upstream.observe(record)
        except (ValueError, httpx.HTTPError, TimeoutError):
            return ResetVerification(passed=True, restored=False, reason="quota_check_failed")
        fresh_model_windows: Final = _model_windows(observation.model_quotas, model)
        quota_windows: Final = filter_routing_quota(provider_family_kind(record), observation.quota).windows
        if any(window.remaining_percent <= 0 for window in (*quota_windows, *fresh_model_windows)):
            return ResetVerification(passed=True, restored=False, reason="quota_not_recovered")
        now: Final = utc_now()
        if not quota_windows or any(
            window.remaining_percent <= 0
            and (window.resets_at is None or window.resets_at > now)
            and not any(current.name == window.name for current in fresh)
            for previous, fresh in (
                (routing_quota(record).windows, quota_windows),
                (_model_windows(record.model_quotas, model), fresh_model_windows),
            )
            for window in previous
        ):
            return ResetVerification(passed=True, restored=False, reason="quota_observation_incomplete")
        # CPA 成功不等于号池恢复；数据库必须仍为验证前快照，且没有独立运行时阻断。
        restored: Final = await self.environments.restore_verified(
            record, model, observation.quota, observation.model_quotas
        )
        return ResetVerification(passed=True, restored=restored, reason="restored" if restored else "state_changed")

    async def prepare(self, environment_id: UUID, previous_request_id: UUID | None, credit_id: str | None = None, provider_scope: str | None = None) -> ResetOperation:
        async with self.ownership.operation(environment_id):
            record: Final = await self.record(environment_id)
            latest: Final = await self.store.latest(environment_id)
            if latest is not None and (
                (latest.status == "prepared" and latest.credential_fingerprints == record.credential_fingerprints)
                or latest.status == "uncertain"
                or (latest.status not in ("prepared", "uncertain") and latest.request_id != previous_request_id)
            ):
                if credit_id is not None and latest.credit_id != credit_id:
                    raise ValueError("已有待核对的兑换，不能替换已确认的重置权益")
                return latest
            observation: Final = await self.upstream.observe(record)
            if provider_scope is not None and provider_scope != observation.provider_scope:
                raise ValueError("供应商账号已变化，请重新查询并确认")
            if provider_family_kind(record) == "glm":
                if (
                    record.openai_compatible is None
                    or "/api/coding/paas/v4" not in str(record.openai_compatible.base_url)
                ):
                    raise ValueError("仅 Coding Plan 接入端点支持 GLM 额度重置与验证")
                if observation.provider_scope is None or not observation.cards:
                    raise ValueError("没有可确认的 GLM 重置权益")
            selected: Final = next((card for card in observation.cards if card.id == credit_id and card.eligible), None)
            chosen: Final = selected.id if selected is not None else observation.credit_id if credit_id is None else None
            if not observation.eligible or observation.available == 0 or chosen is None:
                raise ValueError("没有适用的重置次数或当前无须重置")
            operation: Final = ResetOperation(
                request_id=uuid4(),
                environment_id=environment_id,
                credit_id=chosen,
                credential_fingerprints=record.credential_fingerprints,
                before=observation,
            )
            await self.store.save(operation)
            return operation

    async def consume(self, environment_id: UUID, request_id: UUID) -> ResetOperation:
        async with self.ownership.operation(environment_id):
            record: Final = await self.record(environment_id)
            operation: Final = await self.store.get(environment_id, request_id)
            if operation is None:
                raise ValueError("请先查询并确认本卡的兑换操作")
            if operation.credential_fingerprints != record.credential_fingerprints:
                raise ValueError("凭据已变更，禁止将原兑换身份用于其他凭据")
            if operation.status == "uncertain":
                try:
                    observation = await self.upstream.observe(record)
                except (httpx.HTTPError, TimeoutError, ValueError):
                    return operation
                checked = operation.model_copy(update={"after": observation, "message": "已复查额度，兑换结果仍待核对；未再次发送兑换"})
                await self.store.save(checked)
                return checked
            if operation.status != "prepared":
                return operation
            if operation.before.provider_scope is not None and not await self.store.claim_credit(operation):
                raise ValueError("此供应商重置权益已有兑换记录，请核对原操作，不能从另一张卡重复兑换")
            # 单独提交日志后才发送请求；进程退出或取消也不能生成新兑换身份。
            pending: Final = operation.model_copy(update={"status": "uncertain", "message": "兑换结果待核对"})
            await self.store.save(pending)
            try:
                reply: Final = await self.upstream.consume(record, pending)
            except (httpx.HTTPError, TimeoutError, ValueError):
                return pending
            if reply.code == "nothing_to_reset" and pending.before.provider_scope is not None:
                await self.store.release_credit(pending)
            completed: Final = pending.model_copy(
                update={
                    "status": reply.code,
                    "windows_reset": reply.windows_reset,
                    "message": None,
                }
            )
            await self.store.save(completed)
            try:
                after: Final = await self.upstream.observe(record)
            except (httpx.HTTPError, TimeoutError, ValueError):
                unobserved: Final = completed.model_copy(update={"message": "兑换业务结果已记录，额度复查失败"})
                await self.store.save(unobserved)
                return unobserved
            observed: Final = completed.model_copy(update={"after": after})
            await self.store.save(observed)
            return observed

    async def resolve_uncertain(
        self, environment_id: UUID, request_id: UUID, outcome: ResetCode
    ) -> ResetOperation:
        async with self.ownership.operation(environment_id):
            record: Final = await self.record(environment_id)
            operation: Final = await self.store.get(environment_id, request_id)
            if operation is None:
                raise ValueError("兑换记录不存在")
            if operation.status != "uncertain":
                raise ValueError("仅支持核销不明确状态的兑换记录")
            after: ResetObservation | None = operation.after
            if operation.credential_fingerprints == record.credential_fingerprints:
                try:
                    after = await self.upstream.observe(record)
                except (httpx.HTTPError, TimeoutError, ValueError):
                    pass
            resolved: Final = operation.model_copy(
                update={
                    "status": outcome,
                    "windows_reset": 1 if outcome == "reset" else 0,
                    "after": after,
                    "message": f"人工核对确认：{outcome}",
                }
            )
            await self.store.save(resolved)
            return resolved
