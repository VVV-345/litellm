"""验证额度预筛选、套餐偏好和原生会话亲和性不扩大卡片范围。"""

from datetime import datetime, timedelta, timezone
from typing import Final, Literal
from uuid import UUID, uuid4

import pytest

from litellm import Router
from litellm.proxy.management_endpoints.account_pool_integration import PoolIdentity, pool_identity
from litellm.proxy.management_endpoints.account_pool_native_routing import (
    RoutingQuota,
    RoutingQuotaWindow,
    RoutingSnapshot,
    eligible_deployments,
    preferred_deployments,
    snapshots,
)
from litellm.types.router import AccountPoolRoutingConfig, RouterRateLimitError, RouterRateLimitErrorBasic


def deployment(card, order=0):
    return {
        "model_name": "shared",
        "model_info": {"id": str(card), "account_pool_environment_id": str(card)},
        "litellm_params": {"model": "openai/gpt-6-astra", "api_key": "test", "order": order},
    }


def _capacity_deployment(card: UUID, model_id: str, model_name: str = "shared", order: int = 0) -> dict[str, object]:
    return {
        "model_name": model_name,
        "model_info": {"id": model_id, "managed_by": "account_pool", "account_pool_environment_id": str(card)},
        "litellm_params": {
            "model": "openai/gpt-6.1-sol",
            "api_key": "test",
            "max_parallel_requests": 1,
            "order": order,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["native", "quota", "plan", "expiry", "ordered"])
async def test_account_pool_capacity_precedes_preference_and_recovers(selection: str) -> None:
    first, second = uuid4(), uuid4()
    other: Final = _capacity_deployment(first, "other", "other-model")
    router: Final = Router(
        model_list=[other, _capacity_deployment(first, "first"), _capacity_deployment(second, "second")],
        routing_strategy="least-busy",
        account_pool_routing={"selection": selection, "session_affinity": False, "preferred_account_ids": [str(first)]},
    )
    previous: Final = snapshots.values
    now: Final = datetime.now(timezone.utc)
    snapshots.replace(
        {
            str(first): RoutingSnapshot(
                plan_rank=500,
                quota=RoutingQuota(remaining_percent=90, observed_at=now),
                subscription_active_until=now + timedelta(days=1),
            ),
            str(second): RoutingSnapshot(
                plan_rank=100,
                quota=RoutingQuota(remaining_percent=10, observed_at=now),
                subscription_active_until=now + timedelta(days=2),
            ),
        }
    )
    router.cache.set_cache("shared_request_count", {"first": 0, "second": 1})
    semaphore: Final = router._get_client(other, {}, client_type="max_parallel_requests")
    try:
        async with semaphore:
            selected: Final = await router.async_get_available_deployment(model="shared", request_kwargs={})
            assert selected["model_info"]["id"] == "second"
            assert not router._get_client(selected, {}, client_type="max_parallel_requests").locked()
        recovered: Final = await router.async_get_available_deployment(model="shared", request_kwargs={})
        assert recovered["model_info"]["id"] == "first"
    finally:
        snapshots.replace(previous)
        router.discard()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary", ["all_full", "card_key", "session", "continuation", "order", "excluded", "credential_clone"]
)
async def test_account_pool_capacity_preserves_existing_candidate_boundaries(boundary: str) -> None:
    from contextlib import AsyncExitStack

    from litellm.responses.utils import ResponsesAPIRequestUtils
    from litellm.router_utils.pre_call_checks.deployment_affinity_check import DeploymentAffinityCheck

    first, second = uuid4(), uuid4()
    primary: Final = _capacity_deployment(first, "first")
    backup: Final = {
        **_capacity_deployment(second, "second", order=1 if boundary == "order" else 0),
        **({"model_info": {"id": "second", "original_model_id": "first"}} if boundary == "credential_clone" else {}),
    }
    router: Final = Router(
        model_list=[primary, backup], routing_strategy="least-busy", account_pool_routing={"session_affinity": True}
    )
    reset: Final = pool_identity.set(
        PoolIdentity(
            key_hash="caller",
            request_id=uuid4(),
            card_id=first if boundary == "card_key" else None,
            headers=(("x-session-id", "same"),) if boundary == "session" else (),
        )
    )
    router.cache.set_cache("shared_request_count", {"first": 0, "second": 1})
    cache_key: Final = DeploymentAffinityCheck.get_session_affinity_cache_key("shared", "same", "caller")
    await router.cache.async_set_cache(cache_key, {"model_id": "first"}, ttl=3600)
    kwargs: Final = (
        {"previous_response_id": ResponsesAPIRequestUtils._build_responses_api_response_id("openai", "first", "old")}
        if boundary == "continuation"
        else {"_excluded_deployment_ids": ["second"]}
        if boundary == "excluded"
        else {}
    )
    try:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(router._get_client(primary, {}, client_type="max_parallel_requests"))
            if boundary == "all_full":
                await stack.enter_async_context(router._get_client(backup, {}, client_type="max_parallel_requests"))
            selected: Final = await router.async_get_available_deployment(model="shared", request_kwargs=kwargs)
            assert selected["model_info"]["id"] == "first"
            assert router._get_client(selected, {}, client_type="max_parallel_requests").locked()
    finally:
        pool_identity.reset(reset)
        router.discard()


@pytest.mark.asyncio
async def test_account_pool_capacity_does_not_filter_ordinary_deployments() -> None:
    first, second = uuid4(), uuid4()
    primary: Final = _capacity_deployment(first, "first")
    ordinary: Final = {**_capacity_deployment(second, "second"), "model_info": {"id": "second"}}
    router: Final = Router(model_list=[primary, ordinary], routing_strategy="least-busy")
    router.cache.set_cache("shared_request_count", {"first": 0, "second": 1})
    try:
        async with (
            router._get_client(primary, {}, client_type="max_parallel_requests"),
            router._get_client(ordinary, {}, client_type="max_parallel_requests"),
        ):
            selected: Final = await router.async_get_available_deployment(model="shared", request_kwargs={})
            assert selected["model_info"]["id"] == "second"
    finally:
        router.discard()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,enabled,bound,expected",
    [
        ("upstream_unavailable", True, False, 2),
        ("model_unavailable", True, False, 2),
        ("rate_limit", True, False, 2),
        ("upstream_unavailable", False, False, 1),
        ("upstream_unavailable", True, True, 1),
        ("request_rejected", True, False, 1),
        (None, True, False, 1),
    ],
)
async def test_typed_gateway_failure_only_switches_within_authorized_scope(kind, enabled, bound, expected, monkeypatch):
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.types.llms.openai import ResponsesAPIResponse

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second, 1)], num_retries=0, max_fallbacks=2)
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4(), card_id=first if bound else None))
    snapshots.replace({str(card): RoutingSnapshot(fallback_enabled=enabled) for card in (first, second)})
    attempts = []

    async def provider(**kwargs):
        card = kwargs["litellm_metadata"]["model_info"]["id"]
        attempts.append(card)
        if card == str(first):
            raise ServiceUnavailableError(
                message="unavailable",
                model="shared",
                llm_provider="openai",
                response=httpx.Response(
                    503,
                    headers={"x-account-pool-failure": kind, "x-account-pool-rebuild": "retry-exhausted"}
                    if kind
                    else {},
                    request=httpx.Request("POST", "http://local/v1/responses"),
                ),
            )
        return ResponsesAPIResponse(id="resp_success", created_at=1, model="shared", status="completed", output=[])

    try:
        if expected == 1:
            with pytest.raises(ServiceUnavailableError):
                await router._aresponses_with_streaming_fallbacks(
                    original_function=provider, model="shared", input="hello"
                )
        else:
            result = await router._aresponses_with_streaming_fallbacks(
                original_function=provider, model="shared", input="hello"
            )
            assert result.status == "completed"
        assert attempts == [str(first), str(second)][:expected]
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()

@pytest.mark.asyncio
@pytest.mark.parametrize("preflight,expected_attempts", [(True, 2), (False, 2)])
async def test_preflight_quota_rejection_switches_cards_with_client_tools(
    preflight: bool, expected_attempts: int, monkeypatch
) -> None:
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.types.llms.openai import ResponsesAPIResponse

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second, 1)], num_retries=0, max_fallbacks=2)
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    snapshots.replace({str(card): RoutingSnapshot(fallback_enabled=True) for card in (first, second)})
    attempts = []

    async def provider(**kwargs):
        card = kwargs["litellm_metadata"]["model_info"]["id"]
        attempts.append(card)
        if card == str(first):
            raise ServiceUnavailableError(
                message="no bound account",
                model="shared",
                llm_provider="openai",
                response=httpx.Response(
                    503,
                    headers={
                        "x-account-pool-failure": "quota_exhausted",
                        **({"x-account-pool-preflight": "rejected"} if preflight else {}),
                    },
                    request=httpx.Request("POST", "http://local/v1/responses"),
                ),
            )
        return ResponsesAPIResponse(id="resp_success", created_at=1, model="shared", status="completed", output=[])

    try:
        if expected_attempts == 1:
            with pytest.raises(ServiceUnavailableError):
                await router._aresponses_with_streaming_fallbacks(
                    original_function=provider,
                    model="shared",
                    input="hello",
                    tools=[{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
                )
        else:
            result = await router._aresponses_with_streaming_fallbacks(
                original_function=provider,
                model="shared",
                input="hello",
                tools=[{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
            )
            assert result.status == "completed"
        assert attempts == [str(first), str(second)][:expected_attempts]
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()



def test_preflight_rejection_marks_the_failed_card_depleted_until_reconcile() -> None:
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_native_routing import (
        deplete_failed_deployment,
        eligible_deployments,
    )

    first, second = uuid4(), uuid4()
    previous = snapshots.values
    snapshots.replace({str(card): RoutingSnapshot() for card in (first, second)})
    deployments = [deployment(first), deployment(second, 1)]
    error = ServiceUnavailableError(
        message="no bound account",
        model="shared",
        llm_provider="openai",
        response=httpx.Response(503, request=httpx.Request("POST", "http://local/v1/responses")),
    )
    error.failed_deployment_id = str(first)
    try:
        kept = eligible_deployments(deployments, "shared", snapshots.values, datetime.now(timezone.utc))
        assert len(kept) == 2

        assert deplete_failed_deployment(error, deployments, "shared") is True

        remaining = eligible_deployments(deployments, "shared", snapshots.values, datetime.now(timezone.utc))
        assert [item["model_info"]["id"] for item in remaining] == [str(second)]
    finally:
        snapshots.replace(previous)


@pytest.mark.asyncio
async def test_preflight_quota_rejection_strips_reasoning_before_switching(monkeypatch) -> None:
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.types.llms.openai import ResponsesAPIResponse

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second, 1)], num_retries=0, max_fallbacks=2)
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    snapshots.replace({str(card): RoutingSnapshot(fallback_enabled=True) for card in (first, second)})
    attempts: list[object] = []

    async def provider(**kwargs):
        card = kwargs["litellm_metadata"]["model_info"]["id"]
        attempts.append(kwargs.get("input"))
        if card == str(first):
            raise ServiceUnavailableError(
                message="no bound account",
                model="shared",
                llm_provider="openai",
                response=httpx.Response(
                    503,
                    headers={"x-account-pool-failure": "quota_exhausted", "x-account-pool-preflight": "rejected"},
                    request=httpx.Request("POST", "http://local/v1/responses"),
                ),
            )
        return ResponsesAPIResponse(id="resp_success", created_at=1, model="shared", status="completed", output=[])

    try:
        result = await router._aresponses_with_streaming_fallbacks(
            original_function=provider,
            model="shared",
            input=[
                {"role": "user", "content": "first"},
                {"type": "reasoning", "summary": [], "encrypted_content": "foreign"},
                {"role": "assistant", "content": "answer"},
                {"role": "user", "content": "continue"},
            ],
            tools=[{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
        )
        assert result.status == "completed"
        assert len(attempts) == 2
        retried: Final = attempts[1]
        assert isinstance(retried, list)
        assert all(item.get("type") != "reasoning" for item in retried)
        assert any(item.get("role") == "user" for item in retried)
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()

@pytest.mark.asyncio
async def test_preflight_rejection_does_not_switch_missing_server_history(monkeypatch) -> None:
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_conversation import _PreviousResponseNotFound

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second, 1)], num_retries=0, max_fallbacks=2)
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    snapshots.replace({str(card): RoutingSnapshot(fallback_enabled=True) for card in (first, second)})
    attempts = []

    async def provider(**kwargs):
        card = kwargs["litellm_metadata"]["model_info"]["id"]
        attempts.append(card)
        error = ServiceUnavailableError(
            message="no bound account",
            model="shared",
            llm_provider="openai",
            response=httpx.Response(
                503,
                headers={"x-account-pool-failure": "quota_exhausted", "x-account-pool-preflight": "rejected"},
                request=httpx.Request("POST", "http://local/v1/responses"),
            ),
        )
        error.failed_deployment_id = card
        raise error

    try:
        with pytest.raises(_PreviousResponseNotFound):
            await router._aresponses_with_streaming_fallbacks(
                original_function=provider,
                model="shared",
                input="hello",
                previous_response_id="resp_old",
            )
        assert attempts == [str(first)]
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()

@pytest.mark.asyncio
async def test_availability_failure_does_not_enable_quota_only_preview_model(monkeypatch):
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.types.llms.openai import ResponsesAPIResponse

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    card, preview = uuid4(), uuid4()
    router = Router(
        model_list=[deployment(card), {**deployment(preview), "model_name": "preview"}],
        num_retries=0,
        max_fallbacks=2,
        fallbacks=[{"shared": ["preview"]}],
    )
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    snapshots.replace({str(card): RoutingSnapshot(fallback_enabled=True, quota_switch_preview_model=True)})
    attempts = []

    async def provider(**kwargs):
        attempts.append(kwargs["model"])
        if kwargs["litellm_metadata"]["model_info"]["id"] == str(preview):
            return ResponsesAPIResponse(id="resp_preview", created_at=1, model="preview", status="completed", output=[])
        raise ServiceUnavailableError(
            message="temporary capacity",
            model="shared",
            llm_provider="openai",
            response=httpx.Response(
                503,
                headers={"x-account-pool-failure": "upstream_unavailable", "x-account-pool-rebuild": "retry-exhausted"},
                request=httpx.Request("POST", "http://local/v1/responses"),
            ),
        )

    try:
        with pytest.raises(ServiceUnavailableError):
            await router._aresponses_with_streaming_fallbacks(original_function=provider, model="shared", input="hello")
        assert len(attempts) == 1
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()


def test_typed_transient_error_overrides_quota_words_in_legacy_message():
    import httpx

    from litellm.exceptions import RateLimitError
    from litellm.proxy.management_endpoints.account_pool_native_routing import exhausted_snapshot

    card = uuid4()
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    error = RateLimitError(
        message="echoed diagnostic: insufficient_quota",
        model="shared",
        llm_provider="openai",
        response=httpx.Response(
            429,
            headers={"x-account-pool-failure": "rate_limit"},
            request=httpx.Request("POST", "http://local/v1/responses"),
        ),
    )
    error.failed_deployment_id = str(card)
    try:
        assert exhausted_snapshot(error, [deployment(card)], "shared") is None
    finally:
        pool_identity.reset(reset)


def test_quota_alias_staleness_and_expiry_are_checked_without_network():
    now = datetime.now(timezone.utc)
    cards = [uuid4() for _ in range(5)]
    models = [deployment(card) for card in cards]
    values = {
        str(cards[0]): RoutingSnapshot(quota=RoutingQuota(remaining_percent=80, observed_at=now)),
        str(cards[1]): RoutingSnapshot(quota=RoutingQuota(remaining_percent=0, observed_at=now)),
        str(cards[2]): RoutingSnapshot(
            quota=RoutingQuota(remaining_percent=90, observed_at=now - timedelta(hours=1)), quota_reserve_percent=10
        ),
        str(cards[3]): RoutingSnapshot(subscription_active_until=now - timedelta(seconds=1)),
        str(cards[4]): RoutingSnapshot(
            model_aliases={"shared": "actual"}, model_quotas={"actual": RoutingQuota(remaining_percent=0)}
        ),
    }
    assert eligible_deployments(models, "shared", values, now) == [models[0], models[2]]


def test_preference_keeps_ties_and_unmanaged_deployments():
    now = datetime.now(timezone.utc)
    cards = [uuid4() for _ in range(3)]
    models = [deployment(card) for card in cards]
    direct = {"model_info": {"id": "direct"}}
    values = {
        str(card): RoutingSnapshot(plan_rank=rank, quota=RoutingQuota(remaining_percent=quota, observed_at=now))
        for card, rank, quota in zip(cards, [300, 500, 500], [90, 80, 80])
    }
    assert preferred_deployments(
        [*models, direct], "shared", AccountPoolRoutingConfig(selection="plan"), values, now
    ) == [models[1], models[2], direct]
    assert preferred_deployments(models, "shared", AccountPoolRoutingConfig(selection="quota"), values, now) == [
        models[0]
    ]
    assert preferred_deployments(models, "shared", AccountPoolRoutingConfig(), values, now) == models


def test_explicit_card_order_only_narrows_existing_candidates_and_preserves_direct_routes():
    now = datetime.now(timezone.utc)
    first, second, outside = (str(uuid4()) for _ in range(3))
    models = [deployment(first), deployment(second)]
    direct = {"model_info": {"id": "direct"}}
    config = AccountPoolRoutingConfig(selection="ordered", preferred_account_ids=(outside, second, first))
    assert preferred_deployments([*models, direct], "shared", config, {}, now) == [models[1], direct]
    assert preferred_deployments([models[0]], "shared", config, {}, now) == [models[0]]
    assert preferred_deployments([], "shared", config, {}, now) == []


def test_elapsed_quota_window_allows_probe_without_claiming_fresh_quota():
    from litellm.proxy.management_endpoints.account_pool_native_routing import available
    from litellm.proxy.management_endpoints.account_pool_reconciler import QuotaSnapshot

    now = datetime.now(timezone.utc)
    quota = QuotaSnapshot.model_validate({"observed_at": now - timedelta(hours=1), "windows": [
        {"remaining_percent": 0, "resets_at": now - timedelta(seconds=1)},
        {"remaining_percent": 65, "resets_at": now + timedelta(days=1)},
    ]}).routing_quota()
    assert available(RoutingSnapshot(model_quotas={"shared": quota}), "shared", now)
    assert available(RoutingSnapshot(model_quotas={"shared": quota}, quota_reserve_percent=10), "shared", now)
    assert not available(RoutingSnapshot(model_quotas={"shared": quota}), "shared", now - timedelta(seconds=2))


@pytest.mark.asyncio
async def test_router_filters_exhausted_card_before_native_order_and_honors_scope():
    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second, 1)])
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="test", request_id=uuid4()))
    snapshots.replace({str(first): RoutingSnapshot(quota=RoutingQuota(remaining_percent=0))})
    try:
        selected = await router.async_get_available_deployment(model="shared", request_kwargs={})
        assert selected["model_info"]["id"] == str(second)
        pool_identity.set(PoolIdentity(key_hash="test", request_id=uuid4(), card_id=first))
        with pytest.raises((RouterRateLimitError, RouterRateLimitErrorBasic)):
            await router.async_get_available_deployment(model="shared", request_kwargs={})
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()


@pytest.mark.asyncio
async def test_native_session_pin_is_key_scoped_and_unavailable_pin_can_move():
    from litellm.router_utils.pre_call_checks.deployment_affinity_check import DeploymentAffinityCheck

    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second)], account_pool_routing={"session_affinity": True})
    previous = snapshots.values
    reset = pool_identity.set(
        PoolIdentity(key_hash="caller-a", request_id=uuid4(), headers=(("x-session-id", "same"),))
    )
    try:
        cache_key = DeploymentAffinityCheck.get_session_affinity_cache_key("shared", "same", "caller-a")
        await router.cache.async_set_cache(cache_key, {"model_id": str(second)}, ttl=3600)
        selected = await router.async_get_available_deployment(model="shared", request_kwargs={})
        assert selected["model_info"]["id"] == str(second)
        selected = await router.async_get_available_deployment(
            model="shared", request_kwargs={"_excluded_deployment_ids": [str(second)]}
        )
        assert selected["model_info"]["id"] == str(first)
        pool_identity.set(
            PoolIdentity(key_hash="caller-b", request_id=uuid4(), card_id=first, headers=(("x-session-id", "same"),))
        )
        selected = await router.async_get_available_deployment(model="shared", request_kwargs={})
        assert selected["model_info"]["id"] == str(first)
        pool_identity.set(PoolIdentity(key_hash="caller-a", request_id=uuid4(), headers=(("x-session-id", "same"),)))
        snapshots.replace({str(second): RoutingSnapshot(quota=RoutingQuota(remaining_percent=0))})
        selected = await router.async_get_available_deployment(model="shared", request_kwargs={})
        assert selected["model_info"]["id"] == str(first)
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()


@pytest.mark.asyncio
async def test_stateful_continuation_cannot_move_to_a_different_card():
    from litellm.responses.utils import ResponsesAPIRequestUtils

    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second)])
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="test", request_id=uuid4()))
    response_id = ResponsesAPIRequestUtils._build_responses_api_response_id("openai", str(first), "original")
    try:
        selected = await router.async_get_available_deployment(
            model="shared", request_kwargs={"previous_response_id": response_id}
        )
        assert selected["model_info"]["id"] == str(first)
        snapshots.replace({str(first): RoutingSnapshot(quota=RoutingQuota(remaining_percent=0))})
        with pytest.raises((RouterRateLimitError, RouterRateLimitErrorBasic)):
            await router.async_get_available_deployment(
                model="shared", request_kwargs={"previous_response_id": response_id}
            )
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()


def test_router_setting_updates_take_effect_and_roundtrip():
    from litellm.proxy._types import ConfigYAML

    router = Router()
    try:
        request = ConfigYAML.model_validate(
            {
                "router_settings": {
                    "account_pool_routing": {
                        "selection": "expiry",
                        "session_affinity": True,
                        "session_affinity_ttl_seconds": 900,
                    },
                    "enable_weighted_failover": True,
                }
            }
        )
        persisted = request.router_settings.model_dump(exclude_none=True)
        router.update_settings(**persisted)
        assert router.get_settings()["enable_weighted_failover"] is True
        assert router.get_settings()["account_pool_routing"] == {
            "preferred_account_ids": (),
            "selection": "expiry",
            "session_affinity": True,
            "session_affinity_ttl_seconds": 900,
        }
        assert any(type(callback).__name__ == "DeploymentAffinityCheck" for callback in router.optional_callbacks)
        reloaded = Router(**persisted)
        try:
            assert reloaded.get_settings()["account_pool_routing"] == router.get_settings()["account_pool_routing"]
            assert reloaded.get_settings()["enable_weighted_failover"] is True
        finally:
            reloaded.discard()
    finally:
        router.discard()


@pytest.mark.asyncio
async def test_native_session_hook_creates_pin_with_requested_ttl():
    from litellm.constants import SESSION_DEPLOYMENT_AFFINITY_TTL_METADATA_KEY
    from litellm.router_utils.pre_call_checks.deployment_affinity_check import DeploymentAffinityCheck

    card = uuid4()
    router = Router(
        model_list=[deployment(card)],
        account_pool_routing={"session_affinity": True, "session_affinity_ttl_seconds": 90},
    )
    reset = pool_identity.set(
        PoolIdentity(key_hash="caller", request_id=uuid4(), headers=(("x-session-id", "session"),))
    )
    try:
        kwargs = {}
        selected = await router.async_get_available_deployment(model="shared", request_kwargs=kwargs)
        metadata = kwargs.get("litellm_metadata") or kwargs["metadata"]
        assert metadata[SESSION_DEPLOYMENT_AFFINITY_TTL_METADATA_KEY] == 90
        callback = next(item for item in router.optional_callbacks if isinstance(item, DeploymentAffinityCheck))
        await callback.async_pre_call_deployment_hook(
            {"metadata": {**metadata, "deployment_model_name": "shared"}, "model_info": selected["model_info"]}, None
        )
        cache_key = callback.get_session_affinity_cache_key("shared", "session", "caller")
        assert (await router.cache.async_get_cache(cache_key))["model_id"] == str(card)
    finally:
        pool_identity.reset(reset)
        router.discard()


def test_timing_records_failed_phase_without_request_contents(caplog):
    import json
    import logging

    from litellm.proxy.management_endpoints.account_pool_timing import RequestTiming

    request_id = uuid4()
    timing = RequestTiming(request_id, attempt=2)
    with pytest.raises(RuntimeError), timing.phase("resolve"):
        raise RuntimeError("private content must not enter logs")
    with caplog.at_level(logging.INFO, logger="LiteLLM Proxy"):
        timing.report(503)
    record = next(item for item in caplog.records if item.getMessage().startswith("account_pool_timing "))
    output = json.loads(record.getMessage().removeprefix("account_pool_timing "))
    assert set(output) == {"request_id", "attempt", "status", "total_ms", "phases_ms"}
    assert output["request_id"] == str(request_id)
    assert output["attempt"] == 2
    assert output["status"] == 503
    assert output["phases_ms"]["resolve"] >= 0
    assert "private content" not in record.getMessage()


@pytest.mark.asyncio
async def test_body_session_pins_signed_history_and_refuses_unavailable_card():
    from litellm.exceptions import ServiceUnavailableError
    from litellm.router_utils.pre_call_checks.deployment_affinity_check import DeploymentAffinityCheck

    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second)])
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    body = {"metadata": {"user_id": '{"session_id":"body-session"}'}, "messages": [
        {"role": "assistant", "content": [{"type": "thinking", "signature": "old"}]},
        {"role": "user", "content": "continue"},
    ]}
    try:
        cache_key = DeploymentAffinityCheck.get_session_affinity_cache_key("shared", "body-session", "caller")
        await router.cache.async_set_cache(cache_key, {"model_id": str(second)}, ttl=3600)
        selected = await router.async_get_available_deployment(model="shared", request_kwargs=body)
        assert selected["model_info"]["id"] == str(second)
        snapshots.replace({str(second): RoutingSnapshot(quota=RoutingQuota(remaining_percent=0))})
        with pytest.raises(ServiceUnavailableError, match="signed state"):
            await router.async_get_available_deployment(model="shared", request_kwargs=body)
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()


@pytest.mark.asyncio
async def test_signed_pin_error_cannot_be_bypassed_by_outer_retry_or_fallback():
    from litellm.proxy.management_endpoints.account_pool_session import AccountPoolSessionUnavailableError
    calls = []
    async def unavailable(**kwargs):
        calls.append(kwargs["model"])
        raise AccountPoolSessionUnavailableError(message="signed state unavailable", model="shared", llm_provider="account_pool")
    router = Router(model_list=[deployment(uuid4())], num_retries=3, fallbacks=[{"shared": ["backup"]}])
    try:
        with pytest.raises(AccountPoolSessionUnavailableError):
            await router.async_function_with_fallbacks(model="shared", original_function=unavailable)
        assert calls == ["shared"]
    finally:
        router.discard()


@pytest.mark.asyncio
async def test_signed_pool_request_cannot_fallback_before_gateway_acquisition():
    from litellm.exceptions import ServiceUnavailableError
    calls = []
    async def unavailable(**kwargs):
        calls.append(kwargs["model"])
        raise ServiceUnavailableError(message="no cards", model="shared", llm_provider="account_pool")
    router = Router(model_list=[deployment(uuid4())], num_retries=0, fallbacks=[{"shared": ["backup"]}])
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    try:
        with pytest.raises(ServiceUnavailableError):
            await router.async_function_with_fallbacks(model="shared", original_function=unavailable,
                messages=[{"role": "assistant", "content": [{"type": "thinking", "signature": "old"}]}])
        assert calls == ["shared"]
    finally:
        pool_identity.reset(reset)
        router.discard()


@pytest.mark.asyncio
async def test_native_messages_stream_reuses_gateway_retry_boundary(monkeypatch):
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    router = Router(model_list=[deployment(uuid4())])
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    async def chunks():
        yield b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'
    stream = chunks()
    async def provider(**kwargs):
        return stream
    try:
        response = await router._aanthropic_messages_with_streaming_fallbacks(
            original_function=provider, model="shared", stream=True, litellm_metadata={},
            messages=[{"role": "user", "content": "go"}])
        assert await anext(response) == b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'
        with pytest.raises(StopAsyncIteration):
            await anext(response)
    finally:
        await stream.aclose()
        pool_identity.reset(reset)
        router.discard()


@pytest.mark.asyncio
async def test_model_switch_uses_native_encryption_boundary_without_expanding_key_scope():
    from litellm.exceptions import BadRequestError, ServiceUnavailableError
    from litellm.responses.utils import ResponsesAPIRequestUtils

    first, second = uuid4(), uuid4()
    origin = deployment(first)
    origin["litellm_params"]["api_base"] = "http://card-a/v1"
    same_card = {
        **deployment(first),
        "model_name": "other",
        "model_info": {"id": "other-a", "account_pool_environment_id": str(first)},
        "litellm_params": {"model": "openai/gpt-5.6-terra", "api_key": "test", "api_base": "http://card-a/v1"},
    }
    other_card = {
        **deployment(second),
        "model_name": "other",
        "litellm_params": {"model": "openai/gpt-5.6-terra", "api_key": "test", "api_base": "http://card-b/v1"},
    }
    router = Router(
        model_list=[origin, same_card, other_card],
        enable_pre_call_checks=True,
        optional_pre_call_checks=["encrypted_content_affinity"],
    )
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    encoded = ResponsesAPIRequestUtils._build_encrypted_item_id(str(first), "rs_old")
    try:
        selected = await router.async_get_available_deployment(
            model="other",
            request_kwargs={"input": [{"type": "reasoning", "id": encoded, "encrypted_content": "opaque"}]},
        )
        assert selected["model_info"]["id"] == "other-a"
        pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4(), card_id=second))
        with pytest.raises((BadRequestError, RouterRateLimitError, RouterRateLimitErrorBasic, ServiceUnavailableError)):
            await router.async_get_available_deployment(
                model="other",
                request_kwargs={"input": [{"type": "reasoning", "id": encoded, "encrypted_content": "opaque"}]},
            )
    finally:
        pool_identity.reset(reset)
        router.discard()


@pytest.mark.parametrize("with_additional_tools", [False, True])
def test_foreign_signed_history_is_recovered_before_native_affinity_without_bypassing_scope(with_additional_tools):
    from litellm.proxy.management_endpoints.account_pool_signature import foreign_history_recovery
    from litellm.responses.utils import ResponsesAPIRequestUtils

    card = uuid4()
    router = Router(model_list=[deployment(card)])
    model = deployment(card)["model_name"]
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4(), card_id=card))
    history = [
        {"role": "user", "content": "compute"},
        {
            "type": "reasoning",
            "id": ResponsesAPIRequestUtils._build_encrypted_item_id("foreign", "rs_old"),
            "encrypted_content": "opaque",
        },
        {"type": "function_call", "call_id": "c1", "name": "sum", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "2"},
    ]
    try:
        tools = [{"type": "function", "name": "sum", "parameters": {"type": "object"}}]
        payload = {
            "model": model,
            "input": [*history, {"type": "additional_tools", "tools": tools}] if with_additional_tools else history,
            **({"tools": [{"type": "image_generation"}]} if with_additional_tools else {}),
        }
        recovered = foreign_history_recovery(payload, router)
        assert recovered["input"] == [history[0], history[2], history[3]]
        assert len(payload["input"]) == (5 if with_additional_tools else 4)
        if with_additional_tools:
            assert recovered["tools"] == [{"type": "image_generation"}, *tools]
        assert foreign_history_recovery({**payload, "previous_response_id": "resp_old"}, router) == {}
        assert foreign_history_recovery({**payload, "input": history[:-1]}, router) == {}
        local = {**history[1], "id": ResponsesAPIRequestUtils._build_encrypted_item_id(str(card), "rs_old")}
        assert foreign_history_recovery({**payload, "input": [history[0], local, *history[2:]]}, router) == {}
        assert pool_identity.get().card_id == card
    finally:
        pool_identity.reset(reset)
        router.discard()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe",
    [
        None,
        {"previous_response_id": "resp_prior"},
        {"tools": [{"type": "function"}]},
        {"input": [{"type": "reasoning", "encrypted_content": "opaque"}]},
        {"messages": [{"role": "assistant", "content": [{"type": "thinking", "signature": "opaque"}]}]},
    ],
)
async def test_native_pool_retry_budget_preserves_sdk_single_attempt(monkeypatch, unsafe):
    from litellm import ModelResponse
    from litellm.exceptions import ServiceUnavailableError

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    card = uuid4()
    managed = deployment(card)
    managed["litellm_params"].update({"num_retries": 0, "max_retries": 0})
    router = Router(model_list=[managed], num_retries=1, retry_after=0)
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    attempts = []

    async def provider(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise ServiceUnavailableError(
                message="temporarily unavailable", model="shared", llm_provider="openai", num_retries=0
            )
        return ModelResponse(model="shared", choices=[{"message": {"role": "assistant", "content": "recovered"}}])

    try:
        call = router._ageneric_api_call_with_fallbacks(model="shared", original_function=provider, **(unsafe or {}))
        with pytest.raises(ServiceUnavailableError):
            await call
        assert len(attempts) == 1
        assert all(attempt["num_retries"] == attempt["max_retries"] == 0 for attempt in attempts)
    finally:
        pool_identity.reset(reset)
        router.discard()


@pytest.mark.asyncio
async def test_card_ingress_preserves_key_retry_budget_without_enabling_cross_card_fallback(monkeypatch):
    from litellm.proxy.route_llm_request import route_request
    from litellm.types.router import UpdateRouterConfig

    received = []

    class Ingress:
        async def acompletion(self, **kwargs):
            received.append(kwargs)
            return "completed"

    reset = pool_identity.set(
        PoolIdentity(
            key_hash="caller", request_id=uuid4(), card_id=uuid4(), router_settings=UpdateRouterConfig(num_retries=2)
        )
    )
    try:
        response = await route_request(
            {
                "model": "shared",
                "messages": [{"role": "user", "content": "go"}],
                "router_settings_override": {"num_retries": 2, "fallbacks": [{"shared": ["other"]}]},
            },
            Ingress(),
            None,
            "acompletion",
        )
        assert await response == "completed"
        assert received[0]["num_retries"] == 2
        assert received[0]["fallbacks"] == []
    finally:
        pool_identity.reset(reset)


def test_refreshed_quota_above_manual_reserve_reenables_routing():
    from litellm.proxy.management_endpoints.account_pool_native_routing import available

    now = datetime.now(timezone.utc)
    exhausted = RoutingSnapshot(quota=RoutingQuota(remaining_percent=10, observed_at=now), quota_reserve_percent=10)
    refreshed = RoutingSnapshot(quota=RoutingQuota(remaining_percent=90, observed_at=now), quota_reserve_percent=10)
    assert not available(exhausted, "shared", now)
    assert available(refreshed, "shared", now)


def test_explain_reports_the_tripped_window_and_its_threshold() -> None:
    from litellm.proxy.management_endpoints.account_pool_native_routing import explain

    now = datetime.now(timezone.utc)
    quota = RoutingQuota(
        remaining_percent=74,
        observed_at=now - timedelta(seconds=901),
        windows=(
            RoutingQuotaWindow(
                window_minutes=10080, remaining_percent=74, resets_at=now + timedelta(days=3)
            ),
        ),
    )
    status = explain(uuid4(), RoutingSnapshot(quota=quota, quota_reserve_percent=75), "shared", now)

    assert status.eligible is False
    assert status.reason == "quota_exhausted"
    assert status.windows[0].threshold_percent == 75
    assert status.windows[0].tripped is True
    assert status.age_seconds == 901
    assert status.stale_grace_seconds == 900


def test_explain_separates_expired_snapshot_from_quota_exhaustion() -> None:
    from litellm.proxy.management_endpoints.account_pool_native_routing import explain

    now = datetime.now(timezone.utc)
    quota = RoutingQuota(remaining_percent=90, observed_at=now - timedelta(seconds=901))
    status = explain(uuid4(), RoutingSnapshot(quota=quota, quota_reserve_percent=10), "shared", now)

    assert status.reason is None
    assert status.eligible is True
    assert tuple(gate.passed for gate in status.gates) == (True, True, True, True)
    assert status.gates[3].detail == "expired"


def test_explain_marks_a_fresh_card_within_the_reserve_as_eligible() -> None:
    from litellm.proxy.management_endpoints.account_pool_native_routing import explain

    now = datetime.now(timezone.utc)
    quota = RoutingQuota(remaining_percent=90, observed_at=now)
    status = explain(uuid4(), RoutingSnapshot(quota=quota, quota_reserve_percent=10), "shared", now)

    assert status.eligible is True
    assert status.reason is None
    assert all(gate.passed for gate in status.gates)

@pytest.mark.parametrize(("age", "status", "extra", "expected"), [
    (0, "complete", None, False), (300, "complete", False, False),
    (301, "complete", None, False), (0, "failed", None, False),
    (0, "partial", None, False), (0, "unsupported", None, False),
    (0, "complete", True, True), (None, None, None, False),
])
def test_known_exhaustion_stays_blocked_until_reset_without_automatic_paid_usage(
    age: int | None,
    status: Literal["complete", "partial", "failed", "unsupported"] | None,
    extra: bool | None,
    expected: bool,
) -> None:
    from litellm.proxy.management_endpoints.account_pool_native_routing import available

    now: Final = datetime.now(timezone.utc)
    quota: Final = RoutingQuota(
        remaining_percent=0, observed_at=None if age is None else now - timedelta(seconds=age),
        refresh_status=status, extra_usage_enabled=extra,
    )
    assert available(RoutingSnapshot(quota=quota), "shared", now) is expected


def test_native_extra_usage_still_enforces_its_own_hard_limit() -> None:
    from litellm.proxy.management_endpoints.account_pool_native_routing import available

    now: Final = datetime.now(timezone.utc)
    quota: Final = RoutingQuota(observed_at=now, extra_usage_enabled=True, windows=(
        RoutingQuotaWindow(name="5 hour", window_minutes=300, remaining_percent=0),
        RoutingQuotaWindow(name="Extra usage", window_minutes=43200, remaining_percent=0, resets_at=now + timedelta(seconds=1)),
    ))
    assert not available(RoutingSnapshot(quota=quota), "shared", now)
    assert available(RoutingSnapshot(quota=quota), "shared", now + timedelta(seconds=1))


def test_failed_refresh_keeps_known_exhaustion_and_reports_cached_freshness() -> None:
    from litellm.proxy.management_endpoints.account_pool_native_routing import explain

    now: Final = datetime.now(timezone.utc)
    quota: Final = RoutingQuota(remaining_percent=0, observed_at=now, refresh_status="failed")
    status: Final = explain(uuid4(), RoutingSnapshot(quota=quota), "shared", now)
    assert status.eligible is False and status.reason == "quota_exhausted"
    assert status.gates[3].detail == "stale"


@pytest.mark.asyncio
async def test_chat_client_tools_and_signed_history_switch_on_gateway_quota_and_session_errors() -> None:
    import httpx

    from litellm.exceptions import RateLimitError, ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_session import AccountPoolSessionUnavailableError

    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second, 1)], num_retries=0, max_fallbacks=2)
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    snapshots.replace(
        {
            str(card): RoutingSnapshot(
                quota=RoutingQuota(remaining_percent=80, observed_at=datetime.now(timezone.utc)),
                quota_switch_project=True,
                fallback_enabled=True,
            )
            for card in (first, second)
        }
    )
    initial_snapshots: Final = snapshots.values
    attempts: list[tuple[str, object]] = []
    concurrency_attempts: list[str] = []
    session_attempts: list[str] = []

    async def quota_provider(**kwargs):
        chosen = await router.async_get_available_deployment(model=kwargs["model"], request_kwargs=kwargs)
        card = chosen["model_info"]["id"]
        attempts.append((card, kwargs.get("messages")))
        if card == str(first):
            err = RateLimitError(
                message="quota exhausted",
                model="shared",
                llm_provider="openai",
                response=httpx.Response(
                    429,
                    headers={"x-account-pool-failure": "quota_exhausted"},
                    request=httpx.Request("POST", "http://local/v1/chat/completions"),
                ),
            )
            err.failed_deployment_id = card
            raise err
        return {"ok": True}

    async def concurrency_provider(**kwargs):
        chosen = await router.async_get_available_deployment(model=kwargs["model"], request_kwargs=kwargs)
        card = chosen["model_info"]["id"]
        concurrency_attempts.append(card)
        if card == str(first):
            err = ServiceUnavailableError(
                message="busy",
                model="shared",
                llm_provider="openai",
                response=httpx.Response(
                    503,
                    headers={"x-account-pool-failure": "account_unavailable", "x-account-pool-preflight": "rejected"},
                    request=httpx.Request("POST", "http://local/v1/chat/completions"),
                ),
            )
            err.failed_deployment_id = card
            raise err
        return {"ok": True}

    async def session_provider(**kwargs):
        chosen = await router.async_get_available_deployment(model=kwargs["model"], request_kwargs=kwargs)
        card = chosen["model_info"]["id"]
        session_attempts.append(card)
        if card == str(first):
            err = AccountPoolSessionUnavailableError(
                message="signed state unavailable", model="shared", llm_provider="account_pool"
            )
            err.failed_deployment_id = card
            raise err
        return {"ok": kwargs.get("messages")}

    try:
        # 1. Concurrency preflight rejection switches cards WITHOUT marking card A 0% depleted
        res_busy = await router.async_function_with_fallbacks(
            model="shared",
            original_function=concurrency_provider,
            messages=[{"role": "user", "content": "hi"}],
            metadata={},
        )
        assert res_busy["ok"] is True
        assert concurrency_attempts == [str(first), str(second)]
        assert snapshots.values[str(first)].quota.remaining_percent == 80
        assert "shared" in snapshots.values[str(first)].model_cooldowns

        # 2. Unscoped AccountPoolSessionUnavailableError strips thinking & switches to card B
        snapshots.replace(initial_snapshots)
        res_sess = await router.async_function_with_fallbacks(
            model="shared",
            original_function=session_provider,
            messages=[
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "secret", "signature": "sig-1"},
                        {"type": "text", "text": "hello"},
                    ],
                },
                {"role": "user", "content": "next"},
            ],
            metadata={"session_id": "sess-1"},
        )
        assert all(
            block.get("type") != "thinking"
            for msg in res_sess["ok"]
            if isinstance(msg.get("content"), list)
            for block in msg["content"]
        )
        assert session_attempts == [str(first), str(second)]

        # 3. Chat with client tools + thinking signature switches on real upstream 429 quota_exhausted
        snapshots.replace(initial_snapshots)
        res_quota = await router.async_function_with_fallbacks(
            model="shared",
            original_function=quota_provider,
            messages=[
                {"role": "user", "content": "check weather"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "plan", "signature": "sig-2"},
                        {"type": "text", "text": "checking"},
                    ],
                },
                {"role": "user", "content": "continue"},
            ],
            tools=[{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
            metadata={},
        )
        assert res_quota["ok"] is True
        assert [card for card, _ in attempts] == [str(first), str(second)]
        assert snapshots.values[str(first)].quota.remaining_percent == 0
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()


def test_quota_depleted_blocks_when_card_or_model_quota_is_exhausted() -> None:
    from litellm.proxy.management_endpoints.account_pool_gateway_contracts import (
        Candidate,
        CandidateModelQuota,
        CandidateQuotaWindow,
    )
    from litellm.proxy.management_endpoints.account_pool_management_models import AccountPolicy
    from litellm.proxy.management_endpoints.account_pool_native_routing import quota_depleted
    from litellm.proxy.management_endpoints.account_pool_routing import quota_available

    now: Final = datetime.now(timezone.utc)
    card_exhausted = RoutingSnapshot(
        quota=RoutingQuota(remaining_percent=0, observed_at=now),
        model_quotas={"gpt-5": RoutingQuota(remaining_percent=80, observed_at=now)},
    )
    model_exhausted = RoutingSnapshot(
        quota=RoutingQuota(remaining_percent=80, observed_at=now),
        model_quotas={"gpt-5": RoutingQuota(remaining_percent=0, observed_at=now)},
    )
    both_healthy = RoutingSnapshot(
        quota=RoutingQuota(remaining_percent=80, observed_at=now),
        model_quotas={"gpt-5": RoutingQuota(remaining_percent=80, observed_at=now)},
    )
    assert quota_depleted(card_exhausted, "gpt-5", now) is True
    assert quota_depleted(model_exhausted, "gpt-5", now) is True
    assert quota_depleted(both_healthy, "gpt-5", now) is False

    candidate = Candidate(
        id=uuid4(),
        channel="openai_compatible",
        supplier="openai_compatible",
        environment_version=1,
        policy_version=1,
        enabled_models=("gpt-5",),
        api_base="https://api.example/v1",
        api_key="fixture",
        concurrency_limit=1,
        remaining_percent=0,
        quota_observed_at=now,
        quota_windows=(CandidateQuotaWindow(name="5 hour", remaining_percent=0, window_minutes=300),),
        model_quotas=(
            CandidateModelQuota(
                model="gpt-5",
                remaining_percent=80,
                observed_at=now,
                windows=(CandidateQuotaWindow(name="5 hour", remaining_percent=80, window_minutes=300),),
            ),
        ),
        policy=AccountPolicy(),
    )
    assert quota_available(candidate, AccountPolicy(), "gpt-5") is False


@pytest.mark.asyncio
async def test_preflight_concurrency_and_model_cooldown_are_not_amplified_to_60s() -> None:
    import httpx

    from litellm.exceptions import ServiceUnavailableError
    from litellm.proxy.management_endpoints.account_pool_native_routing import (
        available,
        cooldown_failed_deployment,
        now_utc,
        unavailable_reason,
    )

    first, second = uuid4(), uuid4()
    router = Router(model_list=[deployment(first), deployment(second, 1)], num_retries=0, max_fallbacks=2)
    previous = snapshots.values
    reset = pool_identity.set(PoolIdentity(key_hash="caller", request_id=uuid4()))
    try:
        now: Final = now_utc()
        deployments: Final = router.get_model_list(model_name="shared")
        base_snapshots: Final = {
            str(first): RoutingSnapshot(quota=RoutingQuota(remaining_percent=80, observed_at=now)),
            str(second): RoutingSnapshot(quota=RoutingQuota(remaining_percent=80, observed_at=now)),
        }
        snapshots.replace(base_snapshots)

        # 1. 短暂并发满不应写入 60s 冷却；随后即使 B 卡耗尽，A 卡仍立即可用。
        concurrency_error = ServiceUnavailableError(
            message="busy",
            model="shared",
            llm_provider="openai",
            response=httpx.Response(
                503,
                headers={
                    "x-account-pool-failure": "account_unavailable",
                    "x-account-pool-preflight": "rejected",
                    "x-account-pool-preflight-reason": "concurrency",
                    "retry-after": "1",
                },
                request=httpx.Request("POST", "http://local"),
            ),
        )
        concurrency_error.failed_deployment_id = str(first)
        assert cooldown_failed_deployment(concurrency_error, deployments, "shared") is False
        assert "shared" not in snapshots.values[str(first)].model_cooldowns

        # 2. 网关预检模型冷却（1s / 20s）应精确遵循 Retry-After，不放大成 60s。
        for hint_seconds in (1, 20):
            snapshots.replace(base_snapshots)
            cooling_error = ServiceUnavailableError(
                message="cooling",
                model="shared",
                llm_provider="openai",
                response=httpx.Response(
                    503,
                    headers={
                        "x-account-pool-failure": "account_unavailable",
                        "x-account-pool-preflight": "rejected",
                        "x-account-pool-preflight-reason": "model_cooldown",
                        "retry-after": str(hint_seconds),
                    },
                    request=httpx.Request("POST", "http://local"),
                ),
            )
            cooling_error.failed_deployment_id = str(first)
            before_call = now_utc()
            assert cooldown_failed_deployment(cooling_error, deployments, "shared") is True
            until = snapshots.values[str(first)].model_cooldowns["shared"]
            delta = (until - before_call).total_seconds()
            assert hint_seconds - 1 <= delta <= hint_seconds + 3
            assert unavailable_reason(snapshots.values[str(first)], "shared", before_call) == "model_cooldown"
            assert available(snapshots.values[str(first)], "shared", until + timedelta(seconds=1)) is True

        # 3. 真正的非预检账号故障（无 preflight）仍保持 60s 保底冷却。
        snapshots.replace(base_snapshots)
        account_fault = ServiceUnavailableError(
            message="upstream auth error",
            model="shared",
            llm_provider="openai",
            response=httpx.Response(
                401,
                headers={"x-account-pool-failure": "account_unavailable"},
                request=httpx.Request("POST", "http://local"),
            ),
        )
        account_fault.failed_deployment_id = str(first)
        before_fault = now_utc()
        assert cooldown_failed_deployment(account_fault, deployments, "shared") is True
        fault_delta = (snapshots.values[str(first)].model_cooldowns["shared"] - before_fault).total_seconds()
        assert fault_delta >= 59

        # 4. 真实 Router 双卡模拟：A 卡短暂并发满先切 B 卡，随后 B 卡耗尽，A 卡无需等 60s 立即可接单。
        snapshots.replace({})
        snapshots.replace(base_snapshots)
        calls: list[str] = []
        first_busy = {"active": True}

        async def provider(**kwargs):
            chosen = await router.async_get_available_deployment(model=kwargs["model"], request_kwargs=kwargs)
            card = chosen["model_info"]["id"]
            calls.append(card)
            if card == str(first) and first_busy["active"]:
                first_busy["active"] = False
                err = ServiceUnavailableError(
                    message="busy",
                    model="shared",
                    llm_provider="openai",
                    response=httpx.Response(
                        503,
                        headers={
                            "x-account-pool-failure": "account_unavailable",
                            "x-account-pool-preflight": "rejected",
                            "x-account-pool-preflight-reason": "concurrency",
                            "retry-after": "1",
                        },
                        request=httpx.Request("POST", "http://local"),
                    ),
                )
                err.failed_deployment_id = str(first)
                raise err
            return {"ok": True, "card": card}

        first_res = await router.async_function_with_fallbacks(
            model="shared",
            original_function=provider,
            messages=[{"role": "user", "content": "hi"}],
            metadata={},
        )
        assert first_res["ok"] is True and first_res["card"] == str(second)
        assert calls == [str(first), str(second)]

        snapshots.sync(
            {
                str(first): RoutingSnapshot(quota=RoutingQuota(remaining_percent=80, observed_at=now_utc())),
                str(second): RoutingSnapshot(quota=RoutingQuota(remaining_percent=0, observed_at=now_utc())),
            },
            now_utc(),
        )
        second_res = await router.async_function_with_fallbacks(
            model="shared",
            original_function=provider,
            messages=[{"role": "user", "content": "hi again"}],
            metadata={},
        )
        assert second_res["ok"] is True and second_res["card"] == str(first)
        assert calls[-1] == str(first)
    finally:
        pool_identity.reset(reset)
        snapshots.replace(previous)
        router.discard()


def test_card_quota_exhausted_with_model_balance_reports_quota_exhausted_and_tripped_window() -> None:
    from starlette.datastructures import Headers

    from litellm.proxy.management_endpoints.account_pool_gateway_contracts import (
        Candidate,
        CandidateModelQuota,
        CandidateQuotaWindow,
        Resolution,
    )
    from litellm.proxy.management_endpoints.account_pool_management_models import AccountPolicy
    from litellm.proxy.management_endpoints.account_pool_native_routing import explain
    from litellm.proxy.management_endpoints.account_pool_routing import Rejected, routes

    now: Final = datetime.now(timezone.utc)

    def make_candidate(card_remaining: float, model_remaining: float | None) -> Candidate:
        return Candidate(
            id=uuid4(),
            channel="openai_compatible",
            supplier="openai_compatible",
            environment_version=1,
            policy_version=1,
            enabled_models=("gpt-5",),
            api_base="https://api.example/v1",
            api_key="fixture",
            concurrency_limit=1,
            remaining_percent=card_remaining,
            quota_observed_at=now,
            quota_windows=(CandidateQuotaWindow(name="5 hour", remaining_percent=card_remaining, window_minutes=300),),
            model_quotas=(
                (
                    CandidateModelQuota(
                        model="gpt-5",
                        remaining_percent=model_remaining,
                        observed_at=now,
                        windows=(
                            CandidateQuotaWindow(name="5 hour", remaining_percent=model_remaining, window_minutes=300),
                        ),
                    ),
                )
                if model_remaining is not None
                else ()
            ),
            policy=AccountPolicy(),
        )

    def resolve_candidates(*items: Candidate) -> Resolution:
        return Resolution(
            card_id=items[0].id,
            key_id=uuid4(),
            card_version=1,
            policy_version=1,
            policy=AccountPolicy(),
            candidates=items,
            enabled_models=("gpt-5",),
        )

    card_zero_model_80 = routes(resolve_candidates(make_candidate(0, 80)), "gpt-5", "/v1/responses", Headers())
    assert isinstance(card_zero_model_80, Rejected)
    assert card_zero_model_80.code == "account_pool_quota_exhausted"

    both_exhausted = routes(
        resolve_candidates(make_candidate(0, 80), make_candidate(0, None)), "gpt-5", "/v1/responses", Headers()
    )
    assert isinstance(both_exhausted, Rejected)
    assert both_exhausted.code == "account_pool_quota_exhausted"

    switched = routes(
        resolve_candidates(make_candidate(0, 80), make_candidate(80, 80)), "gpt-5", "/v1/responses", Headers()
    )
    assert not isinstance(switched, Rejected)
    assert len(switched) == 1

    card_exhausted_snapshot = RoutingSnapshot(
        quota=RoutingQuota(
            remaining_percent=0,
            observed_at=now,
            windows=(RoutingQuotaWindow(name="5 hour", window_minutes=300, remaining_percent=0),),
        ),
        model_quotas={
            "gpt-5": RoutingQuota(
                remaining_percent=80,
                observed_at=now,
                windows=(RoutingQuotaWindow(name="5 hour", window_minutes=300, remaining_percent=80),),
            )
        },
    )
    status = explain(uuid4(), card_exhausted_snapshot, "gpt-5", now)
    assert status.eligible is False
    assert status.reason == "quota_exhausted"
    assert any(window.tripped and window.remaining_percent == 0 for window in status.windows)
    quota_gate = next(gate for gate in status.gates if gate.gate == "quota")
    assert quota_gate.passed is False
    assert quota_gate.detail == "card quota exhausted"
