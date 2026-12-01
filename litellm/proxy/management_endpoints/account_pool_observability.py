"""从 LiteLLM 标准调用记录生成账号指标，不重复记账或读取供应商额度。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Final, Literal, Protocol, cast
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from litellm.proxy.management_endpoints.account_pool_management_models import ErrorStats
from litellm.proxy.management_endpoints.account_pool_timing import GatewayLatencyStats


class StatsQuery(Protocol):
    async def __call__(self, sql: str, since: datetime) -> object: ...


class TimingStatsQuery(Protocol):
    def __call__(self) -> GatewayLatencyStats: ...


_STANDARD_STATS_SQL: Final = """
WITH managed AS (
    SELECT model_id, model_name, model_info::jsonb ->> 'account_pool_environment_id' AS owner_id,
        model_info::jsonb ->> 'account_pool_price_reference' AS reference
    FROM "LiteLLM_ProxyModelTable" WHERE model_info::jsonb ->> 'managed_by' = 'account_pool'
), managed_names AS (
    SELECT owner_id, model_name, min(reference) AS reference FROM managed
    GROUP BY owner_id, model_name HAVING count(*) = 1
), attributed AS (
    SELECT s.request_id, s.model, s.model_group, s.metadata, s.status, s.prompt_tokens, s.completion_tokens,
        s.spend, s."startTime", s."endTime", s.request_duration_ms, m.owner_id, m.reference, coalesce(
        s.metadata::jsonb #>> '{spend_logs_metadata,account_pool_account_id}',
        s.metadata::jsonb #>> '{spend_logs_metadata,account_pool_card_id}',
        s.metadata::jsonb ->> 'account_pool_account_id',
        s.metadata::jsonb ->> 'account_pool_card_id',
        m.owner_id
    ) AS account_id,
    coalesce(s.metadata::jsonb #>> '{spend_logs_metadata,account_pool_request_id}',
             s.metadata::jsonb ->> 'account_pool_request_id', s.request_id) AS pool_request_id
    FROM "LiteLLM_SpendLogs" s
    LEFT JOIN managed m ON m.model_id = s.model_id
    WHERE s."startTime" >= ($1::timestamptz AT TIME ZONE 'UTC')
), final_requests AS (
    SELECT DISTINCT ON (pool_request_id) * FROM attributed
    WHERE account_id ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
    ORDER BY pool_request_id, (request_id LIKE 'account-pool:%'), "endTime" DESC
), usage AS (
    SELECT f.*, CASE WHEN f.owner_id = f.account_id THEN f.reference ELSE n.reference END AS price_reference,
        coalesce((metadata::jsonb #>> '{additional_usage_values,cache_read_input_tokens}')::bigint,
                 (metadata::jsonb #>> '{usage_object,cache_read_input_tokens}')::bigint, 0) AS cache_read,
        coalesce((metadata::jsonb #>> '{additional_usage_values,cache_creation_input_tokens}')::bigint,
                 (metadata::jsonb #>> '{usage_object,cache_creation_input_tokens}')::bigint, 0) AS cache_write
    FROM final_requests f LEFT JOIN managed_names n ON n.owner_id = f.account_id
        AND f.owner_id IS DISTINCT FROM f.account_id
        AND n.model_name = regexp_replace(coalesce(nullif(f.model, ''), f.model_group), '^openai/', '')
), priceable AS (
    SELECT usage.*, CASE WHEN prompt_tokens >= cache_read AND cache_read >= 0 AND completion_tokens >= 0
        AND (prompt_tokens > 0 OR completion_tokens > 0) AND cache_write = 0
        THEN price_reference END AS price_model FROM usage
)
SELECT account_id, price_model, count(*)::integer AS total_requests,
    count(*) FILTER (WHERE status = 'success')::integer AS succeeded_requests,
    count(*) FILTER (WHERE status = 'failure')::integer AS failed_requests,
    count(*) FILTER (WHERE (metadata::jsonb #>> '{spend_logs_metadata,account_pool_attempt_count}')::integer > 1)::integer
        AS retried_requests,
    coalesce(sum(prompt_tokens), 0)::bigint AS input_tokens,
    coalesce(sum(completion_tokens), 0)::bigint AS output_tokens,
    coalesce(sum(cache_read), 0)::bigint
        AS cache_read_input_tokens,
    coalesce(sum(cache_write), 0)::bigint
        AS cache_creation_input_tokens,
    coalesce(sum(spend), 0)::double precision AS total_cost_usd,
    count(*) FILTER (WHERE spend IS NOT NULL AND metadata::jsonb ->> 'cost_known' IS DISTINCT FROM 'false')::integer
        AS known_cost_requests,
    avg(coalesce(request_duration_ms,
        extract(epoch FROM ("endTime" - "startTime")) * 1000))::double precision AS average_duration_ms
FROM priceable GROUP BY GROUPING SETS ((account_id, price_model), (account_id), ())
HAVING grouping(price_model) = 1 OR price_model IS NOT NULL
"""


class StandardAccountStats(BaseModel):
    model_config = ConfigDict(frozen=True)

    price_model: str | None = None
    account_id: UUID | None = None
    total_requests: int = Field(ge=0)
    succeeded_requests: int = Field(ge=0)
    failed_requests: int = Field(ge=0)
    retried_requests: int = Field(default=0, ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cache_read_input_tokens: int = Field(default=0, ge=0)
    cache_creation_input_tokens: int = Field(default=0, ge=0)
    total_cost_usd: float = Field(ge=0, allow_inf_nan=False)
    known_cost_requests: int = Field(ge=0)
    average_duration_ms: float | None = None

    def public(self) -> ErrorStats:
        return ErrorStats.model_validate(
            MappingProxyType(
                {
                    **self.model_dump(),
                    "card_id": self.account_id,
                    "statistics_source": "litellm",
                    "cache_rate": min(self.cache_read_input_tokens / self.input_tokens, 1)
                    if self.input_tokens
                    else None,
                }
            )
        )


class CardReferenceUsage(BaseModel):
    card_id: UUID
    model: str
    requests: int
    input_tokens: int
    cache_read_input_tokens: int
    output_tokens: int


class AccountPoolDashboardStats(BaseModel):
    model_config = ConfigDict(frozen=True)

    summary: ErrorStats
    cards: tuple[ErrorStats, ...]
    reference_usage: tuple[CardReferenceUsage, ...] = ()
    statistics_source: Literal["litellm"] = "litellm"
    occurred_from: datetime
    gateway_latency: GatewayLatencyStats = Field(default_factory=GatewayLatencyStats)


class StatisticsDatabase(Protocol):
    async def query_raw(self, sql: str, since: datetime) -> object: ...


def query_gateway_latency_stats() -> GatewayLatencyStats:
    from litellm.proxy.management_endpoints.account_pool_full_logs import full_log_store

    return full_log_store().gateway_latency_stats()


async def query_standard_stats(sql: str, since: datetime) -> object:
    from litellm.proxy.proxy_server import prisma_client

    if prisma_client is None:
        raise HTTPException(503, "LiteLLM statistics database is unavailable")
    database: Final = cast(StatisticsDatabase, prisma_client.db)
    try:
        return await database.query_raw(sql, since)
    except Exception as exc:
        raise HTTPException(503, "LiteLLM statistics database is unavailable") from exc


_DASHBOARD_CACHE_TTL_SECONDS: Final = 15.0
_DASHBOARD_CACHE: dict[int, tuple[float, AccountPoolDashboardStats]] = {}


async def standard_dashboard(
    query: StatsQuery = query_standard_stats,
    *,
    now: datetime | None = None,
    days: int = 30,
    timing_query: TimingStatsQuery = query_gateway_latency_stats,
) -> AccountPoolDashboardStats:
    use_cache: Final = now is None and query is query_standard_stats and timing_query is query_gateway_latency_stats
    if use_cache:
        cached: Final = _DASHBOARD_CACHE.get(days)
        if cached is not None and cached[0] > asyncio.get_running_loop().time():
            return cached[1]
    since: Final = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    rows_result: Final
    gateway_latency: Final
    rows_result, gateway_latency = await asyncio.gather(
        query(_STANDARD_STATS_SQL, since), asyncio.to_thread(timing_query)
    )
    rows: Final = TypeAdapter(tuple[StandardAccountStats, ...]).validate_python(rows_result)
    result: Final = AccountPoolDashboardStats(
        summary=next((row.public() for row in rows if row.account_id is None), ErrorStats(statistics_source="litellm")),
        cards=tuple(row.public() for row in rows if row.account_id is not None and row.price_model is None),
        reference_usage=tuple(
            CardReferenceUsage(
                card_id=row.account_id, model=row.price_model, requests=row.total_requests,
                input_tokens=row.input_tokens, cache_read_input_tokens=row.cache_read_input_tokens,
                output_tokens=row.output_tokens,
            )
            for row in rows if row.account_id is not None and row.price_model is not None
        ),
        occurred_from=since,
        gateway_latency=gateway_latency,
    )
    if use_cache:
        _DASHBOARD_CACHE[days] = (asyncio.get_running_loop().time() + _DASHBOARD_CACHE_TTL_SECONDS, result)
    return result
