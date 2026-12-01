"""验证标准统计的账号归属、缓存用量和数据库故障边界。"""

from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
from typing import Final
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from litellm.proxy.db.prisma_client import PrismaWrapper
from litellm.proxy.db.routing_prisma_wrapper import RoutingPrismaWrapper
from litellm.proxy.management_endpoints.account_pool_observability import standard_dashboard
from litellm.proxy.management_endpoints.account_pool_timing import GatewayLatencyStats


@pytest.mark.asyncio
async def test_standard_dashboard_preserves_final_results_and_cache_usage() -> None:
    account: Final = uuid4()
    now: Final = datetime(2026, 9, 18, tzinfo=timezone.utc)
    totals: Final = {
        "total_requests": 4,
        "succeeded_requests": 3,
        "failed_requests": 1,
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_input_tokens": 80,
        "cache_creation_input_tokens": 10,
        "total_cost_usd": 0.125,
        "known_cost_requests": 3,
        "average_duration_ms": 1500,
    }

    async def query(sql: str, since: datetime) -> object:
        assert since == now - timedelta(days=30)
        return [
            {"account_id": str(account), **totals}, {"account_id": None, **totals},
            {"account_id": str(account), "price_model": "bigmodel.cn/glm-5.3", **totals},
        ]

    latency: Final = GatewayLatencyStats(p95_ms=95, p99_ms=99, sample_count=100)
    dashboard: Final = await standard_dashboard(query, now=now, timing_query=lambda: latency)

    assert len(dashboard.cards) == len(dashboard.reference_usage) == 1
    usage, = dashboard.reference_usage
    assert (usage.card_id, usage.model, usage.requests, usage.cache_read_input_tokens) == (account, "bigmodel.cn/glm-5.3", 4, 80)
    assert dashboard.summary.total_requests == 4
    assert dashboard.summary.failed_requests == 1
    assert dashboard.cards[0].account_id == dashboard.cards[0].card_id == account
    assert dashboard.cards[0].cache_rate == 0.8
    assert dashboard.cards[0].cache_creation_input_tokens == 10
    assert dashboard.cards[0].statistics_source == "litellm"
    assert dashboard.occurred_from == now - timedelta(days=30)
    assert dashboard.gateway_latency == latency


@pytest.mark.asyncio
async def test_standard_dashboard_does_not_hide_database_failure_as_zero_requests() -> None:
    async def unavailable(sql: str, since: datetime) -> object:
        raise HTTPException(503, "LiteLLM statistics database is unavailable")

    with pytest.raises(HTTPException) as failure:
        await standard_dashboard(unavailable, timing_query=GatewayLatencyStats)
    assert failure.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("replica", [False, True])
async def test_statistics_use_dynamic_prisma_query_and_read_replica(replica: bool) -> None:
    query: Final = AsyncMock(return_value=[])
    writer_query: Final = AsyncMock(side_effect=AssertionError("read should use replica"))
    reader: Final = PrismaWrapper(SimpleNamespace(query_raw=query))
    database: Final = (
        RoutingPrismaWrapper(PrismaWrapper(SimpleNamespace(query_raw=writer_query)), reader) if replica else reader
    )
    with patch("litellm.proxy.proxy_server.prisma_client", SimpleNamespace(db=database)):
        report: Final = await standard_dashboard(timing_query=GatewayLatencyStats)
    assert report.summary.total_requests == 0
    query.assert_awaited_once()
    writer_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_statistics_query_against_postgres_prisma_binding() -> None:
    database_url: Final = os.getenv("ACCOUNT_POOL_STATS_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("requires a LiteLLM PostgreSQL database")
    from prisma import Prisma

    client: Final = Prisma(datasource={"url": database_url})
    await client.connect()
    try:
        with patch("litellm.proxy.proxy_server.prisma_client", SimpleNamespace(db=PrismaWrapper(client))):
            report: Final = await standard_dashboard(timing_query=GatewayLatencyStats)
        assert report.statistics_source == "litellm"
        assert report.summary.total_requests >= 0
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [1, 7, 14, 30, 90])
async def test_dashboard_selected_days_filter_summary_and_cards(days):
    now = datetime(2026, 11, 4, tzinfo=timezone.utc)
    async def query(sql, since):
        assert since == now - timedelta(days=days)
        return []
    result = await standard_dashboard(query, now=now, days=days, timing_query=GatewayLatencyStats)
    assert result.occurred_from == now - timedelta(days=days)


def test_dashboard_price_groups_use_final_card_and_model_in_postgres() -> None:
    database_url: Final = os.getenv("ACCOUNT_POOL_STATS_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("requires a PostgreSQL database with temporary table support")
    import psycopg
    from psycopg.rows import dict_row
    from litellm.proxy.management_endpoints.account_pool_observability import _STANDARD_STATS_SQL

    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        conn.execute("""
CREATE TEMP TABLE "LiteLLM_ProxyModelTable" (model_id text PRIMARY KEY, model_name text, model_info jsonb);
CREATE TEMP TABLE "LiteLLM_SpendLogs" (
    request_id text PRIMARY KEY, model_id text, model text, model_group text, metadata jsonb,
    "startTime" timestamp DEFAULT now(), "endTime" timestamp DEFAULT now(), status text DEFAULT 'success',
    prompt_tokens int DEFAULT 100, completion_tokens int DEFAULT 20, spend float DEFAULT 0, request_duration_ms int
);
INSERT INTO "LiteLLM_ProxyModelTable" VALUES
    ('cn', 'glm-5.3', '{"managed_by":"account_pool","account_pool_environment_id":"00000000-0000-4000-8000-000000000001","account_pool_price_reference":"bigmodel.cn/glm-5.3"}'),
    ('us', 'glm-5.3', '{"managed_by":"account_pool","account_pool_environment_id":"00000000-0000-4000-8000-000000000002","account_pool_price_reference":"zai/glm-5.3"}');
INSERT INTO "LiteLLM_SpendLogs" (request_id, model_id, model, metadata) VALUES
    ('gateway', 'cn', 'openai/glm-5.3', '{"spend_logs_metadata":{"account_pool_request_id":"one"},"additional_usage_values":{"cache_read_input_tokens":40}}'),
    ('account-pool:retry', 'cn', 'glm-5.3', '{"account_pool_request_id":"one"}'),
    ('legacy', '', 'openai/glm-5.3', '{"account_pool_card_id":"00000000-0000-4000-8000-000000000001","cost_known":false,"usage_object":{"cache_read_input_tokens":20}}'),
    ('unknown', '', 'glm-new', '{"account_pool_card_id":"00000000-0000-4000-8000-000000000001","cost_known":false}'),
    ('international', 'us', 'openai/glm-5.3', '{}'),
    ('no-usage', 'us', 'openai/glm-5.3', '{}');
UPDATE "LiteLLM_SpendLogs" SET prompt_tokens=0, completion_tokens=0 WHERE request_id='no-usage';
""")
        rows = conn.execute(
            _STANDARD_STATS_SQL.replace("$1", "%s"), (datetime(2020, 1, 1, tzinfo=timezone.utc),)
        ).fetchall()
        models = {r["price_model"]: r for r in rows if r["price_model"]}
        domestic = models["bigmodel.cn/glm-5.3"]
        assert (domestic["total_requests"], domestic["input_tokens"], domestic["cache_read_input_tokens"]) == (2, 200, 60)
        assert models["zai/glm-5.3"]["total_requests"] == 1
        card = next(r for r in rows if r["account_id"] == domestic["account_id"] and not r["price_model"])
        assert (card["total_requests"], card["known_cost_requests"]) == (3, 1)
