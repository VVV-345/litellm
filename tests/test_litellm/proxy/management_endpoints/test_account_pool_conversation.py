import copy
from uuid import uuid4

import pytest


@pytest.fixture
def legacy_conversation_mode(monkeypatch):
    # This module exercises legacy migration behavior; stateless cases opt in explicitly.
    monkeypatch.setenv("FORCE_STATELESS_MODE", "false")


@pytest.mark.asyncio
async def test_missing_history_has_actionable_error_only_when_migration_is_needed(pool, legacy_conversation_mode):
    import httpx

    from litellm.exceptions import BadRequestError, ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation, _PreviousResponseNotFound

    router, (first, second) = pool
    payload = {"model": "shared", "input": "Continue", "previous_response_id": response(first).id}
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []
    async def invoke(value):
        calls.append(value)
    error = ServiceUnavailableError(
        message="quota exhausted", model="shared", llm_provider="openai",
        response=httpx.Response(503, headers={"x-account-pool-failure": "quota_exhausted"},
                                request=httpx.Request("POST", "http://local/v1/responses")),
    )
    error.failed_deployment_id = str(first)
    with pytest.raises(_PreviousResponseNotFound) as failure:
        await conversation.recover(router, payload, error, invoke)
    assert failure.value.openai_code == "previous_response_not_found"
    assert "重发完整" in str(failure.value)
    from unittest.mock import AsyncMock

    from starlette.requests import Request

    from litellm.proxy._types import ProxyException, UserAPIKeyAuth
    from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
    from litellm.proxy.proxy_server import openai_exception_handler
    logging = AsyncMock()
    logging.post_call_failure_hook.return_value = None
    logging.post_call_response_headers_hook.return_value = {}
    with pytest.raises(ProxyException) as public:
        await ProxyBaseLLMRequestProcessing(data={})._handle_llm_api_exception(
            failure.value, UserAPIKeyAuth(), logging,
        )
    request = Request({"type": "http", "method": "POST", "path": "/v1/responses", "headers": []})
    result = await openai_exception_handler(request, public.value)
    import json
    assert result.status_code == 400
    assert json.loads(result.body)["error"]["code"] == "previous_response_not_found"
    assert calls == []
    invalid = BadRequestError(message="invalid parameter", model="shared", llm_provider="openai")
    with pytest.raises(BadRequestError) as unchanged:
        await conversation.recover(router, payload, invalid, invoke)
    assert unchanged.value is invalid

from litellm import Router
from litellm.exceptions import RateLimitError
from litellm.proxy.management_endpoints.account_pool_conversation import ConversationUnavailableError
from litellm.proxy.management_endpoints.account_pool_integration import PoolIdentity, pool_identity
from litellm.proxy.management_endpoints.account_pool_native_routing import (
    RoutingQuota,
    RoutingSnapshot,
    now_utc,
    snapshots,
)
from litellm.responses.utils import ResponsesAPIRequestUtils
from litellm.types.llms.openai import ResponsesAPIResponse


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-conversation-secret-" * 2)
    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "0")
    cards = (uuid4(), uuid4())
    router = Router(
        model_list=[
            {
                "model_name": "shared",
                "model_info": {"id": str(card), "account_pool_environment_id": str(card)},
                "litellm_params": {"model": "openai/test-model", "api_key": "test", "order": index},
            }
            for index, card in enumerate(cards)
        ],
        num_retries=0,
        max_fallbacks=2,
        optional_pre_call_checks=["encrypted_content_affinity", "responses_api_deployment_check"],
    )
    before = snapshots.values
    snapshots.replace({str(card): RoutingSnapshot(quota_switch_project=True) for card in cards})
    token = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    yield router, cards
    pool_identity.reset(token)
    snapshots.replace(before)
    router.discard()


async def test_stateful_responses_recovery_is_default(pool, monkeypatch):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    monkeypatch.delenv("FORCE_STATELESS_MODE", raising=False)
    router, (first, _) = pool
    result = await Conversation.start(
        router,
        {"model": "shared", "input": "Continue", "previous_response_id": response(first).id},
    )
    assert result is not None


@pytest.mark.asyncio
async def test_stateless_mode_skips_gateway_conversation_store(pool, monkeypatch):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    monkeypatch.setenv("FORCE_STATELESS_MODE", "true")
    router, (first, _) = pool
    result = await Conversation.start(
        router,
        {"model": "shared", "input": "Continue", "previous_response_id": response(first).id},
    )
    assert result is None


def response(card, text="What is the intended use?", output=None):
    result = ResponsesAPIResponse(
        id=ResponsesAPIRequestUtils._build_responses_api_response_id("openai", str(card), "resp_" + uuid4().hex),
        created_at=1,
        model="shared",
        status="completed",
        output=output or [{"type": "message", "role": "assistant", "content": text}],
    )
    result._hidden_params = {"model_id": str(card)}
    return result


def chosen(kwargs):
    return kwargs["litellm_metadata"]["model_info"]["id"]


@pytest.mark.asyncio
async def test_foreign_response_requires_explicit_client_resend_then_continues_on_local_id(pool, monkeypatch):
    import json
    from unittest.mock import AsyncMock

    from starlette.requests import Request

    from litellm.proxy._types import ProxyException, UserAPIKeyAuth
    from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
    from litellm.proxy.proxy_server import openai_exception_handler

    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "1")
    router, (local, _) = pool
    foreign = response(uuid4()).id
    history = [{"role": "user", "content": "First"}, {"role": "assistant", "content": "Answer"},
               {"role": "user", "content": "Next"}]
    calls = []

    async def provider(**kwargs):
        calls.append((kwargs["input"], kwargs.get("previous_response_id")))
        return response(local)

    async def send(value, **extra):
        return await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input=value, **extra)

    for value in ("Next", history):
        with pytest.raises(ProxyException) as exc:
            await send(value, previous_response_id=foreign)
        assert exc.value.code == "400"
        assert exc.value.to_dict()["code"] == "previous_response_not_found"
        assert exc.value.param == "previous_response_id" and foreign not in exc.value.message
        logging = AsyncMock()
        logging.post_call_failure_hook.return_value = None
        logging.post_call_response_headers_hook.return_value = {}
        with pytest.raises(ProxyException) as public:
            await ProxyBaseLLMRequestProcessing(data={})._handle_llm_api_exception(exc.value, UserAPIKeyAuth(), logging)
        request = Request({"type": "http", "method": "POST", "path": "/v1/responses", "headers": []})
        result = await openai_exception_handler(request, public.value)
        assert result.status_code == 400
        assert json.loads(result.body)["error"] == exc.value.to_dict()
    assert not calls
    fresh = await send(history)
    assert (await send("Next again", previous_response_id=fresh.id)).status == "completed"
    assert calls == [(history, None), ("Next again", fresh.id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("updated_snapshot", [False, True])
async def test_gateway_quota_503_rebuilds_saved_history_despite_failed_deployment(pool, updated_snapshot):
    import httpx

    from litellm.exceptions import ServiceUnavailableError

    router, (first, second) = pool
    calls = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        calls.append((card, copy.deepcopy(kwargs.get("input")), kwargs.get("previous_response_id")))
        if len(calls) > 1 and card == str(first):
            if updated_snapshot:
                snapshots.replace(
                    {
                        str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0)),
                        str(second): RoutingSnapshot(quota_switch_project=True),
                    }
                )
            raise ServiceUnavailableError(
                message='{"error":{"type":"account_pool_error","code":"account_pool_quota_exhausted"}}',
                model="shared",
                llm_provider="openai",
                response=httpx.Response(
                    503,
                    headers={"x-account-pool-failure": "quota_exhausted"},
                    request=httpx.Request("POST", "http://local/v1/responses"),
                ),
            )
        return response(card)

    initial = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Budget 5000"
    )
    result = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Continue", previous_response_id=initial.id
    )
    assert result.status == "completed"
    assert [call[0] for call in calls] == [str(first), str(first), str(second)]
    assert calls[-1][2] is None
    assert calls[-1][1] == [
        {"role": "user", "content": "Budget 5000"},
        {"type": "message", "role": "assistant", "content": "What is the intended use?"},
        {"role": "user", "content": "Continue"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("preemptive", [False, True])
async def test_saved_history_rebuilds_on_new_card_and_next_turn_uses_new_response(pool, preemptive):
    router, (first, second) = pool
    calls = []

    async def provider(**kwargs):
        calls.append(copy.deepcopy({key: kwargs.get(key) for key in ("input", "previous_response_id")}))
        card = chosen(kwargs)
        if len(calls) > 1 and card == str(first):
            raise RateLimitError(message="insufficient_quota", model="shared", llm_provider="openai")
        return response(card, "Budget 5000, for editing" if card == str(second) else "What is the intended use?")

    initial = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="My budget is 5000"
    )
    if preemptive:
        snapshots.replace(
            {
                str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0)),
                str(second): RoutingSnapshot(quota_switch_project=True),
            }
        )
    continued = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="For video editing", previous_response_id=initial.id
    )
    assert ResponsesAPIRequestUtils.get_model_id_from_response_id(continued.id) == str(second)
    assert calls[-1] == {
        "previous_response_id": None,
        "input": [
            {"role": "user", "content": "My budget is 5000"},
            {"type": "message", "role": "assistant", "content": "What is the intended use?"},
            {"role": "user", "content": "For video editing"},
        ],
    }
    assert len(calls) == (2 if preemptive else 3)
    await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Which GPU?", previous_response_id=continued.id
    )
    assert calls[-1]["previous_response_id"] == continued.id


@pytest.mark.asyncio
async def test_full_signed_history_migrates_without_saving_store_false(pool):
    router, (first, second) = pool
    attempts = []
    original = [
        {"role": "user", "content": "Budget 5000"},
        {"type": "reasoning", "encrypted_content": "opaque-old-state"},
        {"role": "assistant", "content": "For what use?"},
        {"role": "user", "content": "Editing"},
    ]
    unchanged = copy.deepcopy(original)

    async def provider(**kwargs):
        attempts.append(chosen(kwargs))
        if chosen(kwargs) == str(first):
            raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
        assert kwargs["input"] == [unchanged[0], unchanged[2], unchanged[3]]
        return response(second)

    result = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input=original, store=False
    )
    assert result.status == "completed"
    assert attempts == [str(first), str(second)]
    assert original == unchanged


@pytest.mark.asyncio
async def test_signed_marker_at_reserve_threshold_rebuilds_before_upstream(pool):
    router, (first, second) = pool
    snapshots.replace(
        {
            str(first): RoutingSnapshot(
                quota_switch_project=True, quota_reserve_percent=5, quota=RoutingQuota(remaining_percent=4)
            ),
            str(second): RoutingSnapshot(quota_switch_project=True),
        }
    )
    encrypted = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("old-state", str(first))
    attempts = []

    async def provider(**kwargs):
        attempts.append(chosen(kwargs))
        assert kwargs["input"] == [{"role": "user", "content": "Budget 5000"}, {"role": "user", "content": "Editing"}]
        return response(second)

    result = await router._aresponses_with_streaming_fallbacks(
        original_function=provider,
        model="shared",
        store=False,
        input=[
            {"role": "user", "content": "Budget 5000"},
            {"type": "reasoning", "encrypted_content": encrypted},
            {"role": "user", "content": "Editing"},
        ],
    )
    assert result.status == "completed"
    assert attempts == [str(second)]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["missing", "other_key", "store_false", "disabled", "card_bound"])
async def test_missing_or_unauthorized_history_does_not_cross_cards(pool, blocked):
    router, (first, second) = pool
    attempts = []

    async def provider(**kwargs):
        attempts.append(chosen(kwargs))
        if len(attempts) > 1:
            raise RateLimitError(message="insufficient_quota", model="shared", llm_provider="openai")
        return response(first)

    initial = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Private history", store=blocked != "store_false"
    )
    token = pool_identity.set(
        PoolIdentity(
            key_hash="someone-else" if blocked == "other_key" else "caller",
            request_id=uuid4(),
            card_id=first if blocked == "card_bound" else None,
        )
    )
    if blocked == "disabled":
        snapshots.replace(
            {
                str(card): RoutingSnapshot(
                    quota_switch_project=False, quota_switch_preview_model=False, fallback_enabled=False
                )
                for card in (first, second)
            }
        )
    try:
        with pytest.raises(Exception):
            await router._aresponses_with_streaming_fallbacks(
                original_function=provider,
                model="shared",
                input="Next",
                previous_response_id="resp_missing" if blocked == "missing" else initial.id,
            )
        assert str(second) not in attempts
    finally:
        pool_identity.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe",
    [
        {"background": True},
        {"disable_fallbacks": True},
        {"max_fallbacks": 0},
        {"extra_body": {"previous_response_id": "resp_unknown"}},
        {"conversation": "conv_server"},
        {"truncation": "auto"},
        {"input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file_A"}]}]},
        {"input": [{"role": "user", "content": "hello"}, {"type": "compaction", "encrypted_content": "state"}]},
        {
            "input": [
                {"role": "user", "content": "hello"},
                {"type": "function_call_output", "call_id": "missing", "output": "ok"},
            ]
        },
    ],
)
async def test_unsafe_context_never_replays(pool, unsafe):
    router, (first, second) = pool
    attempts = []

    async def provider(**kwargs):
        attempts.append(chosen(kwargs))
        raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")

    with pytest.raises(Exception):
        await router._aresponses_with_streaming_fallbacks(
            original_function=provider,
            model="shared",
            **{
                "input": [{"role": "user", "content": "hello"}, {"type": "reasoning", "encrypted_content": "state"}],
                **unsafe,
            },
        )
    assert attempts == [str(first)]


@pytest.mark.asyncio
async def test_invalid_prompt_is_not_reclassified_by_depleted_snapshot(pool):
    from litellm.exceptions import BadRequestError

    router, (first, second) = pool
    attempts = []

    async def provider(**kwargs):
        attempts.append(chosen(kwargs))
        snapshots.replace(
            {
                str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0)),
                str(second): RoutingSnapshot(quota_switch_project=True),
            }
        )
        raise BadRequestError(message="invalid_prompt", model="shared", llm_provider="openai")

    with pytest.raises(BadRequestError):
        await router._aresponses_with_streaming_fallbacks(
            original_function=provider,
            model="shared",
            input=[{"role": "user", "content": "hello"}, {"type": "reasoning", "encrypted_content": "old"}],
        )
    assert attempts == [str(first)]


@pytest.mark.asyncio
@pytest.mark.parametrize("store", [True, False])
async def test_stream_completion_is_saved_before_delivery_and_can_migrate(pool, store, monkeypatch):
    from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator
    from litellm.types.llms.openai import ResponseCompletedEvent

    router, (first, second) = pool
    completed = response(first)

    class Stream(BaseResponsesAPIStreamingIterator):
        def __init__(self):
            self.events = iter([ResponseCompletedEvent(type="response.completed", response=completed)])
            self._hidden_params = {"model_id": str(first)}

        def __aiter__(self):
            return self

        async def __anext__(self):
            item = next(self.events, None)
            if item is None:
                raise StopAsyncIteration
            return item

    async def provider(**kwargs):
        if kwargs.get("stream"):
            return Stream()
        assert chosen(kwargs) == str(second)
        assert kwargs["input"][0] == {"role": "user", "content": "Budget 5000"}
        return response(second)

    stream = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Budget 5000", stream=True, store=store
    )
    assert isinstance(stream, BaseResponsesAPIStreamingIterator)
    assert (await anext(stream)).response.id == completed.id
    snapshots.replace(
        {
            str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0)),
            str(second): RoutingSnapshot(quota_switch_project=True),
        }
    )
    current = "Editing"
    if not store:
        from litellm.proxy.management_endpoints.account_pool_conversation import ConversationStore

        async def unexpected_load(*args):
            pytest.fail("Verified client history should not need a response body lookup")

        monkeypatch.setattr(ConversationStore, "load_with_status", unexpected_load)
        current = [
            {"role": "user", "content": "Budget 5000"},
            {"role": "assistant", "content": "What is the intended use?"},
            {"role": "user", "content": "Editing"},
        ]
    result = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input=current, previous_response_id=completed.id, store=store,
    )
    assert ResponsesAPIRequestUtils.get_model_id_from_response_id(result.id) == str(second)


@pytest.mark.asyncio
async def test_tool_result_replay_does_not_repeat_the_tool_call(pool):
    router, (first, second) = pool
    initial_output = [{"type": "function_call", "call_id": "call_one", "name": "lookup", "arguments": "{}"}]
    calls = []

    async def provider(**kwargs):
        calls.append(chosen(kwargs))
        if len(calls) == 1:
            return response(first, output=initial_output)
        if chosen(kwargs) == str(first):
            raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
        assert kwargs["input"] == [
            {"role": "user", "content": "Lookup budget"},
            initial_output[0],
            {"type": "function_call_output", "call_id": "call_one", "output": "5000"},
        ]
        return response(second, "Budget is 5000")

    initial = await router._aresponses_with_streaming_fallbacks(
        original_function=provider,
        model="shared",
        input="Lookup budget",
        tools=[{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
    )
    result = await router._aresponses_with_streaming_fallbacks(
        original_function=provider,
        model="shared",
        previous_response_id=initial.id,
        input=[{"type": "function_call_output", "call_id": "call_one", "output": "5000"}],
    )
    assert result.status == "completed"
    assert calls == [str(first), str(first), str(second)]


@pytest.mark.asyncio
async def test_compaction_cache_has_independent_short_ttl():
    from litellm.proxy.management_endpoints.account_pool_conversation import (
        _COMPACTION_TTL,
        CompactionHistoryCache,
    )

    now = [0.0]
    cache = CompactionHistoryCache(clock=lambda: now[0])
    cache.remember("scope", "cipher", ({"role": "user", "content": "private"},))
    raw = [{"type": "compaction", "encrypted_content": "cipher"}]
    assert cache.expand("scope", raw) == [{"role": "user", "content": "private"}]
    now[0] = _COMPACTION_TTL + 0.1
    assert cache.expand("scope", raw) is None


@pytest.mark.asyncio
async def test_compaction_snapshot_respects_store_false():
    from starlette.requests import Request

    from litellm.proxy.management_endpoints import account_pool_gateway_forwarder as forwarder

    request = Request({"type": "http", "method": "POST", "path": "/v1/responses/compact", "headers": []})
    saved = []
    original = forwarder.compaction_history.remember
    forwarder.compaction_history.remember = lambda scope, ciphertext, items: saved.append(ciphertext)
    try:
        parsed = {"output": [{"type": "compaction", "encrypted_content": "cipher"}]}
        common = {"input": [{"role": "user", "content": "private"}]}
        forwarder._remember_compaction_snapshot(request, uuid4(), {**common, "store": False}, parsed)
        assert saved == []
        forwarder._remember_compaction_snapshot(request, uuid4(), {**common, "store": True}, parsed)
        assert saved == ["cipher"]
    finally:
        forwarder.compaction_history.remember = original


@pytest.mark.asyncio
async def test_successful_conversation_completion_slides_history_ttl(pool, monkeypatch):
    import time

    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, _) = pool
    payload = {"model": "shared", "input": "Remember this", "store": True}
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    result = response(first, "Remembered")
    await conversation.complete(result)

    record = await conversation.store.load(conversation.identity, conversation.model, result.id)
    assert record is not None
    assert record.input[-1]["content"] == "Remembered"
    start = time.time()
    day = 24 * 60 * 60
    assert record.expires_at == pytest.approx(start + 7 * day, abs=5)
    monkeypatch.setattr(time, "time", lambda: start + 6 * day)
    second = await Conversation.start(router, {**payload, "input": "Next", "previous_response_id": result.id})
    assert second is not None
    latest = response(first, "Still here")
    await second.complete(latest)
    monkeypatch.setattr(time, "time", lambda: start + 8 * day)
    assert await second.store.load(second.identity, second.model, result.id) is None
    current = await second.store.load(second.identity, second.model, latest.id)
    assert current is not None
    assert current.input[0]["content"] == "Remember this"
    monkeypatch.setattr(time, "time", lambda: start + 13 * day + 1)
    assert await second.store.load(second.identity, second.model, latest.id) is None


@pytest.mark.asyncio
async def test_cache_is_encrypted_scoped_bounded_and_expiring():
    import time

    from litellm.caching.dual_cache import DualCache
    from litellm.proxy.management_endpoints.account_pool_conversation import (
        _MAX_BYTES,
        ConversationRecord,
        ConversationStore,
    )

    cache = DualCache()
    store = ConversationStore(cache, "secret-for-unit-test" * 3)
    identity = PoolIdentity(key_hash="key-a", request_id=uuid4())
    record = ConversationRecord(
        input=({"role": "user", "content": "private budget"},), deployment_id="card-a", expires_at=time.time() + 300
    )
    await store.save(identity, "model-a", "response-a", record)
    raw = await cache.async_get_cache(store.key(identity, "model-a", "response-a"))
    assert "private budget" not in raw
    assert await store.load(identity, "model-a", "response-a") == record
    assert await store.load(identity, "model-b", "response-a") is None
    assert await store.load(identity.model_copy(update={"key_hash": "key-b"}), "model-a", "response-a") is None
    await store.save(identity, "model-a", "expired", record.model_copy(update={"expires_at": time.time() - 1}))
    assert await store.load(identity, "model-a", "expired") is None
    await store.save(
        identity,
        "model-a",
        "oversize",
        record.model_copy(update={"input": ({"role": "user", "content": "x" * (_MAX_BYTES + 4096)},)}),
    )
    assert await store.load(identity, "model-a", "oversize") is None
    await cache.async_set_cache(store.key(identity, "model-a", "response-a"), raw[:-8] + "AAAAAAAA")
    assert await store.load(identity, "model-a", "response-a") is None


@pytest.mark.asyncio
async def test_stream_error_after_output_is_not_replayed_or_saved(pool):
    from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator
    from litellm.types.llms.openai import OutputTextDeltaEvent

    router, (first, _) = pool
    attempts = []

    class Stream(BaseResponsesAPIStreamingIterator):
        def __init__(self):
            self.emitted = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.emitted:
                raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
            self.emitted = True
            return OutputTextDeltaEvent(
                type="response.output_text.delta", delta="partial", item_id="msg_a", output_index=0, content_index=0
            )

    async def provider(**kwargs):
        attempts.append(chosen(kwargs))
        return Stream()

    stream = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Budget 5000", stream=True
    )
    assert (await anext(stream)).delta == "partial"
    with pytest.raises(RateLimitError):
        await anext(stream)
    assert attempts == [str(first)]

@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [None, 50])
async def test_pre_call_unavailable_origin_rebuilds_with_nonempty_quota(pool, remaining):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import EncryptedContentAffinityCheck
    router, (first, second) = pool
    snapshots.replace({str(card): RoutingSnapshot(fallback_enabled=True, quota=RoutingQuota(remaining_percent=remaining)) for card in (first, second)})
    encrypted = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("opaque", str(first))
    payload = {"model": "shared", "store": False, "input": [{"role": "user", "content": "Budget 5000"}, {"type": "reasoning", "encrypted_content": encrypted}, {"role": "assistant", "content": "For what?"}, {"role": "user", "content": "Editing"}]}
    conversation = await Conversation.start(router, payload)
    error = await EncryptedContentAffinityCheck(router)._unavailable_origin_error("shared", str(first), router.get_deployment(str(first)), None)
    rebuilt = conversation.rebuild(router, payload, error)
    assert rebuilt is not None
    assert rebuilt["input"] == [payload["input"][0], payload["input"][2], payload["input"][3]]
    assert str(first) in rebuilt["_excluded_deployment_ids"]

@pytest.mark.asyncio
async def test_rebuilt_second_card_failure_reaches_third_with_same_context(pool):
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    router, (first, second) = pool
    third = uuid4()
    from litellm.types.router import Deployment
    router.add_deployment(Deployment(model_name="shared", model_info={"id": str(third), "account_pool_environment_id": str(third)}, litellm_params={"model": "openai/test-model", "api_key": "test", "order": 2}))
    snapshots.replace({str(card): RoutingSnapshot(fallback_enabled=True) for card in (first, second, third)})
    calls = []
    async def provider(**kwargs):
        card = chosen(kwargs)
        calls.append(card)
        if card != str(third):
            raise ServiceUnavailableError(message="unavailable", model="shared", llm_provider="openai", response=httpx.Response(503, headers={"x-account-pool-failure": "upstream_unavailable", "x-account-pool-rebuild": "retry-exhausted", "x-account-pool-attempt": "1"}, request=httpx.Request("POST", "http://local")))
        assert kwargs["input"] == [{"role": "user", "content": "Budget 5000"}, {"role": "user", "content": "Editing"}]
        return response(third)
    result = await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input=[{"role": "user", "content": "Budget 5000"}, {"type": "reasoning", "encrypted_content": "opaque"}, {"role": "user", "content": "Editing"}])
    assert result.status == "completed"
    assert calls == [str(first), str(second), str(third)]

@pytest.mark.asyncio
async def test_mixed_origin_reasoning_preserves_selected_boundary_and_readable_summary(pool):
    router, (first, second) = pool
    from litellm.proxy.management_endpoints.account_pool_conversation import compatible_reasoning_input
    first_state = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("a", str(first))
    second_state = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("b", str(second))
    history = [{"role": "user", "content": "hello"}, {"type": "reasoning", "encrypted_content": first_state}, {"type": "reasoning", "id": "old", "encrypted_content": second_state, "summary": [{"type": "summary_text", "text": "Visible summary"}]}, {"role": "assistant", "content": "Hello"}, {"role": "user", "content": "continue"}]
    result = compatible_reasoning_input(router, {"input": history}, str(first))
    assert result[1] == history[1]
    assert result[2] == {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Visible summary"}]}
    assert history[2]["encrypted_content"] == second_state

@pytest.mark.asyncio
async def test_mixed_reasoning_is_cleaned_at_real_router_dispatch(pool):
    router, (first, second) = pool
    first_state = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("a", str(first))
    second_state = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("b", str(second))
    async def provider(**kwargs):
        assert chosen(kwargs) == str(first)
        assert len(kwargs["input"]) == 2
        assert kwargs["input"][1]["encrypted_content"] == first_state
        return response(first)
    result = await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input=[{"role": "user", "content": "hello"}, {"type": "reasoning", "encrypted_content": first_state}, {"type": "reasoning", "encrypted_content": second_state}])
    assert result.status == "completed"

@pytest.fixture
def degraded(pool, monkeypatch):
    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "1")
    return pool

@pytest.mark.asyncio
async def test_full_history_replays_without_encrypted_reasoning(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import (
        EncryptedContentOriginUnavailableError,
    )

    router, (first, second) = degraded
    payload = {
        "model": "shared",
        "input": [
            {"type": "message", "role": "user", "content": "Budget 5000"},
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "plan"}], "encrypted_content": "gAAAA"},
            {"type": "message", "role": "assistant", "content": "ok"},
            {"type": "message", "role": "user", "content": "Continue"},
        ],
    }
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []

    async def invoke(value):
        calls.append(value)

    error = EncryptedContentOriginUnavailableError(message="origin unavailable", model="shared", llm_provider="openai")
    error.failed_deployment_id = str(first)
    await conversation.recover(router, payload, error, invoke)

    assert len(calls) == 1
    rebuilt = calls[0]
    assert "previous_response_id" not in rebuilt
    assert all("encrypted_content" not in item for item in rebuilt["input"])
    assert any(item.get("role") == "assistant" for item in rebuilt["input"])

@pytest.mark.asyncio
async def test_partial_history_does_not_replay_only_the_visible_turn(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation, _PreviousResponseNotFound
    from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import (
        EncryptedContentOriginUnavailableError,
    )

    router, _ = degraded
    payload = {"model": "shared", "input": "Continue", "previous_response_id": "resp_unknown"}
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []

    async def invoke(value):
        calls.append(value)

    with pytest.raises(_PreviousResponseNotFound):
        await conversation.recover(router, payload, EncryptedContentOriginUnavailableError(message="gone", model="shared", llm_provider="openai"), invoke)
    assert calls == []

@pytest.mark.asyncio
async def test_generic_server_error_does_not_degrade(degraded):
    from litellm.exceptions import InternalServerError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, _ = degraded
    payload = {"model": "shared", "input": "Continue", "previous_response_id": "resp_unknown"}
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []

    async def invoke(value):
        calls.append(value)

    error = InternalServerError(message="boom", model="shared", llm_provider="openai")
    with pytest.raises(InternalServerError):
        await conversation.recover(router, payload, error, invoke)
    assert calls == []

@pytest.mark.asyncio
async def test_card_bound_key_keeps_switch_gate(degraded, monkeypatch):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    from litellm.proxy.management_endpoints.account_pool_integration import PoolIdentity, pool_identity

    router, cards = degraded
    snapshots.replace(
        {
            str(card): RoutingSnapshot(
                quota_switch_project=False, quota_switch_preview_model=False, fallback_enabled=False
            )
            for card in cards
        }
    )
    token = pool_identity.set(PoolIdentity(key_hash="bound", request_id=uuid4(), card_id=uuid4()))
    try:
        assert await Conversation.start(router, {"model": "shared", "input": "hello"}) is None
    finally:
        pool_identity.reset(token)

@pytest.mark.asyncio
async def test_quota_depleted_snapshot_degrades_full_history(degraded):
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    snapshots.replace(
        {
            str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0)),
            str(second): RoutingSnapshot(quota_switch_project=True),
        }
    )
    payload = {
        "model": "shared",
        "input": [
            {"type": "message", "role": "user", "content": "first"},
            {"type": "message", "role": "assistant", "content": "second"},
            {"type": "message", "role": "user", "content": "third"},
        ],
    }
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []

    async def invoke(value):
        calls.append(value)

    error = ServiceUnavailableError(
        message="quota exhausted",
        model="shared",
        llm_provider="openai",
        response=httpx.Response(503, request=httpx.Request("POST", "http://local/v1/responses")),
    )
    error.failed_deployment_id = str(first)
    await conversation.recover(router, payload, error, invoke)

    assert len(calls) == 1
    assert "previous_response_id" not in calls[0]

@pytest.mark.asyncio
async def test_plain_quota_503_degrades_before_output(degraded):
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    payload = {
        "model": "shared",
        "input": [
            {"type": "message", "role": "user", "content": "first"},
            {"type": "message", "role": "assistant", "content": "second"},
            {"type": "message", "role": "user", "content": "third"},
        ],
    }
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []

    async def invoke(value):
        calls.append(value)

    error = ServiceUnavailableError(
        message="quota exhausted",
        model="shared",
        llm_provider="openai",
        response=httpx.Response(
            503,
            headers={"x-account-pool-failure": "quota_exhausted"},
            request=httpx.Request("POST", "http://local/v1/responses"),
        ),
    )
    error.failed_deployment_id = str(first)
    await conversation.recover(router, payload, error, invoke)

    assert snapshots.values[str(first)].quota.remaining_percent == 0
    assert len(calls) == 1
    assert "previous_response_id" not in calls[0]

@pytest.mark.asyncio
async def test_dangling_tool_call_blocks_replay_without_dropping_history(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import (
        EncryptedContentOriginUnavailableError,
    )

    router, (first, second) = degraded
    payload = {
        "model": "shared",
        "input": [
            {"type": "message", "role": "user", "content": "first"},
            {"type": "message", "role": "assistant", "content": "second"},
            {"type": "function_call", "call_id": "call-1", "name": "tool", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call-1", "output": "ok"},
            {"type": "function_call", "call_id": "call-2", "name": "tool", "arguments": "{}"},
            {"type": "message", "role": "user", "content": "third"},
        ],
    }
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []

    async def invoke(value):
        calls.append(value)

    error = EncryptedContentOriginUnavailableError(message="origin unavailable", model="shared", llm_provider="openai")
    error.failed_deployment_id = str(first)
    with pytest.raises(ConversationUnavailableError):
        await conversation.recover(router, payload, error, invoke)
    assert calls == []

@pytest.mark.asyncio
async def test_extra_body_does_not_block_relaxed_start(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, _ = degraded
    payload = {"model": "shared", "input": "hi", "extra_body": {"include": ["reasoning.encrypted_content"]}}
    assert await Conversation.start(router, payload) is not None

@pytest.mark.asyncio
async def test_extra_body_still_blocks_when_disabled(pool):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, _ = pool
    payload = {"model": "shared", "input": "hi", "extra_body": {"include": ["reasoning.encrypted_content"]}}
    assert await Conversation.start(router, payload) is None

@pytest.mark.asyncio
async def test_extra_body_is_preserved_in_replay(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import (
        EncryptedContentOriginUnavailableError,
    )

    router, (first, second) = degraded
    payload = {
        "model": "shared",
        "extra_body": {"include": ["reasoning.encrypted_content"]},
        "input": [
            {"type": "message", "role": "user", "content": "first"},
            {"type": "message", "role": "assistant", "content": "second"},
            {"type": "message", "role": "user", "content": "third"},
        ],
    }
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []

    async def invoke(value):
        calls.append(value)

    error = EncryptedContentOriginUnavailableError(message="origin unavailable", model="shared", llm_provider="openai")
    error.failed_deployment_id = str(first)
    await conversation.recover(router, payload, error, invoke)

    assert calls[0]["extra_body"] == {"include": ["reasoning.encrypted_content"]}

@pytest.mark.asyncio
async def test_private_item_reference_blocks_replay_without_dropping_history(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import (
        EncryptedContentOriginUnavailableError,
    )

    router, (first, second) = degraded
    payload = {
        "model": "shared",
        "input": [
            {"type": "item_reference", "id": "unsupported"},
            {"type": "message", "role": "user", "content": "hi"},
        ],
    }
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []

    async def invoke(value):
        calls.append(value)

    error = EncryptedContentOriginUnavailableError(message="origin unavailable", model="shared", llm_provider="openai")
    error.failed_deployment_id = str(first)
    with pytest.raises(ConversationUnavailableError):
        await conversation.recover(router, payload, error, invoke)
    assert calls == []

@pytest.mark.asyncio
async def test_preempt_switches_fresh_depleted_origin_with_full_history(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    initial = await Conversation.start(router, {"model": "shared", "input": [{"type": "message", "role": "user", "content": "first"}]})
    parent = response(first, text="second")
    await initial.complete(parent)
    snapshots.replace(
        {
            str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
            str(second): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=100, observed_at=now_utc())),
        }
    )
    payload = {
        "model": "shared",
        "previous_response_id": parent.id,
        "input": [
            {"type": "message", "role": "user", "content": "first"},
            {"type": "message", "role": "assistant", "content": "second"},
            {"type": "message", "role": "user", "content": "third"},
        ],
    }
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    preempted = conversation.preempt(router, payload)
    assert preempted is not None
    assert "previous_response_id" not in preempted
    assert len(preempted["input"]) == 3
    assert str(first) in preempted["_excluded_deployment_ids"]
    assert "x-account-pool-degraded-continuation" not in (preempted.get("headers") or {})

@pytest.mark.asyncio
@pytest.mark.parametrize("with_previous_id", [True, False])
async def test_preempt_does_not_switch_with_partial_history(degraded, with_previous_id):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation, _PreviousResponseNotFound

    router, (first, second) = degraded
    snapshots.replace(
        {
            str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
            str(second): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=100, observed_at=now_utc())),
        }
    )
    if with_previous_id:
        payload = {"model": "shared", "previous_response_id": response(first).id, "input": "Continue"}
    else:
        encrypted = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("old-state", str(first))
        payload = {"model": "shared", "input": [{"type": "compaction", "encrypted_content": encrypted}]}
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    with pytest.raises(_PreviousResponseNotFound if with_previous_id else ConversationUnavailableError):
        conversation.preempt(router, payload)

@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["compaction", "context_compaction"])
async def test_codex_recovery_wrapped_snapshot_preempts_without_leaking_state(degraded, kind):
    from datetime import timedelta

    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_conversation import compaction_history
    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import _remember_compaction_snapshot

    router, (first, second) = degraded
    snapshots.replace({
        str(first): RoutingSnapshot(fallback_enabled=True, subscription_active_until=now_utc() - timedelta(seconds=1)),
        str(second): RoutingSnapshot(fallback_enabled=True),
    })
    request = Request({"type": "http", "method": "POST", "path": "/v1/responses/compact", "headers": []})
    request.state.account_pool_key_hash = "caller"
    original = [{"role": "user", "content": "Remember"}, {"role": "assistant", "content": "OK"}]
    cipher = str(uuid4())
    _remember_compaction_snapshot(request, uuid4(), {"input": original}, {
        "output": [{"type": kind, "encrypted_content": cipher}],
    })
    wrapped = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id(cipher, str(first))
    current = [{"type": kind, "encrypted_content": wrapped}, {"role": "user", "content": "Continue"}]
    assert compaction_history.expand("different-key", current) is None
    attempts = []

    async def provider(**kwargs):
        attempts.append(chosen(kwargs))
        assert kwargs["input"] == [*original, current[-1]]
        assert "previous_response_id" not in kwargs
        return response(second)

    await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input=current)
    assert attempts == [str(second)]
    assert current[0]["encrypted_content"] == wrapped


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,call,output", [
    ({"type": "tool_search", "execution": "client"},
     {"type": "tool_search_call", "execution": "client", "arguments": {"query": "read"}},
     {"type": "tool_search_output", "execution": "client", "tools": [{"type": "function", "name": "read"}]}),
    ({"type": "apply_patch"},
     {"type": "apply_patch_call", "operation": {"type": "delete_file", "path": "example.txt"}},
     {"type": "apply_patch_call_output", "output": "done"}),
    ({"type": "shell", "environment": {"type": "local"}},
     {"type": "shell_call", "environment": {"type": "local"}, "action": {"commands": ["echo example"]}},
     {"type": "shell_call_output", "output": [{"stdout": "example", "stderr": "",
                                             "outcome": {"type": "exit", "exit_code": 0}}]}),
])
async def test_codex_recovery_keeps_completed_client_tool_pairs(degraded, tool, call, output):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    snapshots.replace({
        str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
        str(second): RoutingSnapshot(quota_switch_project=True),
    })
    encrypted = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("opaque", str(first))
    marker = {"type": "reasoning", "encrypted_content": encrypted}
    user = {"role": "user", "content": "Review"}
    done = {"call_id": "c1", "status": "completed"}
    pair = [{**call, **done}, {**output, **done}]
    payload = {"model": "shared", "input": [user, marker, *pair], "tools": [tool], "store": False}
    conversation = await Conversation.start(router, payload)
    rebuilt = conversation.preempt(router, payload)
    assert rebuilt["input"] == [user, *pair]
    assert rebuilt["tools"] == [tool]
    assert rebuilt["store"] is False
    assert str(first) in rebuilt["_excluded_deployment_ids"]
    if tool["type"] in ("shell", "tool_search"):
        optional_status = {**payload, "input": [user, marker, *({**part, "call_id": "c1"} for part in (call, output))]}
        assert (await Conversation.start(router, optional_status)).can_replay(router, optional_status)
    for bad in (
        pair[:1], pair[::-1], [*pair, pair[1]], [{**pair[0], "status": "in_progress"}, pair[1]],
        [pair[0], {**pair[1], "call_id": "other"}],
        [pair[0], {"type": "function_call_output", "call_id": "c1", "output": "wrong type"}],
        [{**pair[0], "execution": "server"}, pair[1]], [{**pair[0], "container_id": "private"}, pair[1]],
    ):
        invalid = {**payload, "input": [user, marker, *bad]}
        assert not (await Conversation.start(router, invalid)).can_replay(router, invalid)


@pytest.mark.asyncio
async def test_codex_recovery_unresolved_input_diagnosis_is_redacted(degraded, monkeypatch):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation, verbose_proxy_logger

    router, (first, second) = degraded
    snapshots.replace({
        str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
        str(second): RoutingSnapshot(quota_switch_project=True),
    })
    warnings = []
    monkeypatch.setenv("ACCOUNT_POOL_CONVERSATION_DEGRADE_UNKNOWN_ITEMS", "false")
    monkeypatch.setattr(verbose_proxy_logger, "warning", lambda fmt, *args: warnings.append(fmt % args))
    marker = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("private-body", str(first))
    for kind, detail, expected_type, expected_sub in (
        ("compaction", "compaction_miss", "compaction", "compaction_miss"),
        ("item_reference", "item_reference", "item_reference", "item_reference"),
        ("private_body", "unknown_item", "other", "unknown_custom_type"),
    ):
        payload = {"model": "shared", "input": [
            {"role": "user", "content": "private-body"}, {"type": "reasoning", "encrypted_content": marker},
            {"type": kind, "id": "private-body", "encrypted_content": marker},
        ]}
        conversation = await Conversation.start(router, payload)
        with pytest.raises(ConversationUnavailableError) as failure:
            conversation.preempt(router, payload)
        assert str(failure.value.code) == "422"
        assert failure.value.headers.get("x-account-pool-retryable") == "false"
        assert "phase=preempt reason=unsupported_input origin_reason=quota_exhausted" in warnings[-1]
        assert (
            f"input_index=2 detail={detail} item_type={expected_type} sub_reason={expected_sub}"
            in warnings[-1]
        )
        assert all(secret not in str(warnings) + str(failure.value) for secret in ("private-body", "private_body", marker))


@pytest.mark.asyncio
async def test_codex_recovery_resolves_only_verified_parent_references(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, _) = degraded
    initial = await Conversation.start(router, {"model": "shared", "input": "Hello"})
    output = {"type": "message", "id": "msg_parent", "role": "assistant", "content": "Hi"}
    parent = response(first, output=[output])
    await initial.complete(parent)
    next_turn = {"role": "user", "content": "Next"}
    ref = {"type": "item_reference", "id": "msg_parent"}
    payload = {"model": "shared", "previous_response_id": parent.id, "input": [ref, next_turn]}
    conversation = await Conversation.start(router, payload)
    assert conversation.can_replay(router, payload)
    assert [item["content"] for item in conversation.history] == ["Hello", "Hi", "Next"]
    for items in ([{**ref, "id": "other"}, next_turn], [next_turn, ref], [ref, ref, next_turn]):
        invalid = {**payload, "input": items}
        assert not (await Conversation.start(router, invalid)).can_replay(router, invalid)


@pytest.mark.asyncio
async def test_preempt_switches_known_depleted_stale_snapshot(degraded):
    from datetime import timedelta

    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    initial = await Conversation.start(router, {"model": "shared", "input": [{"role": "user", "content": "Original"}]})
    parent = response(first, text="Answer")
    await initial.complete(parent)
    snapshots.replace(
        {
            str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc() - timedelta(hours=2))),
            str(second): RoutingSnapshot(quota_switch_project=True),
        }
    )
    payload = {"model": "shared", "previous_response_id": parent.id, "input": [{"role": "user", "content": "Original"}, {"role": "assistant", "content": "Answer"}, {"role": "user", "content": "Continue"}]}
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    assert conversation.preempt(router, payload) is not None

@pytest.mark.asyncio
async def test_router_preempts_before_calling_depleted_origin(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    initial = await Conversation.start(router, {"model": "shared", "input": [{"role": "user", "content": "Original"}]})
    parent = response(first, text="Answer")
    await initial.complete(parent)
    snapshots.replace(
        {
            str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
            str(second): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=100, observed_at=now_utc())),
        }
    )
    calls = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        calls.append(card)
        return response(card)

    await router._aresponses_with_streaming_fallbacks(
        original_function=provider,
        model="shared",
        input=[{"role": "user", "content": "Original"}, {"role": "assistant", "content": "Answer"}, {"role": "user", "content": "Continue"}],
        previous_response_id=parent.id,
    )

    assert calls == [str(second)]

@pytest.mark.asyncio
async def test_signed_session_unavailable_replays_visible_history(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    from litellm.proxy.management_endpoints.account_pool_session import AccountPoolSessionUnavailableError

    router, (first, second) = degraded
    payload = {
        "model": "shared",
        "input": [
            {"type": "message", "role": "user", "content": "first"},
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "plan"}], "signature": "signed"},
            {"type": "message", "role": "assistant", "content": "second"},
            {"type": "message", "role": "user", "content": "third"},
        ],
    }
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    calls = []

    async def invoke(value):
        calls.append(value)

    error = AccountPoolSessionUnavailableError(message="signed state unavailable", model="shared", llm_provider="account_pool")
    error.failed_deployment_id = str(first)
    await conversation.recover(router, payload, error, invoke)

    assert len(calls) == 1
    assert "previous_response_id" not in calls[0]
    assert calls[0]["litellm_metadata"]["account_pool_signed_continuation"] is False
    assert all("signature" not in item for item in calls[0]["input"])

def test_missing_image_result_does_not_silently_drop_history() -> None:
    from litellm.proxy.management_endpoints.account_pool_conversation import visible_input
    history = [{"role": "user", "content": "first"}, {"type": "image_generation_call", "id": "ig-1"}]
    assert visible_input(history, lenient=True) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [300, 10080])
@pytest.mark.parametrize("preemptive", [True, False])
async def test_quota_migration_preserves_image_tools_and_next_turn(degraded, window, preemptive):
    from datetime import timedelta

    from litellm.proxy.management_endpoints.account_pool_native_routing import RoutingQuotaWindow, now_utc
    router, (first, second) = degraded
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
    history = [
        {"role": "user", "content": "Draw a dot then look up its name"},
        {"type": "reasoning", "encrypted_content": ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("old", str(first)), "summary": [{"type": "summary_text", "text": "Draw then check"}]},
        {"type": "image_generation_call", "id": "ig_original", "status": "completed", "result": png},
        {"type": "function_call", "call_id": "call_one", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_one", "output": "dot"},
        {"role": "user", "content": "Continue with that image"},
    ]
    original = copy.deepcopy(history)
    now = now_utc()
    if preemptive:
        snapshots.replace({
            str(first): RoutingSnapshot(quota=RoutingQuota(observed_at=now - timedelta(hours=2), windows=(RoutingQuotaWindow(window_minutes=window, remaining_percent=2, resets_at=now+timedelta(hours=1)),)), quota_reserve_5h_percent=2, quota_reserve_weekly_percent=2),
            str(second): RoutingSnapshot(quota=RoutingQuota(remaining_percent=80, observed_at=now)),
        })
    calls = []
    async def provider(**kwargs):
        card = chosen(kwargs)
        calls.append((card, copy.deepcopy(kwargs)))
        if card == str(first):
            raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
        return response(second, "The saved dot is available")
    tools = [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]
    result = await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input=history, instructions="Keep the original picture", tools=tools)
    assert result.status == "completed"
    assert [card for card, _ in calls] == ([str(second)] if preemptive else [str(first), str(second)])
    received = calls[-1][1]
    assert received["instructions"] == "Keep the original picture"
    assert received["tools"] == tools
    assert original == history
    assert received["input"][-3:] == original[-3:]
    assert all("encrypted_content" not in item for item in received["input"])
    assert any(block.get("image_url") == "data:image/png;base64," + png for item in received["input"] for block in item.get("content", []) if isinstance(block, dict))
    assert any(item.get("summary") == original[1]["summary"] for item in received["input"])
    await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input="Next", previous_response_id=result.id)
    assert calls[-1][0] == str(second)
    assert calls[-1][1]["previous_response_id"] == result.id


@pytest.mark.asyncio
async def test_cached_instructions_and_tools_survive_quota_migration(degraded):
    router, (first, second) = degraded
    calls = []
    async def provider(**kwargs):
        calls.append(copy.deepcopy(kwargs))
        if len(calls) == 1:
            return response(first, output=[{"type": "function_call", "call_id": "lookup_1", "name": "lookup", "arguments": "{}"}])
        if chosen(kwargs) == str(first):
            raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
        return response(second)
    tools = [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]
    initial = await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input="Look up a dot", instructions="Keep all results", tools=tools)
    await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", previous_response_id=initial.id, input=[{"type": "function_call_output", "call_id": "lookup_1", "output": "dot"}])
    assert chosen(calls[-1]) == str(second)
    assert calls[-1].get("instructions") == "Keep all results"
    assert calls[-1].get("tools") == tools


@pytest.mark.asyncio
async def test_relaxed_recovery_does_not_reclassify_invalid_prompt(degraded):
    from litellm.exceptions import BadRequestError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    router, (first, second) = degraded
    snapshots.replace({str(first): RoutingSnapshot(quota=RoutingQuota(remaining_percent=0)), str(second): RoutingSnapshot()})
    payload = {"model": "shared", "input": [{"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Hi"}]}
    conversation = await Conversation.start(router, payload)
    error = BadRequestError(message="invalid_prompt", model="shared", llm_provider="openai")
    error.failed_deployment_id = str(first)
    assert conversation.rebuild(router, payload, error) is None


@pytest.mark.asyncio
async def test_extra_body_server_state_is_not_replayed(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    router, _ = degraded
    payload = {"model": "shared", "input": "Hello", "extra_body": {"previous_response_id": "private_state"}}
    conversation = await Conversation.start(router, payload)
    assert not conversation.can_replay(router, payload)


@pytest.mark.asyncio
async def test_old_cache_with_unsupported_item_cannot_migrate_as_complete_history(degraded):
    import time

    from litellm.proxy.management_endpoints.account_pool_conversation import (
        Conversation,
        ConversationRecord,
        ConversationStore,
    )
    router, (first, _) = degraded
    identity = pool_identity.get()
    store = ConversationStore(router.cache, "test-conversation-secret-" * 2)
    previous = response(first).id
    await store.save(identity, "shared", previous, ConversationRecord(input=({"role": "user", "content": "hello"}, {"type": "image_generation_call", "id": "private"}), deployment_id=str(first), expires_at=time.time()+100))
    conversation = await Conversation.start(router, {"model": "shared", "input": "Next", "previous_response_id": previous})
    assert not conversation.can_replay(router, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped_snapshot", [False, True])
async def test_stream_quota_error_before_output_migrates_complete_history(degraded, wrapped_snapshot):
    from litellm.proxy.management_endpoints.account_pool_conversation import compaction_history
    from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator
    from litellm.types.llms.openai import OutputTextDeltaEvent
    router, (first, second) = degraded
    attempts = []
    class Stream(BaseResponsesAPIStreamingIterator):
        def __init__(self, card):
            self.card = card
            self._hidden_params = {"model_id": card}
            self.closed = False
            self.sent = False
        def __aiter__(self):
            return self
        async def __anext__(self):
            if self.card == str(first):
                raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
            if self.sent:
                raise StopAsyncIteration
            self.sent = True
            return OutputTextDeltaEvent(type="response.output_text.delta", delta="continued", item_id="m", output_index=0, content_index=0)
        async def aclose(self):
            self.closed = True
    async def provider(**kwargs):
        card = chosen(kwargs)
        attempts.append(card)
        if card == str(second):
            assert kwargs["input"] == [{"role": "user", "content": "Keep this history"}]
        return Stream(card)
    items = "Keep this history"
    if wrapped_snapshot:
        cipher = str(uuid4())
        compaction_history.remember("caller", cipher, ({"role": "user", "content": items},))
        wrapped = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id(cipher, str(first))
        items = [{"type": "compaction", "encrypted_content": wrapped}]
    stream = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input=items, stream=True,
    )
    assert (await anext(stream)).delta == "continued"
    assert attempts == [str(first), str(second)]


@pytest.mark.asyncio
async def test_old_cache_image_is_normalized_before_replay(degraded):
    import time

    from litellm.proxy.management_endpoints.account_pool_conversation import (
        Conversation,
        ConversationRecord,
        ConversationStore,
    )
    router, (first, second) = degraded
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
    previous = response(first).id
    store = ConversationStore(router.cache, "test-conversation-secret-" * 2)
    await store.save(pool_identity.get(), "shared", previous, ConversationRecord(input=({"role": "user", "content": "Draw"}, {"type": "image_generation_call", "id": "ig_old", "status": "completed", "result": png}), deployment_id=str(first), expires_at=time.time()+100))
    payload = {"model": "shared", "input": "Continue", "previous_response_id": previous}
    conversation = await Conversation.start(router, payload)
    error = RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
    error.failed_deployment_id = str(first)
    rebuilt = conversation.rebuild(router, payload, error)
    assert not any(item.get("type") == "image_generation_call" for item in rebuilt["input"])
    assert any(block.get("image_url") == "data:image/png;base64,"+png for item in rebuilt["input"] for block in item.get("content", []) if isinstance(block, dict))


@pytest.mark.asyncio
async def test_migration_preserves_opaque_logging_metadata(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    router, (first, _) = degraded
    logging_object = object()
    payload = {"model": "shared", "input": "Hello", "litellm_metadata": {"logging_object": logging_object}}
    conversation = await Conversation.start(router, payload)
    error = RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
    error.failed_deployment_id = str(first)
    rebuilt = conversation.rebuild(router, payload, error)
    assert rebuilt["litellm_metadata"]["logging_object"] is logging_object
    assert "account_pool_signed_continuation" not in payload["litellm_metadata"]


@pytest.mark.asyncio
async def test_stream_preparation_cancellation_closes_source(degraded, monkeypatch):
    import asyncio

    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation, ConversationStream
    monkeypatch.delattr(asyncio, "timeout", raising=False)
    router, _ = degraded
    conversation = await Conversation.start(router, {"model": "shared", "input": "Hello"})
    class Stream:
        closed = False
        def __aiter__(self):
            return self
        async def __anext__(self):
            raise asyncio.CancelledError()
        async def aclose(self):
            self.closed = True
    source = Stream()
    with pytest.raises(asyncio.CancelledError):
        await ConversationStream(source, conversation).prepare()
    assert source.closed


@pytest.mark.asyncio
async def test_large_inline_image_migrates_but_is_not_claimed_as_cached(degraded):
    import base64
    import random
    import struct
    import zlib

    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    router, (first, second) = degraded
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    pixels = random.Random(0).randbytes(512 * 512 * 3)
    scanlines = b"".join(b"\0" + pixels[i:i + 1536] for i in range(0, len(pixels), 1536))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 512, 512, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b"")
    encoded = base64.b64encode(png).decode()
    assert len(encoded) > 256 * 1024
    payload = {"model": "shared", "input": [{"role": "user", "content": "Draw"}, {"type": "image_generation_call", "id": "large", "status": "completed", "result": encoded}]}
    conversation = await Conversation.start(router, payload)
    error = RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
    error.failed_deployment_id = str(first)
    rebuilt = conversation.rebuild(router, payload, error)
    assert rebuilt["input"][1]["content"][1]["image_url"] == "data:image/png;base64," + encoded
    completed = response(second)
    await conversation.complete(completed)
    next_turn = await Conversation.start(router, {"model": "shared", "input": "Next", "previous_response_id": completed.id})
    assert not next_turn.can_replay(router, {})
@pytest.mark.asyncio
@pytest.mark.parametrize("full_replay", [False, True])
async def test_reconnect_history_prefix_is_not_duplicated(degraded, full_replay):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    router, (first, _) = degraded
    initial_items = [{"role": "user", "content": "1"}, {"role": "assistant", "content": "2"}]
    initial = await Conversation.start(router, {"model": "shared", "input": initial_items})
    parent = response(first, text="3")
    await initial.complete(parent)
    current = [*initial_items, {"type": "message", "role": "assistant", "content": "3"}] if full_replay else []
    current.append({"role": "user", "content": "4"})
    continued = await Conversation.start(router, {"model": "shared", "previous_response_id": parent.id, "input": current})
    assert [item["content"] for item in continued.history] == ["1", "2", "3", "4"]


@pytest.mark.parametrize("entry", [
    {"type": "additional_tools", "tools": [{"type": "function", "name": "lookup"}]},
    {"type": "agent_message", "content": [{"type": "input_text", "text": "Visible handoff"}]},
    {"type": "configuration_update", "reasoning": {"effort": "high"}},
    {"type": "compaction_trigger"},
    {"type": "function_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": "result"}]},
])
def test_codex_visible_history_portability(entry):
    from litellm.proxy.management_endpoints.account_pool_conversation import visible_input
    assert visible_input([{"role": "user", "content": "Continue"}, entry]) is not None


@pytest.mark.parametrize("cached,current,expected", [
    ([{"role": "user", "content": "1"}], [{"role": "user", "content": "1"}], ["1", "1"]),
    ([{"role": "user", "content": str(i)} for i in range(1, 4)], [{"role": "user", "content": "1"}], ["1", "2", "3", "1"]),
])
def test_history_merge_preserves_deliberate_repeated_delta(cached, current, expected):
    from litellm.litellm_core_utils.signature_recovery import merge_visible_history
    assert [item["content"] for item in merge_visible_history(tuple(cached), tuple(current))] == expected


@pytest.mark.parametrize(
    "current,expected",
    [
        ([{"role": "user", "content": "1"}, {"role": "user", "content": "2"}], ["1", "2"]),
        ([{"role": "user", "content": "1"}], ["1", "1"]),
    ],
)
def test_single_item_reconnect_overlap_does_not_remove_a_repeated_delta(current, expected):
    from litellm.litellm_core_utils.signature_recovery import merge_visible_history

    cached = ({"role": "user", "content": "1"},)
    assert [item["content"] for item in merge_visible_history(cached, tuple(current))] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "quota", "preempt"])
async def test_verified_client_history_without_stored_body(degraded, failure):
    import httpx

    from litellm.exceptions import BadRequestError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    initial = await Conversation.start(router, {"model": "shared", "input": "First", "store": False})
    parent = response(first, "Answer")
    await initial.complete(parent)
    assert await initial.store.load(initial.identity, "shared", parent.id) is None
    history = [
        {"role": "user", "content": "First"}, {"role": "assistant", "content": "Answer"},
        {"role": "user", "content": "Next"},
    ]
    attempts = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        attempts.append((card, kwargs.get("previous_response_id"), kwargs["input"]))
        if kwargs.get("previous_response_id"):
            if failure == "missing":
                raise BadRequestError(
                    message="expired", model="shared", llm_provider="openai",
                    response=httpx.Response(400, json={"error": {"code": "previous_response_not_found"}},
                                            request=httpx.Request("POST", "http://local/v1/responses")),
                )
            raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
        return response(card)

    if failure == "preempt":
        snapshots.replace({
            str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
            str(second): RoutingSnapshot(quota_switch_project=True),
        })
    result = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input=history, previous_response_id=parent.id, store=False,
    )
    assert result.status == "completed"
    expected = [] if failure == "preempt" else [(str(first), parent.id, history)]
    assert attempts == [*expected, (str(first if failure == "missing" else second), None, history)]
    assert await initial.store.load(initial.identity, "shared", result.id) is None


@pytest.mark.asyncio
async def test_verified_client_history_requires_exact_scoped_prefix_and_safe_tools(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, _) = degraded
    start = {"model": "shared", "store": False, "input": "Read"}
    initial = await Conversation.start(router, start)
    call = {"type": "function_call", "call_id": "c1", "name": "read", "arguments": "{}"}
    parent = response(first, output=[call])
    await initial.complete(parent)
    result = {"type": "function_call_output", "call_id": "c1", "output": "done"}
    items = [{"role": "user", "content": "Read"}, call, result]
    payload = {**start, "previous_response_id": parent.id, "input": items}
    for invalid in (
        {"input": items[1:]}, {"input": [{**items[0], "content": "Changed"}, call, result]},
        {"input": [*items[:-1], {**result, "call_id": "unmatched"}]}, {"truncation": "auto"},
        {"input": [*items, {"type": "item_reference", "id": "remote"}]},
        {"input": [*items, {"type": "compaction", "encrypted_content": "unknown"}]},
        {"input": [*items, {"role": "user", "content": "Next", "container_id": "remote"}]},
        {"previous_response_id": response(first).id}, {"model": "other"},
    ):
        assert not (await Conversation.start(router, {**payload, **invalid})).can_replay(router, payload)
    token = pool_identity.set(PoolIdentity(key_hash="other", request_id=uuid4()))
    try:
        assert not (await Conversation.start(router, payload)).can_replay(router, payload)
    finally:
        pool_identity.reset(token)
    verified = await Conversation.start(router, payload)
    assert verified.can_replay(router, payload)
    assert list(verified.history) == items


@pytest.mark.asyncio
async def test_missing_parent_with_assistant_is_not_complete(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    router, (first, _) = degraded
    payload = {"model": "shared", "previous_response_id": response(first).id, "input": [
        {"role": "user", "content": "Recent context"}, {"role": "assistant", "content": "Recent reply"},
        {"role": "user", "content": "Next"},
    ]}
    conversation = await Conversation.start(router, payload)
    assert conversation.history is None
    assert not conversation.can_replay(router, payload)


def test_web_search_declaration_does_not_block_visible_client_history():
    from litellm.litellm_core_utils.signature_recovery import signature_recovery_reason
    assert signature_recovery_reason({"input": [{"role": "user", "content": "Hello"}], "tools": [{"type": "web_search"}]}) is None
    assert signature_recovery_reason({"input": [{"role": "user", "content": "Hello"}, {"type": "web_search_call", "id": "search"}]}) is not None


@pytest.mark.parametrize("output", [
    [{"type": "input_text", "text": "contents"}],
    [{"type": "input_image", "image_url": "data:image/png;base64,eA=="}],
    [{"type": "input_file", "filename": "readme.txt", "file_data": "data:text/plain;base64,eA=="}],
])
def test_visible_tool_output_arrays_preserve_tool_identity(output):
    from litellm.litellm_core_utils.signature_recovery import signature_recovery_reason
    from litellm.proxy.management_endpoints.account_pool_conversation import visible_input
    history = [{"role": "user", "content": "Read"},
               {"type": "function_call", "id": "tool-item", "call_id": "c1", "name": "read", "arguments": "{}"},
               {"type": "function_call_output", "call_id": "c1", "output": output}]
    visible = visible_input(history)
    assert visible is not None
    assert [dict(item) for item in visible] == history
    assert signature_recovery_reason({"input": history}) is None


def test_visible_history_rejects_unknown_items_without_dropping_them():
    from litellm.proxy.management_endpoints.account_pool_conversation import visible_input
    assert visible_input([{"role": "user", "content": "Keep"}, {"type": "unknown_server_action", "payload": "do not drop"}]) is None


def test_visible_agent_message_keeps_text_without_opaque_ciphertext():
    from litellm.proxy.management_endpoints.account_pool_conversation import visible_input
    agent = {"type": "agent_message", "content": [
        {"type": "input_text", "text": "Visible handoff"},
        {"type": "encrypted_content", "encrypted_content": "old opaque ciphertext"},
    ]}
    visible = visible_input([{"role": "user", "content": "Keep"}, agent])
    assert visible[1]["content"] == [{"type": "input_text", "text": "Visible handoff"}]


@pytest.mark.asyncio
async def test_compaction_can_rebuild_only_with_verified_complete_parent(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    router, (first, _) = degraded
    initial = await Conversation.start(router, {"model": "shared", "input": "Original context"})
    parent = response(first, text="Original reply")
    await initial.complete(parent)
    current = [{"type": "compaction", "encrypted_content": "opaque"}, {"role": "user", "content": "Next"}]
    verified = await Conversation.start(router, {"model": "shared", "previous_response_id": parent.id, "input": current})
    assert verified.can_replay(router, {})
    assert [item["content"] for item in verified.history] == ["Original context", "Original reply", "Next"]
    missing = await Conversation.start(router, {"model": "shared", "previous_response_id": response(first).id, "input": current})
    assert not missing.can_replay(router, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("has_history,reject_twice", [(True, False), (True, True), (False, False)])
async def test_old_response_id_retries_on_the_same_card_only_once(pool, has_history, reject_twice):
    import httpx

    from litellm.exceptions import BadRequestError
    from litellm.proxy._types import ProxyException

    router, (first, _) = pool
    attempts = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        attempts.append((card, kwargs.get("previous_response_id"), kwargs["input"]))
        if kwargs.get("previous_response_id") or reject_twice and len(attempts) > 1:
            raise BadRequestError(
                message="Previous response unavailable", model="shared", llm_provider="openai",
                response=httpx.Response(
                    400, json={"error": {"code": "previous_response_not_found"}},
                    request=httpx.Request("POST", "http://local/v1/responses"),
                ),
            )
        return response(first, "Original result")

    initial = (
        await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input="Remember A")
        if has_history else response(first)
    )
    attempts.clear()
    kwargs = dict(original_function=provider, model="shared", input="Repeat it", previous_response_id=initial.id)
    if not has_history or reject_twice:
        with pytest.raises(BadRequestError if has_history else ProxyException) as rejected:
            await router._aresponses_with_streaming_fallbacks(**kwargs)
        if not has_history:
            assert rejected.value.to_dict()["code"] == "previous_response_not_found"
    else:
        result = await router._aresponses_with_streaming_fallbacks(**kwargs)
        assert result.status == "completed"
    assert [card for card, _, _ in attempts] == [str(first)] * (2 if has_history else 1)
    if has_history:
        assert attempts[-1][1:] == (None, [
            {"role": "user", "content": "Remember A"},
            {"type": "message", "role": "assistant", "content": "Original result"},
            {"role": "user", "content": "Repeat it"},
        ])


@pytest.mark.asyncio
@pytest.mark.parametrize("search_declared", [False, True])
async def test_completed_search_history_crosses_codex_cards_without_reexecuting_search(degraded, search_declared):
    router, (first, second) = degraded
    snapshots.replace({
        str(card): RoutingSnapshot(quota_switch_project=True).model_copy(update={"web_search_history": True})
        for card in (first, second)
    })
    item = {
        "type": "web_search_call", "id": "ws_prior", "status": "completed",
        "action": {"type": "search", "query": "prior query", "sources": [{"type": "url", "url": "https://example.com"}]},
    }
    history = [
        {"role": "user", "content": "Find a source"},
        item,
        {"role": "assistant", "content": "I found https://example.com"},
        {"role": "user", "content": "What was the source?"},
    ]
    unchanged = copy.deepcopy(history)
    tools = [{"type": "web_search", "external_web_access": True}] if search_declared else []
    attempts = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        attempts.append(card)
        if card == str(first):
            raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
        assert kwargs["input"] == unchanged
        assert kwargs["tools"] == (tools if search_declared else [{"type": "web_search", "external_web_access": False}])
        assert kwargs.get("tool_choice") == ("auto" if search_declared else "none")
        assert kwargs["store"] is False
        return response(second, "https://example.com")

    result = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input=history, tools=tools, tool_choice="auto", store=False,
    )
    assert result.status == "completed"
    assert attempts == [str(first), str(second)]
    assert history == unchanged


@pytest.mark.asyncio
@pytest.mark.parametrize("completed,backup_supports_search", [(False, True), (True, False)])
async def test_does_not_send_incomplete_or_unrecognized_search_history_to_backup(
    degraded, monkeypatch, completed, backup_supports_search,
):
    monkeypatch.setenv("ACCOUNT_POOL_CONVERSATION_DEGRADE_UNKNOWN_ITEMS", "false")
    router, (first, second) = degraded
    snapshots.replace({
        str(first): RoutingSnapshot(quota_switch_project=True, web_search_history=True),
        str(second): RoutingSnapshot(quota_switch_project=True, web_search_history=backup_supports_search),
    })
    seen = []

    async def provider(**kwargs):
        seen.append(chosen(kwargs))
        raise RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")

    with pytest.raises(ConversationUnavailableError if not completed else RateLimitError):
        await router._aresponses_with_streaming_fallbacks(
            original_function=provider, model="shared", store=False,
            input=[
                {"role": "user", "content": "Find something"},
                {"type": "web_search_call", "id": "ws_record", "status": "completed" if completed else "searching",
                 "action": {"type": "search", "query": "query"}},
                {"role": "user", "content": "Continue"},
            ],
        )
    assert seen == [str(first)]


@pytest.mark.asyncio
@pytest.mark.parametrize("item,expected_marker,forbidden", [
    (
        {"type": "web_search_call", "id": "custom_ws", "status": "searching", "extra_meta": "v1",
         "action": {"type": "search", "query": "weather"}},
        "Prior web search record [incomplete]",
        (),
    ),
    (
        {"type": "mcp_call", "id": "mc_1", "status": "completed", "server_label": "docs",
         "name": "lookup", "output": "ok", "approval_response_id": "apr_secret", "container_id": "ctr_secret"},
        "Prior historical tool record",
        ("apr_secret", "ctr_secret"),
    ),
    (
        {"type": "mcp_approval_request", "id": "mr_1", "server_label": "ops", "name": "deploy",
         "encrypted_content": "enc_secret"},
        "incomplete/detached from original account",
        ("enc_secret",),
    ),
    (
        {"type": "file_search_call", "id": "fs_1", "status": "completed", "queries": ["roadmap"]},
        "Prior historical tool record",
        (),
    ),
    (
        {"type": "code_interpreter_call", "id": "ci_1", "status": "completed", "container_id": "ctr_1",
         "code": "print(1)"},
        "Prior historical tool record",
        ("ctr_1",),
    ),
    (
        {"type": "computer_call", "id": "cc_1", "status": "in_progress", "action": {"type": "click"}},
        "incomplete/detached from original account",
        (),
    ),
    (
        {"type": "local_shell_call", "id": "ls_1", "status": "completed", "action": {"command": ["echo", "hi"]}},
        "Prior historical tool record",
        (),
    ),
    (
        {"role": "user", "content": [
            {"type": "input_text", "text": "See file"},
            {"type": "input_file", "file_id": "file-orig-secret", "filename": "report.pdf"},
            {"type": "custom_widget", "text": "widget readable text", "signature": "sig_secret"},
        ]},
        "file_id omitted during cross-account switch",
        ("file-orig-secret", "sig_secret"),
    ),
    (
        {"type": "image_generation_call", "id": "ig_1", "status": "in_progress",
         "revised_prompt": "a cat", "result": "base64-not-valid", "encrypted_content": "enc_img"},
        "Prior image-generation record",
        ("base64-not-valid", "enc_img"),
    ),
    (
        {"type": "future_client_widget", "id": "fw_1", "payload": "x" * 12000,
         "encrypted_content": "enc_future", "thought_signature": "ts_future"},
        "...[truncated]",
        ("enc_future", "ts_future"),
    ),
])
async def test_degrade_unknown_items_allows_safe_cross_account_preempt(
    degraded, monkeypatch, item, expected_marker, forbidden,
):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation, verbose_proxy_logger

    router, (first, second) = degraded
    snapshots.replace({
        str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
        str(second): RoutingSnapshot(quota_switch_project=True),
    })
    infos = []
    monkeypatch.setattr(verbose_proxy_logger, "info", lambda fmt, *args: infos.append(fmt % args))
    marker = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("opaque", str(first))
    payload = {
        "model": "shared",
        "input": [{"role": "user", "content": "Start"}, {"type": "reasoning", "encrypted_content": marker}, item],
        "store": False,
    }
    conversation = await Conversation.start(router, payload)
    rebuilt = conversation.preempt(router, payload)
    assert rebuilt is not None
    serialized = str(rebuilt["input"])
    assert expected_marker in serialized
    assert all(secret not in serialized for secret in forbidden)
    assert "future_client_widget" not in " ".join(infos)
    assert any("degraded unsupported items" in line for line in infos)


@pytest.mark.asyncio
async def test_degrade_unknown_content_inside_tool_output_preserves_pairing(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    snapshots.replace({
        str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
        str(second): RoutingSnapshot(quota_switch_project=True),
    })
    marker = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("opaque", str(first))
    payload = {
        "model": "shared",
        "input": [
            {"role": "user", "content": "Read attachment"},
            {"type": "reasoning", "encrypted_content": marker},
            {"type": "function_call", "call_id": "call_1", "name": "read_doc", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_1", "output": [
                {"type": "input_file", "file_id": "file-tool-secret", "filename": "spec.pdf"},
                {"type": "unknown_output_block", "text": "summary line"},
            ]},
        ],
        "tools": [{"type": "function", "name": "read_doc"}],
        "store": False,
    }
    conversation = await Conversation.start(router, payload)
    rebuilt = conversation.preempt(router, payload)
    assert rebuilt is not None
    serialized = str(rebuilt["input"])
    assert "file-tool-secret" not in serialized
    assert "summary line" in serialized
    assert "call_1" in serialized


@pytest.mark.asyncio
async def test_degrade_never_bypasses_compaction_item_reference_or_card_key(degraded):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    snapshots.replace({
        str(first): RoutingSnapshot(quota_switch_project=True, quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
        str(second): RoutingSnapshot(quota_switch_project=True),
    })
    marker = ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("opaque", str(first))
    for bad in (
        {"type": "compaction", "encrypted_content": marker},
        {"type": "item_reference", "id": "msg_missing"},
    ):
        payload = {"model": "shared", "input": [{"role": "user", "content": "Hi"}, {"type": "reasoning", "encrypted_content": marker}, bad]}
        conversation = await Conversation.start(router, payload)
        with pytest.raises(ConversationUnavailableError) as failure:
            conversation.preempt(router, payload)
        assert str(failure.value.code) == "422"
        assert failure.value.headers.get("x-account-pool-retryable") == "false"


@pytest.mark.asyncio
@pytest.mark.parametrize("relaxed", [False, True])
@pytest.mark.parametrize("limit", [2, 3, 10])
async def test_old_id_then_quota_switches_and_preserves_next_turn(pool, monkeypatch, relaxed, limit):
    import httpx

    from litellm.exceptions import BadRequestError, ServiceUnavailableError

    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "1" if relaxed else "0")
    router, (first, second) = pool
    seed = response(first, "Remembered A")
    completed = response(second, "Recovered B")
    attempts = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        attempts.append((card, kwargs.get("previous_response_id"), copy.deepcopy(kwargs["input"])))
        if kwargs["input"] == "Remember A":
            return seed
        if kwargs.get("previous_response_id") == seed.id:
            raise BadRequestError(
                message="Previous response unavailable", model="shared", llm_provider="openai",
                response=httpx.Response(400, json={"error": {"code": "previous_response_not_found"}},
                                        request=httpx.Request("POST", "http://local/v1/responses")),
            )
        if card == str(first):
            raise ServiceUnavailableError(
                message="quota exhausted", model="shared", llm_provider="openai",
                response=httpx.Response(503, headers={"x-account-pool-failure": "quota_exhausted"},
                                        request=httpx.Request("POST", "http://local/v1/responses")),
            )
        return completed

    await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Remember A",
    )
    attempts.clear()
    token = pool_identity.set(pool_identity.get().model_copy(update={"attempt_limit": limit}))
    try:
        result = await router._aresponses_with_streaming_fallbacks(
            original_function=provider, model="shared", input="Repeat A", previous_response_id=seed.id,
        )
    except ServiceUnavailableError:
        if limit != 2:
            raise
        assert [card for card, _, _ in attempts] == [str(first), str(first)]
        return
    finally:
        pool_identity.reset(token)
    assert limit != 2, "recovery exceeded the original attempt budget"
    assert result.id == completed.id
    assert [card for card, _, _ in attempts] == [str(first), str(first), str(second)]
    expected = [
        {"role": "user", "content": "Remember A"},
        {"type": "message", "role": "assistant", "content": "Remembered A"},
        {"role": "user", "content": "Repeat A"},
    ]
    assert attempts[-1][1:] == (None, expected)
    await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Next", previous_response_id=result.id,
    )
    assert attempts[-1][:2] == (str(second), completed.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("relaxed", [False, True])
@pytest.mark.parametrize("case", ["disabled", "max_zero", "excluded", "invalid", "no_candidate"])
async def test_old_id_recovery_keeps_original_failover_boundaries(pool, monkeypatch, relaxed, case):
    import httpx

    from litellm.exceptions import BadRequestError, ServiceUnavailableError

    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "1" if relaxed else "0")
    router, (first, second) = pool
    seed = response(first)
    attempts = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        if kwargs["input"] == "Remember":
            return seed
        attempts.append(card)
        if kwargs.get("previous_response_id"):
            raise BadRequestError(message="old id", model="shared", llm_provider="openai",
                response=httpx.Response(400, json={"error": {"code": "previous_response_not_found"}},
                                        request=httpx.Request("POST", "http://local")))
        if case == "invalid":
            raise BadRequestError(message="invalid input", model="shared", llm_provider="openai")
        raise ServiceUnavailableError(message="quota exhausted", model="shared", llm_provider="openai",
            response=httpx.Response(503, headers={"x-account-pool-failure": "quota_exhausted"},
                                    request=httpx.Request("POST", "http://local")))

    await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input="Remember")
    options = ({"disable_fallbacks": True} if case == "disabled" else {"max_fallbacks": 0}
               if case == "max_zero" else {"_excluded_deployment_ids": [str(second)]} if case == "excluded" else {})
    with pytest.raises(BadRequestError if case == "invalid" else ServiceUnavailableError):
        await router._aresponses_with_streaming_fallbacks(
            original_function=provider, model="shared", input="Next", previous_response_id=seed.id, **options,
        )
    assert attempts == [str(first), str(first)] + ([str(second)] if case == "no_candidate" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("relaxed", [False, True])
@pytest.mark.parametrize("event_type", ["text", "reasoning", "tool"])
async def test_old_id_rebuilt_stream_never_replays_after_output(pool, monkeypatch, relaxed, event_type):
    import httpx

    from litellm.exceptions import BadRequestError, ServiceUnavailableError
    from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator
    from litellm.types.llms.openai import (
        FunctionCallArgumentsDeltaEvent,
        OutputTextDeltaEvent,
        ReasoningSummaryTextDeltaEvent,
    )

    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "1" if relaxed else "0")
    router, (first, second) = pool
    seed = response(first)
    attempts = []
    events = {
        "text": OutputTextDeltaEvent(type="response.output_text.delta", delta="partial", item_id="msg",
                                     output_index=0, content_index=0),
        "reasoning": ReasoningSummaryTextDeltaEvent(type="response.reasoning_summary_text.delta", delta="partial",
                                                    item_id="reason", output_index=0, summary_index=0),
        "tool": FunctionCallArgumentsDeltaEvent(type="response.function_call_arguments.delta", delta="partial",
                                                 item_id="call", output_index=0),
    }

    class Stream(BaseResponsesAPIStreamingIterator):
        def __init__(self):
            self.emitted = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.emitted:
                self.emitted = True
                return events[event_type]
            raise ServiceUnavailableError(message="quota exhausted", model="shared", llm_provider="openai",
                response=httpx.Response(503, headers={"x-account-pool-failure": "quota_exhausted"},
                                        request=httpx.Request("POST", "http://local")))

    async def provider(**kwargs):
        if kwargs["input"] == "Remember":
            return seed
        attempts.append(chosen(kwargs))
        if kwargs.get("previous_response_id"):
            raise BadRequestError(message="old id", model="shared", llm_provider="openai",
                response=httpx.Response(400, json={"error": {"code": "previous_response_not_found"}},
                                        request=httpx.Request("POST", "http://local")))
        return Stream()

    await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input="Remember")
    stream = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Next", previous_response_id=seed.id, stream=True,
    )
    assert (await anext(stream)).delta == "partial"
    with pytest.raises(ServiceUnavailableError):
        await anext(stream)
    assert attempts == [str(first), str(first)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["strict-quota", "strict-old-id", "degraded-quota", "degraded-old-id", "preempt"])
@pytest.mark.parametrize("limit,router_limit,allowed", [(None, 5, 5), (1, 5, 1), (5, 5, 5), (9, 9, 5), (None, 1, 1)])
@pytest.mark.parametrize("success_at", [5, 6])
async def test_conversation_switch_limit_is_five(monkeypatch, mode, limit, router_limit, allowed, success_at):
    import httpx

    from litellm.exceptions import BadRequestError, ServiceUnavailableError

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-five-switches-" * 3)
    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "0" if mode.startswith("strict") else "1")
    cards = tuple(str(uuid4()) for _ in range(7))
    router = Router(
        model_list=[{
            "model_name": "shared",
            "model_info": {"id": card, "account_pool_environment_id": card},
            "litellm_params": {"model": "openai/test-model", "api_key": "test", "order": index},
        } for index, card in enumerate(cards)], num_retries=0, max_fallbacks=router_limit,
        optional_pre_call_checks=["encrypted_content_affinity", "responses_api_deployment_check"],
    )
    before = snapshots.values
    snapshots.replace({card: RoutingSnapshot(quota_switch_project=True) for card in cards})
    token = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    attempts = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        if kwargs["input"] == "Remember":
            return response(card)
        attempts.append(cards.index(card))
        if mode.endswith("old-id") and kwargs.get("previous_response_id"):
            raise BadRequestError(message="old id", model="shared", llm_provider="openai",
                response=httpx.Response(400, json={"error": {"code": "previous_response_not_found"}},
                                        request=httpx.Request("POST", "http://local/v1/responses")))
        if card != cards[success_at]:
            raise ServiceUnavailableError(message="quota exhausted", model="shared", llm_provider="openai",
                response=httpx.Response(503, headers={"x-account-pool-failure": "quota_exhausted"},
                                        request=httpx.Request("POST", "http://local/v1/responses")))
        return response(card)

    try:
        seed = await router._aresponses_with_streaming_fallbacks(
            original_function=provider, model="shared", input="Remember",
        )
        if mode == "preempt":
            snapshots.replace({
                card: RoutingSnapshot(quota_switch_project=True,
                                      quota=RoutingQuota(remaining_percent=0) if index == 0 else RoutingQuota())
                for index, card in enumerate(cards)
            })
        options = {"max_fallbacks": limit} if limit is not None else {}
        if success_at > allowed:
            with pytest.raises(ServiceUnavailableError):
                await router._aresponses_with_streaming_fallbacks(
                    original_function=provider, model="shared", input="Continue", previous_response_id=seed.id, **options,
                )
        else:
            result = await router._aresponses_with_streaming_fallbacks(
                original_function=provider, model="shared", input="Continue", previous_response_id=seed.id, **options,
            )
            assert result.status == "completed"
            assert ResponsesAPIRequestUtils.get_model_id_from_response_id(result.id) == cards[success_at]
        assert attempts == ([0] if mode.endswith("old-id") else []) + list(
            range(1 if mode == "preempt" else 0, min(success_at, allowed) + 1)
        )
    finally:
        pool_identity.reset(token)
        snapshots.replace(before)
        router.discard()


@pytest.mark.asyncio
async def test_card_bound_key_preserves_upstream_error_instead_of_503_when_history_missing(pool):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, _second) = pool
    payload = {"model": "shared", "input": "Continue", "previous_response_id": response(first).id}
    token = pool_identity.set(PoolIdentity(key_hash="bound-key", request_id=uuid4(), card_id=first))
    try:
        conversation = await Conversation.start(router, payload)
        assert conversation is not None
        upstream_error = RateLimitError(message="quota_exhausted", model="shared", llm_provider="openai")
        upstream_error.failed_deployment_id = str(first)

        async def invoke(_rebuilt):
            raise AssertionError("card-bound key must not migrate to another card")

        with pytest.raises(RateLimitError) as caught:
            await conversation.recover(router, payload, upstream_error, invoke)
        assert caught.value is upstream_error
    finally:
        pool_identity.reset(token)


@pytest.mark.asyncio
async def test_single_card_pool_preserves_upstream_error_instead_of_503_when_history_missing(monkeypatch):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "s" * 32)
    only_card = uuid4()
    router = Router(
        model_list=[
            {
                "model_name": "solo",
                "litellm_params": {"model": "openai/gpt-5", "api_base": "http://solo.local/v1", "api_key": "k"},
                "model_info": {"id": str(only_card), "account_pool_environment_id": str(only_card)},
            }
        ]
    )
    before = snapshots.values
    snapshots.replace({str(only_card): RoutingSnapshot()})
    token = pool_identity.set(PoolIdentity(key_hash="pool-key", request_id=uuid4()))
    try:
        payload = {"model": "solo", "input": "Continue", "previous_response_id": response(only_card).id}
        conversation = await Conversation.start(router, payload)
        assert conversation is not None
        upstream_error = RateLimitError(message="quota_exhausted", model="solo", llm_provider="openai")
        upstream_error.failed_deployment_id = str(only_card)

        async def invoke(_rebuilt):
            raise AssertionError("single-card pool has no backup deployment")

        with pytest.raises(RateLimitError) as caught:
            await conversation.recover(router, payload, upstream_error, invoke)
        assert caught.value is upstream_error
    finally:
        pool_identity.reset(token)
        snapshots.replace(before)
        router.discard()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_backup", [False, True])
async def test_preempt_skips_when_ordinary_key_has_single_cooled_card_and_no_history(monkeypatch, blocked_backup):
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "s" * 32)
    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "1")
    only_card = uuid4()
    router = Router(
        model_list=[
            {
                "model_name": "solo",
                "litellm_params": {"model": "openai/gpt-5", "api_base": "http://solo.local/v1", "api_key": "k"},
                "model_info": {"id": str(only_card), "account_pool_environment_id": str(only_card)},
            }
        ] + ([{
            "model_name": "solo",
            "litellm_params": {"model": "openai/gpt-5", "api_base": "http://unused.test/v1", "api_key": "fixture"},
            "model_info": {"id": str(uuid4()), "account_pool_environment_id": str(uuid4()), "blocked": True},
        }] if blocked_backup else [])
    )
    before = snapshots.values
    snapshots.replace(
        {
            str(only_card): RoutingSnapshot(
                quota_switch_project=True,
                quota=RoutingQuota(remaining_percent=0, observed_at=now_utc()),
            )
        }
    )
    token = pool_identity.set(PoolIdentity(key_hash="pool-key", request_id=uuid4()))
    try:
        payload = {"model": "solo", "input": "Continue", "previous_response_id": response(only_card).id}
        conversation = await Conversation.start(router, payload)
        assert conversation is not None
        assert conversation.preempt(router, payload) is None
    finally:
        pool_identity.reset(token)
        snapshots.replace(before)
        router.discard()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,failure_header,rebuild_header,expected_calls",
    [
        (403, "account_unavailable", None, 2),
        (404, "model_unavailable", None, 2),
        (502, "upstream_unavailable", "retry-exhausted", 2),
        (400, "request_rejected", None, 1),
    ],
)
async def test_relaxed_recovery_switches_on_account_model_unavailable_and_exhausted_upstream(
    degraded, status, failure_header, rebuild_header, expected_calls
):
    import httpx

    from litellm.exceptions import APIError

    router, (first, second) = degraded
    attempts = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        attempts.append(card)
        if card == str(first):
            headers = {"x-account-pool-failure": failure_header}
            if rebuild_header:
                headers["x-account-pool-rebuild"] = rebuild_header
            err = APIError(
                status_code=status,
                message="failed",
                llm_provider="openai",
                model="shared",
            )
            err.response = httpx.Response(status, headers=headers, request=httpx.Request("POST", "http://local"))
            err.failed_deployment_id = str(first)
            raise err
        return response(card, "recovered")

    if expected_calls == 2:
        result = await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input="hi")
        assert result.output[0]["content"] == "recovered"
        assert attempts == [str(first), str(second)]
    else:
        with pytest.raises(APIError):
            await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input="hi")
        assert attempts == [str(first)]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["quota_exhausted", "upstream_unavailable", "account_unavailable", "model_unavailable"])
@pytest.mark.parametrize("fallback,quota_switch", [(False, False), (True, False), (False, True)])
async def test_relaxed_recovery_respects_failed_card_switch_policy(degraded, failure, fallback, quota_switch):
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    snapshots.replace({
        str(first): RoutingSnapshot(fallback_enabled=fallback, quota_switch_project=quota_switch),
        str(second): RoutingSnapshot(),
    })
    payload = {"model": "shared", "input": "Hello"}
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    error = ServiceUnavailableError(
        message="failed", model="shared", llm_provider="openai",
        response=httpx.Response(503, headers={
            "x-account-pool-failure": failure,
            "x-account-pool-rebuild": "retry-exhausted",
        }, request=httpx.Request("POST", "http://local/v1/responses")),
    )
    error.failed_deployment_id = str(first)
    rebuilt = conversation.rebuild(router, payload, error)
    allowed = quota_switch if failure == "quota_exhausted" else fallback
    assert (rebuilt is not None) is allowed
    if rebuilt is not None:
        assert rebuilt["_excluded_deployment_ids"] == (str(first),)


@pytest.mark.asyncio
@pytest.mark.parametrize("quota_switch", [False, True])
@pytest.mark.parametrize("failure", ["account_unavailable", "model_unavailable"])
async def test_relaxed_preflight_migration_keeps_quota_switch_exception(degraded, quota_switch, failure):
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    snapshots.replace({
        str(first): RoutingSnapshot(fallback_enabled=False, quota_switch_project=quota_switch),
        str(second): RoutingSnapshot(),
    })
    payload = {"model": "shared", "input": "Hello"}
    conversation = await Conversation.start(router, payload)
    error = ServiceUnavailableError(
        message="busy", model="shared", llm_provider="openai",
        response=httpx.Response(503, headers={
            "x-account-pool-failure": failure, "x-account-pool-preflight": "rejected",
        }, request=httpx.Request("POST", "http://local/v1/responses")),
    )
    error.failed_deployment_id = str(first)
    assert conversation is not None
    assert (conversation.rebuild(router, payload, error) is not None) is (
        quota_switch and failure == "account_unavailable"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["quota_exhausted", "model_cooldown", "disabled"])
@pytest.mark.parametrize("fallback,quota_switch", [(False, False), (True, False), (False, True)])
async def test_preempt_respects_original_card_switch_policy(degraded, reason, fallback, quota_switch):
    from datetime import datetime, timedelta, timezone

    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation

    router, (first, second) = degraded
    async def provider(**kwargs):
        return response(first)
    seed = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Remember",
    )
    snapshot = RoutingSnapshot(
        fallback_enabled=fallback, quota_switch_project=quota_switch,
        quota=RoutingQuota(remaining_percent=0) if reason == "quota_exhausted" else RoutingQuota(),
        model_cooldowns={"shared": datetime.now(timezone.utc) + timedelta(seconds=60)}
        if reason == "model_cooldown" else {},
    )
    snapshots.replace({str(first): snapshot, str(second): RoutingSnapshot()})
    payload = {"model": "shared", "input": "Continue", "previous_response_id": seed.id}
    if reason == "disabled":
        router.model_list[0]["model_info"]["blocked"] = True
    conversation = await Conversation.start(router, payload)
    assert conversation is not None
    allowed = quota_switch if reason == "quota_exhausted" else fallback
    assert (conversation.preempt(router, payload) is not None) is allowed


@pytest.mark.asyncio
async def test_multicard_unavailable_writes_immediate_local_cooldown_and_diverts_next_turn(monkeypatch):
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_native_routing import (
        cooldown_failed_deployment,
        now_utc,
        unavailable_reason,
    )

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-conversation-secret-" * 2)
    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "1")
    cards = (uuid4(), uuid4())
    router = Router(
        model_list=[
            {
                "model_name": "shared",
                "model_info": {"id": str(card), "account_pool_environment_id": str(card)},
                "litellm_params": {"model": "openai/test-model", "api_key": "test", "order": index},
            }
            for index, card in enumerate(cards)
        ],
        num_retries=0,
        max_fallbacks=2,
    )
    before = snapshots.values
    snapshots.replace({str(card): RoutingSnapshot() for card in cards})
    try:
        err = ServiceUnavailableError(
            message="upstream failed",
            model="shared",
            llm_provider="openai",
            response=httpx.Response(
                502,
                headers={"x-account-pool-failure": "upstream_unavailable", "x-account-pool-rebuild": "retry-exhausted"},
                request=httpx.Request("POST", "http://local"),
            ),
        )
        err.failed_deployment_id = str(cards[0])
        assert cooldown_failed_deployment(err, router.get_model_list(model_name="shared"), "shared") is True
        assert unavailable_reason(snapshots.values[str(cards[0])], "shared", now_utc()) == "model_cooldown"
        assert unavailable_reason(snapshots.values[str(cards[1])], "shared", now_utc()) is None
    finally:
        snapshots.replace(before)
        router.discard()


@pytest.mark.asyncio
async def test_gateway_compaction_shadow_history_migrates_and_foreign_ciphertext_stays_rejected(degraded):
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation, compaction_history

    router, (first, second) = degraded
    compaction_history.remember("caller", "enc_gw_compact_1", ({"role": "user", "content": "remember my secret 42"},))
    attempts = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        attempts.append((card, kwargs.get("input")))
        if card == str(first):
            raise ServiceUnavailableError(
                message="quota",
                model="shared",
                llm_provider="openai",
                response=httpx.Response(503, headers={"x-account-pool-failure": "quota_exhausted"}, request=httpx.Request("POST", "http://local")),
            )
        return response(card, "expanded ok")

    migrated = await router._aresponses_with_streaming_fallbacks(
        original_function=provider,
        model="shared",
        input=[{"type": "compaction", "encrypted_content": "enc_gw_compact_1"}, {"role": "user", "content": "next"}],
    )
    assert migrated.output[0]["content"] == "expanded ok"
    assert attempts[1][0] == str(second)
    assert attempts[1][1] == [
        {"role": "user", "content": "remember my secret 42"},
        {"role": "user", "content": "next"},
    ]

    foreign_conv = await Conversation.start(
        router,
        {"model": "shared", "input": [{"type": "compaction", "encrypted_content": "enc_foreign_unknown"}, {"role": "user", "content": "next"}]},
    )
    assert foreign_conv is not None
    assert foreign_conv.history is None


@pytest.mark.asyncio
async def test_migration_keeps_previous_history_when_encrypted_entry_does_not_fit(monkeypatch):
    import time

    from litellm.caching.dual_cache import DualCache
    from litellm.proxy.management_endpoints.account_pool_conversation import ConversationRecord, ConversationStore

    monkeypatch.setenv("ACCOUNT_POOL_CONVERSATION_MAX_BYTES", "1048576")
    store = ConversationStore(DualCache(), "routing-size-unit-test-secret-" * 2)
    identity = PoolIdentity(key_hash="caller", request_id=uuid4())
    first = ConversationRecord(
        input=({"role": "user", "content": "First"},), deployment_id="A", expires_at=time.time() + 3600
    )
    assert await store.save(identity, "shared", "R1", first)
    large = ConversationRecord(
        input=(*first.input, {"role": "assistant", "content": "x" * 850_000}),
        deployment_id="B", expires_at=time.time() + 3600,
    )
    assert len(large.model_dump_json().encode()) < 1024 * 1024
    assert not await store.migrate(
        identity, "shared", previous_response_id="R1", previous_deployment_id="A", response_id="R2", record=large
    )
    assert await store.load(identity, "shared", "R1") == first
    assert await store.load(identity, "shared", "R2") is None


@pytest.mark.asyncio
async def test_migration_does_not_delete_previous_history_on_silent_shared_cache_failure(monkeypatch):
    import time
    from unittest.mock import AsyncMock

    from litellm.caching.dual_cache import DualCache
    from litellm.proxy.management_endpoints.account_pool_conversation import ConversationRecord, ConversationStore

    shared = DualCache()
    store = ConversationStore(DualCache(redis_cache=shared), "shared-cache-unit-test-secret-" * 2)
    identity = PoolIdentity(key_hash="caller", request_id=uuid4())
    first = ConversationRecord(
        input=({"role": "user", "content": "First"},), deployment_id="A", expires_at=time.time() + 3600
    )
    assert await store.save(identity, "shared", "R1", first)
    monkeypatch.setattr(shared, "async_set_cache", AsyncMock(return_value=None))
    assert not await store.migrate(
        identity, "shared", previous_response_id="R1", previous_deployment_id="A",
        response_id="R2", record=first.model_copy(update={"deployment_id": "B"}),
    )
    assert await store.load(identity, "shared", "R1") == first
    assert await shared.async_get_cache(store.key(identity, "shared", "R1")) is not None
    assert await shared.async_get_cache(store.key(identity, "shared", "R2")) is None


@pytest.mark.asyncio
async def test_conversation_cache_only_touches_forward_keys(monkeypatch):
    import time
    from unittest.mock import AsyncMock

    from litellm.caching.dual_cache import DualCache
    from litellm.proxy.management_endpoints.account_pool_conversation import ConversationRecord, ConversationStore

    cache = DualCache()
    store = ConversationStore(cache, "forward-only-unit-test-secret-" * 2)
    identity = PoolIdentity(key_hash="caller", request_id=uuid4())
    record = ConversationRecord(
        input=({"role": "user", "content": "First"},), deployment_id="A", expires_at=time.time() + 3600,
    )
    for method in ("async_set_cache", "async_get_cache", "async_delete_cache"):
        monkeypatch.setattr(cache, method, AsyncMock(wraps=getattr(cache, method)))
    assert await store.save(identity, "shared", "R1", record)
    assert await store.migrate(
        identity, "shared", previous_response_id="R1", previous_deployment_id="A",
        response_id="R2", record=record.model_copy(update={"deployment_id": "B"}),
    )
    keys = [store.key(identity, "shared", response_id) for response_id in ("R1", "R2")]
    assert [call.args[0] for call in cache.async_set_cache.await_args_list] == keys
    assert [call.args[0] for call in cache.async_get_cache.await_args_list] == keys
    cache.async_delete_cache.assert_awaited_once_with(keys[0])
    assert await store.load(identity, "shared", "R1") is None
    assert (await store.load(identity, "shared", "R2")).deployment_id == "B"


@pytest.mark.asyncio
async def test_response_history_is_scoped_and_moves_only_after_successful_save():
    import time

    from litellm.caching.dual_cache import DualCache
    from litellm.proxy.management_endpoints.account_pool_conversation import (
        _MAX_BYTES,
        ConversationRecord,
        ConversationStore,
    )

    cache = DualCache()
    store = ConversationStore(cache, "routing-table-unit-test-secret-" * 2)
    identity = PoolIdentity(key_hash="key-a", request_id=uuid4())
    other_key = identity.model_copy(update={"key_hash": "key-b"})
    record_a = ConversationRecord(
        input=({"role": "user", "content": "Budget 5000"},), deployment_id="card-a", expires_at=time.time() + 300
    )
    assert await store.save(identity, "model-a", "resp-a1", record_a) is True
    assert await store.load(other_key, "model-a", "resp-a1") is None
    assert await store.load(identity, "model-b", "resp-a1") is None

    oversize = record_a.model_copy(
        update={"deployment_id": "card-b", "input": ({"role": "user", "content": "x" * (_MAX_BYTES + 4096)},)}
    )
    assert (
        await store.migrate(
            identity,
            "model-a",
            previous_response_id="resp-a1",
            previous_deployment_id="card-a",
            response_id="resp-b-oversize",
            record=oversize,
        )
        is False
    )
    assert await store.load(identity, "model-a", "resp-a1") == record_a

    record_b = ConversationRecord(
        input=({"role": "user", "content": "Budget 5000"}, {"role": "user", "content": "Video editing"}),
        deployment_id="card-b",
        expires_at=time.time() + 300,
    )
    assert (
        await store.migrate(
            identity,
            "model-a",
            previous_response_id="resp-a1",
            previous_deployment_id="card-a",
            response_id="resp-b2",
            record=record_b,
        )
        is True
    )
    assert await store.load(identity, "model-a", "resp-a1") is None
    assert await store.load(identity, "model-a", "resp-b2") == record_b


@pytest.mark.asyncio
async def test_quota_migration_transfers_response_ownership_and_supports_multihop_tool_history(monkeypatch):
    from litellm.proxy.management_endpoints.account_pool_conversation import ConversationStore

    secret = "test-multihop-routing-secret-" * 2
    monkeypatch.setenv("FORCE_STATELESS_MODE", "false")
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", secret)
    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "1")
    cards = (uuid4(), uuid4(), uuid4())
    card_ids = tuple(str(card) for card in cards)
    router = Router(
        model_list=[
            {
                "model_name": "shared",
                "model_info": {"id": card_id, "account_pool_environment_id": card_id},
                "litellm_params": {"model": "openai/test-model", "api_key": "test", "order": index},
            }
            for index, card_id in enumerate(card_ids)
        ],
        num_retries=0,
        max_fallbacks=3,
        optional_pre_call_checks=["encrypted_content_affinity", "responses_api_deployment_check"],
    )
    before = snapshots.values
    snapshots.replace({card_id: RoutingSnapshot(quota_switch_project=True) for card_id in card_ids})
    identity = PoolIdentity(key_hash="caller", request_id=uuid4())
    token = pool_identity.set(identity)
    store = ConversationStore(router.cache, secret)
    exhausted = set()
    calls = []

    async def provider(**kwargs):
        card = chosen(kwargs)
        calls.append(
            (
                card,
                kwargs.get("previous_response_id"),
                copy.deepcopy(kwargs.get("input")),
                copy.deepcopy(kwargs.get("tools")),
                kwargs.get("instructions"),
            )
        )
        if card in exhausted:
            raise RateLimitError(message="insufficient_quota", model="shared", llm_provider="openai")
        if kwargs.get("input") == "Check disk usage":
            return response(
                card,
                output=[
                    {"type": "function_call", "call_id": "call_disk", "name": "check_disk", "arguments": "{}"},
                ],
            )
        return response(card, f"handled-by-{card_ids.index(card)}")

    try:
        tools = [{"type": "function", "name": "check_disk", "parameters": {"type": "object"}}]
        turn1 = await router._aresponses_with_streaming_fallbacks(
            original_function=provider,
            model="shared",
            input="Check disk usage",
            instructions="Be concise",
            tools=tools,
        )
        assert (await store.load(identity, "shared", turn1.id)).deployment_id == card_ids[0]

        exhausted.add(card_ids[0])
        turn2 = await router._aresponses_with_streaming_fallbacks(
            original_function=provider,
            model="shared",
            previous_response_id=turn1.id,
            input=[{"type": "function_call_output", "call_id": "call_disk", "output": "82% full"}],
        )
        assert ResponsesAPIRequestUtils.get_model_id_from_response_id(turn2.id) == card_ids[1]
        assert calls[-1][0] == card_ids[1]
        assert calls[-1][1] is None
        assert calls[-1][2] == [
            {"role": "user", "content": "Check disk usage"},
            {"type": "function_call", "call_id": "call_disk", "name": "check_disk", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_disk", "output": "82% full"},
        ]
        assert calls[-1][3] == tools
        assert calls[-1][4] == "Be concise"
        assert await store.load(identity, "shared", turn1.id) is None
        assert (await store.load(identity, "shared", turn2.id)).deployment_id == card_ids[1]

        turn3 = await router._aresponses_with_streaming_fallbacks(
            original_function=provider,
            model="shared",
            previous_response_id=turn2.id,
            input="Should I clean logs?",
        )
        assert calls[-1][:2] == (card_ids[1], turn2.id)
        assert (await store.load(identity, "shared", turn2.id)).deployment_id == card_ids[1]
        assert (await store.load(identity, "shared", turn3.id)).deployment_id == card_ids[1]

        exhausted.add(card_ids[1])
        turn4 = await router._aresponses_with_streaming_fallbacks(
            original_function=provider,
            model="shared",
            previous_response_id=turn3.id,
            input="Run cleanup plan",
        )
        assert ResponsesAPIRequestUtils.get_model_id_from_response_id(turn4.id) == card_ids[2]
        assert calls[-1][0] == card_ids[2]
        assert calls[-1][1] is None
        assert calls[-1][2][0] == {"role": "user", "content": "Check disk usage"}
        assert calls[-1][2][-1] == {"role": "user", "content": "Run cleanup plan"}
        assert (await store.load(identity, "shared", turn2.id)).deployment_id == card_ids[1]
        assert await store.load(identity, "shared", turn3.id) is None
        assert (await store.load(identity, "shared", turn4.id)).deployment_id == card_ids[2]
    finally:
        pool_identity.reset(token)
        snapshots.replace(before)
        router.discard()


@pytest.mark.asyncio
async def test_raw_response_id_routes_via_history_and_migrates_without_encoded_marker(pool):
    from litellm.proxy.management_endpoints.account_pool_conversation import ConversationStore

    router, (first, second) = pool
    identity = pool_identity.get()
    store = ConversationStore(router.cache, "test-conversation-secret-" * 2)
    exhausted = set()
    calls = []
    counter = 0

    def raw_response(raw_id, text):
        return ResponsesAPIResponse(
            id=raw_id,
            created_at=1,
            model="shared",
            status="completed",
            output=[{"type": "message", "role": "assistant", "content": text}],
        )

    async def provider(**kwargs):
        nonlocal counter
        assert "_conversation_origin_deployment_id" not in kwargs
        card = chosen(kwargs)
        calls.append((card, kwargs.get("previous_response_id"), copy.deepcopy(kwargs.get("input"))))
        if card in exhausted:
            raise RateLimitError(message="insufficient_quota", model="shared", llm_provider="openai")
        counter += 1
        return raw_response(f"resp_raw_{counter}", f"reply-{counter}")

    turn1 = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Budget 5000"
    )
    assert turn1.id == "resp_raw_1"
    assert (await store.load(identity, "shared", "resp_raw_1")).deployment_id == str(first)

    exhausted.add(str(first))
    turn2 = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="For video editing", previous_response_id="resp_raw_1"
    )
    assert turn2.id == "resp_raw_2"
    assert calls[-2][:2] == (str(first), "resp_raw_1")
    assert calls[-1] == (
        str(second),
        None,
        [
            {"role": "user", "content": "Budget 5000"},
            {"type": "message", "role": "assistant", "content": "reply-1"},
            {"role": "user", "content": "For video editing"},
        ],
    )
    assert await store.load(identity, "shared", "resp_raw_1") is None
    assert (await store.load(identity, "shared", "resp_raw_2")).deployment_id == str(second)

    # Even after card A recovers quota with higher priority, resp_raw_2 still routes to card B via its response record.
    exhausted.clear()
    snapshots.replace(
        {
            str(first): RoutingSnapshot(quota_switch_project=True),
            str(second): RoutingSnapshot(quota_switch_project=True),
        }
    )
    turn3 = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Which GPU?", previous_response_id="resp_raw_2"
    )
    assert turn3.id == "resp_raw_3"
    assert calls[-1] == (str(second), "resp_raw_2", "Which GPU?")


@pytest.mark.asyncio
async def test_failed_migration_keeps_original_response_owner(pool):
    from litellm.proxy.management_endpoints.account_pool_conversation import ConversationStore

    router, (first, second) = pool
    identity = pool_identity.get()
    store = ConversationStore(router.cache, "test-conversation-secret-" * 2)
    fail_all = False

    async def provider(**kwargs):
        if fail_all:
            raise RateLimitError(message="insufficient_quota", model="shared", llm_provider="openai")
        return response(chosen(kwargs), "Remembered")

    turn1 = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Remember me"
    )
    assert (await store.load(identity, "shared", turn1.id)).deployment_id == str(first)

    fail_all = True
    with pytest.raises(RateLimitError):
        await router._aresponses_with_streaming_fallbacks(
            original_function=provider, model="shared", input="Still there?", previous_response_id=turn1.id
        )
    assert (await store.load(identity, "shared", turn1.id)).deployment_id == str(first)


@pytest.mark.asyncio
async def test_stream_migration_transfers_raw_response_ownership(pool):
    from litellm.proxy.management_endpoints.account_pool_conversation import ConversationStore
    from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator
    from litellm.types.llms.openai import ResponseCompletedEvent

    router, (first, second) = pool
    identity = pool_identity.get()
    store = ConversationStore(router.cache, "test-conversation-secret-" * 2)
    exhausted = set()
    calls = []
    counter = 0

    class RawStream(BaseResponsesAPIStreamingIterator):
        def __init__(self, raw_id, text):
            self._hidden_params = {}
            completed = ResponsesAPIResponse(
                id=raw_id,
                created_at=1,
                model="shared",
                status="completed",
                output=[{"type": "message", "role": "assistant", "content": text}],
            )
            self.events = iter([ResponseCompletedEvent(type="response.completed", response=completed)])

        def __aiter__(self):
            return self

        async def __anext__(self):
            item = next(self.events, None)
            if item is None:
                raise StopAsyncIteration
            return item

    async def provider(**kwargs):
        nonlocal counter
        assert "_conversation_origin_deployment_id" not in kwargs
        card = chosen(kwargs)
        calls.append((card, kwargs.get("previous_response_id"), copy.deepcopy(kwargs.get("input"))))
        if card in exhausted:
            raise RateLimitError(message="insufficient_quota", model="shared", llm_provider="openai")
        counter += 1
        return RawStream(f"resp_stream_{counter}", f"stream-reply-{counter}")

    stream1 = await router._aresponses_with_streaming_fallbacks(
        original_function=provider, model="shared", input="Budget 5000", stream=True
    )
    events1 = [event async for event in stream1]
    assert events1[-1].response.id == "resp_stream_1"
    assert (await store.load(identity, "shared", "resp_stream_1")).deployment_id == str(first)

    exhausted.add(str(first))
    stream2 = await router._aresponses_with_streaming_fallbacks(
        original_function=provider,
        model="shared",
        input="For video editing",
        previous_response_id="resp_stream_1",
        stream=True,
    )
    events2 = [event async for event in stream2]
    assert events2[-1].response.id == "resp_stream_2"
    assert calls[-2][:2] == (str(first), "resp_stream_1")
    assert calls[-1] == (
        str(second),
        None,
        [
            {"role": "user", "content": "Budget 5000"},
            {"type": "message", "role": "assistant", "content": "stream-reply-1"},
            {"role": "user", "content": "For video editing"},
        ],
    )
    assert await store.load(identity, "shared", "resp_stream_1") is None
    assert (await store.load(identity, "shared", "resp_stream_2")).deployment_id == str(second)

    exhausted.clear()
    snapshots.replace(
        {
            str(first): RoutingSnapshot(quota_switch_project=True),
            str(second): RoutingSnapshot(quota_switch_project=True),
        }
    )
    stream3 = await router._aresponses_with_streaming_fallbacks(
        original_function=provider,
        model="shared",
        input="Which GPU?",
        previous_response_id="resp_stream_2",
        stream=True,
    )
    events3 = [event async for event in stream3]
    assert events3[-1].response.id == "resp_stream_3"
    assert calls[-1] == (str(second), "resp_stream_2", "Which GPU?")


@pytest.mark.asyncio
async def test_previous_response_missing_on_expired_origin_switches_immediately(pool, legacy_conversation_mode):
    from datetime import datetime, timedelta, timezone

    import httpx

    from litellm.exceptions import BadRequestError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    from litellm.proxy.management_endpoints.account_pool_native_routing import RoutingSnapshot, snapshots

    router, (first, second) = pool
    seed = response(first, "Remembered A")
    completed = response(second, "Recovered B")
    conv1 = await Conversation.start(router, {"model": "shared", "input": "Hello"})
    assert conv1 is not None
    await conv1.complete(seed, fallback_deployment_id=str(first))

    before = snapshots.values
    expired_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    snapshots.replace(
        {
            **before,
            str(first): RoutingSnapshot(
                fallback_enabled=True, quota_switch_project=True, subscription_active_until=expired_at
            ),
        }
    )
    try:
        payload = {"model": "shared", "input": "Continue", "previous_response_id": seed.id}
        conv2 = await Conversation.start(router, payload)
        assert conv2 is not None
        error = BadRequestError(
            message="previous_response_id is not available for this user",
            model="shared",
            llm_provider="openai",
            response=httpx.Response(
                400,
                json={"error": {"code": "previous_response_not_found"}},
                request=httpx.Request("POST", "http://local/v1/responses"),
            ),
        )
        error.failed_deployment_id = str(first)
        seen_excluded: list[tuple[str, ...]] = []

        async def invoke(value):
            seen_excluded.append(tuple(value.get("_excluded_deployment_ids", ())))
            return completed

        result = await conv2.recover(router, payload, error, invoke)
        assert result.id == completed.id
        assert len(seen_excluded) == 1
        assert str(first) in seen_excluded[0]
    finally:
        snapshots.replace(before)


@pytest.mark.asyncio
async def test_recover_recursive_call_preserves_target_payload_and_excluded_deployments(
    pool, legacy_conversation_mode, monkeypatch
) -> None:
    from datetime import datetime, timedelta, timezone

    import httpx

    from litellm.exceptions import BadRequestError, ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_conversation import Conversation
    from litellm.proxy.management_endpoints.account_pool_native_routing import RoutingSnapshot, snapshots

    monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "0")
    router, (first, second) = pool
    seed = response(first, "Remembered A")
    conv1 = await Conversation.start(router, {"model": "shared", "input": "Hello"})
    assert conv1 is not None
    await conv1.complete(seed, fallback_deployment_id=str(first))

    before = snapshots.values
    expired_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    snapshots.replace(
        {
            **before,
            str(first): RoutingSnapshot(
                fallback_enabled=True, quota_switch_project=True, subscription_active_until=expired_at
            ),
        }
    )
    try:
        payload = {"model": "shared", "input": "Continue", "previous_response_id": seed.id}
        conv2 = await Conversation.start(router, payload)
        assert conv2 is not None
        initial_err = BadRequestError(
            message="previous_response_id not found",
            model="shared",
            llm_provider="openai",
            response=httpx.Response(
                400,
                json={"error": {"code": "previous_response_not_found"}},
                request=httpx.Request("POST", "http://local/v1/responses"),
            ),
        )
        initial_err.failed_deployment_id = str(first)
        retry_err = ServiceUnavailableError(
            message="temporary error",
            model="shared",
            llm_provider="openai",
            response=httpx.Response(503, request=httpx.Request("POST", "http://local/v1/responses")),
        )
        retry_err.failed_deployment_id = str(second)
        seen: list[dict[str, object]] = []
        recursive_payloads: list[dict[str, object]] = []
        original_recover = conv2.recover

        async def tracked_recover(r, current_payload, err, inv, **kwargs):
            recursive_payloads.append(dict(current_payload))
            return await original_recover(r, current_payload, err, inv, **kwargs)

        async def invoke(value):
            seen.append(dict(value))
            raise retry_err

        monkeypatch.setattr(conv2, "recover", tracked_recover)
        with pytest.raises(ServiceUnavailableError):
            await conv2.recover(router, payload, initial_err, invoke, fallback_remaining=2)
        assert len(seen) == 1
        assert "previous_response_id" not in seen[0]
        assert str(first) in seen[0].get("_excluded_deployment_ids", ())
        assert len(recursive_payloads) >= 2
        assert "previous_response_id" not in recursive_payloads[1]
        assert str(first) in recursive_payloads[1].get("_excluded_deployment_ids", ())
    finally:
        snapshots.replace(before)
