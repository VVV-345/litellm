"""本文件验证完整日志开关、流式中断、脱敏、独立保留和管理员访问边界。"""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Final, Literal
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import JsonValue
from starlette.datastructures import Headers

from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.account_pool_accounting import PriceSnapshot
from litellm.proxy.management_endpoints.account_pool_full_logs import (
    FullLogQuery,
    FullLogRecord,
    FullLogStore,
    full_log_store,
    query_conditions,
)
from litellm.proxy.management_endpoints.account_pool_gateway_contracts import FinishRequest, Lease
from litellm.proxy.management_endpoints.account_pool_request_log import RequestLog, clean_content, conversation_id
from litellm.proxy.management_endpoints.account_pool_routing import Route
from litellm.proxy.management_endpoints.request_log_endpoints import create_request_log_router
from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import _KEY, setup_gateway


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[FullLogStore]:
    monkeypatch.setenv("ACCOUNT_POOL_FULL_LOG_DIR", str(tmp_path / "full"))
    full_log_store.cache_clear()
    yield full_log_store()
    full_log_store.cache_clear()


def test_disabled_full_logging_never_creates_content_storage(store: FullLogStore) -> None:
    client, control = setup_gateway(
        lambda _: httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "private answer"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 9, "prompt_tokens_details": {"cached_tokens": 80}},
            },
        )
    )
    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "messages": [{"role": "user", "content": "private input"}]},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 200
    assert not store.path.exists()
    assert control.finished[0].input_tokens == 100
    assert control.finished[0].cache_read_input_tokens == 80
    assert "private" not in control.finished[0].model_dump_json()


@pytest.mark.parametrize(
    "endpoint,params,effort,budget",
    [
        ("/v1/chat/completions", {"reasoning_effort": "xhigh"}, "xhigh", None),
        ("/v1/chat/completions", {"reasoning_effort": {"effort": "high", "summary": "detailed"}}, "high", None),
        ("/v1/responses", {"reasoning": {"effort": "low"}}, "low", None),
        ("/v1/messages", {"output_config": {"effort": "max"}}, "max", None),
        ("/v1/messages", {"thinking": {"type": "enabled", "budget_tokens": 2048}}, None, 2048),
        ("/v1/chat/completions", {}, None, None),
        ("/v1/chat/completions", {"reasoning_effort": "private input", "thinking": {"budget_tokens": True}}, None, None),
    ],
)
def test_summary_logs_capture_only_explicit_reasoning_without_full_logging(
    store: FullLogStore, endpoint: str, params: dict[str, JsonValue], effort: str | None, budget: int | None
) -> None:
    client, control = setup_gateway(lambda _: httpx.Response(200, json={"id": "ok"}))
    with client:
        result: Final = client.post(
            endpoint,
            json={"model": "model-a", "input": "private input", **params},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 200
    assert not store.path.exists()
    event: Final = control.finished[0]
    assert (event.reasoning_effort, event.reasoning_budget_tokens) == (effort, budget)
    assert "private input" not in event.model_dump_json()


@pytest.mark.parametrize("skip,complete", [(True, False), (True, True), (False, False), (True, None), (False, None)])
def test_failed_full_log_switch_preserves_daily_usage(store: FullLogStore, skip: bool, complete: bool | None) -> None:
    stream = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n' if complete else ""
    stream += 'data: {"usage":{"prompt_tokens":10,"completion_tokens":4}}\n\n'
    if complete is not False:
        stream += "data: [DONE]\n\n"
    client, control = setup_gateway(
        lambda _: httpx.Response(200, content=stream, headers={"content-type": "text/event-stream"})
    )
    control.resolution = control.resolution.model_copy(
        update={"full_logging_enabled": True, "full_log_skip_failed": skip}
    )
    with client:
        client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "stream": True, "reasoning_effort": "high",
                  "messages": [{"role": "user", "content": "private"}]},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert len(control.finished) == 1
    assert control.finished[0].input_tokens == 10
    assert control.finished[0].output_tokens == 4
    assert control.finished[0].reasoning_effort == "high"
    if complete is None:  # 仅用量和结束标记，不是成功回答。
        assert control.finished[0].upstream_code == "empty_upstream_response"
        assert control.finished[0].http_status == 502
    assert store.storage().row_count == int(complete or not skip)


@pytest.mark.asyncio
async def test_full_log_filters_apply_to_rows_and_totals(store: FullLogStore) -> None:
    log = request_log("http")
    log.observe({"usage": {"prompt_tokens": 7, "completion_tokens": 3}})
    await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/responses", http_status=200, message="ok")
    )
    other = request_log("http")
    await other.finish(
        FinishRequest(lease_id=other.lease.lease_id, endpoint="/v1/responses", http_status=500, message="error")
    )
    page = store.query(FullLogQuery(model="model-a", incomplete=False, http_status=200))
    assert len(page.items) == 1
    assert page.totals.attempts == 1
    assert page.totals.input_tokens == 7
    assert store.query(FullLogQuery(occurred_to=datetime.now(timezone.utc) - timedelta(days=1))).totals.attempts == 0
    assert store.query(FullLogQuery(model="' OR 1=1 --")).items == ()
    scoped = store.query(FullLogQuery(key_id=log.lease.key_id, limit=1))
    assert len(scoped.items) == scoped.totals.attempts == 1
    assert scoped.items[0].key_id == log.lease.key_id
    assert store.query(FullLogQuery(key_id=log.lease.key_id, offset=1)).items == ()
    assert store.query(FullLogQuery(key_id=log.lease.key_id, offset=1)).totals.attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_first", [False, True])
async def test_parent_guardrail_failure_removes_body_even_when_finish_races(
    store: FullLogStore, reject_first: bool
) -> None:
    log = request_log("http")
    log.skip_failed = True
    if reject_first:
        store.reject_request(log.lease.request_id)
    await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/responses", http_status=200, message="ok")
    )
    if not reject_first:
        assert store.storage().row_count == 1
        store.reject_request(log.lease.request_id)
    assert store.storage().row_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("transport,status", [("http", 500), ("websocket", 200)])
async def test_skip_failed_keeps_usage_for_http_error_and_interrupted_websocket(
    store: FullLogStore, transport: Literal["http", "websocket"], status: int
) -> None:
    log = request_log(transport)
    log.skip_failed = True
    log.input_tokens = 7
    log.output_tokens = 3
    log.websocket_pending = transport == "websocket"
    result = await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/responses", http_status=status, message="error")
    )
    assert result.input_tokens == 7
    assert result.output_tokens == 3
    assert store.storage().row_count == 0


@pytest.mark.parametrize("complete", [False, True])
def test_full_sse_retains_partial_reply_and_never_puts_body_in_daily_log(store: FullLogStore, complete: bool) -> None:
    stream = 'data: {"choices":[{"delta":{"content":"hello private answer"}}]}\n\n'
    if complete:
        stream += 'data: {"usage":{"prompt_tokens":10,"completion_tokens":4}}\n\ndata: [DONE]\n\n'
    client, control = setup_gateway(
        lambda _: httpx.Response(200, content=stream, headers={"content-type": "text/event-stream"})
    )
    control.resolution = control.resolution.model_copy(update={"full_logging_enabled": True})
    with client:
        client.post(
            "/v1/chat/completions",
            json={
                "model": "model-a",
                "stream": True,
                "messages": [{"role": "user", "content": f"private input {_KEY}"}],
            },
            headers={"Authorization": f"Bearer {_KEY}", "X-LiteLLM-Session-ID": "same-conversation"},
        )
    page: Final = store.query(FullLogQuery())
    assert page.items
    assert len(page.items) == 1
    saved: Final = store.detail(page.items[0].event_id)
    assert saved is not None
    assert saved.incomplete is not complete
    assert "hello private answer" in saved.model_dump_json()
    assert _KEY not in saved.model_dump_json()
    assert "private input" in saved.model_dump_json()
    assert saved.session_id == control.finished[0].session_id
    assert control.log_updates[0].full_log_state == "stored"
    assert saved.result.spend_sync_state == control.log_updates[0].spend_sync_state
    assert "private" not in control.finished[0].model_dump_json()


def test_session_is_scoped_to_key_and_independent_of_model() -> None:
    headers: Final = Headers({"X-LiteLLM-Session-ID": "conversation-1"})
    assert conversation_id(headers, "key-1") == conversation_id(headers, "key-1")
    assert conversation_id(headers, "key-1") != conversation_id(headers, "key-2")
    assert conversation_id(Headers({"x-client-request-id": "per-request"}), "key-1") is None


def test_full_log_storage_is_idempotent_and_prunes_only_expired_bodies(tmp_path: Path) -> None:
    store: Final = FullLogStore(tmp_path)
    now: Final = datetime.now(timezone.utc)
    record: Final = FullLogRecord(
        event_id=uuid4(),
        request_id=uuid4(),
        card_id=uuid4(),
        account_id=uuid4(),
        key_id=uuid4(),
        session_id="session-one",
        started_at=now - timedelta(days=40),
        finished_at=now,
        model="model-a",
        requested_model="alias",
        attempt=1,
        transport="http",
        result=FinishRequest(lease_id=uuid4(), http_status=200, message="done", endpoint="/v1/responses"),
        request={"input": "question"},
        response={"output": "answer"},
    )
    store.append(record)
    store.append(record)
    recent: Final = record.model_copy(update={"event_id": uuid4(), "started_at": now})
    store.append(recent)
    assert store.storage().row_count == 2
    assert store.query(FullLogQuery(session_id="session-one")).items[0].event_id == record.event_id
    page: Final = store.query(FullLogQuery(session_id="session-one", limit=1))
    assert page.has_more
    assert page.totals.attempts == 2
    assert page.totals.requests == 1
    assert page.totals.unknown_cost_attempts == 2
    assert page.totals.cost_usd is None
    assert store.prune(30) == 1
    assert store.detail(record.event_id) is None
    assert store.detail(recent.event_id).request == {"input": "question"}
    assert store.prune(None) == 1
    assert store.storage().row_count == 0


def test_opening_legacy_database_preserves_rows_and_indexes_filters(tmp_path: Path) -> None:
    store: Final = FullLogStore(tmp_path)
    with closing(sqlite3.connect(store.path)) as legacy, legacy:
        legacy.execute(
            "CREATE TABLE conversations (event_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, card_id TEXT NOT NULL, "
            "session_id TEXT, started_at REAL NOT NULL, summary TEXT NOT NULL, body BLOB NOT NULL)"
        )
        legacy.execute("INSERT INTO conversations VALUES ('old', 'request', 'card', NULL, 1, '{}', ?)", (b"body",))

    with store.connection() as connection:
        rows = connection.execute("SELECT event_id, summary, body FROM conversations").fetchall()
        assert rows == [("old", "{}", b"body")]
        for query, index in (
            (FullLogQuery(card_id=uuid4()), "conversations_card"),
            (FullLogQuery(key_id=uuid4()), "conversations_key"),
            (FullLogQuery(model="model-a"), "conversations_model"),
            (FullLogQuery(http_status=200), "conversations_status"),
        ):
            ((condition, value),) = query_conditions(query)
            plan = connection.execute(
                f"EXPLAIN QUERY PLAN SELECT summary FROM conversations WHERE {condition} "
                "ORDER BY started_at DESC, event_id DESC LIMIT 50", (value,),
            )
            assert any(f"USING INDEX {index} " in row[3] for row in plan), index


def test_complete_log_redacts_nested_credentials_and_inline_attachment_data() -> None:
    cleaned: Final = clean_content(
        {
            "messages": [{"content": "known-token"}],
            "tools": [{"access_token": "unknown-token"}],
            "image_url": "data:image/png;base64,abcd",
        },
        ("known-token",),
    )
    assert cleaned["messages"][0]["content"] == "[REDACTED]"
    assert cleaned["tools"][0]["access_token"] == "[REDACTED]"
    assert "abcd" not in cleaned["image_url"]
    assert "secret-value" not in clean_content('data: {"access_token":"secret-value"}', ())


def test_full_log_api_requires_admin_and_does_not_call_daily_log_cleanup(store: FullLogStore) -> None:
    async def forbidden_manager(*args: object) -> object:
        raise AssertionError("Full log cleanup must never call daily log APIs")

    def require_admin(user: object) -> None:
        if user != "admin":
            raise HTTPException(403)

    app: Final = FastAPI()
    app.include_router(create_request_log_router(forbidden_manager, require_admin))
    app.dependency_overrides[user_api_key_auth] = lambda: "viewer"
    with TestClient(app) as client:
        assert client.get("/logs/full").status_code == 403
        assert client.get("/logs/full/sessions").status_code == 403
        assert client.delete("/logs/full").status_code == 403
        app.dependency_overrides[user_api_key_auth] = lambda: "admin"
        response: Final = client.get("/logs/full")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert client.get("/logs/full?group_by_request=invalid").status_code == 422
        assert client.get("/logs/full?group_by_request=true&limit=101").status_code == 422
        assert client.get("/logs/full/sessions").json()["total"] == 0
        assert client.get("/logs/full/sessions").headers["cache-control"] == "no-store"
        assert client.delete("/logs/full?older_than_days=30").json() == {"deleted": 0}
        assert client.get(f"/logs/full/{uuid4()}").status_code == 404


def test_storage_failure_does_not_change_response_or_skip_daily_log(store: FullLogStore) -> None:
    store.root.write_text("directory unavailable")
    client, control = setup_gateway(
        lambda _: httpx.Response(200, json={"choices": [{"message": {"content": "answer"}}]})
    )
    control.resolution = control.resolution.model_copy(update={"full_logging_enabled": True})
    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "messages": []},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 200
    assert len(control.finished) == 1
    assert control.finished[0].http_status == 200
    assert control.log_updates[0].full_log_state == "failed"


def test_switching_off_preserves_existing_full_records(store: FullLogStore) -> None:
    client, control = setup_gateway(lambda _: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}))
    with client:
        control.resolution = control.resolution.model_copy(update={"full_logging_enabled": True})
        client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "messages": []},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
        control.resolution = control.resolution.model_copy(update={"full_logging_enabled": False})
        client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "messages": []},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert store.storage().row_count == 1
    assert [result.full_log_state for result in control.log_updates] == ["stored", "disabled"]


def request_log(transport: Literal["http", "sse", "websocket"] = "websocket") -> RequestLog:
    _, control = setup_gateway(lambda _: httpx.Response(200, json={}))
    lease: Final = Lease(
        lease_id=uuid4(),
        request_id=uuid4(),
        card_id=control.resolution.card_id,
        key_id=control.resolution.key_id,
        account_id=control.resolution.card_id,
        channel="cliproxyapi",
        supplier="openai_codex",
        model="model-a",
        started_at=datetime.now(timezone.utc),
    )
    return RequestLog(
        lease,
        Route(control.resolution.candidates[0], "model-a", "automatic"),
        control.resolution.model_copy(update={"full_logging_enabled": True}),
        Headers(),
        {"model": "model-a"},
        _KEY,
        transport,
    )


@pytest.mark.asyncio
async def test_websocket_prices_each_response_and_deduplicates_terminal_events(store: FullLogStore) -> None:
    log: Final = request_log()
    log.price = PriceSnapshot(
        model="model-a",
        model_id="deployment",
        source="configured",
        rates={"input_cost_per_token": 0.001, "output_cost_per_token": 0.004, "cache_read_input_token_cost": 0.0001},
        tiered_pricing=[
            {
                "range": [0, 150],
                "input_cost_per_token": 0.001,
                "output_cost_per_token": 0.004,
                "cache_read_input_token_cost": 0.0001,
            },
            {
                "range": [150, 1000000],
                "input_cost_per_token": 0.01,
                "output_cost_per_token": 0.04,
                "cache_read_input_token_cost": 0.001,
            },
        ],
    )
    for identifier in ("response-1", "response-2", "response-2"):
        log.observe(
            {
                "type": "response.completed",
                "response": {
                    "id": identifier,
                    "usage": {"input_tokens": 100, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 80}},
                },
            }
        )
    result: Final = await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/responses", http_status=200, message="done")
    )
    assert result.input_tokens == 200
    assert result.output_tokens == 10
    assert result.cache_read_input_tokens == 160
    assert result.cost_usd == pytest.approx(2 * (0.02 + 0.008 + 0.02))


@pytest.mark.asyncio
async def test_native_stream_usage_and_structural_redaction(store: FullLogStore) -> None:
    log: Final = request_log("sse")
    log.observe(
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 80,
                    "cache_creation_input_tokens": 10,
                }
            },
        }
    )
    log.observe({"type": "message_delta", "usage": {"output_tokens": 5}})
    log.observe({"type": "message_stop"})
    log.capture(
        b'data: {"image_url":"data:image/png;base64,private-image", "url":"https://user:password@host/path?token=private-query"}\n\n'
    )
    result: Final = await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/messages", http_status=200, message="done")
    )
    assert (result.input_tokens, result.output_tokens, result.cache_read_input_tokens) == (10, 5, 80)
    saved: Final = store.detail(log.lease.lease_id)
    assert saved is not None
    assert not saved.incomplete
    assert "private-image" not in saved.model_dump_json()
    assert "private-query" not in saved.model_dump_json()


@pytest.mark.asyncio
async def test_full_content_limit_is_explicit_and_usage_still_collected(store: FullLogStore) -> None:
    log: Final = request_log("http")
    log.capture(b"x" * (16 * 1024 * 1024 + 1))
    log.observe({"usage": {"prompt_tokens": 3, "completion_tokens": 9}})
    result: Final = await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/chat/completions", http_status=200, message="done")
    )
    assert result.full_log_state == "truncated"
    assert result.output_tokens == 9
    saved: Final = store.detail(log.lease.lease_id)
    assert saved is not None
    assert len(saved.response) == 16 * 1024 * 1024


def test_timing_is_persistent_request_scoped_and_independent_of_body_storage(store: FullLogStore) -> None:
    from litellm.proxy.management_endpoints.account_pool_timing import TimingPhase

    request_id: Final = uuid4()
    phase: Final = TimingPhase(attempt=1, phase="acquire", duration_ms=125, status=200)
    store.save_timing(request_id, (phase,))
    reopened: Final = FullLogStore(store.root)
    assert reopened.timing(request_id) == (phase,)
    assert reopened.timing(uuid4()) == ()
    assert not store.path.exists()
    with store.timing_connection() as connection:
        connection.execute("UPDATE request_timings SET recorded_at = 0")
    store.save_timing(uuid4(), (phase,))
    assert reopened.timing(request_id) == ()


def test_timing_writes_defer_physical_pruning_until_threshold(store: FullLogStore) -> None:
    from litellm.proxy.management_endpoints.account_pool_timing import TimingPhase

    expired, live = uuid4(), uuid4()
    phase: Final = TimingPhase(attempt=1, phase="acquire", duration_ms=20, status=200)
    store.save_timing(expired, (phase,))
    with store.timing_connection() as connection:
        connection.execute("UPDATE request_timings SET recorded_at = 0")
    for _ in range(63):
        store.save_timing(live, (phase,))
    with store.timing_connection() as connection:
        assert connection.execute("SELECT count(*) FROM request_timings").fetchone() == (2,)
    assert store.timing(expired) == ()
    store.save_timing(live, (phase,))
    with store.timing_connection() as connection:
        assert connection.execute("SELECT request_id FROM request_timings").fetchall() == [(str(live),)]
    assert store.timing(live) == (phase,)


def test_gateway_latency_stats_use_recent_upstream_header_phases(store: FullLogStore) -> None:
    from litellm.proxy.management_endpoints.account_pool_timing import TimingPhase

    now: Final = datetime.now(timezone.utc)
    samples: Final = tuple(
        TimingPhase(attempt=1, phase="upstream_headers", duration_ms=float(value), status=200)
        for value in range(1, 101)
    )
    store.save_timing(uuid4(), samples)
    store.save_timing(
        uuid4(),
        (
            TimingPhase(attempt=1, phase="resolve", duration_ms=9999, status=200),
            TimingPhase(attempt=1, phase="upstream_headers", duration_ms=10000, status=200),
        ),
    )
    with store.timing_connection() as connection:
        connection.execute(
            "UPDATE request_timings SET recorded_at = ? WHERE duration_ms = ?",
            ((now - timedelta(days=8)).timestamp(), 10000),
        )

    stats: Final = store.gateway_latency_stats(now=now)

    assert stats.sample_count == 100
    assert stats.p95_ms == 95
    assert stats.p99_ms == 99


def test_gateway_latency_stats_are_empty_without_samples(store: FullLogStore) -> None:
    stats: Final = store.gateway_latency_stats(now=datetime.now(timezone.utc))

    assert stats.sample_count == 0
    assert stats.p95_ms is None
    assert stats.p99_ms is None


@pytest.mark.parametrize("percent,success,expected", [(0, True, 0), (100, True, 1), (0, False, 1)])
def test_success_sampling_preserves_failures_and_usage(store, percent, success, expected):
    client, control = setup_gateway(
        lambda _: httpx.Response(
            200 if success else 400,
            json={
                "choices": [{"message": {"content": "answer"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )
    )
    control.resolution = control.resolution.model_copy(
        update={"full_logging_enabled": True, "full_log_sample_percent": percent}
    )
    with client:
        client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={"model": "model-a", "messages": [{"role": "user", "content": "go"}]},
        )
    assert store.storage().row_count == expected
    assert len(control.finished) == 1
    if success:
        assert control.finished[0].input_tokens == 5
        assert control.finished[0].output_tokens == 2


def test_custom_redaction_and_capture_limit_do_not_modify_upstream_payload(store):
    captured = []

    def upstream(request):
        captured.append(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "x" * 3000}}]})

    client, control = setup_gateway(upstream)
    control.resolution = control.resolution.model_copy(
        update={"full_logging_enabled": True, "full_log_max_body_kb": 1, "log_redact_fields": ("email",)}
    )
    with client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={
                "model": "model-a",
                "email": "private@example.com",
                "messages": [{"role": "user", "content": "go"}],
                "encrypted_content": "secret-thinking",
            },
        )
    assert response.status_code == 200 and b"private@example.com" in captured[0]
    record = store.detail(store.query(FullLogQuery()).items[0].event_id)
    assert record.request["email"] == record.request["encrypted_content"] == "[REDACTED]"
    assert record.truncated and record.result.full_log_state == "truncated"


@pytest.mark.asyncio
async def test_full_log_capacity_keeps_newest_records_and_reuses_existing_store(store):
    import secrets

    log = request_log("http")
    await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/responses", http_status=200, message="ok")
    )
    original = store.detail(log.lease.lease_id)
    for index in range(4):
        record = original.model_copy(
            update={
                "event_id": uuid4(),
                "started_at": original.started_at + timedelta(seconds=index + 1),
                "response": secrets.token_hex(400000),
            }
        )
        store.append(record)
    store.limit_storage(1)
    with store.connection() as connection:
        total = connection.execute("SELECT sum(length(body) + length(summary)) FROM conversations").fetchone()[0]
    assert total <= 1024 * 1024
    assert store.query(FullLogQuery()).items[0].event_id == record.event_id
    assert store.storage().row_count < 5


@pytest.mark.asyncio
async def test_session_pages_group_before_pagination_and_isolate_keys(store: FullLogStore) -> None:
    log = request_log("http")
    await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/responses", http_status=200, message="ok")
    )
    original = store.detail(log.lease.lease_id)
    assert original is not None
    store.prune(None)
    first = original.model_copy(update={"session_id": "shared", "session_title": "First question"})
    store.append(first)
    for index in range(1, 4):
        store.append(
            first.model_copy(
                update={
                    "event_id": uuid4(),
                    "request_id": uuid4(),
                    "started_at": first.started_at + timedelta(seconds=index),
                    "session_title": "Later question",
                }
            )
        )
    store.append(first.model_copy(update={"event_id": uuid4(), "key_id": uuid4()}))
    store.append(original.model_copy(update={"event_id": uuid4()}))
    store.append(original.model_copy(update={"event_id": uuid4(), "request_id": uuid4()}))
    with store.connection() as connection:
        connection.execute("UPDATE conversations SET body = ?", (b"not-gzip",))
    page = store.sessions(FullLogQuery(limit=1))
    assert page.total == 4
    assert page.has_more
    assert page.items[0].session_title == "First question"
    assert page.items[0].requests == page.items[0].attempts == 4
    assert page.items[0].key_id == first.key_id
    assert len(store.sessions(FullLogQuery(limit=1, offset=3)).items) == 1
    assert store.sessions(FullLogQuery(offset=4)).items == ()
    scoped = store.sessions(FullLogQuery(key_id=first.key_id, session_id="shared"))
    assert scoped.total == 1
    assert scoped.totals.attempts == 4
    assert store.sessions(FullLogQuery(model="missing")).total == 0
    store.prune(None)
    assert store.sessions(FullLogQuery()).total == 0


@pytest.mark.asyncio
async def test_request_pages_keep_interleaved_retries_together_within_scope(store: FullLogStore) -> None:
    log: Final = request_log("http")
    await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/responses", http_status=200, message="ok")
    )
    original: Final = store.detail(log.lease.lease_id)
    assert original is not None
    first: Final = original.model_copy(
        update={"event_id": uuid4(), "session_id": "shared", "request_id": UUID(int=2), "attempt": 1}
    )
    tied: Final = first.model_copy(update={"event_id": uuid4(), "request_id": UUID(int=3)})
    later: Final = first.model_copy(
        update={"event_id": uuid4(), "request_id": UUID(int=1), "started_at": first.started_at + timedelta(seconds=1)}
    )
    retry: Final = first.model_copy(
        update={"event_id": uuid4(), "attempt": 2, "started_at": first.started_at + timedelta(seconds=2)}
    )
    for item in (tied, first, later, retry):
        store.append(item)
    store.append(first.model_copy(update={"event_id": uuid4(), "key_id": uuid4()}))
    store.append(first.model_copy(update={"event_id": uuid4(), "card_id": uuid4()}))
    store.append(first.model_copy(update={"event_id": uuid4(), "session_id": "other"}))

    query: Final = FullLogQuery(
        session_id="shared", key_id=first.key_id, card_id=first.card_id, group_by_request=True, limit=1
    )
    pages: Final = tuple(store.query(query.model_copy(update={"offset": index})) for index in range(4))
    assert [[item.event_id for item in page.items] for page in pages] == [
        [first.event_id, retry.event_id], [tied.event_id], [later.event_id], []
    ]
    assert [page.has_more for page in pages] == [True, True, False, False]
    assert all((page.totals.requests, page.totals.attempts) == (3, 4) for page in pages)
    all_cards: Final = store.query(query.model_copy(update={"card_id": None}))
    assert len(all_cards.items) == 3
    assert all_cards.totals.attempts == 5


@pytest.mark.asyncio
async def test_session_pages_scope_by_all_cards_or_selected_card(store: FullLogStore) -> None:
    log = request_log("http")
    await log.finish(
        FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/responses", http_status=200, message="ok")
    )
    original = store.detail(log.lease.lease_id)
    assert original is not None
    store.prune(None)
    card_a, card_b = uuid4(), uuid4()
    store.append(
        original.model_copy(
            update={"event_id": uuid4(), "request_id": uuid4(), "card_id": card_a, "session_id": "sess-card-a"}
        )
    )
    store.append(
        original.model_copy(
            update={
                "event_id": uuid4(),
                "request_id": uuid4(),
                "card_id": card_b,
                "session_id": "sess-card-b",
                "started_at": original.started_at + timedelta(seconds=5),
            }
        )
    )
    all_cards = store.sessions(FullLogQuery())
    assert [item.session_id for item in all_cards.items] == ["sess-card-b", "sess-card-a"]
    assert all_cards.total == 2
    only_a = store.sessions(FullLogQuery(card_id=card_a))
    assert [item.session_id for item in only_a.items] == ["sess-card-a"]
    assert only_a.total == 1
    only_b = store.sessions(FullLogQuery(card_id=card_b))
    assert [item.session_id for item in only_b.items] == ["sess-card-b"]
    assert only_b.total == 1


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"metadata": {"session_title": "A title"}, "input": "Question"}, "A title"),
        ({"metadata": {"conversation_title": "Other title"}}, "Other title"),
        (
            {
                "messages": [
                    {"role": "system", "content": "System"},
                    {"role": "user", "content": [{"type": "text", "text": "First question"}]},
                ]
            },
            "First question",
        ),
        ({"input": "Question\nwith   spaces"}, "Question with spaces"),
        ({"input": [{"role": "user", "content": "Question"}]}, "Question"),
        ({"input": [{"role": "user", "content": [{"type": "image", "data": "secret"}]}]}, None),
    ],
)
def test_session_title_uses_cleaned_client_title_or_first_user_text(payload: JsonValue, expected: str | None) -> None:
    from litellm.proxy.management_endpoints.account_pool_request_log import session_title

    assert session_title(clean_content(payload, ())) == expected
    assert session_title(clean_content({"input": "secret-value"}, ("secret-value",))) == "[REDACTED]"


@pytest.mark.parametrize("enabled", [False, True])
def test_persistence_failure_reports_only_selected_storage_and_preserves_known_spend_state(enabled):
    log = request_log("http")
    log.enabled = enabled
    log.keep_success = True
    log.sample_percent = 100
    result = FinishRequest(lease_id=log.lease.lease_id, endpoint="/v1/responses", message="done", http_status=200,
        response_completed=True, input_tokens=11, output_tokens=7, cost_usd=0.25, spend_sync_state="synced")
    failed = log.persistence_failed(result)
    assert failed.full_log_state == ("failed" if enabled else "disabled")
    assert failed.spend_sync_state == "synced"
    assert failed.model_dump(exclude={"full_log_state"}) == result.model_dump(exclude={"full_log_state"})
    pending = result.model_copy(update={"spend_sync_state": "pending"})
    assert log.persistence_failed(pending).spend_sync_state == "failed"


def test_clean_content_redacts_api_key_headers_token_auth_and_cookie_lines() -> None:
    cleaned = clean_content(
        {
            "x-api-key": "raw-x-api-key",
            "X-Goog-Api-Key": "raw-goog-key",
            "note": "Authorization: Token tok_abc123\nCookie: a=1; session=secretval",
        },
        (),
    )
    assert cleaned["x-api-key"] == "[REDACTED]"
    assert cleaned["X-Goog-Api-Key"] == "[REDACTED]"
    assert "tok_abc123" not in str(cleaned["note"])
    assert "secretval" not in str(cleaned["note"])
