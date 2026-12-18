"""本模块使用 PostgreSQL 租约统一多进程并发、会话粘性和短暂故障冷却，不承载模型流量。"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Final, Protocol
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from account_pool.card_keys import hash_card_key
from account_pool.domain import EnvironmentRecord, ModelCooldown, utc_now
from account_pool.gateway_contracts import AcquireRejected, AcquireRequest, Candidate, Lease, Resolution
from account_pool.repository import database_connection
from account_pool.runtime_rollout_repository import RUNTIME_ROLLOUT_SCHEMA

_SCHEMA: Final = (
    """CREATE TABLE IF NOT EXISTS account_pool_leases (
        lease_id uuid PRIMARY KEY, account_id uuid NOT NULL, expires_at timestamptz NOT NULL, payload jsonb NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS account_pool_leases_account_idx ON account_pool_leases (account_id, expires_at)",
    "CREATE INDEX IF NOT EXISTS account_pool_leases_expires_idx ON account_pool_leases (expires_at)",
    """CREATE TABLE IF NOT EXISTS account_pool_sessions (
        binding_hash text PRIMARY KEY, card_id uuid NOT NULL, account_id uuid NOT NULL, expires_at timestamptz NOT NULL
    )""",
    "ALTER TABLE account_pool_sessions ADD COLUMN IF NOT EXISTS card_id uuid",
    # 旧会话无法从单向绑定摘要恢复卡片归属，升级时丢弃短期粘性，避免删除卡片后遗留绑定。
    "DELETE FROM account_pool_sessions WHERE card_id IS NULL",
    "ALTER TABLE account_pool_sessions ALTER COLUMN card_id SET NOT NULL",
    "CREATE INDEX IF NOT EXISTS account_pool_sessions_card_idx ON account_pool_sessions (card_id)",
    """CREATE TABLE IF NOT EXISTS account_pool_runtime_cooldown (
        account_id uuid PRIMARY KEY, expires_at timestamptz NOT NULL
    )""",
)
_TIMEOUT_STREAK_THRESHOLD: Final = 3
_TIMEOUT_STREAK_COOLDOWN_SECONDS: Final = 300


class CooldownRepository(Protocol):
    async def clear_cooldown(self, account_id: UUID) -> None: ...


class LeaseRepository(CooldownRepository, Protocol):
    async def sticky(self, binding_hash: str | None) -> UUID | None: ...
    async def cooling(self) -> tuple[UUID, ...]: ...
    async def in_flight_counts(self, account_id: UUID | None = None) -> dict[UUID, int]: ...
    async def acquire(
        self,
        request: AcquireRequest,
        resolution: Resolution,
        candidate: Candidate,
        binding_hash: str | None,
    ) -> Lease | AcquireRejected: ...
    async def get(self, lease_id: UUID) -> Lease | None: ...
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
    ) -> None: ...


class PostgresLeaseRepository:
    def __init__(self, database_url: str) -> None:
        self._database_url: Final = database_url

    async def initialize(self) -> None:
        async with database_connection(self._database_url) as connection:
            for statement in (*_SCHEMA, RUNTIME_ROLLOUT_SCHEMA):
                await connection.execute(statement)
            await connection.execute(
                """CREATE TABLE IF NOT EXISTS account_pool_token_budget_windows (
                    account_id uuid NOT NULL REFERENCES account_pool_environments(id) ON DELETE CASCADE,
                    window_seconds integer NOT NULL,
                    window_started_at timestamptz NOT NULL,
                    settled_tokens bigint NOT NULL,
                    PRIMARY KEY (account_id, window_seconds, window_started_at)
                )"""
            )

    async def sticky(self, binding_hash: str | None) -> UUID | None:
        if binding_hash is None:
            return None
        async with database_connection(self._database_url) as connection:
            cursor: Final = await connection.execute(
                "SELECT account_id FROM account_pool_sessions WHERE binding_hash = %s AND expires_at > now()",
                (binding_hash,),
            )
            row: Final = await cursor.fetchone()
        return None if row is None else TypeAdapter(UUID).validate_python(row["account_id"])

    async def cooling(self) -> tuple[UUID, ...]:
        async with database_connection(self._database_url) as connection:
            cursor: Final = await connection.execute(
                "SELECT account_id FROM account_pool_runtime_cooldown WHERE expires_at > now()",
            )
            rows: Final = await cursor.fetchall()
        return tuple(TypeAdapter(UUID).validate_python(row["account_id"]) for row in rows)

    async def in_flight_counts(self, account_id: UUID | None = None) -> dict[UUID, int]:
        async with database_connection(self._database_url) as connection:
            if account_id is not None:
                cursor: Final = await connection.execute(
                    "SELECT account_id, count(*)::int AS used "
                    "FROM account_pool_leases WHERE account_id = %s AND expires_at > now() GROUP BY account_id",
                    (account_id,),
                )
            else:
                cursor = await connection.execute(
                    "SELECT account_id, count(*)::int AS used "
                    "FROM account_pool_leases WHERE expires_at > now() GROUP BY account_id",
                )
            rows: Final = await cursor.fetchall()
        return {
            TypeAdapter(UUID).validate_python(row["account_id"]): TypeAdapter(int).validate_python(row["used"])
            for row in rows
        }

    async def clear_cooldown(self, account_id: UUID) -> None:
        async with database_connection(self._database_url) as connection:
            await connection.execute("DELETE FROM account_pool_runtime_cooldown WHERE account_id = %s", (account_id,))

    async def acquire(
        self,
        request: AcquireRequest,
        resolution: Resolution,
        candidate: Candidate,
        binding_hash: str | None,
    ) -> Lease | AcquireRejected:
        async with database_connection(self._database_url) as connection:
            # 锁顺序固定；策略更新也锁环境行，快照版本变化时拒绝使用旧授权或旧配置。
            if binding_hash is not None:
                await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (binding_hash,))
                binding_cursor: Final = await connection.execute(
                    "SELECT account_id FROM account_pool_sessions WHERE binding_hash = %s AND expires_at > now()",
                    (binding_hash,),
                )
                binding_row: Final = await binding_cursor.fetchone()
                if (
                    binding_row is not None
                    and binding_row["account_id"] != candidate.id
                    and not request.allow_session_rebind
                ):
                    return AcquireRejected(reason="session")
            for identifier, version, policy_version in sorted(
                {
                    (resolution.card_id, request.card_version, request.policy_version),
                    (candidate.id, request.account_version, request.account_policy_version),
                }
            ):
                if not await lock_version(connection, identifier, version, policy_version):
                    return AcquireRejected(reason="configuration")
            if request.card_key:
                key_cursor: Final = await connection.execute(
                    "SELECT key_id FROM account_pool_card_keys WHERE card_id = %s AND key_id = %s "
                    "AND key_hash = %s AND revoked_at IS NULL FOR UPDATE",
                    (resolution.card_id, resolution.key_id, hash_card_key(request.card_key)),
                )
                if await key_cursor.fetchone() is None:
                    return AcquireRejected(reason="configuration")
            elif request.binding_id is not None:
                key_binding_cursor: Final = await connection.execute(
                    "SELECT key_id FROM account_pool_card_keys WHERE card_id = %s AND key_id = %s "
                    "AND revoked_at IS NULL FOR UPDATE",
                    (resolution.card_id, request.binding_id),
                )
                if await key_binding_cursor.fetchone() is None:
                    return AcquireRejected(reason="configuration")
            now: Final = utc_now()
            current_cursor: Final = await connection.execute(
                "SELECT payload FROM account_pool_environments WHERE id = %s", (candidate.id,)
            )
            current_row: Final = await current_cursor.fetchone()
            current: Final = None if current_row is None else EnvironmentRecord.model_validate(current_row["payload"])
            model_cooling: Final = (
                next((item for item in current.model_cooldowns if item.model == request.model), None)
                if current is not None
                else None
            )
            if model_cooling is not None and model_cooling.retry_at > now:
                return AcquireRejected(
                    reason="cooldown",
                    retry_after_seconds=min(86400, math.ceil((model_cooling.retry_at - now).total_seconds())),
                )
            needs_recovery_probe: Final = (
                model_cooling is not None
                and model_cooling.reason != "timeout_tracking"
                and not (
                    model_cooling.timeout_state_at is not None
                    and model_cooling.consecutive_timeouts == 0
                    and model_cooling.reason == "consecutive_timeouts"
                )
            )
            if needs_recovery_probe:
                probe: Final = await connection.execute(
                    "SELECT 1 FROM account_pool_leases WHERE account_id = %s "
                    "AND expires_at > now() AND payload->>'model' = %s LIMIT 1",
                    (candidate.id, request.model),
                )
                if await probe.fetchone() is not None:
                    # 已有恢复请求在途，走短暂并发等待，不把这张卡重新判为冷却。
                    return AcquireRejected(reason="concurrency")
            await connection.execute(
                "DELETE FROM account_pool_leases WHERE account_id = %s AND expires_at <= now()", (candidate.id,)
            )
            cooldown: Final = await connection.execute(
                "SELECT account_id FROM account_pool_runtime_cooldown WHERE account_id = %s AND expires_at > now()",
                (candidate.id,),
            )
            if await cooldown.fetchone() is not None:
                return AcquireRejected(reason="cooldown")
            counted: Final = await connection.execute(
                "SELECT count(*) AS used FROM account_pool_leases WHERE account_id = %s",
                (candidate.id,),
            )
            counted_row: Final = await counted.fetchone()
            if counted_row is None or (
                candidate.concurrency_limit > 0
                and TypeAdapter(int).validate_python(counted_row["used"]) >= candidate.concurrency_limit
            ):
                return AcquireRejected(reason="concurrency")
            budget_limit: Final = candidate.policy.routing.token_budget_limit
            budget_window_seconds: Final = (
                candidate.policy.routing.token_budget_window_seconds if budget_limit is not None else None
            )
            budget_window_started_at: Final = (
                await reserve_token_budget(
                    connection,
                    candidate.id,
                    budget_limit,
                    candidate.policy.routing.token_budget_window_seconds,
                    request.estimated_tokens,
                    now,
                )
                if budget_limit is not None
                else None
            )
            if budget_limit is not None and budget_window_started_at is None:
                return AcquireRejected(reason="token_budget")
            lease: Final = Lease(
                lease_id=uuid4(),
                account_id=candidate.id,
                card_id=resolution.card_id,
                key_id=resolution.key_id,
                request_id=request.request_id,
                model=request.model,
                channel=candidate.channel,
                supplier=candidate.supplier,
                started_at=now,
                recovery_version=current.version if current is not None and not request.model_test and (
                    current.oauth_model_check_deferred or current.automatic_cooldown
                ) else None,
                reserved_tokens=request.estimated_tokens if budget_limit is not None else 0,
                budget_enabled=budget_limit is not None,
                budget_window_seconds=budget_window_seconds,
                budget_window_started_at=budget_window_started_at,
                attempt=request.attempt,
                routing_reason=request.routing_reason,
            )
            await connection.execute(
                "INSERT INTO account_pool_leases VALUES (%s, %s, %s, %s)",
                (
                    lease.lease_id,
                    candidate.id,
                    now + timedelta(seconds=request.timeout_seconds + 30),
                    Jsonb(lease.model_dump(mode="json")),
                ),
            )
            if binding_hash is not None:
                await connection.execute(
                    "INSERT INTO account_pool_sessions (binding_hash, card_id, account_id, expires_at) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (binding_hash) DO UPDATE SET "
                    "card_id = EXCLUDED.card_id, account_id = EXCLUDED.account_id, expires_at = EXCLUDED.expires_at",
                    (
                        binding_hash,
                        resolution.card_id,
                        candidate.id,
                        now + timedelta(seconds=resolution.policy.routing.session_affinity_ttl),
                    ),
                )
            await connection.execute(
                "UPDATE account_pool_card_keys SET last_used_at = %s WHERE key_id = %s",
                (now, resolution.key_id),
            )
            return lease

    async def get(self, lease_id: UUID) -> Lease | None:
        async with database_connection(self._database_url) as connection:
            cursor: Final = await connection.execute(
                "SELECT payload FROM account_pool_leases WHERE lease_id = %s",
                (lease_id,),
            )
            row: Final = await cursor.fetchone()
        return None if row is None else Lease.model_validate(row["payload"])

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
        async with database_connection(self._database_url) as connection:
            await _release_lease(
                connection,
                lease,
                cooldown_seconds,
                actual_tokens,
                model_cooldown_seconds,
                model_succeeded,
                timeout_failure,
                clear_sessions,
                failure_reason,
            )


async def _release_lease(
    connection: psycopg.AsyncConnection[Mapping[str, object]],
    lease: Lease,
    cooldown_seconds: int,
    actual_tokens: int | None,
    model_cooldown_seconds: int = 0,
    model_succeeded: bool = False,
    timeout_failure: bool = False,
    clear_sessions: bool = False,
    failure_reason: str | None = None,
) -> None:
    environment: Final = await connection.execute(
        "SELECT id, payload FROM account_pool_environments WHERE id = %s FOR UPDATE",
        (lease.account_id,),
    )
    environment_row: Final = await environment.fetchone()
    deleted: Final = await connection.execute(
        "DELETE FROM account_pool_leases WHERE lease_id = %s RETURNING lease_id", (lease.lease_id,)
    )
    deleted_row: Final = await deleted.fetchone()
    if (
        deleted_row is not None
        and environment_row is not None
        and (model_cooldown_seconds or model_succeeded or timeout_failure)
    ):
        record: Final = EnvironmentRecord.model_validate(environment_row["payload"])
        settled: Final = settle_model_cooldowns(
            record.model_cooldowns,
            lease,
            model_cooldown_seconds,
            model_succeeded,
            utc_now(),
            timeout_failure=timeout_failure,
            failure_reason=failure_reason,
        )
        if settled != record.model_cooldowns:
            await connection.execute(
                "UPDATE account_pool_environments SET payload = jsonb_set(payload, '{model_cooldowns}', %s::jsonb) WHERE id = %s",
                (Jsonb([item.model_dump(mode="json") for item in settled]), lease.account_id),
            )
    if (
        deleted_row is not None
        and lease.budget_window_seconds is not None
        and lease.budget_window_started_at is not None
    ):
        await connection.execute(
            "UPDATE account_pool_token_budget_windows SET settled_tokens = settled_tokens + %s "
            "WHERE account_id = %s AND window_seconds = %s AND window_started_at = %s",
            (
                actual_tokens or 0,
                lease.account_id,
                lease.budget_window_seconds,
                lease.budget_window_started_at,
            ),
        )
    if cooldown_seconds and environment_row is not None and deleted_row is not None:
        await connection.execute(
            "INSERT INTO account_pool_runtime_cooldown VALUES (%s, %s) "
            "ON CONFLICT (account_id) DO UPDATE SET expires_at = GREATEST("
            "account_pool_runtime_cooldown.expires_at, EXCLUDED.expires_at)",
            (lease.account_id, utc_now() + timedelta(seconds=cooldown_seconds)),
        )
    if clear_sessions and deleted_row is not None:
        # 卡片已判定不可用，解除绑定到它的会话，否则同一会话会持续命中同一张废卡。
        await connection.execute(
            "DELETE FROM account_pool_sessions WHERE card_id = %s AND account_id = %s",
            (lease.card_id, lease.account_id),
        )


def settle_model_cooldowns(
    existing: tuple[ModelCooldown, ...],
    lease: Lease,
    seconds: int,
    succeeded: bool,
    now: datetime,
    *,
    timeout_failure: bool = False,
    failure_reason: str | None = None,
) -> tuple[ModelCooldown, ...]:
    previous: Final = next((item for item in existing if item.model == lease.model), None)
    previous_count: Final = previous.consecutive_timeouts if previous is not None else 0
    previous_state_at: Final = previous.timeout_state_at if previous is not None else None
    newer: Final = previous_state_at is None or lease.started_at >= previous_state_at
    timeout_count: Final = (
        previous_count + 1 if timeout_failure and newer else 0 if succeeded and newer else previous_count
    )
    timeout_state_at: Final = (
        lease.started_at
        if newer and (timeout_failure or succeeded and previous_state_at is not None)
        else previous_state_at
    )
    timeout_delay: Final = (
        _TIMEOUT_STREAK_COOLDOWN_SECONDS
        if timeout_failure and newer and timeout_count >= _TIMEOUT_STREAK_THRESHOLD
        else 0
    )
    cooldown_seconds: Final = max(seconds, timeout_delay)
    retry_at: Final = now + timedelta(seconds=cooldown_seconds)
    active_retry_at: Final = max(retry_at, previous.retry_at) if previous is not None else retry_at
    preserve_stale: Final = previous is not None and (not newer or succeeded and previous.retry_at > lease.started_at)
    if preserve_stale and not seconds:
        return existing
    updated_timeout_state: Final = timeout_state_at is not None
    # 429 额度/限流冷却写为 rate_limit 以便额度重置与恢复调度识别；未达阈值的超时追踪不触发单探针降级。
    default_reason: Final = (
        "rate_limit" if failure_reason in ("rate_limit", "quota_exhausted") else "upstream_error"
    )
    cooldown_reason: Final = (
        "consecutive_timeouts"
        if timeout_delay
        else (
            default_reason
            if seconds and default_reason == "rate_limit"
            else previous.reason
            if previous is not None and previous.reason != "timeout_tracking"
            else default_reason
        )
        if cooldown_seconds or preserve_stale
        else "timeout_tracking"
    )
    updated: Final = (
        (
            ModelCooldown(
                model=lease.model,
                retry_at=active_retry_at,
                reason=cooldown_reason,
                consecutive_timeouts=timeout_count,
                timeout_state_at=timeout_state_at,
            ),
        )
        if cooldown_seconds or updated_timeout_state or preserve_stale
        else ()
    )
    # 早于故障开始的并行成功请求不能清除较新的冷却；同时清理其他模型已过期且无超时计数的陈旧条目。
    retained: Final = tuple(
        item
        for item in existing
        if item.model != lease.model
        and (
            item.retry_at > now
            or item.consecutive_timeouts > 0
            or (item.timeout_state_at is not None and (now - item.timeout_state_at).total_seconds() < 3600)
        )
    )
    return (*retained, *updated)


async def reserve_token_budget(
    connection: psycopg.AsyncConnection[Mapping[str, object]],
    account_id: UUID,
    limit: int,
    window_seconds: int,
    requested_tokens: int,
    now: datetime,
) -> datetime | None:
    window_started_at: Final = datetime.fromtimestamp(
        int(now.timestamp()) // window_seconds * window_seconds,
        tz=now.tzinfo,
    )
    budget: Final = await connection.execute(
        """
        INSERT INTO account_pool_token_budget_windows (
            account_id, window_seconds, window_started_at, settled_tokens
        ) VALUES (%s, %s, %s, 0)
        ON CONFLICT (account_id, window_seconds, window_started_at) DO UPDATE
        SET settled_tokens = account_pool_token_budget_windows.settled_tokens
        RETURNING window_started_at, settled_tokens
        """,
        (account_id, window_seconds, window_started_at),
    )
    budget_row: Final = await budget.fetchone()
    if budget_row is None:
        return None
    persisted_window_started_at: Final = TypeAdapter(datetime).validate_python(budget_row["window_started_at"])
    active: Final = await connection.execute(
        "SELECT COALESCE(sum((payload->>'reserved_tokens')::bigint), 0) AS reserved_tokens "
        "FROM account_pool_leases WHERE account_id = %s "
        "AND (payload->>'budget_window_seconds')::integer = %s "
        "AND (payload->>'budget_window_started_at')::timestamptz = %s",
        (account_id, window_seconds, persisted_window_started_at),
    )
    active_row: Final = await active.fetchone()
    settled_tokens: Final = TypeAdapter(int).validate_python(budget_row["settled_tokens"])
    reserved_tokens: Final = (
        0 if active_row is None else TypeAdapter(int).validate_python(active_row["reserved_tokens"])
    )
    return persisted_window_started_at if settled_tokens + reserved_tokens + requested_tokens <= limit else None


async def lock_version(
    connection: psycopg.AsyncConnection[Mapping[str, object]],
    identifier: UUID,
    version: int,
    policy_version: int,
) -> bool:
    cursor: Final = await connection.execute(
        "SELECT (payload->>'version')::integer AS version FROM account_pool_environments WHERE id = %s FOR UPDATE",
        (identifier,),
    )
    row: Final = await cursor.fetchone()
    if row is None or row["version"] != version:
        return False
    maintenance_cursor: Final = await connection.execute(
        "SELECT 1 FROM account_pool_runtime_rollouts WHERE environment_id = %s AND phase <> 'verified'", (identifier,)
    )
    if await maintenance_cursor.fetchone() is not None:
        return False
    policy_cursor: Final = await connection.execute(
        "SELECT version FROM account_pool_policies WHERE card_id = %s",
        (identifier,),
    )
    policy_row: Final = await policy_cursor.fetchone()
    if (0 if policy_row is None else policy_row["version"]) != policy_version:
        return False
    return True
