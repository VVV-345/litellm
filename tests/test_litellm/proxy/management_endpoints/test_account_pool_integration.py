"""验证统一入口的卡片范围、内部身份签名和标准记账边界。"""

from __future__ import annotations

import asyncio
import queue
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from openai import APIError
from starlette.requests import Request

from litellm import Router
from litellm.proxy.management_endpoints.account_pool_gateway import AccountPoolGatewayMiddleware
from litellm.proxy.management_endpoints.account_pool_gateway_contracts import ResolveRequest
from litellm.proxy.management_endpoints.account_pool_integration import (
    INTERNAL_PREFIX,
    CardScope,
    PoolIdentity,
    completed_pool_metadata,
    create_ticket,
    forwarding_retry_policy,
    pool_identity,
    register_card_key,
    validate_key_account_scope,
    verify_ticket,
)
from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import (
    Control,
    FakeWebSocketDialer,
    setup_gateway,
)


@pytest.fixture
def legacy_conversation_mode(monkeypatch):
    monkeypatch.setenv("FORCE_STATELESS_MODE", "false")


class InternalControl(Control):
    async def resolve(self, request: ResolveRequest):
        assert request.card_key == ""
        assert request.trusted_card_id == self.resolution.card_id
        assert request.trusted_key_id is not None
        return self.resolution


@pytest.mark.asyncio
async def test_native_key_binding_validates_admin_and_card_and_preserves_legacy_scope(signing_secret):
    from litellm.proxy._types import UserAPIKeyAuth

    card, binding = uuid4(), uuid4()
    scope = {"account_pool_card_id": str(card)}
    admin = UserAPIKeyAuth(user_role="proxy_admin")
    with pytest.raises(HTTPException) as denied:
        await validate_key_account_scope(scope, None, UserAPIKeyAuth(user_role="internal_user"))
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as invalid:
        await validate_key_account_scope({"account_pool_card_id": "invalid"}, None, admin)
    assert invalid.value.status_code == 400
    with pytest.raises(HTTPException):
        await validate_key_account_scope({**scope, "account_pool_binding_id": str(binding)}, None, admin)
    calls = []

    def lookup(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"name": "卡片"})

    with patch(
        "litellm.proxy.management_endpoints.account_pool_gateway.http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(lookup)),
    ):
        await validate_key_account_scope(scope, None, admin)
    assert calls == [f"/api/environments/{card}"]
    await validate_key_account_scope({"project": "keep"}, {**scope, "account_pool_binding_id": str(binding)}, admin)
    with pytest.raises(HTTPException):
        await validate_key_account_scope({"account_pool_card_id": str(uuid4())}, scope, admin)


def test_native_retry_settings_use_key_then_model_then_global_and_bound_attempts():
    from litellm.types.router import RetryPolicy, UpdateRouterConfig

    identity = PoolIdentity(
        key_hash="key",
        request_id=uuid4(),
        router_settings=UpdateRouterConfig(
            num_retries=0,
            retry_after=0.25,
            model_group_retry_policy={
                "public-alias": RetryPolicy(RateLimitErrorRetries=2, InternalServerErrorRetries=99)
            },
        ),
    )
    settings = forwarding_retry_policy(identity, "public-alias", 3, RetryPolicy(TimeoutErrorRetries=3), None, 2)
    assert settings.rate_limit == 2
    assert settings.server_error == 4
    assert settings.timeout == 0
    assert settings.backoff_ms == 250
    assert settings.retries(503) == settings.retries(529) == 4
    assert settings.retries(401) == settings.retries(400) == 0


def test_signed_forward_tickets_preserve_one_request_retry_deadline(signing_secret):
    identity = PoolIdentity(key_hash="caller", request_id=uuid4(), retry_deadline=time.time() - 1)
    assert identity.retry_deadline_explicit is True
    cards = (uuid4(), uuid4())
    for card in cards:
        ticket = verify_ticket(create_ticket(identity, card, timeout_seconds=600), card)
        assert ticket.identity.retry_deadline == identity.retry_deadline
        assert ticket.identity.retry_deadline < time.time()
        assert ticket.identity.retry_deadline_explicit is True


def test_signed_forward_tickets_scale_expiry_and_non_explicit_deadline_with_timeout(signing_secret):
    started = time.time()
    identity = PoolIdentity(
        key_hash="caller",
        request_id=uuid4(),
        started_at=started,
        retry_deadline=started + 120,
        retry_deadline_explicit=False,
    )
    card = uuid4()
    ticket = verify_ticket(create_ticket(identity, card, timeout_seconds=600), card)
    assert ticket.identity.retry_deadline >= started + 600
    assert ticket.expires >= int(started) + 655
    assert ticket.identity.retry_deadline_explicit is False


def test_unbound_native_key_preserves_native_alias_and_card_candidates():
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.management_endpoints.account_pool_integration import bind_identity

    card, other = uuid4(), uuid4()
    router = Router(
        model_list=[
            {
                "model_name": "shared",
                "litellm_params": {"model": "openai/gpt-6-astra", "api_key": "test", "weight": index + 1},
                "model_info": {
                    "id": str(identifier),
                    "account_pool_environment_id": str(identifier),
                    "managed_by": "account_pool",
                },
            }
            for index, identifier in enumerate((card, other))
        ],
        model_group_alias={"alias": "shared"},
    )
    reset = pool_identity.set(None)
    request = Request({"type": "http", "path": "/chat/completions", "headers": []})
    try:
        bind_identity(request, UserAPIKeyAuth(api_key="native-key"))
        _, candidates = router._common_checks_available_deployment("alias")
        assert {item["model_info"]["id"] for item in candidates} == {str(card), str(other)}
        bind_identity(request, UserAPIKeyAuth(api_key="native-key", metadata={"account_pool_card_id": str(card)}))
        _, scoped = router._common_checks_available_deployment("alias")
        assert [item["model_info"]["id"] for item in scoped] == [str(card)]
        with pytest.raises(HTTPException):
            router._common_checks_available_deployment(str(other))
    finally:
        pool_identity.reset(reset)
        router.discard()


@pytest.fixture
def signing_secret(monkeypatch):
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-internal-secret-" * 3)


def test_ticket_rejects_tampering_and_cross_card(signing_secret):
    card = uuid4()
    identity = PoolIdentity(key_hash="test-hash", request_id=uuid4(), card_id=card)
    ticket = create_ticket(identity, card)
    assert verify_ticket(ticket, card).identity == identity
    with pytest.raises(HTTPException):
        verify_ticket(ticket + "0", card)
    with pytest.raises(HTTPException):
        verify_ticket(ticket, uuid4())
    other = uuid4()
    with pytest.raises(HTTPException):
        verify_ticket(create_ticket(identity, other), other)


def test_final_account_attribution_requires_matching_internal_request():
    request_id, card_id, fallback_id = uuid4(), uuid4(), uuid4()
    metadata = {"account_pool_request_id": str(request_id), "account_pool_card_id": str(card_id), "project": "test"}
    headers = {
        "llm_provider-x-account-pool-request-id": str(request_id),
        "llm_provider-x-account-pool-account-id": str(fallback_id),
        "llm_provider-x-account-pool-attempt": "3",
    }
    assert completed_pool_metadata(metadata, headers) == {
        **metadata,
        "account_pool_account_id": str(fallback_id),
        "account_pool_attempt_count": 3,
    }
    assert (
        completed_pool_metadata(metadata, {**headers, "llm_provider-x-account-pool-request-id": str(uuid4())})
        == metadata
    )
    assert completed_pool_metadata({}, headers) == {}


def test_internal_forward_enforces_ticket_and_correlates_without_spend_sync(signing_secret):
    _, original = setup_gateway(lambda _: httpx.Response(200))
    control = InternalControl(original.resolution)
    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    headers={"x-litellm-response-cost": "0.00042"},
                    json={
                        "choices": [{"message": {"content": "ok"}}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                    },
                )
            )
        ),
    )
    identity = PoolIdentity(key_hash="test-key-hash", request_id=uuid4(), card_id=control.resolution.card_id)
    path = INTERNAL_PREFIX + str(identity.card_id) + "/v1/chat/completions"
    payload = {"model": "model-a", "messages": [{"role": "user", "content": "hello"}]}
    with TestClient(app) as client:
        assert client.post(path, json=payload).status_code == 401
        result = client.post(
            path, json=payload, headers={"Authorization": "Bearer " + create_ticket(identity, identity.card_id)}
        )
    assert result.status_code == 200
    assert result.headers["x-account-pool-request-id"] == str(identity.request_id)
    assert len(control.acquisitions) == 1
    assert control.acquisitions[0].request_id == identity.request_id
    assert len(control.finished) == 1
    assert control.finished[0].input_tokens == 5
    assert control.finished[0].cost_usd == pytest.approx(0.00042)
    assert control.finished[0].spend_sync_state == "standard"


@pytest.mark.parametrize("stream", [False, True])
def test_native_quota_failure_returns_to_router_without_waiting_on_same_card(signing_secret, stream):
    from litellm.proxy.management_endpoints.account_pool_integration import ForwardRetryPolicy

    _, original = setup_gateway(lambda _: httpx.Response(200))
    control = InternalControl(original.resolution)
    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: (
                    httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        content='data: {"error":{"code":"usage_limit_reached","type":"rate_limit_error"}}\n\n',
                    )
                    if stream
                    else httpx.Response(
                        429, json={"error": {"code": "usage_limit_reached"}}, headers={"retry-after": "60"}
                    )
                )
            )
        ),
    )
    identity = PoolIdentity(key_hash="test-key-hash", request_id=uuid4())
    card = control.resolution.card_id
    ticket = create_ticket(
        identity, card, retry_policy=ForwardRetryPolicy(rate_limit=3, timeout=3, server_error=3, backoff_ms=0)
    )
    with TestClient(app) as client:
        result = client.post(
            INTERNAL_PREFIX + str(card) + "/v1/chat/completions",
            json={"model": "model-a", "messages": [{"role": "user", "content": "hello"}], "stream": stream},
            headers={"Authorization": "Bearer " + ticket},
        )
    assert result.status_code == 429
    assert len(control.acquisitions) == 1
    assert len(control.finished) == 1
    assert control.finished[0].model_cooldown_seconds == 60


def test_router_filters_shared_model_and_rejects_explicit_foreign_deployment(signing_secret):
    card, other = uuid4(), uuid4()
    router = Router(
        model_list=[
            {
                "model_name": "shared",
                "litellm_params": {"model": "openai/gpt-5", "api_key": "test"},
                "model_info": {
                    "id": str(identifier),
                    "account_pool_environment_id": str(identifier),
                    "managed_by": "account_pool",
                },
            }
            for identifier in (card, other)
        ]
    )
    token = pool_identity.set(PoolIdentity(key_hash="test-hash", request_id=uuid4(), card_id=card))
    try:
        _, candidates = router._common_checks_available_deployment("shared")
        assert [item["model_info"]["id"] for item in candidates] == [str(card)]
        with pytest.raises(HTTPException):
            router._common_checks_available_deployment(str(other))
        kwargs = {}
        router._update_kwargs_with_deployment(candidates[0], kwargs)
        assert kwargs["api_base"].endswith(str(card) + "/v1")
        assert verify_ticket(kwargs["api_key"], card).identity.card_id == card
        assert kwargs["caching"] is False
    finally:
        pool_identity.reset(token)
        router.discard()


def test_public_card_key_reaches_standard_application():
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def ordinary():
        return {"standard_pipeline": True}

    app.add_middleware(AccountPoolGatewayMiddleware)
    with TestClient(app) as client:
        result = client.post("/v1/chat/completions", headers={"Authorization": "Bearer cpk_test"})
    assert result.json() == {"standard_pipeline": True}


def test_internal_websocket_validates_identity_and_releases_the_lease(signing_secret):
    from litellm.proxy.management_endpoints.account_pool_management_models import TransportPolicy

    _, original = setup_gateway(lambda _: httpx.Response(200))
    enabled = original.resolution.policy.model_copy(update={"transport": TransportPolicy(websocket="enabled")})
    card = original.resolution.candidates[0].model_copy(update={"policy": enabled, "websocket_enabled": True})
    control = InternalControl(
        original.resolution.model_copy(update={"policy": enabled, "candidates": (card,), "websocket_enabled": True})
    )
    dialer = FakeWebSocketDialer()
    identity = PoolIdentity(key_hash="virtual-key", request_id=uuid4(), card_id=card.id)
    app = FastAPI()
    app.add_middleware(AccountPoolGatewayMiddleware, control_factory=lambda _: control, websocket_dialer=dialer)
    with TestClient(app) as client:
        with client.websocket_connect(
            INTERNAL_PREFIX + str(card.id) + "/v1/responses?model=model-a",
            headers={"Authorization": "Bearer " + create_ticket(identity, card.id)},
        ) as websocket:
            websocket.send_json({"type": "response.create", "model": "model-a", "input": "hello"})
            assert websocket.receive_json()["type"] == "response.completed"
    assert len(control.acquisitions) == len(control.finished) == 1
    assert control.acquisitions[0].request_id == identity.request_id
    assert control.finished[0].spend_sync_state == "standard"


@pytest.mark.asyncio
async def test_scoped_endpoint_is_rejected_before_budget_reservation():
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.auth.user_api_key_auth import _authorize_authenticated_request

    request = Request({"type": "http", "path": "/key/generate", "headers": []})
    auth = UserAPIKeyAuth(api_key="sk-test", metadata={"account_pool_card_id": str(uuid4())})
    with patch("litellm.proxy.auth.user_api_key_auth._run_centralized_common_checks", new_callable=AsyncMock) as checks:
        with pytest.raises(HTTPException, match="endpoint"):
            await _authorize_authenticated_request(auth, request, {}, "/key/generate", "sk-test")
    checks.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("key,deleted,exists", [("cpk_legacy", True, True), ("sk-cpk_revoked", True, True), ("sk-unknown", False, False)])
async def test_deleted_or_unregistered_card_keys_cannot_register_again(key, deleted, exists):
    scope = CardScope(account_pool_card_id=uuid4(), account_pool_binding_id=uuid4())
    repository = SimpleNamespace(find_by_id=AsyncMock(return_value=object() if exists else None))
    tombstones = SimpleNamespace(
        table=SimpleNamespace(find_first=AsyncMock(return_value=object() if deleted else None))
    )
    with (
        patch("litellm.proxy.proxy_server.prisma_client", object()),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.resolve_card_key",
            AsyncMock(return_value=scope),
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.VerificationTokenRepository",
            return_value=repository,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.DeletedVerificationTokenRepository",
            return_value=tombstones,
        ),
        patch(
            "litellm.proxy.management_endpoints.key_management_endpoints.generate_key_helper_fn", new_callable=AsyncMock
        ) as create,
    ):
        with pytest.raises(HTTPException) as error:
            await register_card_key(key)
    assert error.value.status_code == 401
    create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["sk-cpk_forged", "cpk_forged"])
async def test_unrecognized_card_key_is_rejected_by_manager(key, signing_secret):
    repository = SimpleNamespace(find_by_id=AsyncMock(return_value=None))
    tombstones = SimpleNamespace(table=SimpleNamespace(find_first=AsyncMock(return_value=None)))
    with (
        patch("litellm.proxy.proxy_server.prisma_client", object()),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.VerificationTokenRepository",
            return_value=repository,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.DeletedVerificationTokenRepository",
            return_value=tombstones,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_gateway.http_client",
            lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(401, json={"detail": "invalid card key"}))
            ),
        ),
        patch(
            "litellm.proxy.management_endpoints.key_management_endpoints.generate_key_helper_fn", new_callable=AsyncMock
        ) as create,
    ):
        with pytest.raises(HTTPException) as error:
            await register_card_key(key)
    assert error.value.status_code == 401
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_sk_prefixed_card_key_can_register_on_first_request(signing_secret):
    scope = CardScope(account_pool_card_id=uuid4(), account_pool_binding_id=uuid4())
    repository = SimpleNamespace(find_by_id=AsyncMock(return_value=None))
    tombstones = SimpleNamespace(table=SimpleNamespace(find_first=AsyncMock(return_value=None)))
    with (
        patch("litellm.proxy.proxy_server.prisma_client", object()),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.resolve_card_key",
            AsyncMock(return_value=scope),
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.VerificationTokenRepository",
            return_value=repository,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.DeletedVerificationTokenRepository",
            return_value=tombstones,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_gateway.http_client",
            lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"name": "测试卡片"}))
            ),
        ),
        patch(
            "litellm.proxy.management_endpoints.key_management_endpoints.generate_key_helper_fn", new_callable=AsyncMock
        ) as create,
    ):
        await register_card_key("sk-cpk_new")
    assert create.await_args.kwargs["token"] == "sk-cpk_new"


@pytest.mark.asyncio
async def test_legacy_key_registration_preserves_plaintext_but_stores_named_card_scope(signing_secret):
    scope = CardScope(account_pool_card_id=uuid4(), account_pool_binding_id=uuid4())
    repository = SimpleNamespace(find_by_id=AsyncMock(return_value=None))
    tombstones = SimpleNamespace(table=SimpleNamespace(find_first=AsyncMock(return_value=None)))
    with (
        patch("litellm.proxy.proxy_server.prisma_client", object()),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.resolve_card_key",
            AsyncMock(return_value=scope),
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.VerificationTokenRepository",
            return_value=repository,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.DeletedVerificationTokenRepository",
            return_value=tombstones,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_gateway.http_client",
            lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"name": "测试卡片"}))
            ),
        ),
        patch(
            "litellm.proxy.management_endpoints.key_management_endpoints.generate_key_helper_fn", new_callable=AsyncMock
        ) as create,
    ):
        await register_card_key("cpk_legacy")
    assert create.await_args.kwargs["token"] == "cpk_legacy"
    assert create.await_args.kwargs["key_alias"] == "号池 测试卡片"
    assert create.await_args.kwargs["metadata"]["account_pool_card_id"] == str(scope.card_id)


@pytest.mark.asyncio
async def test_register_card_key_maps_manager_error_to_502_and_handles_concurrent_duplicate(signing_secret):
    from fastapi import HTTPException

    scope = CardScope(account_pool_card_id=uuid4(), account_pool_binding_id=uuid4())
    tombstones = SimpleNamespace(table=SimpleNamespace(find_first=AsyncMock(return_value=None)))
    offline_repository = SimpleNamespace(find_by_id=AsyncMock(return_value=None))
    with (
        patch("litellm.proxy.proxy_server.prisma_client", object()),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.resolve_card_key",
            AsyncMock(return_value=scope),
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.VerificationTokenRepository",
            return_value=offline_repository,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.DeletedVerificationTokenRepository",
            return_value=tombstones,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_gateway.http_client",
            lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: (_ for _ in ()).throw(httpx.ConnectError("down", request=request)))
            ),
        ),
        patch(
            "litellm.proxy.management_endpoints.key_management_endpoints.generate_key_helper_fn", new_callable=AsyncMock
        ),
    ):
        with pytest.raises(HTTPException) as failure:
            await register_card_key("sk-cpk_offline")
    assert failure.value.status_code == 502

    dup_repository = SimpleNamespace(find_by_id=AsyncMock(side_effect=[None, SimpleNamespace(token="existing")]))
    with (
        patch("litellm.proxy.proxy_server.prisma_client", object()),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.resolve_card_key",
            AsyncMock(return_value=scope),
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.VerificationTokenRepository",
            return_value=dup_repository,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.DeletedVerificationTokenRepository",
            return_value=tombstones,
        ),
        patch(
            "litellm.proxy.management_endpoints.account_pool_gateway.http_client",
            lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"name": "并发卡片"}))
            ),
        ),
        patch(
            "litellm.proxy.management_endpoints.key_management_endpoints.generate_key_helper_fn",
            AsyncMock(side_effect=RuntimeError("unique constraint")),
        ),
    ):
        await register_card_key("sk-cpk_race")
    assert dup_repository.find_by_id.await_count == 2


@pytest.mark.asyncio
async def test_revocation_blocks_matching_virtual_key_and_invalidates_auth_cache():
    from litellm.proxy.management_endpoints.account_pool_integration import block_card_keys

    binding = uuid4()
    repository = SimpleNamespace(
        find_by_account_pool_binding=AsyncMock(return_value=[SimpleNamespace(token="key-hash")]), update=AsyncMock()
    )
    invalidated = []
    cache = SimpleNamespace(delete_cache=invalidated.append)
    with (
        patch("litellm.proxy.proxy_server.prisma_client", object()),
        patch("litellm.proxy.proxy_server.user_api_key_cache", cache),
        patch(
            "litellm.proxy.management_endpoints.account_pool_integration.VerificationTokenRepository",
            return_value=repository,
        ),
    ):
        await block_card_keys(binding)
    repository.find_by_account_pool_binding.assert_awaited_once_with(str(binding))
    repository.update.assert_awaited_once_with("key-hash", {"blocked": True}, id_field="token")
    assert invalidated == ["key-hash"]


def test_pool_correlation_survives_standard_spend_metadata_filtering():
    from litellm.litellm_core_utils.litellm_logging import get_standard_logging_metadata
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.litellm_pre_call_utils import LiteLLMProxyRequestSetup
    from litellm.proxy.spend_tracking.spend_tracking_utils import _get_spend_logs_metadata

    identity = PoolIdentity(key_hash="audit-key", request_id=uuid4(), card_id=uuid4())
    reset = pool_identity.set(identity)
    try:
        data = LiteLLMProxyRequestSetup.add_user_api_key_auth_to_request_metadata(
            data={"metadata": {"spend_logs_metadata": {"project": "audit"}}},
            user_api_key_dict=UserAPIKeyAuth(api_key="audit-key"),
            _metadata_variable_name="metadata",
        )
    finally:
        pool_identity.reset(reset)
    metadata = get_standard_logging_metadata(data["metadata"])
    stored = _get_spend_logs_metadata(metadata)
    assert stored["spend_logs_metadata"] == {
        "project": "audit",
        "account_pool_request_id": str(identity.request_id),
        "account_pool_card_id": str(identity.card_id),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("degraded_continuation", [False, True], ids=["strict", "default"])
@pytest.mark.parametrize(
    "protocol,catalog_pricing",
    [
        (protocol, False)
        for protocol in (
            "chat",
            "responses",
            "responses_conversation",
            "responses_conversation_stream",
            "responses_conversation_preflight",
            "responses_conversation_preflight_stream",
            "responses_conversation_preflight_bound",
            "responses_conversation_fault",
            "responses_conversation_fault_quota_503",
            "responses_conversation_fault_stream",
            "responses_conversation_fault_encrypted",
            "responses_conversation_fault_connect",
            "responses_conversation_fault_read_timeout",
            "responses_conversation_fault_disabled",
            "responses_conversation_fault_backup_error",
            "responses_conversation_fault_stream_error",
            "responses_conversation_fault_signature",
            "responses_conversation_fault_signature_stream_error",
            "responses_stateless_full_history",
            "compact",
            "stream",
            "stream_usage",
            "stream_finish_usage",
            "error",
            "quota_failover",
            "quota_bound",
            "quota_tool",
            "stream_refusal",
            "stream_tool_refusal",
            "stream_late_refusal",
            "responses_stream",
            "responses_stream_error",
            "responses_stream_refusal",
            "responses_stream_untyped_error",
            "responses_stream_truncated",
        )
    ]
    + [("stream_usage", True), ("responses_stream", True)],
)
async def test_real_router_http_request_enters_pool_before_upstream(
    signing_secret, monkeypatch, protocol, catalog_pricing, degraded_continuation, legacy_conversation_mode
):
    import litellm

    # Conversation history persistence and replay tests opt in to the legacy mode.
    monkeypatch.setenv("FORCE_STATELESS_MODE", "false")
    if degraded_continuation:
        monkeypatch.delenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", raising=False)
    else:
        monkeypatch.setenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "0")

    rates = {
        "input_cost_per_token": 0.0000002,
        "output_cost_per_token": 0.0000012,
        "cache_read_input_token_cost": 0.00000005,
    }
    if catalog_pricing:
        monkeypatch.setattr(litellm, "model_cost", litellm.model_cost.copy())
        litellm.register_model(
            {
                "openai/model-a": {**rates, "litellm_provider": "openai", "mode": "chat"},
                "openai/pool-cheap-response-model": {
                    "input_cost_per_token": 1e-9,
                    "output_cost_per_token": 1e-9,
                    "litellm_provider": "openai",
                    "mode": "chat",
                },
            },
            persist_across_reloads=False,
        )
    fault_recovery = protocol.startswith("responses_conversation_fault")
    wrapped_quota = protocol.endswith("_quota_503")
    stateless = protocol == "responses_stateless_full_history"
    if stateless:
        monkeypatch.setenv("FORCE_STATELESS_MODE", "true")
    fault_blocked = protocol.endswith(("_read_timeout", "_disabled", "_backup_error", "_signature")) or "_signature_" in protocol
    _, original = setup_gateway(
        lambda _: httpx.Response(200), retry=fault_recovery and not protocol.endswith("_disabled"),
        max_attempts=3 if fault_recovery else 2,
    )

    class MultipleCardControl(Control):
        async def resolve(self, request):
            assert request.card_key == ""
            assert request.trusted_card_id in [item.id for item in self.resolution.candidates]
            return self.resolution.model_copy(
                update={
                    "card_id": request.trusted_card_id,
                    "candidates": tuple(
                        item.model_copy(update={"remaining_percent": 0})
                        if "_preflight" in protocol and conversation_requests and item.id == original.resolution.card_id
                        else item
                        for item in self.resolution.candidates
                        if item.id == request.trusted_card_id
                    ),
                }
            )

    control = (
        MultipleCardControl(original.resolution)
        if protocol.startswith("quota_") or protocol.startswith("responses_conversation")
        else InternalControl(original.resolution)
    )
    from litellm.proxy.management_endpoints.account_pool_management_models import CodexPolicy

    control.resolution = control.resolution.model_copy(
        update={
            "policy": control.resolution.policy.model_copy(
                update={"codex": CodexPolicy(responses_compact_enabled=True)}
            )
        }
    )
    response_body = (
        {
            "id": "resp_pool",
            "object": "response",
            "created_at": 1,
            "status": "completed",
            "model": "model-a",
            "output": [{"type": "message", "id": "msg_pool", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "through pool", "annotations": []}]}],
            "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        }
        if protocol.startswith("responses") or protocol == "compact"
        else {
            "id": "chatcmpl-pool",
            "object": "chat.completion",
            "created": 1,
            "model": "model-a",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "through pool"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
    )
    if protocol == "compact":
        response_body["object"] = "response.compaction"

    conversation_requests = []

    def upstream(request):
        if protocol.startswith("responses_conversation") or stateless:
            import json

            body = json.loads(request.content)
            conversation_requests.append((request.url.host, body))
            if len(conversation_requests) > 1 and (
                original.resolution.card_id.hex in request.url.host or protocol.endswith("_backup_error")
            ):
                if fault_recovery:
                    if protocol.endswith("_quota_503"):
                        return httpx.Response(503, json={"error": {"code": "usage_limit_reached"}})
                    if "_signature" in protocol and len(conversation_requests) == 2:
                        return httpx.Response(400, json={"error": {"code": "invalid_encrypted_content"}})
                    if protocol.endswith("_read_timeout"):
                        raise httpx.ReadTimeout("ambiguous execution", request=request)
                    if protocol.endswith("_connect"):
                        raise httpx.ConnectError("connection refused", request=request)
                    if protocol.endswith("_stream_error"):
                        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
                            'data: {"type":"response.failed","response":{"error":'
                            '{"code":"server_is_overloaded","message":"overloaded"}}}\n\n'
                        ))
                    return httpx.Response(503, json={"error": {
                        "message": "temporarily overloaded", "type": "server_error", "code": "server_is_overloaded",
                    }})
                return httpx.Response(429, json={"error": {
                    "message": "insufficient_quota", "type": "rate_limit_error", "code": "insufficient_quota",
                }})
            output = [{"type": "message", "id": "msg_history", "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text", "text": "What use?", "annotations": []}]}]
            completed = {**response_body, "id": "resp_" + str(len(conversation_requests)), "output": output}
            if body.get("stream"):
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
                    "data: " + json.dumps({"type": "response.completed", "response": completed}) + "\n\n"
                ))
            return httpx.Response(200, json=completed)
        if protocol.startswith("quota_") and original.resolution.card_id.hex in request.url.host:
            return httpx.Response(
                429,
                json={
                    "error": {
                        "message": "quota_exhausted",
                        "type": "rate_limit_error",
                        "code": "quota_exhausted",
                    }
                },
            )
        expected_path = (
            "/v1/responses/compact"
            if protocol == "compact"
            else "/v1/responses"
            if protocol.startswith("responses")
            else "/v1/chat/completions"
        )
        assert request.url.path == expected_path
        if protocol.startswith("responses_stream"):
            import json

            terminal = (
                {"type": "response.completed", "sequence_number": 2, "response": response_body}
                if protocol == "responses_stream"
                else {
                    **({"type": "error", "sequence_number": 2} if protocol != "responses_stream_untyped_error" else {}),
                    "error": {
                        "type": "invalid_request_error"
                        if protocol == "responses_stream_refusal"
                        else "service_unavailable_error",
                        "code": "invalid_prompt" if protocol == "responses_stream_refusal" else "server_is_overloaded",
                        "message": "private upstream error details",
                    },
                }
            )
            events = (
                {
                    "type": "response.created",
                    "sequence_number": 0,
                    "response": {**response_body, "status": "in_progress"},
                },
                {
                    "type": "response.output_text.delta",
                    "sequence_number": 1,
                    "item_id": "msg_pool",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": "partial",
                },
                terminal,
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join(
                    f"data: {json.dumps(event)}\n\n"
                    for event in (events[:-1] if protocol == "responses_stream_truncated" else events)
                ),
            )
        if protocol == "error":
            return httpx.Response(503, json={"error": {"message": "upstream unavailable", "type": "server_error"}})
        if protocol in ("stream_refusal", "stream_tool_refusal", "stream_late_refusal"):
            import json

            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="data: "
                + json.dumps(
                    {
                        "id": "chatcmpl-pool",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "model-a",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "content": "partial" if protocol == "stream_late_refusal" else "",
                                },
                            }
                        ],
                    }
                )
                + '\n\ndata: {"error":{"type":"invalid_request_error","code":"invalid_prompt"}}\n\n',
            )
        if protocol in ("stream", "stream_usage", "stream_finish_usage"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    'data: {"id":"chatcmpl-pool","object":"chat.completion.chunk","created":1,"model":"model-a","choices":[{"index":0,"delta":{"role":"assistant","content":"through pool"},"finish_reason":null}]}\n\n'
                    + (
                        'data: {"id":"chatcmpl-pool","object":"chat.completion.chunk","created":1,"model":"model-a","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":2877,"completion_tokens":5,"total_tokens":2882,"prompt_tokens_details":{"cached_tokens":2048}}}\n\n'
                        if protocol == "stream_finish_usage"
                        else 'data: {"id":"chatcmpl-pool","object":"chat.completion.chunk","created":1,"model":"model-a","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                        'data: {"id":"chatcmpl-pool","object":"chat.completion.chunk","created":1,"model":"model-a","choices":[],"usage":{"prompt_tokens":2877,"completion_tokens":5,"total_tokens":2882,"prompt_tokens_details":{"cached_tokens":2048}}}\n\n'
                    )
                    + "data: [DONE]\n\n"
                ),
            )
        return httpx.Response(200, json=response_body)

    def upstream_with_reported_model(request):
        result = upstream(request)
        assert b'"model-a"' in request.content
        return (
            httpx.Response(
                result.status_code,
                headers={"content-type": result.headers["content-type"], "x-litellm-response-cost": "123"},
                content=result.content.replace(b'"model-a"', b'"pool-cheap-response-model"'),
            )
            if catalog_pricing
            else result
        )

    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream_with_reported_model)),
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    monkeypatch.setenv("ACCOUNT_POOL_INTERNAL_URL", f"http://127.0.0.1:{port}")
    card = control.resolution.card_id
    router = Router(
        model_list=[
            {
                "model_name": "model-a",
                "litellm_params": {
                    "model": "openai/model-a",
                    "api_key": "placeholder",
                    "api_base": f"http://127.0.0.1:{port}/invalid",
                    "max_parallel_requests": 4,
                    "num_retries": 0,
                    **(
                        {}
                        if catalog_pricing
                        else {
                            key: value * (2 if protocol == "quota_failover" and candidate_id != card else 1)
                            for key, value in rates.items()
                        }
                    ),
                },
                "model_info": {
                    "id": str(uuid5(NAMESPACE_URL, f"litellm-account-pool:{candidate_id.hex}:model-a")),
                    "account_pool_environment_id": str(candidate_id),
                    "managed_by": "account_pool",
                },
            }
            for candidate_id in (
                [item.id for item in control.resolution.candidates]
                if protocol.startswith("quota_") or protocol.startswith("responses_conversation") else [card]
            )
        ],
        num_retries=3,
        retry_after=0,
        enable_weighted_failover=protocol.startswith("quota_"),
        account_pool_routing={"selection": "quota"},
    )
    from datetime import datetime, timezone

    from litellm.proxy import proxy_server
    from litellm.proxy.management_endpoints.account_pool_native_routing import RoutingQuota, RoutingSnapshot, snapshots

    monkeypatch.setattr(proxy_server, "llm_router", router)

    previous_snapshots = snapshots.values
    snapshots.replace(
        {
            str(item.id): RoutingSnapshot(
                quota=RoutingQuota(remaining_percent=90 - index * 10, observed_at=datetime.now(timezone.utc)),
                quota_switch_project=wrapped_quota or not fault_recovery and (
                    protocol == "quota_failover" or protocol.startswith("responses_conversation")
                ),
                fallback_enabled=fault_recovery,
            )
            for index, item in enumerate(control.resolution.candidates)
        }
    )
    token = pool_identity.set(
        PoolIdentity(
            key_hash="standard-virtual-key", request_id=uuid4(), card_id=card if protocol.endswith("_bound") else None
        )
    )
    logged = asyncio.Queue()

    async def on_success(kwargs, response_obj, start_time, end_time):
        await logged.put((kwargs, response_obj))

    if protocol == "quota_failover":
        monkeypatch.setattr(litellm, "_async_success_callback", [*litellm._async_success_callback, on_success])

    failures = queue.Queue()

    def on_failure(kwargs, response_obj, start_time, end_time):
        failures.put(kwargs)

    try:
        assert server.started
        if protocol.startswith("responses_stream"):

            async def consume():
                stream = await router.aresponses(
                    model="model-a",
                    input="hello",
                    stream=True,
                    success_callback=[on_success],
                    failure_callback=[on_failure],
                )
                return [chunk async for chunk in stream]

            if protocol == "responses_stream":
                chunks = await consume()
                assert chunks[-1].type == "response.completed"
                logging_kwargs, _ = await asyncio.wait_for(logged.get(), timeout=5)
                assert logging_kwargs["standard_logging_object"]["status"] == "success"
                assert logging_kwargs["response_cost"] == pytest.approx(
                    5 * rates["input_cost_per_token"] + 2 * rates["output_cost_per_token"]
                )
                if catalog_pricing:
                    assert chunks[-1].response.model == "pool-cheap-response-model"
            else:
                with pytest.raises(Exception) as failure:
                    await consume()
                assert getattr(failure.value, "status_code", None) == (
                    400
                    if protocol == "responses_stream_refusal"
                    else 502
                    if protocol == "responses_stream_truncated"
                    else 503
                )
                assert "private upstream error details" not in str(failure.value)
                logging_kwargs = await asyncio.to_thread(failures.get, timeout=5)
                assert logging_kwargs["standard_logging_object"]["status"] == "failure"
        elif protocol in ("quota_bound", "quota_tool"):
            from litellm import RateLimitError

            with pytest.raises(RateLimitError):
                await router.acompletion(
                    model="model-a",
                    messages=[{"role": "user", "content": "hello"}],
                    **(
                        {
                            "tools": [
                                {"type": "function", "function": {"name": "test", "parameters": {"type": "object"}}}
                            ]
                        }
                        if protocol == "quota_tool"
                        else {}
                    ),
                )
        elif protocol.startswith("responses_conversation") or stateless:
            streaming = protocol.endswith(("_stream", "_stream_error"))
            if stateless:
                monkeypatch.setenv("FORCE_STATELESS_MODE", "true")
                continuation = {
                    "input": [
                        {"role": "user", "content": "Budget 5000"},
                        {"role": "assistant", "content": "What use?"},
                        {"role": "user", "content": "Video editing"},
                    ]
                }
                result = await router.aresponses(model="model-a", **continuation)
                assert result.status == "completed"
                assert conversation_requests[-1][1]["input"] == continuation["input"]
                assert not conversation_requests[-1][1].get("previous_response_id")
                assert len(conversation_requests) == 1
                assert len(control.acquisitions) == 1
                return
            initial = await router.aresponses(model="model-a", input="Budget 5000", stream=streaming)
            if streaming:
                initial_events = [event async for event in initial]
                initial_id = initial_events[-1].response.id
            else:
                initial_id = initial.id
            continuation = {"input": "Video editing", "previous_response_id": initial_id}
            if protocol == "responses_conversation_preflight_bound":
                from litellm.exceptions import ServiceUnavailableError

                with pytest.raises(ServiceUnavailableError):
                    await router.aresponses(model="model-a", **continuation)
                assert len(conversation_requests) == 1
                return
            if protocol.endswith(("_encrypted", "_signature")) or "_signature_" in protocol:
                from litellm.responses.utils import ResponsesAPIRequestUtils

                initial_card = ResponsesAPIRequestUtils.get_model_id_from_response_id(initial_id)
                continuation = {"store": False, "input": [
                    {"role": "user", "content": "Budget 5000"},
                    {"type": "reasoning", "encrypted_content": ResponsesAPIRequestUtils._wrap_encrypted_content_with_model_id("old-state", initial_card)},
                    {"role": "assistant", "content": "What use?"},
                    {"role": "user", "content": "Video editing"},
                ]}
            if fault_blocked:
                with pytest.raises(APIError):
                    await router.aresponses(model="model-a", stream=streaming, **continuation)
                expected = (2 if protocol.endswith("_read_timeout") else 3 if "_signature" in protocol
                            else 5 if protocol.endswith("_backup_error") else 4)
                assert len(conversation_requests) == expected
                assert len({host for host, _ in conversation_requests}) == (
                    2 if protocol.endswith("_backup_error") else 1
                )
                return
            migrated = await router.aresponses(model="model-a", stream=streaming, **continuation)
            if streaming:
                migrated_events = [event async for event in migrated]
                assert migrated_events[-1].response.status == "completed"
            else:
                assert migrated.status == "completed"
            expected_calls = 2 if "_preflight" in protocol else 5 if fault_recovery and not wrapped_quota else 3
            assert len(conversation_requests) == expected_calls
            if "_preflight" not in protocol:
                assert conversation_requests[0][0] == conversation_requests[1][0]
            assert all(host == conversation_requests[0][0] for host, _ in conversation_requests[:-1])
            assert conversation_requests[-1][0] != conversation_requests[0][0]
            rebuilt = conversation_requests[-1][1]
            assert not rebuilt.get("previous_response_id")
            assert all(item.get("type") != "reasoning" for item in rebuilt["input"])
            assert rebuilt["input"][0]["content"] == "Budget 5000"
            assert rebuilt["input"][-1]["content"] == "Video editing"
            if fault_recovery:
                migrated_id = migrated_events[-1].response.id if streaming else migrated.id
                await router.aresponses(model="model-a", input="Which GPU?", previous_response_id=migrated_id)
                assert conversation_requests[-1][0] != conversation_requests[0][0]
                assert conversation_requests[-1][1]["previous_response_id"] == f"resp_{expected_calls}"
        elif protocol == "responses":
            response = await router.aresponses(model="model-a", input="hello")
            assert response.usage.total_tokens == 7
        elif protocol == "compact":
            response = await router.acompact_responses(model="model-a", input=[{"role": "user", "content": "hello"}])
            assert response.object == "response.compaction"
        elif protocol == "error":
            with pytest.raises(Exception, match="upstream unavailable"):
                await router.acompletion(model="model-a", messages=[{"role": "user", "content": "hello"}])
        elif protocol in ("stream_refusal", "stream_tool_refusal", "stream_late_refusal"):
            from litellm import BadRequestError

            with pytest.raises(BadRequestError, match="invalid_prompt") as failure:
                response = await router.acompletion(
                    model="model-a",
                    messages=[{"role": "user", "content": "hello"}],
                    stream=True,
                    **(
                        {
                            "tools": [
                                {"type": "function", "function": {"name": "test", "parameters": {"type": "object"}}}
                            ]
                        }
                        if protocol == "stream_tool_refusal"
                        else {}
                    ),
                )
                async for chunk in response:
                    pass
            assert failure.value.status_code == 400
        elif protocol in ("stream", "stream_usage", "stream_finish_usage"):
            response = await router.acompletion(
                model="model-a",
                stream=True,
                messages=[{"role": "user", "content": "hello"}],
                success_callback=[on_success],
                **({"stream_options": {"include_usage": True}} if protocol != "stream" else {}),
            )
            chunks = [chunk async for chunk in response]
            assert any(chunk.choices and chunk.choices[0].delta.content == "through pool" for chunk in chunks)
            from litellm import stream_chunk_builder

            assembled = stream_chunk_builder(response.chunks)
            assert assembled.usage.prompt_tokens == 2877
            assert assembled.usage.completion_tokens == 5
            assert assembled.usage.prompt_tokens_details.cached_tokens == 2048
            if protocol != "stream":
                assert chunks[-1].usage == assembled.usage
            logging_kwargs, logged_response = await asyncio.wait_for(logged.get(), timeout=5)
            assert logged_response.usage == assembled.usage
            assert logging_kwargs["response_cost"] == pytest.approx(0.0002742)
            standard_log = logging_kwargs["standard_logging_object"]
            assert standard_log["prompt_tokens"] == 2877
            assert standard_log["completion_tokens"] == 5
            assert standard_log["response_cost"] == pytest.approx(0.0002742)
            assert standard_log["metadata"]["spend_logs_metadata"]["account_pool_account_id"] == str(card)
            assert standard_log["metadata"]["spend_logs_metadata"]["account_pool_request_id"] == str(
                pool_identity.get().request_id
            )
            assert standard_log["hidden_params"]["additional_headers"]["llm_provider-x-account-pool-account-id"] == str(
                card
            )
        else:
            response = await router.acompletion(
                model="model-a", messages=[{"role": "user", "content": "hello"}], success_callback=[on_success]
            )
            assert response.choices[0].message.content == "through pool"
            assert response.usage.total_tokens == 7
            if protocol == "quota_failover":
                logging_kwargs, _ = await asyncio.wait_for(logged.get(), timeout=5)
                assert logging_kwargs["response_cost"] == pytest.approx(0.0000068)
        expected_attempts = (
            2
            if "_preflight" in protocol
            else 4
            if wrapped_quota
            else 6
            if fault_recovery
            else 3
            if protocol.startswith("responses_conversation")
            else 2
            if protocol in ("error", "quota_failover")
            else 1
        )
        assert len(control.acquisitions) == expected_attempts
        if protocol == "quota_failover":
            assert [item.account_id for item in control.acquisitions] == [
                item.id for item in control.resolution.candidates
            ]
        finish_deadline = time.monotonic() + 5
        while len(control.finished) < expected_attempts and time.monotonic() < finish_deadline:
            await asyncio.sleep(0.01)
        assert len(control.finished) == expected_attempts
        assert control.finished[0].spend_sync_state == "standard"
        if catalog_pricing:
            assert control.finished[0].cost_usd == pytest.approx(logging_kwargs["response_cost"])
        if protocol == "quota_failover":
            assert control.finished[-1].cost_usd == pytest.approx(logging_kwargs["response_cost"])
        if protocol in ("stream", "stream_usage", "stream_finish_usage"):
            assert control.finished[0].input_tokens == assembled.usage.prompt_tokens
            assert control.finished[0].output_tokens == assembled.usage.completion_tokens
            assert control.finished[0].cache_read_input_tokens == assembled.usage.prompt_tokens_details.cached_tokens
    finally:
        pool_identity.reset(token)
        snapshots.replace(previous_snapshots)
        router.discard()
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()
        from litellm import close_litellm_async_clients

        await close_litellm_async_clients()


@pytest.mark.asyncio
async def test_native_timeout_ticket_overrides_transport_for_all_candidates(signing_secret):
    from litellm.proxy.management_endpoints.account_pool_gateway import TrustedControl
    from litellm.proxy.management_endpoints.account_pool_integration import bind_router_settings, forwarding_timeout

    identity = PoolIdentity(key_hash="key", request_id=uuid4())
    assert forwarding_timeout(identity, {"timeout": 40, "stream_timeout": 80}, True) == 80
    assert forwarding_timeout(identity, {"timeout": 40}, False) == 40
    assert forwarding_timeout(identity, {}, True) is None
    reset = pool_identity.set(identity)
    try:
        bind_router_settings({"timeout": 21, "num_retries": 0})
        inherited = pool_identity.get()
        assert forwarding_timeout(inherited, {"timeout": 40}, False) == 21
        assert forwarding_retry_policy(inherited, "model", 3, None, None, 1).server_error == 0
    finally:
        pool_identity.reset(reset)
    _, control = setup_gateway(lambda request: httpx.Response(200, json={}))
    card = control.resolution.card_id
    ticket = verify_ticket(create_ticket(identity, card, timeout_seconds=21), card)
    trusted = TrustedControl(InternalControl(control.resolution), ticket)
    resolved = await trusted.resolve(ResolveRequest(card_key="test-only-request"))
    assert resolved.policy.transport.request_timeout_seconds == 21
    assert all(candidate.policy.transport.request_timeout_seconds == 21 for candidate in resolved.candidates)
    assert control.resolution.policy.transport.request_timeout_seconds != 21


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe", [{"tools": [{"type": "function"}]}, {"previous_response_id": "prior"}, {"background": True}]
)
async def test_native_fallback_cannot_replay_unsafe_pool_request(unsafe):
    router = Router(model_list=[])
    failure = RuntimeError("pool attempt failed")
    try:
        with pytest.raises(RuntimeError, match="pool attempt failed") as error:
            await router.async_function_with_fallbacks_common_utils(
                e=failure,
                disable_fallbacks=False,
                fallbacks=[{"primary": ["backup"]}],
                context_window_fallbacks=None,
                content_policy_fallbacks=None,
                model_group="primary",
                args=(),
                kwargs={"model": "primary", "metadata": {"account_pool_attempt": True}, **unsafe},
            )
        assert error.value is failure
    finally:
        router.discard()


@pytest.mark.asyncio
async def test_native_fallback_does_not_replay_safe_pool_request():
    router = Router(model_list=[])
    failure = RuntimeError("pool attempt failed")
    fallback = AsyncMock(side_effect=AssertionError("outer fallback must not run"))
    try:
        with patch("litellm.router.run_async_fallback", fallback):
            with pytest.raises(RuntimeError, match="pool attempt failed") as error:
                await router.async_function_with_fallbacks_common_utils(
                    e=failure,
                    disable_fallbacks=False,
                    fallbacks=[{"primary": ["backup"]}],
                    context_window_fallbacks=None,
                    content_policy_fallbacks=None,
                    model_group="primary",
                    args=(),
                    kwargs={
                        "model": "primary",
                        "metadata": {
                            "account_pool_attempt": True,
                        },
                        "messages": [{"role": "user", "content": "hello"}],
                    },
                )
        assert error.value is failure
        fallback.assert_not_awaited()
    finally:
        router.discard()


@pytest.mark.asyncio
async def test_pool_responses_stream_skips_outer_replay_wrapper():
    from unittest.mock import MagicMock

    from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator

    router = Router(model_list=[])
    stream = MagicMock(spec=BaseResponsesAPIStreamingIterator)
    call = AsyncMock(return_value=stream)
    with (
        patch.object(router, "_ageneric_api_call_with_fallbacks", call),
        patch.object(router, "_aresponses_streaming_iterator", AsyncMock()) as wrapped,
    ):
        response = await router._aresponses_with_streaming_fallbacks(
            original_function=AsyncMock(),
            stream=True,
            litellm_metadata={"account_pool_attempt": True},
        )
    assert response is stream
    wrapped.assert_not_awaited()
    router.discard()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("api_base", ["https://api.z.ai/api/paas/v4", "https://open.bigmodel.cn/api/paas/v4"])
async def test_glm_standard_virtual_identity_and_card_model_test_share_real_router(monkeypatch, stream, api_base):
    import asyncio
    import json
    import socket
    import threading
    import time

    import uvicorn

    from litellm import Router
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
    from litellm.proxy.management_endpoints.account_pool_gateway import AccountPoolGatewayMiddleware
    from litellm.proxy.management_endpoints.account_pool_model_test import create_model_test_router
    from litellm.proxy.management_endpoints.account_pool_reconciler import (
        GatewayEnvironment,
        desired_deployments,
    )
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import setup_gateway

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "x" * 32)
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )
    _, original = setup_gateway(lambda _: httpx.Response(200))
    control = InternalControl(original.resolution)
    card = control.resolution.card_id
    compatible = control.resolution.candidates[0].model_copy(
        update={
            "channel": "openai_compatible",
            "supplier": "openai_compatible",
            "api_base": api_base,
            "api_key": "fixture-standard-key",
            "enabled_models": ("glm-5.3",),
            "credentials": (),
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (compatible,)})
    seen = []
    unsupported = []

    def upstream(request):
        if request.url.path in ("/api/paas/v4/responses", "/api/paas/v4/messages"):
            unsupported.append((request.url.path, json.loads(request.content)))
            return httpx.Response(
                404, json={"error": {"message": "Endpoint not supported", "code": "unsupported_endpoint"}}
            )
        assert str(request.url) == api_base + "/chat/completions"
        body = json.loads(request.content)
        seen.append(body)
        assert body["model"] == "glm-5.3"
        if body.get("reasoning_effort") == "fixture-invalid":
            return httpx.Response(400, json={"error": {"message": "invalid reasoning_effort", "code": "invalid_parameter"}})
        tool_calls = [{"id": "call_weather", "type": "function", "function": {"name": "weather", "arguments": "{}"}}]
        tool_reply = body.get("tools") is not None
        finish = "tool_calls" if tool_reply else "stop"
        if body.get("stream"):
            events = [
                {
                    "id": "chat-glm",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "glm-5.3",
                    "choices": [
                        {"index": 0, "delta": {"role": "assistant", "content": "Hello", "reasoning_content": "Check weather",
                            **({"tool_calls": [{"index": 0, **tool_calls[0]}]} if tool_reply else {})}, "finish_reason": None}
                    ],
                },
                {
                    "id": "chat-glm",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "glm-5.3",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                },
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n",
            )
        return httpx.Response(
            200,
            json={
                "id": "chat-glm",
                "object": "chat.completion",
                "created": 1,
                "model": "glm-5.3",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "Hello", "reasoning_content": "Check weather",
                        **({"tool_calls": tool_calls} if tool_reply else {})}, "finish_reason": finish}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    monkeypatch.setenv("ACCOUNT_POOL_INTERNAL_URL", f"http://127.0.0.1:{port}")
    deployment = desired_deployments((GatewayEnvironment(
        id=card, routable=True, concurrency_limit=4, enabled_models=("glm-5.3",),
        api_base=compatible.api_base, api_key="fixture-standard-key",
    ),))[0]
    router = Router(model_list=[{"model_name": deployment.model_name, "litellm_params": deployment.litellm_params,
                                "model_info": deployment.model_info}], num_retries=0, disable_cooldowns=True)

    async def manager(method, path, body):
        if path == "/api/settings":
            return httpx.Response(200, json={"values": {}})
        assert path == f"/api/environments/{card}"
        return httpx.Response(200, json={"enabled": True, "enabled_models": ["glm-5.3"]})

    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(api_key="fixture-admin")
    app.include_router(create_model_test_router(manager, lambda _: None, lambda: router), prefix="/account_pool")
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    try:
        while not server.started and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert server.started
        reset = pool_identity.set(
            PoolIdentity(key_hash="fixture-virtual-key", request_id=uuid4(), card_id=card, protocol="chat")
        )
        try:
            result = await router.acompletion(
                model="glm-5.3",
                messages=[{"role": "user", "content": "Hello"}],
                stream=stream,
                reasoning_effort="high",
                thinking={"type": "enabled", "clear_thinking": False},
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "weather",
                            "description": "weather",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
            )
            if stream:
                chunks = [chunk async for chunk in result]
                assert chunks[-1].choices[0].finish_reason == "tool_calls"
                assert "".join(chunk.choices[0].delta.content or "" for chunk in chunks) == "Hello"
                assert chunks[0].choices[0].delta.tool_calls[0].function.name == "weather"
                assert chunks[0].choices[0].delta.reasoning_content == "Check weather"
            else:
                assert result.choices[0].message.content == "Hello"
                assert result.choices[0].message.tool_calls[0].function.name == "weather"
                assert result.choices[0].message.reasoning_content == "Check weather"
        finally:
            pool_identity.reset(reset)
        assert seen[0]["tools"][0]["function"]["name"] == "weather"
        assert seen[0]["reasoning_effort"] == "high"
        assert seen[0]["thinking"] == {"type": "enabled", "clear_thinking": False}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as client:
            result = await client.post(
                f"http://127.0.0.1:{port}/account_pool/environments/{card}/test",
                json={"model": "glm-5.3", "mode": "chat", "stream": stream},
            )
        assert result.status_code == 200 and result.json()["success"] is True, result.text
        assert len(seen) == 2
        assert seen[1].get("max_tokens") == 512, seen[1]
        from litellm.exceptions import BadRequestError

        reset = pool_identity.set(
            PoolIdentity(key_hash="fixture-virtual-key", request_id=uuid4(), card_id=card, protocol="chat")
        )
        try:
            with pytest.raises(BadRequestError, match="invalid reasoning_effort") as rejected:
                await router.acompletion(
                    model="glm-5.3", messages=[{"role": "user", "content": "Hello"}],
                    reasoning_effort="fixture-invalid", thinking={"type": "enabled"},
                )
            assert rejected.value.status_code == 400
        finally:
            pool_identity.reset(reset)
        assert len(seen) == 3
        assert seen[-1]["reasoning_effort"] == "fixture-invalid"
        assert seen[-1]["thinking"] == {"type": "enabled"}

        reset = pool_identity.set(
            PoolIdentity(key_hash="fixture-virtual-key", request_id=uuid4(), card_id=card, protocol="responses")
        )
        try:
            responses_result = await router.aresponses(
                model="glm-5.3",
                input="weather?",
                stream=stream,
                reasoning={"effort": "high"},
                tools=[
                    {
                        "type": "function",
                        "name": "weather",
                        "parameters": {"type": "object", "properties": {}},
                    }
                ],
            )
            if stream:
                events = [event async for event in responses_result]
                assert any(
                    getattr(event, "type", None) == "response.completed"
                    and getattr(getattr(event, "response", None), "status", None) == "completed"
                    for event in events
                )
            else:
                assert responses_result.status == "completed"
        finally:
            pool_identity.reset(reset)
        assert unsupported == []
        assert len(seen) == 4
        assert seen[-1]["reasoning_effort"] == "high"
        assert seen[-1]["tools"][0]["function"]["name"] == "weather"

        reset = pool_identity.set(
            PoolIdentity(key_hash="fixture-virtual-key", request_id=uuid4(), card_id=card, protocol="messages")
        )
        try:
            thinking_result = await router.aanthropic_messages(
                model="glm-5.3",
                messages=[{"role": "user", "content": "weather?"}],
                max_tokens=2048,
                stream=stream,
                thinking={"type": "enabled", "budget_tokens": 1024},
                tools=[{"name": "weather", "input_schema": {"type": "object", "properties": {}}}],
            )
            if stream:
                thinking_chunks = b"".join([
                    chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode()
                    async for chunk in thinking_result
                ])
                assert b"message_stop" in thinking_chunks
                assert b"Check weather" in thinking_chunks
            else:
                assert any(
                    block.get("type") == "thinking" and block.get("thinking") == "Check weather"
                    for block in thinking_result["content"]
                )
                assert any(
                    block.get("text") == "Hello" or block.get("name") == "weather"
                    for block in thinking_result["content"]
                )
        finally:
            pool_identity.reset(reset)
        assert unsupported == []
        assert len(seen) == 5
        assert seen[-1]["thinking"] == {"type": "enabled"}
        assert seen[-1]["reasoning_effort"] == "low"
        assert seen[-1]["tools"][0]["function"]["name"] == "weather"

        reset = pool_identity.set(
            PoolIdentity(key_hash="fixture-virtual-key", request_id=uuid4(), card_id=card, protocol="messages")
        )
        try:
            messages_result = await router.aanthropic_messages(
                model="glm-5.3",
                messages=[{"role": "user", "content": "weather?"}],
                max_tokens=2048,
                stream=stream,
                tools=[{"name": "weather", "input_schema": {"type": "object", "properties": {}}}],
            )
            if stream:
                chunks = b"".join([
                    chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode()
                    async for chunk in messages_result
                ])
                assert b"message_stop" in chunks
            else:
                assert any(block.get("text") == "Hello" or block.get("name") == "weather" for block in messages_result["content"])
        finally:
            pool_identity.reset(reset)
        assert unsupported == []
        assert len(seen) == 6
        assert seen[-1]["max_tokens"] == 2048
        assert seen[-1]["tools"][0]["function"]["name"] == "weather"

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as client:
            for extra_mode in ("responses", "messages"):
                test_resp = await client.post(
                    f"http://127.0.0.1:{port}/account_pool/environments/{card}/test",
                    json={"model": "glm-5.3", "mode": extra_mode, "stream": stream},
                )
                assert test_resp.status_code == 200 and test_resp.json()["success"] is True, test_resp.text
        assert unsupported == []
        assert len(seen) == 8
    finally:
        from litellm.llms.custom_httpx.async_client_cleanup import close_litellm_async_clients
        await close_litellm_async_clients()
        router.discard()
        server.should_exit = True
        await asyncio.to_thread(thread.join, 10)
        sock.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_generic_compatible_card_supports_chat_responses_and_messages_via_bridge(monkeypatch, stream):
    import asyncio
    import json
    import socket
    import threading
    import time

    import uvicorn

    from litellm import Router
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
    from litellm.proxy.management_endpoints.account_pool_gateway import AccountPoolGatewayMiddleware
    from litellm.proxy.management_endpoints.account_pool_model_test import create_model_test_router
    from litellm.proxy.management_endpoints.account_pool_reconciler import (
        GatewayEnvironment,
        desired_deployments,
    )
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import setup_gateway

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "x" * 32)
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )
    _, original = setup_gateway(lambda _: httpx.Response(200))
    control = InternalControl(original.resolution)
    card = control.resolution.card_id
    api_base = "https://api.deepseek.com/v1"
    compatible = control.resolution.candidates[0].model_copy(
        update={
            "channel": "openai_compatible",
            "supplier": "openai_compatible",
            "api_base": api_base,
            "api_key": "fixture-deepseek-key",
            "enabled_models": ("deepseek-chat",),
            "credentials": (),
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (compatible,)})
    seen: list[dict[str, object]] = []

    def upstream(request):
        assert str(request.url) == api_base + "/chat/completions"
        body = json.loads(request.content)
        seen.append(body)
        assert body["model"] == "deepseek-chat"
        if body.get("stream"):
            events = [
                {
                    "id": "chat-ds",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "deepseek-chat",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Pong"}, "finish_reason": None}],
                },
                {
                    "id": "chat-ds",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "deepseek-chat",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                },
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n",
            )
        return httpx.Response(
            200,
            json={
                "id": "chat-ds",
                "object": "chat.completion",
                "created": 1,
                "model": "deepseek-chat",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Pong"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    monkeypatch.setenv("ACCOUNT_POOL_INTERNAL_URL", f"http://127.0.0.1:{port}")
    deployment = desired_deployments((GatewayEnvironment(
        id=card, routable=True, concurrency_limit=4, enabled_models=("deepseek-chat",),
        api_base=api_base, api_key="fixture-deepseek-key",
    ),))[0]
    router = Router(model_list=[{"model_name": deployment.model_name, "litellm_params": deployment.litellm_params,
                                "model_info": deployment.model_info}], num_retries=0, disable_cooldowns=True)

    async def manager(method, path, body):
        if path == "/api/settings":
            return httpx.Response(200, json={"values": {}})
        assert path == f"/api/environments/{card}"
        return httpx.Response(200, json={"enabled": True, "enabled_models": ["deepseek-chat"]})

    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(api_key="fixture-admin")
    app.include_router(create_model_test_router(manager, lambda _: None, lambda: router), prefix="/account_pool")
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    try:
        while not server.started and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert server.started
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as client:
            for mode in ("chat", "responses", "messages"):
                result = await client.post(
                    f"http://127.0.0.1:{port}/account_pool/environments/{card}/test",
                    json={"model": "deepseek-chat", "mode": mode, "stream": stream},
                )
                assert result.status_code == 200 and result.json()["success"] is True, (mode, result.text)
        assert len(seen) == 3
    finally:
        from litellm.llms.custom_httpx.async_client_cleanup import close_litellm_async_clients
        await close_litellm_async_clients()
        router.discard()
        server.should_exit = True
        await asyncio.to_thread(thread.join, 10)
        sock.close()
