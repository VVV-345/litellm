"""本文件验证卡片网关的鉴权隔离、重试边界、流式转发和租约释放。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Final, Literal
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from starlette.websockets import WebSocket

from litellm.proxy.management_endpoints.account_pool_gateway import AccountPoolGatewayMiddleware, session_hash
from litellm.proxy.management_endpoints.account_pool_gateway_client import ControlError
from litellm.proxy.management_endpoints.account_pool_gateway_contracts import (
    AcquireRejected,
    AcquireRequest,
    Candidate,
    CandidateModelQuota,
    CandidateQuotaWindow,
    FinishRequest,
    GatewayCredential,
    Lease,
    Resolution,
    ResolveRequest,
)
from litellm.proxy.management_endpoints.account_pool_management_models import (
    AccountPolicy,
    CodexPolicy,
    ModelAlias,
    RoutingPolicy,
    TransportPolicy,
)
from litellm.proxy.management_endpoints.account_pool_routing import Rejected, plan_rank, routes, upstream_url
from litellm.proxy.management_endpoints.account_pool_websocket import (
    UpstreamWebSocket,
    WebSocketDialRequest,
    forward_websocket,
)

_KEY: Final = "cpk_" + "test-only-" * 5
_DONE_WITH_OUTPUT: Final = b'data: {"type":"response.completed","response":{"status":"completed","output":[{"content":"ok"}]}}\n\n'


@pytest.fixture
def compatible_identity_http(monkeypatch):
    from litellm.proxy.management_endpoints.account_pool_integration import INTERNAL_PREFIX, PoolIdentity, create_ticket

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "only-for-tests-" * 4)
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )

    def forward(base, endpoint, body, stable, protect, card_id, internal=False, verified=False):
        seen = []

        def upstream(request):
            seen.append(request)
            return httpx.Response(200, json={"id": "fixture", "model": "model-a"})

        client, control = setup_gateway(upstream)
        policy = AccountPolicy.model_validate({"compatible_identity": {
            "stable_client_identity": stable, "protect_user_identifiers": protect,
            **({"custom_metadata_verified": True} if verified else {}),
        }})
        account = candidate(card_id).model_copy(update={
            "channel": "openai_compatible", "supplier": "openai_compatible", "api_base": base,
            "headers": (("User-Agent", "card-specific-client"),), "policy": policy,
        })
        control.resolution = control.resolution.model_copy(update={"card_id": card_id, "candidates": (account,)})
        key = _KEY
        if internal:
            class TrustedTestControl(Control):
                async def resolve(self, request):
                    assert request.trusted_card_id == card_id
                    return self.resolution

            trusted = TrustedTestControl(control.resolution)
            app = FastAPI()
            app.add_middleware(
                AccountPoolGatewayMiddleware, control_factory=lambda _: trusted,
                client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
            )
            client = TestClient(app)
            endpoint = INTERNAL_PREFIX + str(card_id) + endpoint
            key = create_ticket(PoolIdentity(key_hash="fixture-caller", request_id=uuid4()), card_id)
        with client:
            response = client.post(endpoint, json=body, headers={"Authorization": f"Bearer {key}", "User-Agent": "inbound"})
        assert response.status_code == 200 and len(seen) == 1, response.text
        assert seen[0].headers["authorization"] == "Bearer internal-secret"
        return seen[0].headers.get_list("user-agent"), json.loads(seen[0].content)

    return forward


@pytest.mark.parametrize("internal", [False, True])
@pytest.mark.parametrize("stable,protect", [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize("base,path,verified,pseudonyms", [
    ("https://open.bigmodel.cn/api/paas/v4", "/v1/chat/completions", True, False),
    ("https://api.z.ai/api/coding/paas/v4", "/v1/chat/completions", True, False),
    ("https://opencode.ai/zen/v1", "/v1/chat/completions", False, False),
    ("https://opencode.ai/zen/v1", "/v1/chat/completions", True, True),
    ("https://compatible.test/v1", "/v1/responses", False, False),
    ("https://compatible.test/v1", "/v1/responses", True, True),
    ("https://compatible.test/v1", "/v1/messages", True, False),
])
def test_compatible_identity_http_wire(compatible_identity_http, base, path, verified, pseudonyms, stable, protect, internal):
    private = {name: "private-" + name for name in (
        "user_api_key_user_id", "account_pool_card_id", "account_pool_environment_id", "litellm_device_id", "litellm_user_id",
    )}
    public = {"user_id": "provider-session", "device_id": "vendor", "card_id": "business", "custom": "keep"}
    schema = {"type": "object", "properties": {"litellm_device_id": {"type": "string"}}}
    if path.endswith("messages"):
        request_fields = {
            "messages": [{"role": "assistant", "content": [{"type": "thinking", "thinking": "prior", "signature": "signed"}]},
                         {"role": "user", "content": "keep"}], "max_tokens": 64,
            "tools": [{"name": "read", "input_schema": schema}],
        }
    elif path.endswith("responses"):
        request_fields = {
            "previous_response_id": "resp_previous", "input": [{"type": "reasoning", "encrypted_content": "signed"}],
            "user": "end-user", "safety_identifier": "stable-safety", "prompt_cache_key": "same-cache",
            "tools": [{"type": "function", "name": "read", "parameters": schema}],
        }
    else:
        request_fields = {
            "messages": [{"role": "user", "content": "keep"}],
            "tools": [{"type": "function", "function": {"name": "read", "parameters": schema}}],
            **({"user": "end-user", "safety_identifier": "stable-safety"} if "opencode" in base else {"user_id": "provider-user"}),
        }
    body = {
        "model": "model-a", "metadata": {**public, **private}, "litellm_metadata": {"trace": "internal"},
        **request_fields,
    }
    agents, sent = compatible_identity_http(base, path, body, stable, protect, uuid4(), internal, verified)
    assert agents == ["LiteLLM-Account-Pool" if stable else "card-specific-client"]
    assert "litellm_metadata" not in sent
    assert {k: v for k, v in sent.items() if k != "metadata"} == {
        k: v for k, v in body.items() if k not in ("metadata", "litellm_metadata")
    }
    metadata = sent["metadata"]
    expect_pseudonyms = protect and pseudonyms
    assert {k: metadata[k] for k in public} == public
    assert set(metadata) == (set(public) | set(private) if expect_pseudonyms else set(public))
    if expect_pseudonyms:
        assert all(isinstance(metadata[k], str) and metadata[k] and v not in metadata[k] for k, v in private.items())


def test_compatible_identity_http_restarts_and_disabled_policy(compatible_identity_http):
    base, path, card = "https://compatible.test/v1", "/v1/chat/completions", uuid4()
    body = {"model": "model-a", "metadata": {"litellm_user_id": "alpha", "custom": "keep"}, "messages": []}

    def send(identifier, payload, protect=True):
        return compatible_identity_http(base, path, payload, False, protect, identifier, verified=True)[1]

    alias = send(card, body)["metadata"]["litellm_user_id"]
    assert alias != "alpha" and send(card, body)["metadata"]["litellm_user_id"] == alias
    assert send(uuid4(), body)["metadata"]["litellm_user_id"] != alias
    assert send(card, {**body, "metadata": {"litellm_user_id": "beta", "custom": "keep"}})["metadata"]["litellm_user_id"] != alias
    disabled_sent = send(card, body, False)
    assert disabled_sent["metadata"] == {"custom": "keep"}
    bare = {"model": "model-a", "messages": []}
    assert send(card, bare) == bare
    for restricted_base, restricted_path in (
        ("https://api.z.ai/api/coding/paas/v4", path), (base, "/v1/messages"),
    ):
        sent = compatible_identity_http(restricted_base, restricted_path, body, False, True, card)[1]
        assert sent["metadata"] == {"custom": "keep"}


def test_compatible_identity_http_returns_503_when_signing_key_is_unconfigured(monkeypatch):
    monkeypatch.delenv("ACCOUNT_POOL_MANAGER_TOKEN", raising=False)
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )
    client, control = setup_gateway(lambda _: pytest.fail("unconfigured signing key must not call upstream"))
    card_id = control.resolution.card_id
    policy = AccountPolicy.model_validate({
        "compatible_identity": {"protect_user_identifiers": True, "custom_metadata_verified": True},
    })
    account = candidate(card_id).model_copy(update={
        "channel": "openai_compatible",
        "supplier": "openai_compatible",
        "api_base": "https://compatible.test/v1",
        "policy": policy,
    })
    control.resolution = control.resolution.model_copy(update={"candidates": (account,)})
    with client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={"model": "model-a", "metadata": {"litellm_user_id": "alpha"}, "messages": []},
        )
    assert response.status_code == 503
    assert len(control.acquisitions) == len(control.finished) == 1


@pytest.mark.parametrize("stable,protect,verified", [
    (False, False, False),
    (True, False, False),
    (False, True, False),
    (True, True, True),
])
def test_compatible_identity_strips_sdk_and_private_gateway_headers_and_extra_metadata(
    monkeypatch, stable, protect, verified
):
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "only-for-tests-" * 4)
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "fixture", "model": "model-a"})

    client, control = setup_gateway(upstream)
    policy = AccountPolicy.model_validate({
        "compatible_identity": {
            "stable_client_identity": stable,
            "protect_user_identifiers": protect,
            "custom_metadata_verified": verified,
        }
    })
    account = candidate(control.resolution.card_id).model_copy(update={
        "channel": "openai_compatible",
        "supplier": "openai_compatible",
        "api_base": "https://compatible.test/v1",
        "headers": (("User-Agent", "card-custom-ua"), ("X-Card-Custom", "keep-card")),
        "policy": policy,
    })
    control.resolution = control.resolution.model_copy(update={"candidates": (account,)})
    extra_private = {
        "user_api_key_hash": "hash-secret",
        "user_api_key_user_email": "alice@example.test",
        "user_api_key_team_id": "team-1",
        "user_api_key_alias": "alias-1",
        "account_pool_request_id": "req-1",
        "spend_logs_metadata": {"secret": "internal"},
    }
    body = {
        "model": "model-a",
        "metadata": {"litellm_user_id": "alpha", "custom": "keep", **extra_private},
        "messages": [{"role": "user", "content": "hi"}],
    }
    inbound_headers = {
        "Authorization": f"Bearer {_KEY}",
        "User-Agent": "inbound-ua",
        "x-stainless-os": "Windows",
        "x-stainless-lang": "python",
        "originator": "codex_cli_rs",
        "x-app": "cursor",
        "x-litellm-session-id": "gw-sess-1",
        "x-session-affinity": "aff-1",
    }
    with client:
        response = client.post("/v1/chat/completions", headers=inbound_headers, json=body)
    assert response.status_code == 200 and len(seen) == 1
    out_headers = {k.lower(): v for k, v in seen[0].headers.raw}
    out_names = {k.lower().decode() for k, _ in seen[0].headers.raw}
    assert seen[0].headers.get("x-card-custom") == "keep-card"
    assert seen[0].headers.get_list("user-agent") == ["LiteLLM-Account-Pool" if stable else "card-custom-ua"]
    for sdk_header in ("x-stainless-os", "x-stainless-lang", "originator", "x-app"):
        assert (sdk_header not in out_names) is stable
    for gw_header in ("x-litellm-session-id", "x-session-affinity"):
        assert gw_header not in out_names
    assert "litellm_metadata" not in json.loads(seen[0].content)
    sent_metadata = json.loads(seen[0].content)["metadata"]
    assert sent_metadata["custom"] == "keep"
    for key in extra_private:
        assert key not in sent_metadata
    if protect and verified:
        assert sent_metadata["litellm_user_id"] != "alpha"
    else:
        assert "litellm_user_id" not in sent_metadata
    assert out_headers is not None


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("internal", [False, True])
def test_rejected_reasoning_lineage_skips_only_known_ciphertext_on_later_turns(stream, internal, monkeypatch):
    captured = []

    def upstream(request):
        body = json.loads(request.content)
        captured.append(body)
        rejected = any(item.get("encrypted_content") == "old-rejected" for item in body["input"])
        if not stream:
            return httpx.Response(400, json={"error": {"code": "invalid_encrypted_content"}}) if rejected else httpx.Response(200, json={"id": "ok"})
        event = {"type": "error", "error": {"code": "invalid_encrypted_content"}} if rejected else {"type": "response.completed", "response": {"id": "ok", "output": [{"content": "ok"}]}}
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=f"data: {json.dumps(event)}\n\n")

    client, control = setup_gateway(upstream)
    endpoint = "/v1/responses"
    authorization = f"Bearer {_KEY}"
    if internal:
        from litellm.proxy.management_endpoints.account_pool_integration import (
            INTERNAL_PREFIX,
            PoolIdentity,
            create_ticket,
        )

        monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
        class InternalControl(Control):
            async def resolve(self, request):
                assert request.trusted_card_id == self.resolution.card_id
                return self.resolution

        control = InternalControl(control.resolution)
        app = FastAPI()
        app.add_middleware(
            AccountPoolGatewayMiddleware, control_factory=lambda _: control,
            client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
        )
        client = TestClient(app)
        endpoint = INTERNAL_PREFIX + str(control.resolution.card_id) + endpoint
        authorization = "Bearer " + create_ticket(PoolIdentity(key_hash="caller", request_id=uuid4()), control.resolution.card_id)
    old = {"type": "reasoning", "encrypted_content": "old-rejected"}
    new = {"type": "reasoning", "encrypted_content": "new-valid"}
    base = {"model": "model-a", "stream": stream, "store": False, "input": [{"role": "user", "content": "Keep"}, old]}
    headers = {"Authorization": authorization, "session-id": "lineage-session"}
    with client:
        assert client.post(endpoint, headers=headers, json=base).status_code == 200
        assert client.post(endpoint, headers=headers, json={**base, "input": [*base["input"], new]}).status_code == 200
        assert len(captured) == 3
        assert captured[-1]["input"] == [{"role": "user", "content": "Keep"}, new]
        assert client.post(endpoint, headers={**headers, "session-id": "different-session"}, json=base).status_code == 200
    assert len(captured) == 5
    assert captured[-2]["input"] == base["input"]


@pytest.mark.parametrize("signed", [False, True])
def test_gateway_slow_first_event_is_not_limited_by_retry_deadline(signed):
    import time

    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(0.08)
            yield b'data: {"type":"response.output_text.delta","delta":"within request timeout"}\n\n'
            yield b'data: {"type":"response.completed","response":{"id":"ok","output":[{"content":"ok"}]}}\n\n'

    client, _ = setup_gateway(lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=SlowStream()), retry=True)

    @client.app.middleware("http")
    async def short_retry_budget(request, call_next):
        request.state.account_pool_retry_deadline = time.time() + 0.04
        return await call_next(request)

    items = [{"role": "user", "content": "Keep"}]
    if signed:
        items.append({"type": "reasoning", "encrypted_content": "valid"})
    with client:
        result = client.post("/v1/responses", headers={"Authorization": f"Bearer {_KEY}"}, json={"model": "model-a", "stream": True, "input": items})
    assert "within request timeout" in result.text


@pytest.mark.parametrize("param,expected", [(None, None), ("input[1].encrypted_content", "second"), ("input.2.encrypted_content", "first")])
def test_signature_lineage_records_only_uniquely_identified_ciphertext(param, expected):
    from litellm.proxy.management_endpoints.account_pool_signature import SignatureLineage

    lineage = SignatureLineage()
    payload = {"input": [{"role": "user", "content": "Keep"},
                         {"type": "reasoning", "encrypted_content": "first"},
                         {"type": "reasoning", "encrypted_content": "second"},
                         {"type": "compaction", "encrypted_content": "opaque compaction"}]}
    lineage.remember("scope", payload, {"error": {"code": "invalid_encrypted_content", "param": param}})
    cleaned = lineage.clean("scope", payload)
    if expected is None:
        assert cleaned is None
        assert not lineage.entries
    else:
        assert [item["encrypted_content"] for item in cleaned["input"] if item.get("type") == "reasoning"] == [expected]
        assert cleaned["input"][-1] == payload["input"][-1]
        assert lineage.clean("other scope", payload) is None
        assert "first" not in repr(lineage.entries)
        assert "second" not in repr(lineage.entries)


def test_signature_lineage_expires_and_bounds_hash_only_state():
    from litellm.proxy.management_endpoints.account_pool_signature import SignatureLineage

    clock = [0.0]
    lineage = SignatureLineage(lambda: clock[0])
    error = {"code": "invalid_encrypted_content"}
    for index in range(1025):
        lineage.remember("scope", {"input": [{"type": "reasoning", "encrypted_content": f"cipher-{index}"}]}, error)
    assert len(lineage.entries) == 1024
    assert lineage.clean("scope", {"input": [{"type": "reasoning", "encrypted_content": "cipher-0"}]}) is None
    assert all(len(scope) == 5 and len(digest) == 64 for scope, digest in lineage.entries)
    clock[0] = 3601.0
    assert lineage.clean("scope", {"input": [{"type": "reasoning", "encrypted_content": "cipher-1024"}]}) is None


def test_signature_lineage_without_session_does_not_skip_future_rejections():
    captured = []

    def upstream(request):
        body = json.loads(request.content)
        captured.append(body)
        rejected = any(item.get("type") == "reasoning" for item in body["input"])
        return httpx.Response(400, json={"error": {"code": "invalid_encrypted_content"}}) if rejected else httpx.Response(200, json={"id": "ok"})

    client, _ = setup_gateway(upstream)
    payload = {"model": "model-a", "input": [{"role": "user", "content": "Keep"}, {"type": "reasoning", "encrypted_content": "old"}]}
    with client:
        for _ in range(2):
            assert client.post("/v1/responses", headers={"Authorization": f"Bearer {_KEY}"}, json=payload).status_code == 200
    assert len(captured) == 4
    assert captured[0] == captured[2] == payload


@pytest.mark.parametrize("reason", ["quota_exhausted", "model_unavailable", "subscription_expired"])
def test_preflight_reports_typed_account_failure_without_upstream_attempt(reason: str) -> None:
    client, control = setup_gateway(lambda _: pytest.fail("preflight must not call upstream"))
    changes = (
        {"remaining_percent": 0}
        if reason == "quota_exhausted"
        else {"enabled_models": ("other-model",)}
        if reason == "model_unavailable"
        else {"subscription_active_until": datetime.now(timezone.utc) - timedelta(minutes=1)}
    )
    control.resolution = control.resolution.model_copy(
        update={"candidates": tuple(account.model_copy(update=changes) for account in control.resolution.candidates)}
    )
    with client:
        result = client.post("/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"})
    assert result.status_code == (429 if reason == "quota_exhausted" else 503)
    assert result.json()["error"]["code"] == "account_pool_" + reason
    assert result.headers["x-account-pool-preflight"] == "rejected"
    assert control.acquisitions == []


def test_upstream_failure_is_not_marked_preflight() -> None:
    def upstream(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": "invalid_request_error", "message": "bad input"}})

    client, _ = setup_gateway(upstream, retry=True, max_attempts=2)
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == 400
    assert result.headers["x-account-pool-failure"] == "request_rejected"
    assert "x-account-pool-preflight" not in result.headers


def test_model_cooldown_rejection_returns_429() -> None:
    client, control = setup_gateway(lambda _: pytest.fail("cooldown must not call upstream"), retry=True, max_attempts=2)
    control.model_cooldown_account_ids = frozenset(account.id for account in control.resolution.candidates)
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == 429
    assert result.json()["error"]["code"] == "account_pool_model_cooldown"
    assert result.headers["x-account-pool-failure"] == "account_unavailable"
    assert result.headers["retry-after"] == "1"
    assert result.headers["x-account-pool-preflight"] == "rejected"
    assert [item.account_id for item in control.acquisitions] == [
        account.id for account in control.resolution.candidates
    ]


def test_runtime_cooldown_rejection_returns_503() -> None:
    client, control = setup_gateway(lambda _: pytest.fail("cooldown must not call upstream"), retry=True, max_attempts=2)
    control.cooldown_account_ids = frozenset(account.id for account in control.resolution.candidates)
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "account_pool_account_unavailable"
    assert result.headers["x-account-pool-preflight"] == "rejected"


def test_internal_forward_model_cooldown_stays_503(monkeypatch) -> None:
    from litellm.proxy.management_endpoints.account_pool_integration import INTERNAL_PREFIX, PoolIdentity, create_ticket

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    _, original = setup_gateway(lambda _: pytest.fail("cooldown must not call upstream"), max_attempts=1)
    resolution = original.resolution.model_copy(update={"candidates": original.resolution.candidates[:1]})

    class InternalControl(Control):
        async def resolve(self, request: ResolveRequest) -> Resolution:
            return self.resolution

    control = InternalControl(resolution)
    control.model_cooldown_account_ids = frozenset({resolution.candidates[0].id})
    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(500))
        ),
    )
    ticket = create_ticket(
        PoolIdentity(key_hash="virtual-key", request_id=uuid4(), protocol="responses"),
        resolution.card_id,
    )
    with TestClient(app) as client:
        response = client.post(
            INTERNAL_PREFIX + str(resolution.card_id) + "/v1/responses",
            json={"model": "model-a", "input": "hi"},
            headers={"Authorization": "Bearer " + ticket},
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "account_pool_account_unavailable"


@pytest.mark.parametrize("quota", [False, True])
def test_quota_switches_immediately_but_transient_429_retries_same_card(quota: bool) -> None:
    calls = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if len(calls) == 1:
            return httpx.Response(
                429, json={"error": {"code": "usage_limit_reached" if quota else "rate_limit_exceeded"}}
            )
        return httpx.Response(200, json={"id": "resp_success"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=2)
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == 200
    assert len(calls) == 2
    assert (calls[0] != calls[1]) is quota
    assert control.finished[0].switched_account is quota
    assert quota or control.finished[0].model_cooldown_seconds == 0


def test_account_pool_quota_rejection_switches_cards() -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if len(calls) == 1:
            return httpx.Response(
                503,
                json={"error": {"type": "account_pool_error", "code": "account_pool_quota_exhausted"}},
            )
        return httpx.Response(200, json={"id": "resp_success"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=2)
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == 200
    assert len(calls) == 2 and calls[0] != calls[1]
    assert control.finished[0].failure_reason == "quota_exhausted"
    assert control.finished[0].model_cooldown_seconds == 60
    assert control.finished[0].switched_account


@pytest.mark.parametrize("stream", [False, True])
def test_stateful_quota_failure_requests_conversation_recovery(stream: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    from litellm.proxy.management_endpoints.account_pool_integration import (
        INTERNAL_PREFIX,
        PoolIdentity,
        conversation_replay,
        create_ticket,
    )

    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if stream:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content='data: {"type":"response.failed","response":{"error":{"code":"usage_limit_reached"}}}\n\n',
            )
        return httpx.Response(503, json={"error": {"code": "usage_limit_reached"}})

    _, original = setup_gateway(upstream, retry=True, max_attempts=1)

    class InternalControl(Control):
        async def resolve(self, request: ResolveRequest) -> Resolution:
            assert request.trusted_card_id == self.resolution.card_id
            return self.resolution

    control = InternalControl(original.resolution)
    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    replay_token = conversation_replay.set("safe")
    try:
        ticket = create_ticket(
            PoolIdentity(key_hash="caller", request_id=uuid4(), card_id=control.resolution.card_id),
            control.resolution.card_id,
        )
    finally:
        conversation_replay.reset(replay_token)

    with TestClient(app) as client:
        result = client.post(
            INTERNAL_PREFIX + str(control.resolution.card_id) + "/v1/responses",
            json={
                "model": "model-a",
                "previous_response_id": "resp_old",
                "input": [{"role": "user", "content": "continue"}],
                **({"stream": True} if stream else {}),
            },
            headers={"Authorization": "Bearer " + ticket},
        )

    assert result.status_code == (429 if stream else 503)
    assert len(calls) == 1
    assert result.headers["x-account-pool-rebuild"] == "retry-exhausted"


def test_failover_rebuildable_allows_client_tools_without_signed_state() -> None:
    from litellm.proxy.management_endpoints.account_pool_retry import failover_rebuildable

    tools = [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]
    assert failover_rebuildable({"model": "model-a", "input": [{"role": "user", "content": "hi"}], "tools": tools})
    assert failover_rebuildable({"model": "model-a", "input": "hi", "tools": tools})
    assert not failover_rebuildable({"model": "model-a", "previous_response_id": "resp_old", "input": "hi"})
    assert failover_rebuildable(
        {
            "model": "model-a",
            "input": [
                {"type": "additional_tools", "role": "developer", "tools": tools},
                {"role": "user", "content": "hi"},
            ],
        }
    )
    assert not failover_rebuildable({"model": "model-a", "input": [{"type": "unknown_control"}, {"role": "user", "content": "hi"}]})
    assert not failover_rebuildable({"model": "model-a", "tools": [{"type": "web_search"}]})


def test_quota_failure_with_client_tools_switches_cards() -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"code": "usage_limit_reached"}})
        return httpx.Response(200, json={"id": "resp_success"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=2)
    with client:
        result = client.post(
            "/v1/responses",
            json={
                "model": "model-a",
                "input": [{"role": "user", "content": "hello"}],
                "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
            },
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 200
    assert len(calls) == 2 and calls[0] != calls[1]
    assert control.finished[0].failure_reason == "quota_exhausted"
    assert control.finished[0].switched_account


def test_quota_failure_strips_foreign_reasoning_on_next_card() -> None:
    requests: list[tuple[str, dict[str, object]]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.host, json.loads(request.content)))
        if len(requests) == 1:
            return httpx.Response(429, json={"error": {"code": "usage_limit_reached"}})
        if len(requests) == 2:
            return httpx.Response(400, json={"error": {"code": "thinking_signature_invalid"}})
        return httpx.Response(200, json={"id": "resp_success"})

    tools = [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]
    payload = {
        "model": "model-a",
        "input": [
            {"role": "user", "content": "first"},
            {"type": "reasoning", "summary": [], "encrypted_content": "foreign"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "continue"},
        ],
        "tools": tools,
    }
    client, control = setup_gateway(upstream, retry=True, max_attempts=2)
    with client:
        result = client.post("/v1/responses", json=payload, headers={"Authorization": f"Bearer {_KEY}"})
    assert result.status_code == 200
    assert len(requests) == 3
    assert requests[1][0] != requests[0][0]
    assert requests[2][0] == requests[1][0]
    assert all(item.get("type") != "reasoning" for item in requests[2][1]["input"])
    assert requests[2][1]["tools"] == tools


def test_cooling_card_with_client_tools_fails_over() -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json={"id": "resp_success"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=2)
    first = control.resolution.candidates[0].id
    second = control.resolution.candidates[1].id
    control.cooldown_account_ids = frozenset({first})
    with client:
        result = client.post(
            "/v1/responses",
            json={
                "model": "model-a",
                "input": [{"role": "user", "content": "hello"}],
                "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
            },
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 200
    assert [item.account_id for item in control.acquisitions] == [first, second]
    assert len(calls) == 1


def test_unknown_control_item_does_not_fail_over() -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(429, json={"error": {"code": "usage_limit_reached"}})

    client, control = setup_gateway(upstream, retry=True, max_attempts=2)
    with client:
        result = client.post(
            "/v1/responses",
            json={
                "model": "model-a",
                "input": [
                    {"type": "unknown_control"},
                    {"role": "user", "content": "hello"},
                ],
                "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
            },
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 429
    assert len(calls) == 1


@pytest.mark.parametrize("quota", [False, True])
def test_stream_quota_switches_but_transient_limit_retries_before_output(quota: bool) -> None:
    calls = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        error = {"type": "error", "code": "usage_limit_reached" if quota else "rate_limit_exceeded"}
        content = (
            'data: {"type":"response.created","response":{"id":"discard-me"}}\n\n'
            + "data: "
            + json.dumps(error)
            + "\n\n"
            if len(calls) == 1
            else 'data: {"type":"response.output_text.delta","delta":"OK"}\n\ndata: {"type":"response.completed"}\n\n'
        )
        return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=2)
    with client:
        result = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello", "stream": True},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 200
    assert result.text.count("response.completed") == 1
    assert "discard-me" not in result.text
    assert len(calls) == 2
    assert (calls[0] != calls[1]) is quota
    assert control.finished[0].failure_reason == ("quota_exhausted" if quota else "rate_limit")
    assert control.finished[0].model_cooldown_seconds == (60 if quota else 0)


def test_unknown_reserved_quota_is_not_reported_as_confirmed_exhaustion() -> None:
    client, control = setup_gateway(lambda _: httpx.Response(200, json={"id": "resp_probe", "output": [{"content": "ok"}]}))
    control.resolution = control.resolution.model_copy(
        update={
            "policy": AccountPolicy(routing=RoutingPolicy(quota_reserve_percent=10)),
        }
    )
    with client:
        result = client.post("/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"})
    assert result.status_code == 200
    assert result.json()["id"] == "resp_probe"
    assert "x-account-pool-failure" not in result.headers


@pytest.mark.parametrize("code,status", [("auth_unavailable", 503), ("model_not_found", 400), ("model_cooldown", 429)])
def test_cliproxy_unavailable_model_skips_same_card_retry(code: str, status: int) -> None:
    calls = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return (
            httpx.Response(status, json={"error": {"code": code}}, headers={"retry-after": "300"})
            if len(calls) == 1
            else httpx.Response(200, json={"id": "resp_success"})
        )

    client, control = setup_gateway(upstream, retry=True, max_attempts=3)
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == 200
    assert len(calls) == 2 and calls[0] != calls[1]
    assert control.finished[0].switched_account


@pytest.mark.parametrize("safe", [False, True])
def test_connect_failure_marks_safe_failover_but_read_timeout_does_not(safe: bool) -> None:
    def upstream(request: httpx.Request) -> httpx.Response:
        raise (httpx.ConnectError("unreachable") if safe else httpx.ReadTimeout("unknown upstream completion"))

    client, control = setup_gateway(upstream, retry=True, max_attempts=1)
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == (502 if safe else 504)
    assert (result.headers.get("x-account-pool-failure") == "upstream_unavailable") is safe
    assert (result.headers.get("x-account-pool-rebuild") == "retry-exhausted") is safe
    assert len(control.acquisitions) == (2 if safe else 1)


def test_connect_failure_records_redacted_transport_error_detail_and_proxy(monkeypatch) -> None:
    from contextlib import asynccontextmanager

    import litellm.proxy.management_endpoints.account_pool_gateway_forwarder as forwarder

    @asynccontextmanager
    async def mock_upstream_client(client: httpx.AsyncClient, _proxy: str | None):
        yield client

    monkeypatch.setattr(forwarder, "upstream_client", mock_upstream_client)

    def upstream(request: httpx.Request) -> httpx.Response:
        root_cause = OSError(
            "[Errno -2] Name or service not known via http://secretuser:secretpass@host.docker.internal:7891 key=internal-secret"
        )
        raise httpx.ConnectError("All connection attempts failed", request=request) from root_cause

    client, control = setup_gateway(upstream, retry=False, max_attempts=1)
    proxy_candidate: Final = control.resolution.candidates[0].model_copy(
        update={
            "credentials": (
                GatewayCredential(
                    api_key="internal-secret",
                    proxy_url="http://secretuser:secretpass@host.docker.internal:7891",
                ),
            ),
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (proxy_candidate,)})

    with client:
        result = client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {_KEY}"},
        )

    assert result.status_code == 502
    assert result.json() == {"error": {"message": "Upstream connection or response failed"}}
    detail: Final = control.finished[0].detail or ""
    assert "dns_resolution_failed" in detail
    assert "ConnectError <- OSError" in detail
    assert "proxy=host.docker.internal:7891" in detail
    assert "secretuser" not in detail
    assert "secretpass" not in detail
    assert "internal-secret" not in detail


@pytest.mark.asyncio
async def test_expired_shared_retry_deadline_does_not_start_another_upstream_attempt() -> None:
    import time

    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import forward

    _, control = setup_gateway(lambda _: httpx.Response(200))

    async def receive():
        await asyncio.Event().wait()

    request = Request(
        {
            "type": "http",
            "path": "/v1/responses",
            "method": "POST",
            "headers": [],
            "query_string": b"",
            "asgi": {"spec_version": "2.4"},
        },
        receive,
    )
    request.state.account_pool_retry_deadline = time.time() - 1
    messages = []

    async def send(message):
        messages.append(message)

    selected = routes(control.resolution, "model-a", request.url.path, Headers())
    assert not isinstance(selected, Rejected)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={}))) as client:
        await forward(
            request,
            {"model": "model-a", "input": "hello"},
            _KEY,
            None,
            control.resolution,
            selected,
            control,
            client,
            send,
        )
    assert control.acquisitions == []
    assert messages[0]["status"] == 503
    assert b"retry_deadline_exceeded" in b"".join(message.get("body", b"") for message in messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed_seconds,expected_status", [(150, 200), (605, 503)])
async def test_non_explicit_retry_deadline_honors_600s_request_timeout(elapsed_seconds: int, expected_status: int) -> None:
    import time

    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import forward

    _, control = setup_gateway(lambda _: httpx.Response(200, json={"id": "ok"}), retry=True, max_attempts=2)
    control.resolution = control.resolution.model_copy(
        update={
            "policy": control.resolution.policy.model_copy(
                update={"transport": control.resolution.policy.transport.model_copy(update={"request_timeout_seconds": 600})}
            ),
            "candidates": tuple(
                item.model_copy(
                    update={
                        "policy": item.policy.model_copy(
                            update={"transport": item.policy.transport.model_copy(update={"request_timeout_seconds": 600})}
                        )
                    }
                )
                for item in control.resolution.candidates
            ),
        }
    )

    async def receive():
        await asyncio.Event().wait()

    request = Request(
        {
            "type": "http",
            "path": "/v1/responses",
            "method": "POST",
            "headers": [],
            "query_string": b"",
            "asgi": {"spec_version": "2.4"},
        },
        receive,
    )
    started = time.time() - elapsed_seconds
    request.state.account_pool_request_started_at = started
    request.state.account_pool_retry_deadline = started + 120
    request.state.account_pool_retry_deadline_explicit = False
    messages = []

    async def send(message):
        messages.append(message)

    selected = routes(control.resolution, "model-a", request.url.path, Headers())
    assert not isinstance(selected, Rejected)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"id": "ok"}))) as client:
        await forward(
            request,
            {"model": "model-a", "input": "hello"},
            _KEY,
            None,
            control.resolution,
            selected,
            control,
            client,
            send,
        )
    assert messages[0]["status"] == expected_status
    if expected_status == 503:
        assert control.acquisitions == []
        assert b"retry_deadline_exceeded" in b"".join(message.get("body", b"") for message in messages)
    else:
        assert len(control.acquisitions) == 1


def test_retry_after_beyond_remaining_budget_stops_without_sleeping_or_rotating() -> None:
    client, control = setup_gateway(
        lambda _: httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}}, headers={"retry-after": "300"}),
        retry=True,
        max_attempts=3,
    )
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "retry_deadline_exceeded"
    assert len(control.acquisitions) == 1
    assert control.finished[0].retry_after_seconds == 300


def test_cloudflare_1010_stays_on_the_same_account_without_cooldown() -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            403,
            json={"cloudflare_error": True, "code": 1010, "error_name": "browser_signature_banned"},
            headers={"retry-after": "60"},
        )

    client, control = setup_gateway(upstream, retry=True, max_attempts=3)
    with client:
        result = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 403
    assert len(calls) == 1
    assert len(control.acquisitions) == 1
    assert control.acquisitions[0].account_id.hex in calls[0]
    assert len(control.finished) == 1
    finished: Final = control.finished[0]
    assert finished.failure_reason == "upstream_unavailable"
    assert finished.upstream_code == "cloudflare_1010"
    assert finished.switched_account is False
    assert finished.retryable is False
    assert finished.model_cooldown_seconds == 0
    assert finished.retry_after_seconds == 0


def test_plain_text_cloudflare_1010_stays_on_the_same_account_without_cooldown() -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(403, content=b"\nError Code: 1010\n", headers={"retry-after": "60"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=3)
    with client:
        result = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 403
    assert len(calls) == 1
    assert len(control.acquisitions) == 1
    assert control.acquisitions[0].account_id.hex in calls[0]
    finished: Final = control.finished[0]
    assert finished.failure_reason == "upstream_unavailable"
    assert finished.upstream_code == "cloudflare_1010"
    assert finished.switched_account is False
    assert finished.model_cooldown_seconds == 0
    assert finished.retry_after_seconds == 0


def test_plain_forbidden_403_stays_account_unavailable() -> None:
    client, control = setup_gateway(lambda _: httpx.Response(403, content=b"forbidden"), retry=True, max_attempts=2)
    with client:
        result = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 403
    assert control.finished[0].failure_reason == "account_unavailable"
    assert control.finished[0].upstream_code != "cloudflare_1010"


@pytest.mark.parametrize(
    "headers,body,expected",
    [
        ({"retry-after": "6"}, {"error": {"code": "server_is_overloaded"}}, 6),
        (
            {},
            {
                "error": {"code": "server_is_overloaded"},
                "response": {"error": {"headers": {"retry-after-ms": "7000"}}},
            },
            7,
        ),
        ({"retry-after": "60"}, {"error": {"code": "server_is_overloaded"}}, 8),
    ],
)
def test_capacity_shed_retry_after_stays_on_the_same_account(monkeypatch, headers, body, expected) -> None:
    slept: list[float] = []

    async def instant(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.asyncio.sleep",
        instant,
    )
    calls: list[int] = []

    def upstream(_: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503, json=body, headers=headers)
        return httpx.Response(200, json={"id": "ok"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=3)
    with client:
        result = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 200
    assert control.finished[0].retry_after_seconds == expected
    assert control.finished[0].failure_reason == "upstream_unavailable"
    assert control.finished[0].model_cooldown_seconds == 0
    assert control.finished[0].switched_account is False
    assert len(control.acquisitions) == 2
    assert control.acquisitions[0].account_id == control.acquisitions[1].account_id
    assert control.acquisitions[1].routing_reason == "same_account_retry"
    assert slept == [float(expected)]


def test_stream_quota_retains_upstream_reset_without_replaying_output() -> None:
    body = (
        'data: {"type":"response.output_text.delta","delta":"already sent"}\n\n'
        'data: {"type":"error","code":"usage_limit_reached","resets_in_seconds":321}\n\n'
    )
    client, control = setup_gateway(
        lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body),
        retry=True,
    )
    with client:
        result = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello", "stream": True},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 200 and result.text.count("already sent") == 1
    assert len(control.acquisitions) == 1
    assert control.finished[0].failure_reason == "quota_exhausted"
    assert control.finished[0].model_cooldown_seconds == 321


def test_upstream_cannot_spoof_gateway_failover_headers_for_rejected_request() -> None:
    client, control = setup_gateway(
        lambda _: httpx.Response(
            503,
            json={"error": {"code": "cyber_policy"}},
            headers={
                "x-account-pool-failure": "quota_exhausted",
                "x-account-pool-rebuild": "retry-exhausted",
            },
        ),
        retry=True,
    )
    with client:
        result = client.post("/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"})
    assert result.headers["x-account-pool-failure"] == "request_rejected"
    assert "x-account-pool-rebuild" not in result.headers
    assert len(control.acquisitions) == 1


def test_concurrency_exhaustion_is_typed_without_claiming_upstream_quota() -> None:
    client, control = setup_gateway(lambda _: pytest.fail("unavailable lease must not reach upstream"), retry=True)
    control.exhausted = True
    with client:
        result = client.post("/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"})
    assert result.status_code == 503
    assert result.headers["x-account-pool-failure"] == "account_unavailable"
    assert result.json()["error"]["code"] == "account_pool_account_unavailable"
    assert control.finished == []
    assert result.headers["retry-after"] == "1"
    assert len(control.acquisitions) == 2 * len(control.resolution.candidates)


@pytest.mark.parametrize("detail,status,checks", [
    ("Card configuration changed", 200, 2),
    ("Account configuration changed", 200, 2),
    ({"reason": "session"}, 409, 1),
    ({"reason": "configuration"}, 409, 1),
])
def test_version_conflict_refreshes_only_before_sending(monkeypatch, detail, status, checks) -> None:
    from litellm.proxy.management_endpoints.account_pool_gateway_client import ManagerControl

    client, control = setup_gateway(lambda _: httpx.Response(200, json={"output": [{"content": "ok"}]}))
    original = control.acquire
    seen = []

    async def conflict(request):
        seen.append(request.card_version)
        if len(seen) == 1:
            control.resolution = control.resolution.model_copy(update={"card_version": 2})
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: httpx.Response(409, json={"detail": detail})
            )) as http:
                return await ManagerControl(http, "https://manager.test", "fixture").acquire(request)
        return await original(request)

    monkeypatch.setattr(control, "acquire", conflict)
    with client:
        response = client.post("/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"})
    assert response.status_code == status
    assert seen == [1, 2][:checks]
    assert len(control.finished) == int(status == 200)


def test_brief_concurrency_wait_rechecks_admission_without_replaying(monkeypatch) -> None:
    client, control = setup_gateway(lambda _: httpx.Response(200, json={"output": [{"content": "ok"}]}))
    control.exhausted = True
    acquire = control.acquire

    async def release_after_rejection(request):
        lease = await acquire(request)
        control.exhausted = False
        return lease

    monkeypatch.setattr(control, "acquire", release_after_rejection)
    with client:
        response = client.post("/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"})
    assert response.status_code == 200
    assert [item.attempt for item in control.acquisitions] == [1, 1]
    assert len(control.finished) == 1


@pytest.mark.asyncio
async def test_retry_window_does_not_cut_off_a_successful_active_stream() -> None:
    import time

    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import forward

    class Upstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.output_text.delta","delta":"working"}\n\n'
            await asyncio.sleep(0.3)
            yield _DONE_WITH_OUTPUT

    _, control = setup_gateway(lambda _: httpx.Response(200))

    async def receive():
        await asyncio.Event().wait()

    request = Request(
        {
            "type": "http",
            "path": "/v1/responses",
            "method": "POST",
            "headers": [],
            "query_string": b"",
            "asgi": {"spec_version": "2.4"},
        },
        receive,
    )
    request.state.account_pool_retry_deadline = time.time() + 0.15
    messages = []

    async def send(message):
        messages.append(message)

    selected = routes(control.resolution, "model-a", request.url.path, Headers())
    assert not isinstance(selected, Rejected)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Upstream()),
        )
    ) as client:
        await forward(
            request,
            {"model": "model-a", "input": "hello", "stream": True},
            _KEY,
            None,
            control.resolution,
            selected,
            control,
            client,
            send,
        )
    assert b"response.completed" in b"".join(message.get("body", b"") for message in messages)
    assert control.finished[0].http_status == 200


@pytest.mark.parametrize("code", ["context_length_exceeded", "cyber_policy", "content_policy_violation"])
def test_wrapped_request_rejection_never_retries_or_cools_account(code: str) -> None:
    client, control = setup_gateway(lambda _: httpx.Response(503, json={"error": {"code": code}}), retry=True)
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == 503
    assert len(control.acquisitions) == 1
    assert control.finished[0].model_cooldown_seconds == 0


@pytest.mark.asyncio
async def test_stream_bootstrap_bounds_buffer_and_replays_every_byte() -> None:
    from litellm.proxy.management_endpoints.account_pool_retry import StreamBootstrap

    oversized: Final = b": ping\n\n" * (4 * 1024 * 1024 // 8 + 1) + b"data: [DONE]\n\n"

    async def chunks():
        yield oversized

    bootstrap: Final = StreamBootstrap(chunks())
    await bootstrap.prepare()
    assert bootstrap.buffer.tell() == 4 * 1024 * 1024
    assert bootstrap.limit_reason == "preflight_limit"
    assert b"".join([chunk async for chunk in bootstrap.replay()]) == oversized
    await bootstrap.close()


@pytest.mark.asyncio
async def test_stream_bootstrap_timeout_keeps_pending_success_for_replay() -> None:
    from litellm.proxy.management_endpoints.account_pool_retry import StreamBootstrap

    ready = asyncio.Event()
    done = _DONE_WITH_OUTPUT

    async def chunks():
        await ready.wait()
        yield done

    bootstrap = StreamBootstrap(chunks(), responses_api=True)
    try:
        await bootstrap.prepare(asyncio.get_running_loop().time() + 0.01)
        assert bootstrap.limit_reason == "preflight_timeout"
        ready.set()
        assert b"".join([chunk async for chunk in bootstrap.replay()]) == done
    finally:
        await bootstrap.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [17, 1000000])
@pytest.mark.parametrize("kind", ["65535", "65536", "65537", "comments", "ping", "metadata", "large_error", "tool"])
async def test_signature_preflight_crosses_soft_limit_without_replaying_tools(kind, chunk_size) -> None:
    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import forward

    error = b'data: {"type":"error","error":{"code":"thinking_signature_invalid"}}\n\n'
    done = _DONE_WITH_OUTPUT
    if kind.isdigit():
        data = b": " + b"x" * (int(kind) - len(error) - 4) + b"\n\n" + error
    elif kind == "comments":
        data = b": ping\n\n" * 8192 + error
    elif kind == "ping":
        data = b'data: {"type":"ping"}\n\n' * 3000 + error
    elif kind == "metadata":
        data = b'data: {"type":"response.metadata","padding":"' + b"x" * 65536 + b'"}\n\n' + error
    elif kind == "large_error":
        data = b'data: {"type":"error","error":{"code":"thinking_signature_invalid","message":"' + b"x" * 65536 + b'"}}\n\n'
    else:
        data = b'data: {"type":"response.output_item.added","item":{"type":"function_call","call_id":"new","name":"lookup","arguments":"{}"}}\n\n' + error

    class Chunks(httpx.AsyncByteStream):
        def __init__(self, content):
            self.content = content

        async def __aiter__(self):
            for index in range(0, len(self.content), chunk_size):
                yield self.content[index:index + chunk_size]

    captured = []
    emitted = []
    history = [
        {"role": "user", "content": "fixture task"},
        {"type": "reasoning", "encrypted_content": "fixture-state"},
        {"type": "function_call", "call_id": "old", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "old", "output": "fixture result"},
    ]
    payload = {"model": "model-a", "stream": True, "input": history,
               "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
               "tool_choice": "auto"}

    def upstream(request):
        captured.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=Chunks(data if len(captured) == 1 else done))

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        emitted.append(message)

    _, control = setup_gateway(upstream, max_attempts=3)
    request = Request({"type": "http", "path": "/v1/responses", "method": "POST", "headers": [],
                       "query_string": b"", "asgi": {"spec_version": "2.4"}}, receive)
    request.state.account_pool_standard_accounting = True
    selected = routes(control.resolution, "model-a", request.url.path, Headers())
    assert not isinstance(selected, Rejected)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        await forward(request, payload, _KEY, None, control.resolution, selected, control, client, send)
    assert len(captured) == (1 if kind == "tool" else 2)
    assert all(call.url == captured[0].url for call in captured)
    for call in captured:
        body = json.loads(call.content)
        assert body["tools"] == payload["tools"] and body["tool_choice"] == "auto"
        assert [item for item in body["input"] if item.get("type") in ("function_call", "function_call_output")] == history[2:]
    body = b"".join(message.get("body", b"") for message in emitted)
    assert control.finished[0].http_status == (400 if kind == "tool" else 200)
    if kind == "tool":
        assert body.count(b"response.output_item.added") == 1
    else:
        assert body == done


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,handshake,terminal",
    [
        ("/v1/responses", b'data: {"type":"response.created"}\n\n', _DONE_WITH_OUTPUT),
        ("/v1/chat/completions", b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n', b"data: [DONE]\n\n"),
    ],
)
@pytest.mark.parametrize("with_tools", [False, True])
async def test_nonreplayable_stream_forwards_handshake_before_waiting_for_output(
    path: str, handshake: bytes, terminal: bytes, with_tools: bool
) -> None:
    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import Attempt, guarded_stream_response

    delivered: Final = asyncio.Event()
    _, control = setup_gateway(lambda _: httpx.Response(200), max_attempts=1)
    lease: Final = await control.acquire(
        AcquireRequest(
            card_key=_KEY,
            account_id=control.resolution.card_id,
            request_id=uuid4(),
            model="model-a",
            card_version=1,
            policy_version=1,
            account_version=2,
            account_policy_version=1,
            timeout_seconds=30,
            attempt=1,
        )
    )
    assert isinstance(lease, Lease)

    async def send(message):
        if message["type"] == "http.response.body" and handshake in message.get("body", b""):
            delivered.set()

    class Upstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield handshake
            await asyncio.wait_for(delivered.wait(), timeout=1)
            if path == "/v1/chat/completions":
                yield b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
            yield terminal

    request: Final = Request(
        {"type": "http", "path": path, "method": "POST", "headers": [], "asgi": {"spec_version": "2.4"}}
    )
    selected: Final = routes(control.resolution, "model-a", path, Headers())
    assert not isinstance(selected, Rejected)
    attempt: Final = Attempt(lease, path, send)
    response: Final = httpx.Response(200, stream=Upstream())
    try:
        assert await guarded_stream_response(
            request,
            response,
            {"stream": True, **({"tools": [{"type": "function"}]} if with_tools else {})},
            selected[0],
            control.resolution,
            attempt,
            lease.account_id if with_tools else None,
            None,
            float("inf"),
        )
    finally:
        await response.aclose()
    assert delivered.is_set()
    assert attempt.result.http_status == 200


@pytest.mark.parametrize("path,body", [
    ("/v1/chat/completions", {"choices": [{"message": {"content": " "}, "finish_reason": "stop"}]}),
    ("/v1/responses", {"status": "completed", "output": []}),
    ("/v1/responses", {"output": []}),
    ("/v1/chat/completions", {"choices": []}),
    ("/v1/responses", {"status": "completed", "output": [{"type": "message", "content": []}]}),
    ("/v1/messages", {"type": "message", "content": [], "stop_reason": "end_turn"}),
])
def test_empty_success_is_not_proof_and_does_not_repeat_a_request(path, body):
    response = httpx.Response(200, json={**body, "usage": {"input_tokens": 7, "output_tokens": 0}})
    client, control = setup_gateway(lambda _: response, retry=True)
    with client:
        result = client.post(path, headers={"Authorization": f"Bearer {_KEY}"}, json={
            "model": "model-a",
            **({"input": "hello"} if path.endswith("responses") else {"messages": [{"role": "user", "content": "hello"}]}),
        })
    assert result.status_code == 502
    assert result.json()["error"]["code"] == "empty_upstream_response"
    assert len(control.finished) == 1
    saved = control.finished[0]
    assert (saved.http_status, saved.response_completed, saved.retryable) == (502, False, False)
    assert (saved.input_tokens, saved.output_tokens) == (7, 0)


@pytest.mark.parametrize("path,events", [
    ("/v1/chat/completions", [{"choices": [{"delta": {}, "finish_reason": "stop"}]}, "[DONE]"]),
    ("/v1/responses", [{"type": "response.completed", "response": {"status": "completed", "output": []}}]),
    ("/v1/responses", [{"type": "response.completed"}]),
    ("/v1/chat/completions", ["[DONE]"]),
    ("/v1/messages", [{"type": "message_start"}, {"type": "message_stop"}]),
])
def test_empty_sse_ends_with_one_error_not_a_success_or_retry(path, events):
    body = "".join("data: " + (event if isinstance(event, str) else json.dumps(event)) + "\n\n" for event in events)
    client, control = setup_gateway(lambda _: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"}))
    with client:
        result = client.post(path, headers={"Authorization": f"Bearer {_KEY}"}, json={
            "model": "model-a", "stream": True,
            **({"input": "hello"} if path.endswith("responses") else {"messages": [{"role": "user", "content": "hello"}]}),
        })
    assert sum("empty_upstream_response" in line for line in result.text.splitlines()) == 1
    assert "[DONE]" not in result.text and "response.completed" not in result.text
    assert "finish_reason" not in result.text
    assert len(control.finished) == 1
    assert control.finished[0].http_status == 502 and not control.finished[0].completed_successfully


@pytest.mark.parametrize("endpoint,body,stream,expected", [
    ("/v1/responses", {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}, False, True),
    ("/v1/responses", {"status": "incomplete", "output": []}, False, False),
    ("/v1/responses", {"error": {"code": "invalid_request_error"}}, False, False),
    ("/v1/responses", {"id": "empty"}, False, False),
    ("/v1/chat/completions", {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}, False, True),
    ("/v1/chat/completions", {"choices": [{"message": {"content": "partial"}, "finish_reason": None}]}, False, False),
    ("/v1/responses", 'data: {"type":"response.completed","response":{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"ok"}]}]}}\n\n', True, True),
    ("/v1/responses", 'data: {"type":"response.incomplete","response":{"status":"incomplete"}}\n\n', True, False),
    ("/v1/responses", 'data: {"type":"response.output_text.delta","delta":"partial"}\n\n', True, False),
    ("/v1/responses", 'data: {"type":"error","error":{"code":"server_error"}}\n\n', True, False),
    ("/v1/chat/completions", 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":null}]}\n\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n', True, True),
    ("/v1/chat/completions", 'data: [DONE]\n\n', True, False),
])
def test_quota_call_proof_requires_completed_response(endpoint, body, stream, expected):
    response = (httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
                if stream else httpx.Response(200, json=body))
    client, control = setup_gateway(lambda _: response)
    with client:
        client.post(endpoint, headers={"Authorization": f"Bearer {_KEY}"}, json={
            "model": "model-a", "stream": stream,
            **({"input": "hello"} if endpoint.endswith("responses") else {"messages": [{"role": "user", "content": "hello"}]}),
        })
    assert control.finished
    assert all(getattr(item, "response_completed", False) is expected for item in control.finished)


class Control:
    def __init__(self, resolution: Resolution) -> None:
        self.resolution: Final = resolution
        self.acquisitions: list[AcquireRequest] = []
        self.finished: list[FinishRequest] = []
        self.log_updates = []
        self.revoked = False
        self.exhausted = False
        self.budget_exhausted_account_ids: frozenset[UUID] = frozenset()
        self.unavailable_account_ids: frozenset[UUID] = frozenset()
        self.cooldown_account_ids: frozenset[UUID] = frozenset()
        self.model_cooldown_account_ids: frozenset[UUID] = frozenset()

    async def resolve(self, request: ResolveRequest) -> Resolution:
        if request.card_key != _KEY:
            raise ControlError(401)
        return self.resolution

    async def acquire(self, request: AcquireRequest) -> Lease | AcquireRejected:
        self.acquisitions.append(request)
        if self.revoked:
            raise ControlError(401)
        if self.exhausted:
            return AcquireRejected(reason="concurrency")
        if request.account_id in self.budget_exhausted_account_ids:
            return AcquireRejected(reason="token_budget")
        if request.account_id in self.unavailable_account_ids:
            return AcquireRejected(reason="concurrency")
        if request.account_id in self.model_cooldown_account_ids:
            return AcquireRejected(reason="model_cooldown", retry_after_seconds=1)
        if request.account_id in self.cooldown_account_ids:
            return AcquireRejected(reason="cooldown", retry_after_seconds=0)
        return Lease(
            lease_id=uuid4(),
            card_id=self.resolution.card_id,
            key_id=self.resolution.key_id,
            account_id=request.account_id,
            request_id=request.request_id,
            model=request.model,
            channel="cliproxyapi",
            supplier="openai_codex",
            started_at=datetime.now(timezone.utc),
            attempt=request.attempt,
            routing_reason=request.routing_reason,
        )

    async def finish(self, request: FinishRequest) -> None:
        self.finished.append(request)

    async def log_status(self, request) -> None:
        self.log_updates.append(request)


class FakeUpstreamWebSocket:
    def __init__(self) -> None:
        self.subprotocol: str | None = None
        self.sent: list[str | bytes] = []
        self.responses: asyncio.Queue[str | bytes] = asyncio.Queue()

    async def send(self, message: str | bytes) -> None:
        self.sent.append(message)
        payload: Final = json.loads(message)
        await self.responses.put(
            json.dumps(
                {
                    "type": "response.completed",
                    "response": {"id": "resp_1", "model": payload["model"], "output": [{"content": "ok"}]},
                }
            )
        )

    async def recv(self) -> str | bytes:
        return await self.responses.get()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        return None


class FakeUpstreamContext(AbstractAsyncContextManager[UpstreamWebSocket]):
    def __init__(self, upstream: FakeUpstreamWebSocket) -> None:
        self.upstream: Final = upstream

    async def __aenter__(self) -> UpstreamWebSocket:
        return self.upstream

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        return None


class FakeWebSocketDialer:
    def __init__(self) -> None:
        self.upstream: Final = FakeUpstreamWebSocket()
        self.requests: list[WebSocketDialRequest] = []

    def connect(self, request: WebSocketDialRequest) -> AbstractAsyncContextManager[UpstreamWebSocket]:
        self.requests.append(request)
        return FakeUpstreamContext(self.upstream)


def candidate(
    identifier: UUID,
    priority: int = 0,
    *,
    plan_type: str | None = None,
    auth_file_plan_type: str | None = None,
    subscription_active_until: datetime | None = None,
) -> Candidate:
    return Candidate(
        id=identifier,
        channel="cliproxyapi",
        supplier="openai_codex",
        environment_version=2,
        policy_version=1,
        enabled_models=("model-a",),
        api_base=f"http://cliproxy-{identifier.hex}:8317/v1",
        api_key="internal-secret",
        concurrency_limit=1,
        policy=AccountPolicy(routing=RoutingPolicy(priority=priority)),
        plan_type=plan_type,
        auth_file_plan_type=auth_file_plan_type,
        subscription_active_until=subscription_active_until,
    )


def _dispatch_card(middleware: AccountPoolGatewayMiddleware):
    from litellm.proxy.management_endpoints.account_pool_integration import CARD_KEY_PREFIXES

    async def dispatch(scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await middleware.lifespan(scope, receive, send)
            return
        if scope["type"] not in ("http", "websocket"):
            await middleware.app(scope, receive, send)
            return
        scheme, _, key = Headers(scope=scope).get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not key.strip().startswith(CARD_KEY_PREFIXES):
            await middleware.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await middleware._dispatch_websocket(scope, receive, send, key.strip())
            return
        await middleware._dispatch_http(scope, receive, send, key.strip())

    return dispatch


def setup_gateway(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    retry: bool = False,
    max_attempts: int = 2,
    websocket_dialer: FakeWebSocketDialer | None = None,
):
    card: Final = uuid4()
    policy: Final = AccountPolicy(
        model_aliases=(ModelAlias(alias="public-model", target="model-a"),),
        routing=RoutingPolicy(fallback_enabled=retry, max_attempts=max_attempts, backoff_ms=0),
    )
    control: Final = Control(
        Resolution(
            card_id=card,
            key_id=uuid4(),
            card_version=1,
            policy_version=1,
            policy=policy,
            candidates=(candidate(card, 10), candidate(uuid4())),
        )
    )
    app: Final = FastAPI()

    @app.post("/v1/chat/completions")
    async def ordinary() -> dict[str, str]:
        return {"route": "ordinary"}

    app.add_middleware(
        lambda app, **kwargs: _dispatch_card(AccountPoolGatewayMiddleware(app, **kwargs)),
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        websocket_dialer=websocket_dialer,
    )
    return TestClient(app), control


@pytest.mark.parametrize("stream,partial", [(False, False), (True, False), (True, True)])
def test_internal_forward_is_one_attempt_and_exposes_pre_output_errors_to_router(monkeypatch, stream, partial):
    from litellm.proxy.management_endpoints.account_pool_integration import (
        INTERNAL_PREFIX,
        ForwardRetryPolicy,
        PoolIdentity,
        create_ticket,
    )

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    calls = []

    def upstream(request):
        calls.append(request)
        if stream:
            prefix = 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n' if partial else ""
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=prefix + 'data: {"error":{"type":"server_error","code":"server_is_overloaded"}}\n\n',
            )
        return httpx.Response(503, json={"error": {"type": "server_error", "message": "busy"}})

    _, original = setup_gateway(upstream, max_attempts=1)

    class SelectedControl(Control):
        async def resolve(self, request):
            assert request.trusted_card_id == self.resolution.card_id
            return self.resolution.model_copy(update={"candidates": self.resolution.candidates[:1]})

    control = SelectedControl(original.resolution)
    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    identity = PoolIdentity(key_hash="caller", request_id=uuid4())
    ticket = create_ticket(
        identity,
        control.resolution.card_id,
        retry_policy=ForwardRetryPolicy(rate_limit=2, timeout=2, server_error=2, backoff_ms=0),
    )
    with TestClient(app) as client:
        response = client.post(
            INTERNAL_PREFIX + str(control.resolution.card_id) + "/v1/chat/completions",
            json={"model": "model-a", "messages": [{"role": "user", "content": "go"}], "stream": stream},
            headers={"Authorization": "Bearer " + ticket},
        )
    assert response.status_code == (200 if partial else 503)
    assert len(calls) == len(control.acquisitions) == len(control.finished) == 1
    if partial:
        assert "partial" in response.text
        assert "server_is_overloaded" in response.text


def test_internal_forward_retries_safe_request_with_gateway_budget(monkeypatch) -> None:
    from litellm.proxy.management_endpoints.account_pool_integration import (
        INTERNAL_PREFIX,
        ForwardRetryPolicy,
        PoolIdentity,
        create_ticket,
    )

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    calls = []

    def upstream(request):
        calls.append(request)
        return (
            httpx.Response(503, json={"error": {"code": "server_is_overloaded"}})
            if len(calls) == 1
            else httpx.Response(200, json={"id": "response-ok"})
        )

    _, original = setup_gateway(upstream, max_attempts=3)

    class InternalControl(Control):
        async def resolve(self, request):
            assert request.trusted_card_id == self.resolution.card_id
            return self.resolution

    control = InternalControl(original.resolution)
    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    identity = PoolIdentity(key_hash="caller", request_id=uuid4())
    ticket = create_ticket(
        identity,
        control.resolution.card_id,
        retry_policy=ForwardRetryPolicy(rate_limit=0, timeout=0, server_error=0, backoff_ms=0),
    )
    with TestClient(app) as client:
        response = client.post(
            INTERNAL_PREFIX + str(control.resolution.card_id) + "/v1/chat/completions",
            json={"model": "model-a", "messages": [{"role": "user", "content": "hello"}]},
            headers={"Authorization": "Bearer " + ticket},
        )

    assert response.status_code == 200
    assert len(calls) == 2
    assert [item.account_id for item in control.acquisitions] == [control.resolution.card_id] * 2
    assert control.finished[0].retryable
    assert control.finished[-1].http_status == 200


def test_internal_forward_retries_declared_client_tools_on_same_card(monkeypatch) -> None:
    from litellm.proxy.management_endpoints.account_pool_integration import (
        INTERNAL_PREFIX,
        ForwardRetryPolicy,
        PoolIdentity,
        create_ticket,
    )

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(503, json={"error": {"code": "server_is_overloaded"}})

    _, original = setup_gateway(upstream, max_attempts=3)

    class InternalControl(Control):
        async def resolve(self, request):
            assert request.trusted_card_id == self.resolution.card_id
            return self.resolution

    control = InternalControl(original.resolution)
    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    identity = PoolIdentity(key_hash="caller", request_id=uuid4())
    ticket = create_ticket(
        identity,
        control.resolution.card_id,
        retry_policy=ForwardRetryPolicy(rate_limit=0, timeout=0, server_error=0, backoff_ms=0),
    )
    with TestClient(app) as client:
        response = client.post(
            INTERNAL_PREFIX + str(control.resolution.card_id) + "/v1/chat/completions",
            json={
                "model": "model-a",
                "messages": [{"role": "user", "content": "hello"}],
                "tools": [{"type": "function", "function": {"name": "lookup"}}],
            },
            headers={"Authorization": "Bearer " + ticket},
        )

    assert response.status_code == 503
    assert len(calls) == len(control.acquisitions) == len(control.finished) == 3
    assert {item.account_id for item in control.acquisitions} == {control.resolution.card_id}


@pytest.mark.parametrize(
    "policy,expected",
    [
        (RoutingPolicy(), "automatic"),
        (RoutingPolicy(strategy="priority"), "priority"),
        (RoutingPolicy(strategy="quota"), "quota"),
        (RoutingPolicy(strategy="plan"), "plan"),
        (RoutingPolicy(strategy="expiry"), "expiry"),
        (RoutingPolicy(strategy="custom"), "custom_order"),
    ],
)
def test_route_reason_matches_the_active_selection_strategy(policy: RoutingPolicy, expected: str) -> None:
    first: Final = candidate(uuid4(), 10).model_copy(update={"remaining_percent": 80})
    second: Final = candidate(uuid4()).model_copy(update={"remaining_percent": 20})
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=AccountPolicy(routing=policy),
        candidates=(first, second),
    )

    selected: Final = routes(resolution, "model-a", "/v1/responses", Headers())

    assert not isinstance(selected, Rejected)
    assert selected[0].reason == expected


@pytest.mark.parametrize(
    "routing",
    [
        RoutingPolicy(),
        RoutingPolicy(strategy="random"),
        RoutingPolicy(strategy="priority"),
        RoutingPolicy(strategy="quota"),
        RoutingPolicy(strategy="plan"),
        RoutingPolicy(strategy="expiry"),
        RoutingPolicy(strategy="custom"),
    ],
)
def test_single_account_route_reason_is_explicit(routing: RoutingPolicy) -> None:
    account: Final = candidate(uuid4())
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=AccountPolicy(routing=routing),
        candidates=(account,),
    )

    selected: Final = routes(resolution, "model-a", "/v1/responses", Headers())

    assert not isinstance(selected, Rejected)
    assert selected[0].reason == "single_account"


def test_plan_routing_prefers_verified_higher_tiers_and_uses_quota_as_a_tiebreaker() -> None:
    observed_at: Final = datetime.now(timezone.utc)
    plus: Final = candidate(uuid4(), plan_type="plus").model_copy(
        update={"remaining_percent": 90, "quota_observed_at": observed_at}
    )
    pro_lite: Final = candidate(uuid4(), plan_type="pro", auth_file_plan_type="prolite").model_copy(
        update={"remaining_percent": 30, "quota_observed_at": observed_at}
    )
    pro_max: Final = candidate(uuid4(), plan_type="pro", auth_file_plan_type="promax").model_copy(
        update={"remaining_percent": 10, "quota_observed_at": observed_at}
    )
    unknown: Final = candidate(uuid4())
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=AccountPolicy(routing=RoutingPolicy(strategy="plan")),
        candidates=(unknown, plus, pro_lite, pro_max),
    )

    selected: Final = routes(resolution, "model-a", "/v1/responses", Headers())

    assert not isinstance(selected, Rejected)
    assert tuple(route.account.id for route in selected) == (pro_max.id, pro_lite.id, plus.id, unknown.id)


@pytest.mark.parametrize(
    ("plan_type", "expected"),
    (("enterprise", 700), ("ultra-tier", 650), ("supergrok-heavy", 650), ("max", 600), ("supergrok", 500)),
)
def test_plan_rank_supports_verified_non_codex_tiers(plan_type: str, expected: int) -> None:
    assert plan_rank(candidate(uuid4(), plan_type=plan_type)) == expected


def test_expired_quota_snapshot_does_not_reject_available_account() -> None:
    now: Final = datetime.now(timezone.utc)
    account: Final = candidate(uuid4()).model_copy(
        update={
            "remaining_percent": 90,
            "quota_observed_at": now - timedelta(seconds=901),
            "quota_windows": (
                CandidateQuotaWindow(
                    window_minutes=300, remaining_percent=90, resets_at=now + timedelta(hours=1)
                ),
            ),
        }
    )
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=AccountPolicy(routing=RoutingPolicy(quota_reserve_percent=10)),
        candidates=(account,),
    )

    selected = routes(resolution, "model-a", "/v1/responses", Headers())
    assert not isinstance(selected, Rejected)
    assert selected[0].account.id == account.id

def test_model_quota_applies_only_to_the_routed_model() -> None:
    observed_at: Final = datetime.now(timezone.utc)
    account: Final = candidate(uuid4()).model_copy(
        update={
            "enabled_models": ("model-a", "model-b"),
            "remaining_percent": 90,
            "quota_observed_at": observed_at,
            "model_quotas": (CandidateModelQuota(model="model-a", remaining_percent=0, observed_at=observed_at),),
        }
    )
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=AccountPolicy(routing=RoutingPolicy(strategy="quota")),
        candidates=(account,),
    )

    exhausted: Final = routes(resolution, "model-a", "/v1/responses", Headers())
    available: Final = routes(resolution, "model-b", "/v1/responses", Headers())

    assert exhausted == Rejected(
        503, "No bound account currently supports this model and policy", "account_pool_quota_exhausted"
    )
    assert not isinstance(available, Rejected)
    assert available[0].account.id == account.id


def test_expiry_routing_prefers_soonest_active_subscription_and_skips_expired_accounts() -> None:
    now: Final = datetime.now(timezone.utc)
    expired: Final = candidate(uuid4(), plan_type="enterprise", subscription_active_until=now - timedelta(days=1))
    sooner: Final = candidate(uuid4(), plan_type="plus", subscription_active_until=now + timedelta(days=30))
    later: Final = candidate(uuid4(), plan_type="pro", subscription_active_until=now + timedelta(days=60))
    unknown: Final = candidate(uuid4(), plan_type="enterprise")
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=AccountPolicy(routing=RoutingPolicy(strategy="expiry")),
        candidates=(expired, unknown, later, sooner),
    )

    selected: Final = routes(resolution, "model-a", "/v1/responses", Headers())

    assert not isinstance(selected, Rejected)
    assert tuple(route.account.id for route in selected) == (sooner.id, later.id, unknown.id)


@pytest.mark.parametrize("strategy", ("auto", "random", "priority", "quota", "plan", "expiry", "custom"))
def test_expired_subscription_is_never_routable_for_any_strategy(
    strategy: Literal["auto", "random", "priority", "quota", "plan", "expiry", "custom"],
) -> None:
    now: Final = datetime.now(timezone.utc)
    expired: Final = candidate(
        uuid4(),
        priority=100,
        plan_type="enterprise",
        subscription_active_until=now - timedelta(seconds=1),
    ).model_copy(update={"remaining_percent": 100, "quota_observed_at": now})
    active: Final = candidate(
        uuid4(),
        priority=-100,
        plan_type="free",
        subscription_active_until=now + timedelta(days=1),
    ).model_copy(update={"remaining_percent": 1, "quota_observed_at": now})
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=AccountPolicy(routing=RoutingPolicy(strategy=strategy)),
        candidates=(expired, active),
    )

    selected: Final = routes(resolution, "model-a", "/v1/responses", Headers())

    assert not isinstance(selected, Rejected)
    assert tuple(route.account.id for route in selected) == (active.id,)


def test_streaming_rule_can_disable_stream_requests() -> None:
    account: Final = candidate(uuid4())
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=AccountPolicy(),
        candidates=(account,),
        streaming_mode="disabled",
    )

    selected: Final = routes(resolution, "model-a", "/v1/chat/completions", Headers(), stream=True)

    assert selected == Rejected(403, "Streaming is disabled for this account")


def test_websocket_route_requires_card_and_candidate_enablement() -> None:
    account: Final = candidate(uuid4())
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=AccountPolicy(),
        candidates=(account,),
    )

    disabled: Final = routes(resolution, "model-a", "/v1/responses", Headers(), websocket=True)
    card_enabled: Final = resolution.model_copy(update={"websocket_enabled": True})
    no_candidate: Final = routes(card_enabled, "model-a", "/v1/responses", Headers(), websocket=True)

    assert disabled == Rejected(403, "WebSocket transport is disabled for this card")
    assert no_candidate == Rejected(
        503, "No bound account currently supports this model and policy", "account_pool_policy_rejected"
    )


def test_websocket_distinguishes_turns_and_rejects_empty_completed_output():
    class Turns(FakeUpstreamWebSocket):
        async def send(self, message):
            self.sent.append(message)
            await self.responses.put(json.dumps({"type": "response.completed", "response": {
                "id": f"r{len(self.sent)}", "status": "completed",
                "output": [{"type": "message", "content": "ok"}] if len(self.sent) == 1 else [],
            }}))

    class Dialer(FakeWebSocketDialer):
        def __init__(self):
            self.upstream = Turns()
            self.requests = []

    client, control = setup_gateway(lambda _: httpx.Response(500), websocket_dialer=Dialer())
    policy = control.resolution.policy.model_copy(update={"transport": TransportPolicy(websocket="enabled")})
    enabled = control.resolution.candidates[0].model_copy(update={"policy": policy, "websocket_enabled": True})
    control.resolution = control.resolution.model_copy(
        update={"policy": policy, "candidates": (enabled,), "websocket_enabled": True}
    )
    with client.websocket_connect("/v1/responses?model=public-model", headers={"Authorization": f"Bearer {_KEY}"}) as ws:
        ws.send_json({"type": "response.create", "model": "public-model", "input": "one"})
        assert ws.receive_json()["type"] == "response.completed"
        ws.send_json({"type": "response.create", "model": "public-model", "input": "two"})
        assert ws.receive_json()["error"]["code"] == "empty_upstream_response"
    assert [item.http_status for item in control.finished] == [200, 502]
    assert len({item.request_id for item in control.acquisitions}) == 2
    assert control.finished[0].session_id and control.finished[0].session_id == control.finished[1].session_id


def test_card_websocket_forwards_frames_with_internal_auth_and_releases_the_lease() -> None:
    dialer: Final = FakeWebSocketDialer()
    client, control = setup_gateway(lambda _: httpx.Response(500), websocket_dialer=dialer)
    enabled_policy: Final = control.resolution.policy.model_copy(
        update={"transport": TransportPolicy(websocket="enabled", debug_log_enabled=True)}
    )
    enabled_candidate: Final = control.resolution.candidates[0].model_copy(
        update={
            "policy": control.resolution.candidates[0].policy.model_copy(
                update={"transport": TransportPolicy(websocket="enabled")}
            ),
            "websocket_enabled": True,
            "credentials": (
                GatewayCredential(
                    api_key="internal-secret",
                    proxy_url="http://proxy-user:proxy-secret@proxy.test:8080",
                ),
            ),
        }
    )
    control.resolution = control.resolution.model_copy(
        update={
            "policy": enabled_policy,
            "candidates": (enabled_candidate,),
            "websocket_enabled": True,
        }
    )

    with client.websocket_connect(
        "/v1/responses?model=public-model&trace=query-secret&token=query-token-secret",
        headers={"Authorization": f"Bearer {_KEY}"},
    ) as socket:
        socket.send_json({"type": "response.create", "model": "public-model", "input": "hello"})
        response: Final = socket.receive_json()

    assert response["response"]["model"] == "public-model"
    assert json.loads(dialer.upstream.sent[0])["model"] == "model-a"
    assert dialer.requests[0].url.endswith("/v1/responses?model=model-a&trace=query-secret&token=query-token-secret")
    headers: Final = dict(dialer.requests[0].headers)
    assert headers["authorization"] == "Bearer internal-secret"
    request_repr: Final = str(dialer.requests)
    assert _KEY not in request_repr
    assert "internal-secret" not in request_repr
    assert "proxy-secret" not in request_repr
    assert len(control.acquisitions) == 1
    assert len(control.finished) == 1
    assert control.finished[0].method == "GET"
    assert json.loads(control.finished[0].detail or "{}") == {
        "account_id": str(enabled_candidate.id),
        "query_fields": ["model", "trace"],
        "supplier": "openai_codex",
        "transport": "websocket",
    }
    assert all(
        secret not in (control.finished[0].detail or "")
        for secret in (_KEY, "internal-secret", "proxy-secret", "query-secret", "query-token-secret")
    )


def test_websocket_model_change_releases_the_lease_and_closes_the_connection() -> None:
    dialer: Final = FakeWebSocketDialer()
    client, control = setup_gateway(lambda _: httpx.Response(500), websocket_dialer=dialer)
    enabled_candidate: Final = control.resolution.candidates[0].model_copy(
        update={
            "policy": control.resolution.candidates[0].policy.model_copy(
                update={"transport": TransportPolicy(websocket="enabled")}
            ),
            "websocket_enabled": True,
        }
    )
    control.resolution = control.resolution.model_copy(
        update={
            "policy": control.resolution.policy.model_copy(update={"transport": TransportPolicy(websocket="enabled")}),
            "candidates": (enabled_candidate,),
            "websocket_enabled": True,
        }
    )

    with client.websocket_connect(
        "/v1/responses?model=public-model",
        headers={"Authorization": f"Bearer {_KEY}"},
    ) as socket:
        socket.send_json({"type": "response.create", "model": "different-model", "input": "hello"})
        closed: Final = socket.receive()

    assert closed["type"] == "websocket.close"
    assert closed["code"] == 1008
    assert len(control.finished) == 1
    assert control.finished[0].http_status == 400
    assert control.finished[0].message == "WebSocket frame changes the routed model"


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["connection", "relay", "cancellation"])
async def test_websocket_lifetime_releases_capacity_and_stops_both_directions(monkeypatch, phase: str) -> None:
    from litellm.proxy.management_endpoints import account_pool_websocket

    policy: Final = AccountPolicy(transport=TransportPolicy(websocket="enabled", request_timeout_seconds=5))
    account: Final = candidate(uuid4()).model_copy(update={"policy": policy, "websocket_enabled": True})
    resolution: Final = Resolution(
        card_id=uuid4(),
        key_id=uuid4(),
        card_version=1,
        policy_version=1,
        policy=policy,
        candidates=(account,),
        websocket_enabled=True,
    )

    class CapacityControl(Control):
        active: UUID | None = None

        async def acquire(self, request: AcquireRequest) -> Lease | AcquireRejected:
            if self.active is not None:
                return AcquireRejected(reason="concurrency")
            result = await super().acquire(request)
            assert isinstance(result, Lease)
            self.active = result.lease_id
            return result

        async def finish(self, request: FinishRequest) -> None:
            assert self.active == request.lease_id
            self.active = None
            await super().finish(request)

    control: Final = CapacityControl(resolution)
    connected: Final = asyncio.Event()
    upstream_closed: Final = asyncio.Event()
    relay_cancelled: Final = asyncio.Event()
    downstream_cancelled: Final = asyncio.Event()
    upstream: Final = FakeUpstreamWebSocket()

    class Connection(AbstractAsyncContextManager[UpstreamWebSocket]):
        async def __aenter__(self) -> UpstreamWebSocket:
            if phase == "connection":
                connected.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    upstream_closed.set()
            return upstream

        async def __aexit__(self, exc_type, exc_value, traceback) -> None:
            upstream_closed.set()

    class Dialer:
        def connect(self, request: WebSocketDialRequest) -> AbstractAsyncContextManager[UpstreamWebSocket]:
            return Connection()

    original_recv: Final = upstream.recv

    async def upstream_recv() -> str | bytes:
        try:
            return await original_recv()
        finally:
            relay_cancelled.set()

    upstream.recv = upstream_recv
    inbound: Final[asyncio.Queue[dict[str, object]]] = asyncio.Queue()
    await inbound.put({"type": "websocket.connect"})
    sent: Final[list[dict[str, object]]] = []

    async def receive():
        try:
            return await inbound.get()
        finally:
            if connected.is_set():
                downstream_cancelled.set()

    async def send(message):
        sent.append(message)
        if message["type"] == "websocket.accept":
            connected.set()

    socket: Final = WebSocket(
        {"type": "websocket", "path": "/v1/responses", "query_string": b"model=model-a", "headers": [], "scheme": "ws"},
        receive,
        send,
    )
    real_timeout_at: Final = asyncio.timeout_at
    deadlines: Final[list[float]] = []

    def accelerated_deadline(deadline: float):
        remaining: Final = deadline - asyncio.get_running_loop().time()
        assert 0 < remaining <= 5
        deadlines.append(remaining)
        return real_timeout_at(asyncio.get_running_loop().time() + (5 if phase == "cancellation" else 0.05))

    monkeypatch.setattr(account_pool_websocket.asyncio, "timeout_at", accelerated_deadline)
    selected: Final = routes(resolution, "model-a", "/v1/responses", Headers(), websocket=True)
    assert not isinstance(selected, Rejected)
    task: Final = asyncio.create_task(
        forward_websocket(socket, _KEY, "model-a", None, resolution, selected, control, Dialer())
    )
    try:
        await asyncio.wait_for(connected.wait(), timeout=1)
        assert isinstance(await control.acquire(control.acquisitions[0]), AcquireRejected)
        if phase == "cancellation":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await asyncio.wait_for(asyncio.shield(task), timeout=1)
            assert len(deadlines) == 1
            assert sent[-1] == {"type": "websocket.close", "code": 1001, "reason": "WebSocket request timed out"}
        assert upstream_closed.is_set()
        if phase != "connection":
            assert relay_cancelled.is_set()
            assert downstream_cancelled.is_set()
        assert len(control.finished) == 1
        assert control.finished[0].http_status == (499 if phase == "cancellation" else 504)
        assert not control.finished[0].retryable
        assert isinstance(await control.acquire(control.acquisitions[0]), Lease)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_http_debug_detail_records_structure_without_secret_values() -> None:
    client, control = setup_gateway(lambda _: httpx.Response(200, json={"output": [{"content": "ok"}]}))
    control.resolution = control.resolution.model_copy(
        update={
            "policy": control.resolution.policy.model_copy(
                update={"transport": TransportPolicy(debug_log_enabled=True)}
            )
        }
    )

    with client:
        response: Final = client.post(
            "/v1/responses?trace=enabled&token=query-secret",
            json={"model": "public-model", "input": "body-secret", "api_key": "body-key-secret"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )

    assert response.status_code == 200
    detail: Final = control.finished[0].detail or ""
    assert json.loads(detail) == {
        "account_id": str(control.resolution.candidates[0].id),
        "query_fields": ["trace"],
        "request_fields": ["input", "model"],
        "stream": False,
        "supplier": "openai_codex",
        "transport": "http",
    }
    assert all(
        secret not in detail
        for secret in (_KEY, "internal-secret", "query-secret", "body-secret", "body-key-secret", "enabled")
    )


def test_card_key_forwards_only_to_bound_target_with_internal_credentials() -> None:
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["authorization"] == "Bearer internal-secret"
        assert "x-api-key" not in request.headers and "cookie" not in request.headers
        assert "x-account-pool-card-id" not in request.headers
        assert UUID(request.headers["session-id"]).version == 5
        assert "x-claude-code-session-id" not in request.headers
        assert request.headers["anthropic-beta"] == "context-1m"
        assert request.headers["x-codex-turn-metadata"] == '{"turn_id":"turn-1"}'
        assert request.url.query == b"api-version=2026-09-01&feature=one&feature=two"
        assert json.loads(request.content)["model"] == "model-a"
        return httpx.Response(
            200,
            headers={
                "x-litellm-response-cost": "0.00042",
                "x-request-id": "upstream-request",
                "x-ratelimit-remaining-requests": "7",
            },
            json={"model": "model-a", "choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 4, "completion_tokens": 2}},
        )

    client, control = setup_gateway(upstream)
    with client:
        response: Final = client.post(
            "/v1/chat/completions?api-version=2026-09-01&feature=one&feature=two",
            json={"model": "public-model", "messages": []},
            headers={
                "Authorization": f"Bearer {_KEY}",
                "Cookie": "token=private",
                "x-api-key": "downstream-key",
                "x-account-pool-card-id": str(uuid4()),
                "Session-Id": "codex-session",
                "X-Claude-Code-Session-Id": "claude-session",
                "Anthropic-Beta": "context-1m",
                "X-Codex-Turn-Metadata": '{"turn_id":"turn-1"}',
            },
        )
    assert response.status_code == 200 and response.json()["model"] == "public-model"
    assert seen[0].url.host == f"cliproxy-{control.resolution.card_id.hex}"
    assert len(control.finished) == 1 and control.finished[0].input_tokens == 4
    assert control.finished[0].cost_usd == 0.00042
    assert control.acquisitions[0].routing_reason == "automatic"
    assert control.acquisitions[0].estimated_tokens == 0
    assert response.headers["x-request-id"] == "upstream-request"
    assert response.headers["x-ratelimit-remaining-requests"] == "7"
    assert response.headers["x-account-pool-request-id"]
    assert _KEY not in response.text and "internal-secret" not in response.text


def test_session_hash_recognizes_codex_and_claude_session_headers() -> None:
    codex: Final = session_hash(Headers({"Session-Id": "codex-session"}), "gpt-5")
    claude: Final = session_hash(Headers({"X-Claude-Code-Session-Id": "claude-session"}), "claude")

    assert codex is not None
    assert claude is not None
    assert codex != claude


def test_upstream_error_preserves_safe_json_and_rate_limit_headers() -> None:
    def upstream(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"retry-after": "12", "x-request-id": "provider-request"},
            json={
                "error": {
                    "message": "quota exceeded for Bearer internal-secret",
                    "type": "rate_limit_error",
                    "code": "rate_limit_exceeded",
                    "authorization": "Bearer internal-secret",
                }
            },
        )

    client, _ = setup_gateway(upstream)
    with client:
        response: Final = client.post(
            "/v1/responses",
            json={"model": "model-a"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )

    assert response.status_code == 429
    assert response.json()["error"] == {
        "message": "quota exceeded for REDACTED",
        "type": "rate_limit_error",
        "code": "rate_limit_exceeded",
        "authorization": "[REDACTED]",
    }
    assert response.headers["retry-after"] == "12"
    assert response.headers["x-request-id"] == "provider-request"
    assert response.headers["x-account-pool-request-id"]


def test_openai_compatible_route_uses_prefixed_model_custom_headers_and_weighted_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url",
        lambda url: (url, "api.example.com"),
    )
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["host"] == "api.example.com"
        assert request.headers["x-provider-feature"] == "enabled"
        assert request.headers.get_list("authorization") in (["Bearer first-key"], ["Bearer second-key"])
        assert request.headers["accept-encoding"] == "identity"
        assert json.loads(request.content)["model"] == "chat-model"
        assert json.loads(request.content)["max_completion_tokens"] == 256
        return httpx.Response(200, json={"model": "chat-model", "choices": [{"message": {"content": "ok"}}]})

    client, control = setup_gateway(upstream)
    compatible: Final = control.resolution.candidates[0].model_copy(
        update={
            "channel": "openai_compatible",
            "supplier": "openai_compatible",
            "enabled_models": ("vendor/chat-model",),
            "api_base": "https://api.example.com/v1",
            "api_key": "first-key",
            "credentials": (
                GatewayCredential(api_key="first-key", weight=2),
                GatewayCredential(api_key="second-key", weight=1),
            ),
            "headers": (
                ("x-provider-feature", "enabled"),
                ("Authorization", "Bearer provider-override"),
                ("Host", "attacker.example"),
                ("Accept-Encoding", "gzip"),
            ),
            "model_prefix": "vendor/",
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (compatible,)})
    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            json={"model": "vendor/chat-model", "messages": [], "max_completion_tokens": 256},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 200
    assert response.json()["model"] == "vendor/chat-model"
    assert seen[0].url == "https://api.example.com/v1/chat/completions"


def test_openai_compatible_strips_private_session_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url",
        lambda url: (url, "api.example.com"),
    )
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"model": "chat-model", "choices": [{"message": {"content": "ok"}}]})

    client, control = setup_gateway(upstream)
    compatible: Final = control.resolution.candidates[0].model_copy(
        update={
            "channel": "openai_compatible",
            "supplier": "openai_compatible",
            "enabled_models": ("vendor/chat-model",),
            "api_base": "https://api.example.com/v1",
            "api_key": "first-key",
            "credentials": (GatewayCredential(api_key="first-key", weight=1),),
            "model_prefix": "vendor/",
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (compatible,)})
    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            json={"model": "vendor/chat-model", "messages": []},
            headers={
                "Authorization": f"Bearer {_KEY}",
                "x-session-id": "secret-session",
                "x-litellm-session-id": "secret-litellm-session",
                "x-claude-code-session-id": "secret-claude-session",
            },
        )
    assert response.status_code == 200
    lower_headers: Final = {name.lower() for name in seen[0].headers.keys()}
    assert "x-session-id" not in lower_headers
    assert "x-litellm-session-id" not in lower_headers
    assert "x-claude-code-session-id" not in lower_headers


def test_explicit_output_cap_is_included_in_token_reservation() -> None:
    client, control = setup_gateway(lambda _: httpx.Response(200, json={"output": [{"content": "ok"}]}))
    budget_policy: Final = AccountPolicy(routing=RoutingPolicy(token_budget_limit=10000))
    control.resolution = control.resolution.model_copy(
        update={
            "candidates": tuple(
                item.model_copy(update={"policy": budget_policy}) for item in control.resolution.candidates
            )
        }
    )
    with client:
        response: Final = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello", "max_output_tokens": 321},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 200
    assert control.acquisitions[0].estimated_tokens > 321


def test_models_and_management_scope_are_separate_from_ordinary_keys() -> None:
    client, _ = setup_gateway(lambda _: pytest.fail("No upstream request expected"))
    with client:
        assert (
            client.get("/v1/models", headers={"Authorization": f"Bearer {_KEY}"}).json()["data"][1]["id"]
            == "public-model"
        )
        assert client.get("/account_pool/environments", headers={"Authorization": f"Bearer {_KEY}"}).status_code == 403
        assert client.post(
            "/v1/chat/completions", json={"model": "model-a"}, headers={"Authorization": "Bearer ordinary"}
        ).json() == {"route": "ordinary"}
        assert client.get("/v1/models", headers={"Authorization": "Bearer cpk_invalid"}).status_code == 401


def test_invalid_card_key_is_rejected_before_json_body_is_parsed() -> None:
    client, _ = setup_gateway(lambda _: pytest.fail("No upstream request expected"))
    invalid_key: Final = "cpk_" + "invalid-key-material"
    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            content=b"not-json",
            headers={"Authorization": f"Bearer {invalid_key}", "Content-Type": "application/json"},
        )
    assert response.status_code == 401


def test_models_include_account_aliases_and_card_aliases_that_target_them() -> None:
    client, control = setup_gateway(lambda _: pytest.fail("No upstream request expected"))
    account: Final = control.resolution.candidates[0]
    account_alias: Final = account.model_copy(
        update={"policy": AccountPolicy(model_aliases=(ModelAlias(alias="account-model", target="model-a"),))}
    )
    control.resolution = control.resolution.model_copy(
        update={
            "policy": AccountPolicy(model_aliases=(ModelAlias(alias="public-account-model", target="account-model"),)),
            "candidates": (account_alias, *control.resolution.candidates[1:]),
        }
    )
    with client:
        response: Final = client.get("/v1/models", headers={"Authorization": f"Bearer {_KEY}"})
    assert {item["id"] for item in response.json()["data"]} >= {
        "model-a",
        "account-model",
        "public-account-model",
    }


def test_responses_compact_requires_policy_and_preserves_the_upstream_path() -> None:
    seen: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"output": [{"content": "ok"}]})

    client, control = setup_gateway(upstream)
    with client:
        denied: Final = client.post(
            "/v1/responses/compact",
            json={"model": "model-a", "input": "test"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
        control.resolution = control.resolution.model_copy(
            update={"policy": AccountPolicy(codex=CodexPolicy(responses_compact_enabled=True))}
        )
        allowed: Final = client.post(
            "/v1/responses/compact",
            json={"model": "model-a", "input": "test"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert denied.status_code == 403
    assert allowed.status_code == 200
    assert seen == ["/v1/responses/compact"]


def test_image_tool_skips_accounts_that_disable_image_generation() -> None:
    seen: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(200, json={"output": [{"content": "ok"}]})

    client, control = setup_gateway(upstream)
    disabled: Final = control.resolution.candidates[0].model_copy(
        update={"policy": AccountPolicy(transport=TransportPolicy(image_generation="disabled"))}
    )
    control.resolution = control.resolution.model_copy(
        update={"candidates": (disabled, control.resolution.candidates[1])}
    )
    with client:
        response: Final = client.post(
            "/v1/responses",
            json={"model": "model-a", "tools": [{"type": "image_generation"}]},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 503
    assert seen == []


def test_upstream_redirect_is_reported_as_gateway_failure() -> None:
    client, control = setup_gateway(lambda _: httpx.Response(302, headers={"location": "https://example.test"}))
    with client:
        response: Final = client.post(
            "/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert response.status_code == 502
    assert control.finished[0].http_status == 502


@pytest.mark.parametrize("revoked,exhausted,expected", [(True, False, 401), (False, True, 503)])
def test_revocation_and_concurrency_are_checked_before_forwarding(
    revoked: bool, exhausted: bool, expected: int
) -> None:
    client, control = setup_gateway(lambda _: pytest.fail("No upstream request expected"))
    control.revoked = revoked
    control.exhausted = exhausted
    with client:
        response: Final = client.post(
            "/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert response.status_code == expected


def test_token_budget_exhaustion_falls_through_with_explicit_reason() -> None:
    seen: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(200, json={"output": [{"content": "ok"}]})

    client, control = setup_gateway(upstream, retry=True)
    rejected: Final = control.resolution.candidates[0].id
    control.budget_exhausted_account_ids = frozenset((rejected,))
    with client:
        response: Final = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 200
    assert seen == [f"cliproxy-{control.resolution.candidates[1].id.hex}"]
    assert [request.routing_reason for request in control.acquisitions] == ["automatic", "token_budget_fallback"]


def test_all_token_budgets_exhausted_returns_rate_limit() -> None:
    client, control = setup_gateway(lambda _: pytest.fail("No upstream request expected"))
    control.budget_exhausted_account_ids = frozenset(item.id for item in control.resolution.candidates)

    with client:
        response: Final = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )

    assert response.status_code == 429
    assert response.json()["error"]["message"] == "No bound account has available local token budget"


def test_fallback_reaches_candidates_after_the_second_account() -> None:
    seen: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(503 if len(seen) < 3 else 200, json={"output": [{"content": "ok"}]})

    client, control = setup_gateway(upstream, retry=True, max_attempts=1)
    third: Final = candidate(uuid4(), -1)
    control.resolution = control.resolution.model_copy(
        update={"candidates": (*control.resolution.candidates, third)}
    )

    with client:
        response: Final = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )

    assert response.status_code == 200
    assert seen == [
        f"cliproxy-{control.resolution.candidates[0].id.hex}",
        f"cliproxy-{control.resolution.candidates[1].id.hex}",
        f"cliproxy-{third.id.hex}",
    ]


@pytest.mark.parametrize("fallback,expected_attempts,expected_accounts", [(False, 5, 1), (True, 10, 2)])
def test_same_card_attempt_budget_is_independent_of_failover(fallback, expected_attempts, expected_accounts) -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        raise httpx.ConnectError("upstream unreachable", request=request)

    client, control = setup_gateway(upstream, retry=fallback, max_attempts=5)
    with client:
        response = client.post("/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"})
    assert response.status_code == 502
    assert len(calls) == expected_attempts
    assert len(set(calls)) == expected_accounts
    assert calls[:5] == [calls[0]] * 5
    assert [item.attempt for item in control.acquisitions] == list(range(1, expected_attempts + 1))
    assert len({item.request_id for item in control.acquisitions}) == 1
    assert control.acquisitions[1].routing_reason == "same_account_retry"
    assert not control.finished[0].switched_account
    if fallback:
        assert control.finished[4].switched_account
        assert control.acquisitions[5].routing_reason == "retry_failover"


@pytest.mark.parametrize(
    "error",
    [
        {"type": "error", "code": "server_error", "message": "private upstream details"},
        {"error": {"code": "server_error", "message": "private upstream details"}},
    ],
)
def test_stream_start_events_are_discarded_before_same_card_retry(error) -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        content = (
            'data: {"type":"response.created","response":{"id":"failed-attempt"}}\n\n'
            'data: {"type":"response.in_progress"}\n\n'
            f"data: {json.dumps(error)}\n\n"
            if len(calls) == 1
            else 'data: {"type":"response.created","response":{"id":"successful-attempt"}}\n\n'
            'data: {"type":"response.output_text.delta","delta":"OK"}\n\n'
            'data: {"type":"response.completed"}\n\n'
        )
        return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"})

    client, control = setup_gateway(upstream)
    control.resolution = control.resolution.model_copy(
        update={
            "candidates": tuple(
                account.model_copy(update={"supplier": "anthropic_claude"}) for account in control.resolution.candidates
            )
        }
    )
    with client:
        response = client.post(
            "/v1/responses", json={"model": "model-a", "stream": True}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert response.status_code == 200
    assert "successful-attempt" in response.text and "OK" in response.text
    assert "failed-attempt" not in response.text and "private upstream" not in response.text
    assert len(calls) == 2 and len(set(calls)) == 1
    assert control.finished[0].upstream_code == "server_error"
    assert control.finished[0].model_cooldown_seconds == 1
    assert control.finished[-1].http_status == 200


@pytest.mark.parametrize("with_history", [False, True])
def test_preoutput_overload_retries_client_tools_without_exposing_errors(with_history: bool) -> None:
    calls: list[httpx.Request] = []
    history = [
        {"role": "user", "content": "hello"},
        {"type": "reasoning", "encrypted_content": "preserve-this-state"},
        {"type": "function_call", "call_id": "old-call", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "old-call", "output": "already executed"},
    ]
    payload = {
        "model": "model-a", "stream": True,
        "input": history if with_history else "hello",
        "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
    }

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = (
            'data: {"type":"response.created","response":{"id":"discard-me"}}\n\n'
            'data: {"type":"error","code":"server_is_overloaded"}\n\n'
            if len(calls) < 3 else
            'data: {"type":"response.created","response":{"id":"success"}}\n\n'
            'data: {"type":"response.output_text.delta","delta":"OK"}\n\n'
            'data: {"type":"response.completed"}\n\n'
        )
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=3)
    with client:
        response = client.post("/v1/responses", json=payload, headers={"Authorization": f"Bearer {_KEY}"})
    assert response.status_code == 200
    assert '"delta":"OK"' in response.text
    assert response.text.count("response.completed") == 1
    assert "discard-me" not in response.text and "server_is_overloaded" not in response.text
    assert len(calls) == 3
    assert {call.url.host for call in calls} == {f"cliproxy-{control.resolution.card_id.hex}"}
    assert all(json.loads(call.content) == payload for call in calls)
    assert [item.retryable for item in control.finished] == [True, True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["overload", "timeout", "disconnect", "control", "internal", "internal_final"])
async def test_delayed_preoutput_overload_stays_hidden_while_keepalive_is_sent(failure: str) -> None:
    from starlette.requests import Request

    import litellm
    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import forward

    messages = []
    calls = []
    ping = asyncio.Event()

    class Upstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.created","response":{"id":"discard-me"}}\n\n'
            if failure == "overload":
                await asyncio.sleep(15.1)
            elif failure in ("timeout", "disconnect"):
                await asyncio.Event().wait()
            else:
                await asyncio.sleep(0.1)
            yield b'data: {"type":"error","code":"server_is_overloaded"}\n\n'

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return (
            httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Upstream())
            if len(calls) == 1 or failure == "internal_final" else
            httpx.Response(200, headers={"content-type": "text/event-stream"},
                           content=_DONE_WITH_OUTPUT)
        )

    async def send(message):
        messages.append(message)
        if b": ping" in message.get("body", b""):
            ping.set()

    async def receive():
        if failure == "disconnect":
            await ping.wait()
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()

    _, control = setup_gateway(upstream, max_attempts=3)
    if failure == "timeout":
        control.resolution = control.resolution.model_copy(update={
            "policy": control.resolution.policy.model_copy(update={
                "transport": TransportPolicy(request_timeout_seconds=1),
            }),
        })
    if failure == "control":
        class RevokedControl(Control):
            async def finish(self, result):
                await super().finish(result)
                self.revoked = True

        control = RevokedControl(control.resolution)
    request = Request({"type": "http", "path": "/v1/responses", "method": "POST", "headers": [],
                       "query_string": b"", "asgi": {"spec_version": "2.4"}}, receive)
    if failure.startswith("internal"):
        request.state.account_pool_standard_accounting = True
    selected = routes(control.resolution, "model-a", request.url.path, Headers())
    assert not isinstance(selected, Rejected)
    previous = litellm.sse_keepalive_ping_interval_seconds
    try:
        litellm.sse_keepalive_ping_interval_seconds = 0.05
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            task = asyncio.create_task(forward(request, {"model": "model-a", "stream": True}, _KEY, None,
                                               control.resolution, selected, control, client, send))
            try:
                if not failure.startswith("internal"):
                    await asyncio.wait_for(ping.wait(), timeout=1)
                    assert not task.done()
                await asyncio.wait_for(task, timeout=20)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        litellm.sse_keepalive_ping_interval_seconds = previous
    body = b"".join(message.get("body", b"") for message in messages)
    if failure.startswith("internal"):
        assert not ping.is_set()
        start: Final = next(message for message in messages if message["type"] == "http.response.start")
        headers: Final = dict(start["headers"])
        assert headers[b"x-account-pool-account-id"].decode() == str(control.resolution.card_id)
        attempts: Final = 3 if failure == "internal_final" else 2
        assert headers[b"x-account-pool-attempt"] == str(attempts).encode()
        assert len(calls) == len(control.finished) == attempts
        assert not control.finished[-1].retryable
        if failure == "internal_final":
            assert start["status"] == 503 and b"server_is_overloaded" in body
        return
    if failure != "overload":
        assert len(calls) == 1
        assert b"response.completed" not in body
        if failure != "disconnect":
            assert b'"type": "error"' in body
            assert messages[-1]["more_body"] is False
        else:
            assert control.finished[0].http_status == 499
        assert sum(message["type"] == "http.response.start" for message in messages) == 1
        return
    assert len(calls) == 2
    assert "discard-me" not in body.decode() and b"server_is_overloaded" not in body
    assert body.count(b"response.completed") == 1
    assert sum(message["type"] == "http.response.start" for message in messages) == 1
    assert [item.retryable for item in control.finished] == [True, False]


@pytest.mark.parametrize("code", ["server_is_overloaded", "unclassified_error"])
def test_tool_retry_requires_explicit_transient_error(code: str) -> None:
    client, control = setup_gateway(
        lambda _: httpx.Response(503, json={"error": {"code": code}}), retry=True, max_attempts=3
    )
    with client:
        response = client.post("/v1/responses", json={
            "model": "model-a", "input": "hello", "tools": [{"type": "function", "name": "lookup"}],
        }, headers={"Authorization": f"Bearer {_KEY}"})
    assert response.status_code == 503
    assert len(control.acquisitions) == 6
    assert len({item.account_id for item in control.acquisitions}) == 2


@pytest.mark.parametrize("tls_failure", [True, False])
def test_cliproxy_tls_handshake_diagnostic_preserves_retry_policy(tls_failure: bool) -> None:
    code = "upstream_tls_handshake_failed"
    message = "TLS handshake with upstream failed before an HTTP response."
    error = {
        "code": "internal_server_error",
        "type": "server_error",
        "message": message if tls_failure else "server error",
    }
    if tls_failure:
        error["transport_error"] = code
    client, control = setup_gateway(lambda _: httpx.Response(500, json={"error": error}), retry=True)
    policy = control.resolution.policy
    routing = policy.routing.model_copy(update={"retryable_statuses": (500,)})
    control.resolution = control.resolution.model_copy(update={"policy": policy.model_copy(update={"routing": routing})})
    with client:
        response = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello", "tools": [{"type": "function", "name": "lookup"}]},
            headers={"Authorization": f"Bearer {_KEY}"},
        )

    assert response.status_code == 500
    assert response.json()["error"] == error
    assert len(control.finished) == 4
    assert len({item.account_id for item in control.acquisitions}) == 2
    assert all(item.model_cooldown_seconds == 1 for item in control.finished)
    assert {item.upstream_code for item in control.finished} == {code if tls_failure else "internal_server_error"}
    assert {item.message for item in control.finished} == {message if tls_failure else "Upstream HTTP 500"}


@pytest.mark.parametrize("extra", [
    {"previous_response_id": "old"},
    {"conversation": "old"},
    {"background": True},
    {"tools": [{"type": "web_search"}]},
    {"input": [{"type": "item_reference", "id": "old"}]},
    {"input": [{"role": "user", "content": "go"},
               {"type": "function_call", "call_id": "unpaired", "name": "lookup", "arguments": "{}"}]},
])
def test_preoutput_overload_does_not_replay_unrecoverable_state(extra) -> None:
    client, control = setup_gateway(lambda _: httpx.Response(
        200, headers={"content-type": "text/event-stream"},
        content=b'data: {"type":"error","code":"server_is_overloaded"}\n\n',
    ), retry=True, max_attempts=3)
    with client:
        response = client.post("/v1/responses", json={
            "model": "model-a", "stream": True, "input": "hello",
            "tools": [{"type": "function", "name": "lookup"}], **extra,
        }, headers={"Authorization": f"Bearer {_KEY}"})
    assert "server_is_overloaded" in response.text
    assert len(control.acquisitions) == 1
    assert not control.finished[0].retryable


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/v1/messages", "/v1/chat/completions"])
async def test_retry_keepalive_converts_final_http_error_to_one_sse_error(path: str) -> None:
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    from litellm.proxy.management_endpoints.account_pool_retry import RetryStream

    sent = []

    async def send(message):
        sent.append(message)

    request = Request({"type": "http", "path": path, "method": "POST", "headers": []})
    output = RetryStream(request, send, uuid4())
    await output.ping()
    await JSONResponse({"error": {"message": "busy", "code": "server_is_overloaded"}}, status_code=503)(
        request.scope, request.receive, output.emit
    )
    assert sum(message["type"] == "http.response.start" for message in sent) == 1
    body = b"".join(message.get("body", b"") for message in sent)
    assert body.count(b"server_is_overloaded") == (2 if path == "/v1/responses" else 1)
    frame = json.loads(body.split(b"data: ")[-1])
    assert frame["error"]["status_code"] == 503
    assert sent[-1]["more_body"] is False


@pytest.mark.asyncio
async def test_retry_keepalive_does_not_write_after_response_commits() -> None:
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    from litellm.proxy.management_endpoints.account_pool_retry import RetryStream

    sent: Final = asyncio.Queue()

    async def send(message):
        sent.put_nowait(message)

    request: Final = Request({"type": "http", "path": "/v1/responses", "method": "POST", "headers": []})
    output: Final = RetryStream(request, send, uuid4())
    await JSONResponse({"error": {"message": "busy"}}, status_code=503)(
        request.scope, request.receive, output.emit
    )
    assert sent.qsize() == 2
    await output.ping()
    assert sent.qsize() == 2


@pytest.mark.asyncio
async def test_bootstrap_deadline_does_not_expose_unfinished_handshake_and_closes_reader() -> None:
    from litellm.proxy.management_endpoints.account_pool_retry import StreamBootstrap

    closed = asyncio.Event()

    async def chunks():
        try:
            yield b'data: {"type":"response.created"}\n\n'
            await asyncio.Event().wait()
        finally:
            closed.set()

    bootstrap = StreamBootstrap(chunks(), responses_api=True)
    try:
        await bootstrap.prepare(asyncio.get_running_loop().time() + 0.03)
        assert bootstrap.limit_reason == "preflight_timeout"
        assert not bootstrap.state.meaningful
    finally:
        await bootstrap.close()
    assert closed.is_set()


@pytest.mark.parametrize(
    "event",
    [
        {"type": "response.output_text.delta", "delta": "hello"},
        {"type": "response.function_call_arguments.delta", "delta": "{}"},
        {"type": "response.reasoning_text.delta", "delta": "thinking"},
    ],
)
def test_stream_error_after_meaningful_event_is_never_replayed(event) -> None:
    content = "data: " + json.dumps(event) + '\n\ndata: {"type":"error","code":"server_error"}\n\n'
    client, control = setup_gateway(
        lambda _: httpx.Response(200, content=content, headers={"content-type": "text/event-stream"}), retry=True
    )
    with client:
        response = client.post(
            "/v1/responses", json={"model": "model-a", "stream": True}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert response.status_code == 200
    assert len(control.acquisitions) == 1
    assert control.finished[0].http_status == 502
    assert not control.finished[0].retryable


@pytest.mark.parametrize("stream_error", [False, True])
@pytest.mark.parametrize("tools", [[], [{"type": "function", "function": {"name": "lookup"}}]])
def test_codex_retries_obey_card_budget_and_tool_replay_boundary(stream_error, tools) -> None:
    def upstream(_: httpx.Request) -> httpx.Response:
        if stream_error:
            return httpx.Response(
                200,
                content='data: {"error":{"code":"server_error"}}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(503, json={"error": {"code": "server_is_overloaded"}})

    client, control = setup_gateway(upstream, retry=True, max_attempts=5)
    with client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "stream": True, "tools": tools},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == (200 if stream_error else 503)
    if stream_error:
        assert json.loads(response.text.strip().removeprefix("data: "))["error"]["status_code"] == 502
    assert len(control.acquisitions) == len(control.finished) == 10
    assert control.acquisitions[0].account_id == control.resolution.card_id
    assert not control.finished[-1].retryable
    assert len({entry.account_id for entry in control.acquisitions}) == 2
    assert [entry.attempt for entry in control.acquisitions] == list(range(1, 11))


@pytest.mark.parametrize(
    "extra",
    [
        {"previous_response_id": "old-response"},
        {"conversation": "old-conversation"},
        {"tools": [{"type": "web_search"}]},
        {"background": True},
    ],
)
def test_stateful_or_tool_requests_are_not_replayed(extra) -> None:
    client, control = setup_gateway(
        lambda _: httpx.Response(503, json={"error": {"code": "server_error"}}), retry=True, max_attempts=5
    )
    with client:
        response = client.post(
            "/v1/responses", json={"model": "model-a", **extra}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert response.status_code == 503
    assert len(control.acquisitions) == 1


@pytest.mark.parametrize("with_tools", [False, True])
@pytest.mark.parametrize("code", ["invalid_prompt", "content_policy_violation"])
def test_stream_refusal_before_content_returns_400_without_retry(with_tools: bool, code: str) -> None:
    content: Final = (
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}\n\n'
        f'data: {{"error":{{"type":"invalid_request_error","code":"{code}",'
        '"message":"private upstream details internal-secret"}}\n\n'
    )
    client, control = setup_gateway(
        lambda _: httpx.Response(200, content=content, headers={"content-type": "text/event-stream"}),
        retry=True,
        max_attempts=5,
    )
    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "stream": True, **({"tools": [{"type": "function"}]} if with_tools else {})},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == (200 if with_tools else 400)
    error = json.loads(response.text.strip().split("data: ")[-1])["error"] if with_tools else response.json()["error"]
    assert error["code"] == code
    assert error["type"] == "invalid_request_error"
    assert "private upstream" not in response.text and "internal-secret" not in response.text
    assert len(control.acquisitions) == len(control.finished) == 1
    assert control.finished[0].http_status == 400
    assert control.finished[0].upstream_code == code
    assert control.finished[0].model_cooldown_seconds == 0
    assert not control.finished[0].retryable


@pytest.mark.parametrize(
    "delta", [{"content": "hello"}, {"tool_calls": [{"index": 0}]}, {"reasoning_content": "think"}]
)
def test_stream_refusal_after_content_preserves_error_without_replay(delta: dict[str, object]) -> None:
    content: Final = (
        "data: "
        + json.dumps({"choices": [{"index": 0, "delta": delta}]})
        + '\n\ndata: {"error":{"code":"invalid_prompt","type":"invalid_request_error",'
        '"message":"private upstream details internal-secret"}}\n\n'
    )
    client, control = setup_gateway(
        lambda _: httpx.Response(200, content=content, headers={"content-type": "text/event-stream"}),
        retry=True,
    )
    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "stream": True},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 200
    error: Final = json.loads(response.text.split("data: ")[-1])["error"]
    assert error["code"] == "invalid_prompt"
    assert error["type"] == "invalid_request_error"
    assert error["status_code"] == 400
    assert "private upstream" not in response.text and "internal-secret" not in response.text
    assert len(control.acquisitions) == len(control.finished) == 1
    assert control.finished[0].http_status == 400
    assert not control.finished[0].retryable


def test_tool_stream_failure_before_output_is_not_replayed() -> None:
    client, control = setup_gateway(
        lambda _: httpx.Response(
            200,
            content='data: {"error":{"code":"server_error"}}\n\n',
            headers={"content-type": "text/event-stream"},
        ),
        retry=True,
        max_attempts=5,
    )
    with client:
        response: Final = client.post(
            "/v1/responses",
            json={"model": "model-a", "stream": True, "tools": [{"type": "web_search"}]},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 200
    assert json.loads(response.text.removeprefix("data: "))["type"] == "error"
    assert control.finished[0].http_status == 502
    assert len(control.acquisitions) == len(control.finished) == 1
    assert not control.finished[0].retryable


def test_retry_records_one_request_chain_and_uses_next_bound_account() -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"code": "usage_limit_reached", "message": "Bearer private"}})
        return httpx.Response(200, json={"output": [{"content": "ok"}]})

    client, control = setup_gateway(upstream, retry=True)
    control.resolution = control.resolution.model_copy(
        update={
            "candidates": tuple(
                account.model_copy(update={"supplier": "anthropic_claude"}) for account in control.resolution.candidates
            )
        }
    )
    with client:
        response: Final = client.post(
            "/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert response.status_code == 200 and len(set(calls)) == 2
    assert len({request.request_id for request in control.acquisitions}) == 1
    assert control.finished[0].next_account_id == control.acquisitions[1].account_id
    assert control.finished[0].retryable and control.finished[1].http_status == 200
    assert [request.attempt for request in control.acquisitions] == [1, 2]
    assert [request.routing_reason for request in control.acquisitions] == ["automatic", "retry_failover"]
    assert "private" not in str(control.finished)


@pytest.mark.parametrize("previous_response_id,retry", [(None, False), ("upstream-response", True)])
def test_failover_requires_permission_and_does_not_replay_stateful_requests(previous_response_id, retry) -> None:
    client, control = setup_gateway(lambda _: httpx.Response(503, json={"error": {"code": "unavailable"}}), retry=retry)
    with client:
        response: Final = client.post(
            "/v1/responses",
            json={"model": "model-a", "previous_response_id": previous_response_id},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 503
    assert len(control.acquisitions) == (2 if previous_response_id is None else 1)
    assert len({item.account_id for item in control.acquisitions}) == 1
    assert not control.finished[-1].retryable


def test_read_timeout_is_not_retried_even_with_fallback_enabled() -> None:
    def upstream(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("secret upstream response", request=request)

    client, control = setup_gateway(upstream, retry=True)
    with client:
        response: Final = client.post(
            "/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert response.status_code == 504 and len(control.acquisitions) == 1
    assert control.finished[0].http_status == 504 and not control.finished[0].retryable


@pytest.mark.parametrize("streaming", (False, True))
@pytest.mark.parametrize("responses_api", (False, True))
def test_gateway_preserves_cache_usage_in_completion_logs(streaming: bool, responses_api: bool) -> None:
    usage: Final = (
        {"input_tokens": 100, "output_tokens": 9, "input_tokens_details": {"cached_tokens": 80}}
        if responses_api
        else {"prompt_tokens": 100, "completion_tokens": 9, "prompt_tokens_details": {"cached_tokens": 80}}
    )
    payload: Final = (
        {"type": "response.completed", "response": {"output": [{"content": "ok"}], "usage": usage}}
        if responses_api else {"choices": [{"delta": {"content": "ok"}}], "usage": usage}
    )
    body: Final = f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n"
    client, control = setup_gateway(
        lambda _: (
            httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
            if streaming
            else httpx.Response(200, json=payload)
        )
    )
    with client:
        response: Final = client.post(
            "/v1/responses" if responses_api else "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={"model": "model-a", "stream": streaming},
        )
    assert response.status_code == 200
    result: Final = control.finished[0].model_dump()
    assert result["input_tokens"] == 100
    assert result["output_tokens"] == 9
    assert result.get("cache_read_input_tokens") == 80
    assert result.get("cache_creation_input_tokens") == 0


def test_stream_cache_usage_preserves_zero_and_missing_fields() -> None:
    from litellm.proxy.management_endpoints.account_pool_stream import EventStream

    state: Final = EventStream()
    state.observe_payload({"usage": {"input_tokens": 12, "cache_read_input_tokens": 0}})
    state.observe_payload({"usage": {"output_tokens": 3}})
    assert getattr(state, "cache_read_input_tokens", None) == 0
    assert getattr(state, "cache_creation_input_tokens", None) is None
    assert state.input_tokens == 12
    assert state.output_tokens == 3


def test_stream_keeps_sse_and_releases_lease_after_consumption() -> None:
    stream: Final = 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: [DONE]\n\n'
    client, control = setup_gateway(
        lambda _: httpx.Response(200, content=stream, headers={"content-type": "text/event-stream"})
    )
    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "stream": True},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 200 and response.text == stream
    assert control.finished[0].http_status == 200


def test_concurrency_falls_through_to_next_candidate_without_consuming_retry_budget() -> None:
    seen: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(200, json={"output": [{"content": "ok"}]})

    client, control = setup_gateway(upstream, retry=True)
    sticky: Final = control.resolution.candidates[0].id
    control.resolution = control.resolution.model_copy(update={"sticky_account_id": sticky})
    control.unavailable_account_ids = frozenset((sticky,))
    with client:
        response: Final = client.post(
            "/v1/responses",
            json={"model": "model-a"},
            headers={"Authorization": f"Bearer {_KEY}", "x-session-id": "sticky-session"},
        )
    assert response.status_code == 200
    assert seen == [f"cliproxy-{control.resolution.candidates[1].id.hex}"]
    assert [request.attempt for request in control.acquisitions] == [1, 1]
    assert [request.allow_session_rebind for request in control.acquisitions] == [False, True]
    assert [request.routing_reason for request in control.acquisitions] == ["session_affinity", "concurrency_fallback"]


def test_truncated_stream_is_logged_as_failure_and_never_replayed() -> None:
    partial: Final = 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
    client, control = setup_gateway(
        lambda _: httpx.Response(200, content=partial, headers={"content-type": "text/event-stream"}), retry=True
    )
    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "stream": True},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert response.status_code == 200
    assert "Upstream stream interrupted" in response.text
    assert len(control.acquisitions) == 1
    assert control.finished[0].http_status == 502


def test_sticky_backup_is_kept_while_it_remains_eligible() -> None:
    card: Final = uuid4()
    backup: Final = candidate(uuid4())
    backup = backup.model_copy(update={"policy": AccountPolicy(routing=RoutingPolicy(is_backup=True))})
    control: Final = Control(
        Resolution(
            card_id=card,
            key_id=uuid4(),
            card_version=1,
            policy_version=1,
            policy=AccountPolicy(routing=RoutingPolicy(session_affinity=True, fallback_enabled=True)),
            candidates=(candidate(card, 10), backup),
            sticky_account_id=backup.id,
        )
    )
    app: Final = FastAPI()
    app.add_middleware(
        lambda app, **kwargs: _dispatch_card(AccountPoolGatewayMiddleware(app, **kwargs)),
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"output": [{"content": "ok"}]}))
        ),
    )
    with TestClient(app) as client:
        response: Final = client.post(
            "/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert response.status_code == 200
    assert control.acquisitions[0].account_id == backup.id
    assert control.acquisitions[0].routing_reason == "session_affinity"


@pytest.mark.parametrize("replay_mode", ["disabled", "migrated"])
def test_internal_forward_ignores_stale_sticky_account_and_rebinds(
    monkeypatch: pytest.MonkeyPatch, replay_mode: Literal["disabled", "migrated"]
) -> None:
    from litellm.proxy.management_endpoints.account_pool_integration import (
        INTERNAL_PREFIX,
        PoolIdentity,
        conversation_replay,
        create_ticket,
    )

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    card_a: Final = uuid4()
    card_b: Final = uuid4()
    seen: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(
            200,
            json={"id": "ok", "model": "model-a", "choices": [{"message": {"role": "assistant", "content": "hi"}}]},
        )

    class FailoverControl(Control):
        async def resolve(self, request: ResolveRequest) -> Resolution:
            assert request.trusted_card_id == card_b
            return self.resolution

    control: Final = FailoverControl(
        Resolution(
            card_id=card_b,
            key_id=uuid4(),
            card_version=1,
            policy_version=1,
            policy=AccountPolicy(routing=RoutingPolicy(session_affinity=True, fallback_enabled=True)),
            candidates=(candidate(card_b),),
            sticky_account_id=card_a,
        )
    )
    app: Final = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    token: Final = conversation_replay.set(replay_mode)
    try:
        ticket: Final = create_ticket(PoolIdentity(key_hash="caller", request_id=uuid4()), card_b)
    finally:
        conversation_replay.reset(token)
    with TestClient(app) as client:
        response: Final = client.post(
            INTERNAL_PREFIX + str(card_b) + "/v1/chat/completions",
            json={
                "model": "model-a",
                "messages": [{"role": "user", "content": "run"}],
                "tools": [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}],
            },
            headers={"Authorization": f"Bearer {ticket}", "x-session-id": "stale-session"},
        )
    assert response.status_code == 200
    assert seen == [f"cliproxy-{card_b.hex}"]
    assert len(control.acquisitions) == 1
    assert control.acquisitions[0].account_id == card_b
    assert control.acquisitions[0].allow_session_rebind is True
    assert control.acquisitions[0].routing_reason == "session_rebind"


@pytest.mark.parametrize("rebuildable", [True, False])
def test_direct_card_sticky_unavailable_only_rebinds_when_failover_ready(rebuildable: bool) -> None:
    card_a: Final = uuid4()
    card_b: Final = uuid4()
    control: Final = Control(
        Resolution(
            card_id=card_b,
            key_id=uuid4(),
            card_version=1,
            policy_version=1,
            policy=AccountPolicy(routing=RoutingPolicy(session_affinity=True, fallback_enabled=True)),
            candidates=(candidate(card_b),),
            sticky_account_id=card_a,
        )
    )
    app: Final = FastAPI()
    app.add_middleware(
        lambda inner, **kwargs: _dispatch_card(AccountPoolGatewayMiddleware(inner, **kwargs)),
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"id": "ok", "output": [{"content": "ok"}]}))
        ),
    )
    payload: Final[dict[str, object]] = (
        {
            "model": "model-a",
            "input": "run",
            "tools": [{"type": "function", "name": "read", "parameters": {"type": "object"}}],
        }
        if rebuildable
        else {"model": "model-a", "input": "run", "previous_response_id": "resp_prev"}
    )
    with TestClient(app) as client:
        response: Final = client.post(
            "/v1/responses",
            json=payload,
            headers={"Authorization": f"Bearer {_KEY}", "x-session-id": "direct-session"},
        )
    if rebuildable:
        assert response.status_code == 200
        assert len(control.acquisitions) == 1
        assert control.acquisitions[0].account_id == card_b
        assert control.acquisitions[0].allow_session_rebind is True
    else:
        assert response.status_code == 503
        assert control.acquisitions == []



@pytest.mark.parametrize("cost", [None, "", "-0.01", "nan", "inf", "1_000", "invalid"])
def test_untrusted_upstream_cost_is_not_recorded(cost: str | None) -> None:
    headers: Final = {} if cost is None else {"x-litellm-response-cost": cost}
    client, control = setup_gateway(lambda _: httpx.Response(200, headers=headers, json={"output": [{"content": "ok"}]}))

    with client:
        response: Final = client.post(
            "/v1/responses", json={"model": "model-a"}, headers={"Authorization": f"Bearer {_KEY}"}
        )

    assert response.status_code == 200
    assert control.finished[0].cost_usd is None


def test_truncated_stream_keeps_trusted_upstream_cost() -> None:
    partial: Final = 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
    client, control = setup_gateway(
        lambda _: httpx.Response(
            200,
            content=partial,
            headers={"content-type": "text/event-stream", "x-litellm-response-cost": "0.00042"},
        )
    )

    with client:
        response: Final = client.post(
            "/v1/chat/completions",
            json={"model": "model-a", "stream": True},
            headers={"Authorization": f"Bearer {_KEY}"},
        )

    assert response.status_code == 200
    assert control.finished[0].cost_usd == 0.00042


@pytest.mark.parametrize("reason", ["max_output_tokens", "content_filter"])
def test_responses_incomplete_preserves_terminal_details_and_usage(reason: str) -> None:
    from litellm.proxy.management_endpoints.account_pool_stream import EventStream

    payload: Final = {
        "type": "response.incomplete",
        "response": {
            "id": "resp-test",
            "status": "incomplete",
            "incomplete_details": {"reason": reason},
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }
    frame: Final = b"data: " + json.dumps(payload).encode()
    stream: Final = EventStream(responses_api=True)
    assert stream.observe(frame) == frame + b"\n\n"
    assert stream.terminal
    assert not stream.failed
    assert stream.meaningful
    assert stream.input_tokens == 10
    assert stream.output_tokens == 5


def test_responses_stream_errors_keep_sdk_fields_and_sequence() -> None:
    from litellm.proxy.management_endpoints.account_pool_stream import EventStream

    state: Final = EventStream(responses_api=True)
    state.observe(b'data: {"type":"response.output_text.delta","sequence_number":12,"delta":"partial"}')
    payload: Final = state.observe(b'data: {"type":"error","code":"server_error","message":"private details"}')
    error: Final = json.loads(payload.removeprefix(b"data: "))
    assert error["type"] == "error"
    assert error["sequence_number"] == 13
    assert error["message"] == "Upstream stream reported an error"
    assert error["code"] == "server_error"
    assert error["param"] is None
    assert "private details" not in payload.decode()
    assert state.failed


@pytest.mark.parametrize("payload", [
    {"input": [{"type": "reasoning", "encrypted_content": "opaque"}]},
    {"input": [{"type": "function_call_output", "output": "done"}]},
    {"messages": [{"role": "tool", "content": "done"}]},
    {"messages": [{"role": "assistant", "tool_calls": [{"id": "call"}]}]},
])
def test_stateful_payloads_without_tools_definition_are_not_replayed(payload):
    from litellm.proxy.management_endpoints.account_pool_retry import replay_safe
    assert replay_safe(payload) is False


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reject_again", [False, True])
def test_signature_recovery_is_once_on_same_card_before_output(stream: bool, reject_again: bool) -> None:
    captured = []
    payload = {"model": "model-a", "stream": stream, "messages": [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "prior", "signature": "old"},
                                             {"type": "text", "text": "answer"}]},
        {"role": "user", "content": "continue"},
    ], "metadata": {"user_id": '{"session_id":"session-a"}'}}

    def upstream(request):
        captured.append(request)
        rejected = len(captured) == 1 or reject_again
        if not stream:
            return httpx.Response(400, json={"error": {"code": "thinking_signature_invalid"}}) if rejected else httpx.Response(
                200, json={"type": "message", "content": [{"type": "text", "text": "ok"}]})
        body = 'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":7}}}\n\n'
        body += ('event: error\ndata: {"type":"error","error":{"type":"invalid_request_error","message":"Invalid signature in thinking block"}}\n\n'
                 if rejected else 'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\n')
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    client, control = setup_gateway(upstream, max_attempts=3)
    with client:
        response = client.post("/v1/messages", headers={"Authorization": f"Bearer {_KEY}"}, json=payload)
    assert len(captured) == 2
    assert captured[0].url == captured[1].url
    assert captured[0].headers["x-claude-code-session-id"] == captured[1].headers["x-claude-code-session-id"]
    assert json.loads(captured[0].content) == payload
    cleaned = json.loads(captured[1].content)
    assert cleaned["messages"][1]["content"] == [{"type": "text", "text": "answer"}]
    assert cleaned["messages"][0] == payload["messages"][0]
    assert len(control.acquisitions) == len(control.finished) == 1
    assert "signature_recovery" in control.finished[0].detail
    assert control.finished[0].http_status == (400 if reject_again else 200)
    if stream:
        assert response.text.count("event: message_start") == 1
        assert ("event: error" in response.text) == reject_again
    else:
        assert response.status_code == (400 if reject_again else 200)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/v1/responses", "/v1/messages"])
@pytest.mark.parametrize("accounting", [False, True])
@pytest.mark.parametrize("case,stream", [
    ("recovered", False), ("recovered", True),
    ("retry_exhausted", False), ("retry_exhausted", True),
    ("no_removable_state", False), ("no_removable_state", True),
    ("output_started", True), ("preflight_limit", True),
    ("retry_failed", False), ("retry_failed", True),
])
async def test_signature_diagnostics_match_observed_recovery(endpoint, accounting, case, stream) -> None:
    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import forward

    captured = []
    emitted = []
    responses_api = endpoint == "/v1/responses"
    visible = {"role": "user", "content": "synthetic visible history"}
    history = [visible]
    if case != "no_removable_state":
        history.append(
            {"type": "reasoning", "encrypted_content": "synthetic-secret"} if responses_api else
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "synthetic-secret", "signature": "synthetic-signature"},
                {"type": "text", "text": "previous answer"},
            ]}
        )
    payload = {"model": "model-a", "stream": stream, "input" if responses_api else "messages": history}

    def upstream(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        recovered = case == "recovered" and len(captured) == 2
        other_failure = case == "retry_failed" and len(captured) == 2
        code = "server_error" if other_failure else "thinking_signature_invalid"
        if not stream:
            return (
                httpx.Response(200, json={"id": "synthetic-ok", "output": [{"content": "ok"}]}) if recovered else
                httpx.Response(503 if other_failure else 400, json={"error": {"code": code}})
            )
        prefix = (
            'data: {"type":"response.output_text.delta","delta":"visible"}\n\n' if responses_api else
            'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"visible"}}\n\n'
        ) if case == "output_started" or recovered else ""
        if case == "preflight_limit":
            prefix = ": ping\n\n" * (4 * 1024 * 1024 // 8)
        event = (
            {"type": "response.completed" if responses_api else "message_stop"} if recovered else
            {"type": "error", "error": {"code": code}}
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            content=prefix + "data: " + json.dumps(event) + "\n\n",
        )

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        emitted.append(message)

    _, control = setup_gateway(upstream, max_attempts=3)
    request = Request({
        "type": "http", "path": endpoint, "method": "POST", "headers": [],
        "query_string": b"", "asgi": {"spec_version": "2.4"},
    }, receive)
    request.state.account_pool_standard_accounting = accounting
    selected = routes(control.resolution, "model-a", endpoint, Headers())
    assert not isinstance(selected, Rejected)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        await forward(request, payload, _KEY, None, control.resolution, selected, control, client, send)

    retried = case in ("recovered", "retry_exhausted", "retry_failed")
    assert len(captured) == (2 if retried else 1)
    assert len(control.acquisitions) == len(control.finished) == 1
    field = "input" if responses_api else "messages"
    assert all(body[field][0] == visible for body in captured)
    if retried:
        assert "synthetic-secret" not in json.dumps(captured[-1])
        if not responses_api:
            assert captured[-1][field][1]["content"] == [{"type": "text", "text": "previous answer"}]
    body = b"".join(message.get("body", b"") for message in emitted).decode()
    if case not in ("recovered", "retry_failed"):
        errors = (
            [json.loads(body)["error"]] if body.startswith("{") else
            [json.loads(line[6:])["error"] for line in body.splitlines() if line.startswith("data: ")
             and "error" in json.loads(line[6:])]
        )
        assert case in errors[-1]["message"]
        assert "思考状态校验失败" in errors[-1]["message"]
        assert "跨上游" not in errors[-1]["message"]
        if case != "no_removable_state":
            assert "no_removable_state" not in errors[-1]["message"]
    detail = control.finished[0].detail
    assert f"signature_recovery: {case};" in detail
    assert f"signature_retry_count={int(retried)};" in detail
    assert "same_card=true" in detail
    if case != "recovered":
        assert f"output_started={str(case == 'output_started').lower()}" in detail
    assert "synthetic-secret" not in detail and "synthetic-signature" not in detail
    if case == "preflight_limit":
        assert "visible" not in body
    assert control.finished[0].http_status == (
        200 if case == "recovered" else 502 if case == "retry_failed" and stream else
        503 if case == "retry_failed" else 400
    )


def test_native_messages_tool_stream_is_unchanged_and_never_replayed() -> None:
    captured = []
    frames = ('event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"call-1","name":"run","input":{}}}\n\n'
              'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{}"}}\n\n'
              'event: message_stop\ndata: {"type":"message_stop"}\n\n')
    def upstream(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, content=frames, headers={"content-type": "text/event-stream"})
    payload = {"model": "model-a", "stream": True, "system": "rules", "thinking": {"type": "enabled", "budget_tokens": 1024},
               "tools": [{"name": "run", "input_schema": {"type": "object"}}],
               "messages": [{"role": "user", "content": "go"}]}
    client, control = setup_gateway(upstream, max_attempts=3)
    with client:
        response = client.post("/v1/messages", headers={"Authorization": f"Bearer {_KEY}"}, json=payload)
    assert captured == [payload]
    assert response.text == frames
    assert control.finished[0].http_status == 200


@pytest.mark.parametrize("extra,reason", [
    ({"tools": [{"type": "function"}]}, "server_or_unknown_tools"),
    ({"previous_response_id": "resp_old"}, "server_state_required"),
    ({"messages": [{"role": "assistant", "content": [{"type": "thinking", "signature": "old"}]}]},
     "incomplete_history"),
    ({"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": "done"}]}]},
     "unpaired_tool_history"),
])
def test_signature_error_does_not_replay_tool_or_partial_history(extra, reason) -> None:
    captured = []
    def upstream(request):
        captured.append(request)
        return httpx.Response(400, json={"error": {"code": "thinking_signature_invalid"}})
    client, control = setup_gateway(upstream, max_attempts=3)
    with client:
        response = client.post("/v1/messages", headers={"Authorization": f"Bearer {_KEY}"}, json={
            "model": "model-a", "messages": [{"role": "user", "content": "go"},
                {"role": "assistant", "content": [{"type": "thinking", "signature": "old"}, {"type": "text", "text": "hi"}]}], **extra})
    assert response.status_code == 400
    assert len(captured) == len(control.acquisitions) == 1
    assert len(control.finished) == 1
    assert f"signature_recovery: {reason};" in control.finished[0].detail
    assert "signature_retry_count=0;" in control.finished[0].detail
    assert "output_started=false" in control.finished[0].detail
    assert "same_card=true" in control.finished[0].detail


@pytest.mark.parametrize("payload", [
    {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": "call", "input": {}}]}]},
    {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": "done"}]}]},
    {"input": [{"type": "custom_tool_call", "call_id": "call", "input": "run"}]},
])
def test_native_tool_history_is_not_replayable(payload) -> None:
    from litellm.proxy.management_endpoints.account_pool_retry import replay_safe
    assert replay_safe(payload) is False


def test_forwarded_session_is_stable_per_key_and_preserves_agent_identity() -> None:
    captured = []
    def upstream(request):
        captured.append(request)
        return httpx.Response(200, json={"type": "message", "content": [{"type": "text", "text": "ok"}]})
    client, control = setup_gateway(upstream)
    with client:
        for index in range(3):
            if index == 2:
                control.resolution = control.resolution.model_copy(update={"key_id": uuid4()})
            assert client.post("/v1/messages", headers={"Authorization": f"Bearer {_KEY}", "x-claude-code-agent-id": "worker"},
                               json={"model": "model-a", "metadata": {"user_id": '{"session_id":"same"}'},
                                     "messages": [{"role": "user", "content": "go"}]}).status_code == 200
    assert captured[0].headers["x-claude-code-session-id"] == captured[1].headers["x-claude-code-session-id"]
    assert captured[0].headers["x-claude-code-session-id"] != captured[2].headers["x-claude-code-session-id"]
    assert all(request.headers["x-claude-code-agent-id"] == "worker" for request in captured)



def test_signature_stream_error_after_output_never_replays():
    captured = []
    def upstream(request):
        captured.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"already sent"}}\n\n'
            'data: {"type":"error","error":{"code":"thinking_signature_invalid"}}\n\n'))
    client, control = setup_gateway(upstream, max_attempts=3)
    with client:
        response = client.post("/v1/messages", headers={"Authorization": f"Bearer {_KEY}"}, json={
            "model": "model-a", "stream": True, "messages": [{"role": "user", "content": "go"},
                {"role": "assistant", "content": [{"type": "thinking", "signature": "old"}, {"type": "text", "text": "old reply"}]}]})
    assert len(captured) == 1
    assert response.text.count("already sent") == 1
    assert "thinking_signature_invalid" in response.text
    assert control.finished[0].http_status == 400



def test_responses_encrypted_state_recovery_preserves_text_history():
    requests = []
    def upstream(request):
        requests.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"code": "invalid_encrypted_content"}}) if len(requests) == 1 else httpx.Response(
            200, json={"id": "resp-new", "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}]})
    client, control = setup_gateway(upstream, max_attempts=3)
    with client:
        response = client.post("/v1/responses", headers={"Authorization": f"Bearer {_KEY}"}, json={
            "model": "model-a", "prompt_cache_key": "session", "input": [
                {"role": "user", "content": "first"},
                {"type": "reasoning", "encrypted_content": "old", "summary": []},
                {"role": "assistant", "content": "answer"}, {"role": "user", "content": "continue"}]})
    assert response.status_code == 200
    assert len(requests) == 2
    assert requests[1]["input"] == [requests[0]["input"][i] for i in (0, 2, 3)]
    assert requests[1]["prompt_cache_key"] == "session"
    assert "signature_recovery" in control.finished[0].detail


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("style", ["responses", "messages", "chat"])
def test_signature_recovery_keeps_complete_client_tool_history(stream, style):
    from copy import deepcopy

    from litellm.litellm_core_utils.signature_recovery import recover_signature_history

    histories = {
        "responses": {
            "input": [
                {"role": "user", "content": "read a file"},
                {"type": "reasoning", "encrypted_content": "foreign", "summary": []},
                {"type": "function_call", "call_id": "call-1", "name": "read", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "call-1", "output": "file contents"},
            ],
            "tools": [{"type": "function", "name": "read", "parameters": {"type": "object"}}],
        },
        "messages": {
            "messages": [
                {"role": "user", "content": "read a file"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "old", "signature": "foreign"},
                        {"type": "tool_use", "id": "call-1", "name": "read", "input": {}},
                    ],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call-1", "content": "file contents"}],
                },
            ],
            "tools": [{"name": "read", "input_schema": {"type": "object"}}],
        },
        "chat": {
            "messages": [
                {"role": "user", "content": "read a file"},
                {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "old",
                    "tool_calls": [
                        {"type": "function", "id": "call-1", "function": {"name": "read", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call-1", "content": "file contents"},
            ],
            "tools": [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}],
        },
    }
    payload = {"model": "model-a", "stream": stream, **histories[style]}
    original = deepcopy(payload)
    expected = recover_signature_history(payload)
    assert expected is not None and expected["tools"] == payload["tools"]
    requests = []

    def upstream(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            if stream:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content='data: {"type":"response.created"}\n\ndata: {"type":"error","error":{"code":"thinking_signature_invalid"}}\n\n',
                )
            return httpx.Response(400, json={"error": {"code": "thinking_signature_invalid"}})
        return (
            httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
            )
            if stream
            else httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        )

    client, control = setup_gateway(upstream, max_attempts=3)
    path = {"responses": "/v1/responses", "messages": "/v1/messages", "chat": "/v1/chat/completions"}[style]
    with client:
        response = client.post(path, headers={"Authorization": f"Bearer {_KEY}"}, json=payload)
    assert response.status_code == 200
    assert requests == [original, expected]
    assert payload == original
    assert len(control.acquisitions) == 1
    assert "signature_recovery" in control.finished[0].detail


def test_image_tool_declaration_does_not_enable_generic_same_card_retry() -> None:
    from litellm.proxy.management_endpoints.account_pool_retry import failover_rebuildable, same_card_replay_safe
    payload = {"input": [{"role": "user", "content": "Draw a dot"}], "tools": [{"type": "image_generation"}]}
    assert failover_rebuildable(payload)
    assert not same_card_replay_safe(payload)


def test_signature_recovery_promotes_codex_additional_tools_and_drops_control_items() -> None:
    from litellm.litellm_core_utils.signature_recovery import recover_signature_history

    tools = [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]
    payload = {
        "model": "model-a",
        "input": [
            {"type": "additional_tools", "role": "developer", "id": "at_1", "tools": tools},
            {"type": "configuration_update", "reasoning": {"effort": "high"}},
            {"type": "compaction_trigger"},
            {"role": "user", "content": "hi"},
            {"type": "reasoning", "encrypted_content": "foreign", "summary": []},
            {"role": "assistant", "content": "ok"},
        ],
    }
    recovered = recover_signature_history(payload)
    assert recovered is not None
    assert recovered["input"] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok"},
    ]
    assert recovered["tools"] == tools
    assert (
        recover_signature_history(
            {
                "model": "model-a",
                "input": [
                    {"type": "additional_tools", "role": "developer", "tools": [{"type": "web_search"}]},
                    {"role": "user", "content": "hi"},
                ],
            }
        )
        is None
    )

    kept = recover_signature_history(
        {**payload, "tools": [{"type": "function", "name": "kept", "parameters": {"type": "object"}}]}
    )
    assert kept is not None
    assert kept["tools"] == [{"type": "function", "name": "kept", "parameters": {"type": "object"}}, *tools]


@pytest.mark.parametrize("image_tools", [[], [{"type": "image_generation"}]])
def test_responses_signature_recovery_promotes_codex_additional_tools(image_tools) -> None:
    requests: list[dict[str, object]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(400, json={"error": {"code": "thinking_signature_invalid"}})
        return httpx.Response(200, json={"id": "resp_success"})

    tools = [
        {"type": "function", "name": "exec_command", "parameters": {"type": "object"}},
        {"type": "custom", "name": "apply_patch"},
    ]
    payload = {
        "model": "model-a",
        "tools": image_tools,
        "input": [
            {"type": "additional_tools", "role": "developer", "id": "at_1", "tools": tools},
            {"role": "user", "content": "hi"},
            {"type": "reasoning", "encrypted_content": "foreign", "summary": []},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "continue"},
        ],
    }
    client, control = setup_gateway(upstream, max_attempts=3)
    with client:
        response = client.post("/v1/responses", headers={"Authorization": f"Bearer {_KEY}"}, json=payload)
    assert response.status_code == 200
    assert len(requests) == 2
    retried = requests[1]
    assert retried["tools"] == [*image_tools, *tools]
    assert all(item.get("type") != "additional_tools" for item in retried["input"])
    assert all(item.get("type") != "reasoning" for item in retried["input"])
    assert [item for item in retried["input"] if item.get("role") == "user"] == [
        {"role": "user", "content": "hi"},
        {"role": "user", "content": "continue"},
    ]
    assert "signature_recovery" in control.finished[0].detail


def test_signature_recovery_merges_tools_without_overwriting_current_definitions() -> None:
    from litellm.litellm_core_utils.signature_recovery import recover_signature_history

    current = {"type": "function", "name": "exec_command", "description": "current"}
    old = {**current, "description": "old"}
    patch = {"type": "custom", "name": "apply_patch"}
    namespace = {"type": "namespace", "name": "local", "description": "current namespace", "tools": [current]}
    payload = {
        "tools": [{"type": "image_generation"}, current, namespace],
        "input": [
            {"role": "user", "content": "Continue"},
            {"type": "additional_tools", "tools": [old, patch, {**namespace, "tools": [old, patch]}]},
        ],
    }
    recovered = recover_signature_history(payload)
    assert recovered is not None
    assert recovered["tools"] == [
        {"type": "image_generation"}, current, {**namespace, "tools": [current, patch]}, patch,
    ]
    assert payload["tools"] == [{"type": "image_generation"}, current, namespace]
    assert recovered["input"] == [{"role": "user", "content": "Continue"}]


def test_signature_recovery_strips_gemini_thought_signatures() -> None:
    from litellm.litellm_core_utils.signature_recovery import recover_signature_history

    payload = {
        "messages": [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1__thought__signature",
                        "type": "function",
                        "function": {
                            "name": "lookup",
                            "arguments": "{}",
                            "provider_specific_fields": {"thought_signature": "signature"},
                        },
                        "provider_specific_fields": {"thought_signature": "signature"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1__thought__signature", "content": "ok"},
            {"role": "user", "content": "continue"},
        ]
    }
    recovered = recover_signature_history(payload)
    assert recovered is not None
    call = recovered["messages"][1]["tool_calls"][0]
    assert call["id"] == "call_1"
    assert call["function"] == {"name": "lookup", "arguments": "{}"}
    assert recovered["messages"][2]["tool_call_id"] == "call_1"


def test_signature_recovery_keeps_readable_agent_message() -> None:
    from litellm.litellm_core_utils.signature_recovery import recover_signature_history

    agent = {
        "type": "agent_message",
        "author": "a",
        "recipient": "b",
        "content": [{"type": "input_text", "text": "visible"}],
    }
    recovered = recover_signature_history(
        {"input": [agent, {"type": "reasoning", "encrypted_content": "foreign"}, {"role": "user", "content": "continue"}]}
    )
    assert recovered is not None
    assert recovered["input"] == [agent, {"role": "user", "content": "continue"}]


def test_signature_recovery_drops_encrypted_agent_message() -> None:
    from litellm.litellm_core_utils.signature_recovery import recover_signature_history

    recovered = recover_signature_history(
        {
            "input": [
                {"type": "agent_message", "content": [{"type": "encrypted_content", "encrypted_content": "foreign"}]},
                {"role": "user", "content": "hi"},
            ]
        }
    )
    assert recovered is not None
    assert recovered["input"] == [{"role": "user", "content": "hi"}]


def test_responses_signature_recovery_preserves_agent_message() -> None:
    requests: list[dict[str, object]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(400, json={"error": {"code": "thinking_signature_invalid"}})
        return httpx.Response(200, json={"id": "resp_success"})

    agent = {
        "type": "agent_message",
        "author": "a",
        "recipient": "b",
        "content": [{"type": "input_text", "text": "visible"}],
    }
    payload = {
        "model": "model-a",
        "input": [agent, {"type": "reasoning", "encrypted_content": "foreign"}, {"role": "user", "content": "continue"}],
    }
    client, control = setup_gateway(upstream, max_attempts=3)
    with client:
        response = client.post("/v1/responses", headers={"Authorization": f"Bearer {_KEY}"}, json=payload)
    assert response.status_code == 200
    assert len(requests) == 2
    assert requests[1]["input"] == [agent, {"role": "user", "content": "continue"}]
    assert "signature_recovery" in control.finished[0].detail


def test_signature_recovery_reports_unknown_item_type() -> None:
    from litellm.litellm_core_utils.signature_recovery import signature_recovery_reason

    assert (
        signature_recovery_reason({"input": [{"type": "mystery_item"}, {"role": "user", "content": "hi"}]})
        == "unsupported_history:input[0]:mystery_item"
    )


@pytest.mark.parametrize(
    "history,tools",
    [
        ([{"type": "function_call_output", "call_id": "missing", "output": "done"}], []),
        ([{"type": "function_call", "call_id": "missing", "name": "read", "arguments": "{}"}], []),
        (
            [
                {"type": "function_call_output", "call_id": "c", "output": "done"},
                {"type": "function_call", "call_id": "c"},
            ],
            [],
        ),
        ([{"type": "web_search_call", "id": "search-1"}], [{"type": "web_search"}]),
        ([], [{"type": "mcp", "server_url": "https://example.com"}]),
        ([], [{"type": "namespace", "name": "hosted", "tools": [{"type": "web_search"}]}]),
    ],
)
def test_signature_recovery_rejects_incomplete_tools_and_server_side_actions(history, tools):
    from litellm.litellm_core_utils.signature_recovery import recover_signature_history

    assert (
        recover_signature_history(
            {
                "tools": tools,
                "input": [
                    {"role": "user", "content": "go"},
                    {"type": "reasoning", "encrypted_content": "old"},
                    *history,
                ],
            }
        )
        is None
    )


def test_signature_recovery_does_not_change_unsigned_thinking_requests_or_accept_malformed_blocks():
    from litellm.litellm_core_utils.signature_recovery import recover_signature_history

    unsigned = {"thinking": {"type": "enabled", "budget_tokens": 1024}, "messages": [{"role": "user", "content": "hello"}]}
    assert recover_signature_history(unsigned) is None
    malformed = {"messages": [{"role": "user", "content": [{"type": {"unexpected": "object"}}]}]}
    assert recover_signature_history(malformed) is None


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("style", ["responses", "chat", "messages"])
def test_cross_site_signature_recovery_preserves_visible_history_and_custom_tools(stream, style):
    from copy import deepcopy

    histories = {
        "responses": [
            {"role": "user", "content": "first"},
            {"type": "reasoning", "id": "rs_foreign", "encrypted_content": "foreign-secret", "summary": []},
            {"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "Cannot do that"}]},
            {"role": "user", "content": "Try a different task"},
            {"type": "custom_tool_call", "call_id": "c1", "namespace": "files", "name": "read", "input": "file"},
            {"type": "custom_tool_call_output", "call_id": "c1", "output": "visible result"},
        ],
        "chat": [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": None, "refusal": "Cannot do that", "tool_calls": None},
            {"role": "user", "content": "Try a different task"},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "prior", "signature": "foreign-secret"}],
             "tool_calls": [{"type": "custom", "id": "c1", "custom": {"name": "read", "input": "file"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "visible result"},
        ],
        "messages": [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "foreign-secret"},
                {"type": "text", "text": "visible answer"}, {"type": "tool_use", "id": "c1", "name": "read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "visible result"}]},
        ],
    }
    field = "input" if style == "responses" else "messages"
    tools = {
        "responses": [{"type": "namespace", "name": "files", "description": "File tools",
                       "tools": [{"type": "custom", "name": "read"}]}],
        "chat": [{"type": "custom", "custom": {"name": "read"}}],
        "messages": [{"name": "read", "input_schema": {"type": "object"}}],
    }
    payload = {"model": "model-a", "stream": stream, field: histories[style], "tools": tools[style]}
    expected = deepcopy(payload)
    if style == "responses":
        del expected[field][1]
    elif style == "chat":
        expected[field][3]["content"] = None
    else:
        del expected[field][1]["content"][0]
    original = deepcopy(payload)
    captured = []

    def upstream(request):
        captured.append(request)
        if len(captured) == 1:
            return httpx.Response(400, json={"error": {"code": "thinking_signature_invalid"}})
        if stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content='data: {"type":"response.completed","response":{"output":[{"content":"ok"}]}}\n\n')
        return httpx.Response(200, json={"id": "resp-new", "output": [{"content": "ok"}]})

    client, control = setup_gateway(upstream, max_attempts=3)
    path = {"responses": "/v1/responses", "chat": "/v1/chat/completions", "messages": "/v1/messages"}[style]
    with client:
        response = client.post(path, headers={"Authorization": f"Bearer {_KEY}"}, json=payload)
    assert response.status_code == 200
    assert [json.loads(request.content) for request in captured] == [original, expected]
    assert payload == original
    assert captured[0].url == captured[1].url
    assert captured[0].headers["authorization"] == captured[1].headers["authorization"]
    assert len(control.acquisitions) == len(control.finished) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("history_item,reason", [
    ({"type": "compaction", "encrypted_content": "foreign-secret"}, "encrypted_compaction"),
    ({"type": "context_compaction", "encrypted_content": "foreign-secret"}, "encrypted_compaction"),
    ({"type": "item_reference", "id": "opaque-private-id"}, "server_item_reference"),
    ({"role": "assistant", "content": [{"type": "private-unknown-type", "text": "private-content"}]},
     "unsupported_content"),
])
def test_cross_site_signature_failure_explains_unrecoverable_history_without_exposing_content(stream, history_item, reason):
    captured = []

    def upstream(request):
        captured.append(request)
        error = {"code": "thinking_signature_invalid", "message": "Encrypted content could not be verified"}
        if stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content="data: " + json.dumps({"type": "error", "error": error}) + "\n\n")
        return httpx.Response(400, json={"error": error})

    client, control = setup_gateway(upstream, max_attempts=3)
    with client:
        response = client.post("/v1/responses", headers={"Authorization": f"Bearer {_KEY}"}, json={
            "model": "model-a", "stream": stream, "input": [
                {"role": "user", "content": "first"},
                {"type": "reasoning", "encrypted_content": "foreign-secret"}, history_item,
                {"role": "user", "content": "continue"},
            ],
        })
    assert response.status_code == (200 if stream else 400)
    assert len(captured) == len(control.acquisitions) == len(control.finished) == 1
    assert control.finished[0].http_status == 400
    assert reason in control.finished[0].detail
    assert "input[2]" in control.finished[0].detail
    assert "signature_retry_count=0;" in control.finished[0].detail
    assert "output_started=false" in control.finished[0].detail
    assert "same_card=true" in control.finished[0].detail
    public = json.loads(response.text.removeprefix("data: ")) if stream else response.json()
    assert public["error"]["code"] == "thinking_signature_invalid"
    assert reason in public["error"]["message"]
    assert "新建会话" in public["error"]["message"]
    for secret in ("foreign-secret", "opaque-private-id", "private-unknown-type", "private-content"):
        assert secret not in response.text and secret not in control.finished[0].detail


def test_signature_recovery_keeps_multimodal_inputs_and_does_not_replay_unsigned_empty_content():
    from litellm.litellm_core_utils.signature_recovery import recover_signature_history

    user = {"role": "user", "content": [
        {"type": "input_audio", "input_audio": {"data": "audio", "format": "wav"}},
        {"type": "file", "file": {"filename": "note.txt", "file_data": "text"}},
    ]}
    refusal = {"role": "assistant", "content": [{"type": "refusal", "refusal": "Cannot do that"}], "tool_calls": None,
               "reasoning_content": "old"}
    payload = {"messages": [user, refusal], "tools": None}
    assert recover_signature_history(payload) == {
        "messages": [user, {key: value for key, value in refusal.items() if key != "reasoning_content"}], "tools": None,
    }
    unsigned = {"messages": [user, {"role": "assistant", "content": [], "refusal": "Cannot do that"}]}
    assert recover_signature_history(unsigned) is None


@pytest.mark.parametrize("with_tools", [False, True])
def test_responses_done_without_terminal_event_is_failure(with_tools: bool) -> None:
    body = b'data: {"type":"response.output_text.delta","delta":"partial"}\n\ndata: [DONE]\n\n'
    client, control = setup_gateway(
        lambda _: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"}), retry=True
    )
    with client:
        response = client.post(
            "/v1/responses",
            json={"model": "model-a", "stream": True, **({"tools": [{"type": "function"}]} if with_tools else {})},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert control.finished[0].http_status == 502
    assert control.finished[0].upstream_code == "stream_incomplete"
    assert len(control.acquisitions) == 1
    assert "partial" in response.text
    assert "response.completed" not in response.text
    assert "[DONE]" not in response.text
    assert '"type": "error"' in response.text


async def run_transport_case(upstream: httpx.AsyncByteStream, *, seconds: int = 3, send_error: bool = False,
                             heartbeat: float | None = None):
    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import Attempt, execute

    _, control = setup_gateway(lambda _: httpx.Response(200))
    control.resolution = control.resolution.model_copy(update={"sse_heartbeat_interval_seconds": heartbeat})
    lease = await control.acquire(
        AcquireRequest(
            card_key=_KEY,
            account_id=control.resolution.card_id,
            request_id=uuid4(),
            model="model-a",
            card_version=1,
            policy_version=1,
            account_version=2,
            account_policy_version=1,
            timeout_seconds=seconds,
            attempt=1,
        )
    )
    assert isinstance(lease, Lease)
    messages = []

    async def send(message):
        if send_error and message["type"] == "http.response.body":
            raise BrokenPipeError("private downstream address")
        messages.append(message)

    request = Request(
        {
            "type": "http",
            "path": "/v1/responses",
            "method": "POST",
            "headers": [],
            "query_string": b"",
            "asgi": {"spec_version": "2.4"},
        }
    )
    selected = routes(control.resolution, "model-a", "/v1/responses", Headers())
    assert not isinstance(selected, Rejected)
    attempt = Attempt(lease, "/v1/responses", send)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=upstream)
        )
    ) as client:
        await execute(
            request,
            {"model": "model-a", "stream": True},
            selected[0],
            control.resolution,
            client,
            attempt,
            None,
            seconds,
        )
    return attempt, b"".join(message.get("body", b"") for message in messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,status,code",
    [
        ("total", 504, "request_timeout"),
        ("read", 504, "upstream_read_timeout"),
        ("upstream_os", 502, "upstream_connection_error"),
        ("decode", 502, "upstream_invalid_response"),
        ("downstream", 499, "downstream_disconnected"),
    ],
)
async def test_stream_transport_failures_have_distinct_causes(mode: str, status: int, code: str) -> None:
    class Upstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.created","sequence_number":0}\n\n'
            if mode == "total":
                while True:
                    await asyncio.sleep(0.05)
                    yield b": upstream ping\n\n"
            if mode == "read":
                raise httpx.ReadTimeout("private upstream token")
            if mode == "upstream_os":
                raise OSError("private upstream address")
            if mode == "decode":
                raise httpx.DecodingError("invalid upstream response encoding")
            yield b'data: {"type":"response.completed","sequence_number":1}\n\n'

    attempt, body = await run_transport_case(Upstream(), seconds=1, send_error=mode == "downstream")
    assert attempt.result.http_status == status
    assert attempt.result.upstream_code == code
    assert "private" not in (attempt.result.model_dump_json() + body.decode())
    assert not attempt.result.retryable
    if mode != "downstream":
        assert '"type": "error"' in body.decode()
        assert code.encode() in body
        assert b"response.completed" not in body


@pytest.mark.asyncio
async def test_account_pool_stream_uses_existing_keepalive_setting() -> None:
    import litellm

    class Upstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.created"}\n\n'
            await asyncio.sleep(0.15)
            yield _DONE_WITH_OUTPUT

    previous = litellm.sse_keepalive_ping_interval_seconds
    try:
        litellm.sse_keepalive_ping_interval_seconds = 0.03
        attempt, body = await run_transport_case(Upstream())
    finally:
        litellm.sse_keepalive_ping_interval_seconds = previous
    assert b": ping" in body
    assert attempt.result.http_status == 200
    assert body.count(b"response.completed") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["internal", "disconnect_before_headers", "disconnect_during_stream"])
async def test_cancellation_source_is_recorded_without_retry_or_failover(cause: str) -> None:
    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import forward

    entered = asyncio.Event()
    closed = asyncio.Event()
    messages = []
    inbound = asyncio.Queue()

    class Upstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    async def upstream(_):
        if cause != "disconnect_during_stream":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Upstream())

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.body":
            entered.set()

    _, control = setup_gateway(lambda _: httpx.Response(200), max_attempts=1)
    request = Request({"type": "http", "method": "POST", "path": "/v1/chat/completions",
                       "headers": [], "query_string": b"", "asgi": {"spec_version": "2.0"}}, inbound.get)
    selected = routes(control.resolution, "model-a", request.url.path, Headers())
    assert not isinstance(selected, Rejected)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        task = asyncio.create_task(forward(request, {"model": "model-a", "stream": True}, _KEY, None,
                                           control.resolution, selected, control, client, send))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if cause != "internal":
                inbound.put_nowait({"type": "http.disconnect"})
            if cause != "disconnect_during_stream":
                if cause == "disconnect_before_headers":
                    assert await request.is_disconnected()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await asyncio.wait_for(task, 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert closed.is_set()
    assert len(control.acquisitions) == len(control.finished) == 1
    result = control.finished[0]
    assert result.http_status == 499
    assert result.upstream_code == ("internal_cancelled" if cause == "internal" else "downstream_disconnected")
    assert result.message == ("Request cancelled internally" if cause == "internal" else "Downstream disconnected")
    assert not result.retryable and not result.switched_account


@pytest.mark.asyncio
@pytest.mark.parametrize("interval,global_interval,has_ping", [(0, 0.03, False), (0.03, 0, True), (0.3, 0.03, False)])
async def test_account_pool_heartbeat_override_is_scoped(interval, global_interval, has_ping):
    import litellm

    class Upstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.created"}\n\n'
            await asyncio.sleep(0.15)
            yield _DONE_WITH_OUTPUT

    previous = litellm.sse_keepalive_ping_interval_seconds
    try:
        litellm.sse_keepalive_ping_interval_seconds = global_interval
        attempt, body = await run_transport_case(Upstream(), heartbeat=interval)
        assert (b": ping" in body) is has_ping
        assert litellm.sse_keepalive_ping_interval_seconds == global_interval
        assert attempt.result.http_status == 200
        assert body.count(b"response.completed") == 1
    finally:
        litellm.sse_keepalive_ping_interval_seconds = previous


@pytest.mark.parametrize("api", [False, True])
def test_stream_bootstrap_requires_responses_terminal_event(api: bool) -> None:
    from litellm.proxy.management_endpoints.account_pool_retry import StreamBootstrap

    async def chunks():
        yield b"data: [DONE]\n\n"

    bootstrap = StreamBootstrap(chunks(), responses_api=api)
    bootstrap.capture(b"data: [DONE]\n\n")
    assert bootstrap.state.terminal is (not api)


def test_read_timeout_policy_roundtrips_between_manager_and_gateway() -> None:
    from account_pool.policies import TransportPolicy as ManagerTransport

    manager = ManagerTransport(request_timeout_seconds=300, read_timeout_seconds=60)
    gateway = TransportPolicy.model_validate_json(manager.model_dump_json())
    assert gateway.request_timeout_seconds == 300
    assert gateway.read_timeout_seconds == 60
    assert ManagerTransport.model_validate_json(gateway.model_dump_json()) == manager
    for cls in (ManagerTransport, TransportPolicy):
        assert cls().read_timeout_seconds is None
        with pytest.raises(ValueError):
            cls(read_timeout_seconds=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 8])
async def test_read_idle_timeout_uses_real_socket_and_keeps_parallel_streams(count: int) -> None:
    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import Attempt, execute

    closed = []

    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
            writer.write(b'data: {"type":"response.created"}\n\n')
            await writer.drain()
            await asyncio.sleep(1.3)
            writer.write(_DONE_WITH_OUTPUT)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            closed.append(True)

    server = await asyncio.start_server(upstream, "127.0.0.1", 0)
    address = server.sockets[0].getsockname()
    _, control = setup_gateway(lambda _: httpx.Response(200))
    account = control.resolution.candidates[0]

    class LocalTransport(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            local = httpx.Request(
                request.method,
                request.url.copy_with(host="127.0.0.1", port=address[1]),
                headers=request.headers,
                stream=request.stream,
                extensions=request.extensions,
            )
            return await super().handle_async_request(local)

    async def call(idle: int):
        resolution = control.resolution.model_copy(
            update={
                "policy": AccountPolicy(
                    transport=TransportPolicy(request_timeout_seconds=10, read_timeout_seconds=idle)
                ),
                "candidates": (account,),
            }
        )
        lease = await control.acquire(
            AcquireRequest(
                card_key=_KEY,
                account_id=account.id,
                request_id=uuid4(),
                model="model-a",
                card_version=1,
                policy_version=1,
                account_version=2,
                account_policy_version=1,
                timeout_seconds=10,
                attempt=1,
            )
        )
        assert isinstance(lease, Lease)
        request = Request(
            {
                "type": "http",
                "path": "/v1/responses",
                "method": "POST",
                "headers": [],
                "query_string": b"",
                "asgi": {"spec_version": "2.4"},
            }
        )
        messages = []

        async def send(message):
            messages.append(message)

        selected = routes(resolution, "model-a", "/v1/responses", Headers())
        assert not isinstance(selected, Rejected)
        attempt = Attempt(lease, "/v1/responses", send)
        async with httpx.AsyncClient(transport=LocalTransport(verify=False), trust_env=False) as client:
            await execute(
                request, {"model": "model-a", "stream": True}, selected[0], resolution, client, attempt, None, 10
            )
        body = b"".join(m.get("body", b"") for m in messages)
        return attempt.result.http_status, attempt.result.upstream_code, b"response.completed" in body

    try:
        failures = await asyncio.gather(*(call(1) for _ in range(count)))
        successes = await asyncio.gather(*(call(5) for _ in range(count)))
    finally:
        server.close()
        await server.wait_closed()
    assert failures == [(504, "upstream_read_timeout", False)] * count
    assert successes == [(200, None, True)] * count
    assert len(closed) == count * 2

@pytest.mark.parametrize("model_test,migrated,limit,expected", [
    (True, False, 10, 1), (False, True, 2, 1), (False, False, 2, 2),
])
def test_signed_test_and_migration_attempt_limits(monkeypatch, model_test, migrated, limit, expected):
    from litellm.proxy.management_endpoints.account_pool_integration import (
        INTERNAL_PREFIX,
        PoolIdentity,
        conversation_replay,
        create_ticket,
    )
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-manager-key-" * 3)
    calls = []
    def upstream(request):
        calls.append(request.url.host)
        return httpx.Response(503, json={"error": {"code": "server_is_overloaded"}})
    _, original = setup_gateway(upstream, retry=True, max_attempts=5)
    class InternalControl(Control):
        async def resolve(self, request):
            assert request.trusted_card_id == self.resolution.card_id
            return self.resolution
    control = InternalControl(original.resolution)
    app = FastAPI()
    app.add_middleware(AccountPoolGatewayMiddleware, control_factory=lambda _: control, client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    token = conversation_replay.set("migrated" if migrated else "disabled")
    try:
        ticket = create_ticket(PoolIdentity(key_hash="caller", request_id=uuid4(), card_id=control.resolution.card_id, model_test=model_test, attempt_limit=limit), control.resolution.card_id)
    finally:
        conversation_replay.reset(token)
    with TestClient(app) as client:
        result = client.post(INTERNAL_PREFIX + str(control.resolution.card_id) + "/v1/responses", json={"model": "model-a", "input": [{"role": "user", "content": "hello"}]}, headers={"Authorization": "Bearer " + ticket})
    assert result.status_code == 503
    assert len(calls) == expected and len(set(calls)) == 1
    assert all(item.model_test is model_test for item in control.acquisitions)
    assert result.headers.get("x-account-pool-attempt") == str(expected)
    if migrated:
        assert result.headers["x-account-pool-rebuild"] == "retry-exhausted"


@pytest.mark.parametrize("ingress,path,status", [("chat", "/v1/chat/completions", 200), ("chat", "/v1/responses", 400), ("responses", "/v1/responses", 200)])
def test_controlled_passthrough_retains_protocol_auth_and_lease(monkeypatch, ingress, path, status):
    from litellm.proxy.management_endpoints.account_pool_integration import INTERNAL_PREFIX, PoolIdentity, create_ticket

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    calls = []
    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={"id": "test", "usage": {"input_tokens": 3, "output_tokens": 2}})
    _, original = setup_gateway(upstream, max_attempts=1)
    policy = original.resolution.policy.model_copy(update={"transport": TransportPolicy(passthrough_enabled=True, supported_protocols=("chat", "responses"))})
    resolution = original.resolution.model_copy(update={"policy": policy, "candidates": original.resolution.candidates[:1]})
    class InternalControl(Control):
        async def resolve(self, request):
            assert request.trusted_card_id == self.resolution.card_id
            return self.resolution
    control = InternalControl(resolution)
    app = FastAPI()
    app.add_middleware(AccountPoolGatewayMiddleware, control_factory=lambda _: control, client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    identity = PoolIdentity(key_hash="virtual-key", request_id=uuid4(), protocol=ingress)
    ticket = create_ticket(identity, resolution.card_id)
    body = {"model": "model-a", "messages": [{"role": "user", "content": "hi"}], "vendor_option": {"keep": True}}
    with TestClient(app) as client:
        url = INTERNAL_PREFIX + str(resolution.card_id) + path
        unauthorized = client.post(url, json=body, headers={"Authorization": "Bearer invalid"})
        assert unauthorized.status_code >= 400
        assert not calls and not control.acquisitions
        response = client.post(url, json=body, headers={"Authorization": "Bearer " + ticket})
    assert response.status_code == status, response.text
    if status == 200:
        assert len(calls) == len(control.acquisitions) == len(control.finished) == 1
        assert calls[0].url.path == path
        assert json.loads(calls[0].content) == body
        assert calls[0].headers["authorization"] == "Bearer internal-secret"
        assert response.json()["usage"]["output_tokens"] == 2
    else:
        assert response.json()["error"]["code"] == "account_pool_protocol_conversion_disabled"
        assert not calls and not control.acquisitions


def test_passthrough_does_not_bypass_quota(monkeypatch):
    from litellm.proxy.management_endpoints.account_pool_integration import INTERNAL_PREFIX, PoolIdentity, create_ticket
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    def upstream(request):
        pytest.fail("depleted card must not send upstream")
    _, original = setup_gateway(upstream, max_attempts=1)
    policy = original.resolution.policy.model_copy(update={"transport": TransportPolicy(passthrough_enabled=True)})
    resolution = original.resolution.model_copy(update={"policy": policy, "candidates": tuple(c.model_copy(update={"remaining_percent": 0}) for c in original.resolution.candidates[:1])})
    class InternalControl(Control):
        async def resolve(self, request):
            assert request.trusted_card_id == self.resolution.card_id
            return self.resolution
    control = InternalControl(resolution)
    app = FastAPI()
    app.add_middleware(AccountPoolGatewayMiddleware, control_factory=lambda _: control, client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    ticket = create_ticket(PoolIdentity(key_hash="virtual-key", request_id=uuid4(), protocol="responses"), resolution.card_id)
    with TestClient(app) as client:
        response = client.post(INTERNAL_PREFIX + str(resolution.card_id) + "/v1/responses", json={"model": "model-a", "input": "hi"}, headers={"Authorization": "Bearer " + ticket})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "account_pool_quota_exhausted"
    assert not control.acquisitions


@pytest.mark.parametrize("with_tools", [False, True])
def test_final_lease_rejection_must_not_claim_zero_upstream_calls(with_tools):
    calls = []

    def upstream(request):
        calls.append(str(request.url))
        control.exhausted = True
        return httpx.Response(503, json={"error": {"type": "server_error", "code": "server_error", "message": "failed"}})

    client, control = setup_gateway(upstream, retry=True, max_attempts=2)
    payload = {"model": "model-a", "input": "hello"}
    if with_tools:
        payload["tools"] = [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]
    with client:
        response = client.post("/v1/responses", json=payload, headers={"Authorization": "Bearer " + _KEY})
    print(json.dumps({  # noqa: T201  # Transaction probe records the literal preflight behavior.
        "probe": "mixed-upstream-then-lease-rejection", "with_tools": with_tools,
        "upstream_calls": len(calls), "acquisitions": len(control.acquisitions),
        "status": response.status_code, "preflight": response.headers.get("x-account-pool-preflight"),
        "upstream_statuses_recorded": [item.http_status for item in control.finished],
    }))
    assert len(calls) == 1
    assert response.status_code == 503
    assert "x-account-pool-preflight" not in response.headers

def test_degraded_headers_marker():
    from types import SimpleNamespace

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import degraded_headers

    request = SimpleNamespace(state=SimpleNamespace(account_pool_degraded_continuation="partial-history"))

    assert degraded_headers(request) == {"x-account-pool-degraded-continuation": "partial-history"}


@pytest.mark.parametrize("image_tool", [False, True])
def test_image_history_signature_recovery_preserves_result(image_tool):
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
    captured = []
    def upstream(request):
        captured.append(json.loads(request.content))
        if len(captured) == 1:
            return httpx.Response(400, json={"error": {"code": "thinking_signature_invalid", "message": "invalid signature"}})
        return httpx.Response(200, json={"id": "resp_ok", "object": "response", "output": [{"content": "ok"}]})
    client, _ = setup_gateway(upstream, max_attempts=3)
    history = [{"role": "user", "content": "hello"} for _ in range(151)] + [
        {"type": "reasoning", "encrypted_content": "foreign-state"},
        {"type": "image_generation_call", "id": "ig_original", "status": "completed", "result": png},
    ]
    with client:
        result = client.post("/v1/responses", headers={"Authorization": f"Bearer {_KEY}"}, json={"model": "model-a", "input": history, **({"tools": [{"type": "image_generation"}]} if image_tool else {})})
    assert result.status_code == 200
    assert len(captured) == 2
    assert all("encrypted_content" not in item for item in captured[-1]["input"])
    assert any(block.get("image_url") == "data:image/png;base64,"+png for item in captured[-1]["input"] for block in item.get("content", []) if isinstance(block, dict))


@pytest.mark.parametrize("code,backups,started,signal", [
    ("usage_limit_reached", True, False, True),
    ("auth_unavailable", True, False, True),
    ("subscription_expired", True, False, True),
    ("usage_limit_reached", False, False, False),
    ("usage_limit_reached", True, True, False),
    ("invalid_request_error", True, False, False),
    ("server_error", True, False, False),
])
def test_websocket_requests_history_only_for_blocked_continuation(code, backups, started, signal):
    class MissingHistory(FakeUpstreamWebSocket):
        async def send(self, message):
            if not json.loads(message).get("previous_response_id"):
                return await super().send(message)
            self.sent.append(message)
            if started:
                await self.responses.put(json.dumps({"type": "response.output_text.delta", "delta": "started"}))
            elif signal:
                await self.responses.put(json.dumps({"type": "response.created", "response": {"id": "failed"}}))
            await self.responses.put(json.dumps({"type": "error", "error": {"code": code}}))

    dialer = FakeWebSocketDialer()
    dialer.upstream = MissingHistory()
    client, control = setup_gateway(lambda _: httpx.Response(500), retry=True, websocket_dialer=dialer)
    policy = control.resolution.policy.model_copy(update={"transport": TransportPolicy(websocket="enabled")})
    candidates = tuple(
        card.model_copy(update={"policy": policy, "websocket_enabled": True})
        for card in control.resolution.candidates
    )
    control.resolution = control.resolution.model_copy(
        update={"policy": policy, "candidates": candidates if backups else candidates[:1], "websocket_enabled": True}
    )
    with client.websocket_connect("/v1/responses?model=public-model", headers={"Authorization": f"Bearer {_KEY}"}) as socket:
        create = {"type": "response.create", "model": "public-model"}
        socket.send_json({**create, "input": "Next", "previous_response_id": "resp_missing"})
        if started:
            assert socket.receive_json()["delta"] == "started"
        event = socket.receive_json()
        assert event["type"] == "error"
        if signal:
            assert event["status"] == 400
            assert event["error"]["code"] == "previous_response_not_found"
            assert event["error"]["param"] == "previous_response_id"
            assert len(dialer.upstream.sent) == 1
            socket.send_json({**create, "input": [{"role": "user", "content": "Full request"}]})
            assert socket.receive_json()["type"] == "response.completed"
        else:
            assert event["error"]["code"] == code
    assert len(dialer.requests) == 1
    assert control.finished[0].upstream_code == code
    assert not control.finished[0].switched_account


@pytest.mark.parametrize("same_key", [True, False])
def test_websocket_codex_recovery_expands_only_same_key_snapshot(same_key):
    from litellm.proxy.management_endpoints.account_pool_conversation import compaction_history

    class Expired(FakeUpstreamWebSocket):
        async def send(self, message):
            if self.sent:
                return await super().send(message)
            self.sent.append(message)
            await self.responses.put(json.dumps({"type": "error", "error": {"code": "quota_exhausted"}}))

    dialer = FakeWebSocketDialer()
    dialer.upstream = Expired()
    client, control = setup_gateway(lambda _: httpx.Response(500), retry=True, websocket_dialer=dialer)
    policy = control.resolution.policy.model_copy(update={"transport": TransportPolicy(websocket="enabled")})
    candidates = tuple(
        card.model_copy(update={"policy": policy, "websocket_enabled": True})
        for card in control.resolution.candidates
    )
    control.resolution = control.resolution.model_copy(
        update={"policy": policy, "candidates": candidates, "websocket_enabled": True}
    )
    cipher = str(uuid4())
    first = {"role": "user", "content": "Remember"}
    last = {"role": "user", "content": "Continue"}
    compaction_history.remember(str(control.resolution.key_id if same_key else uuid4()), cipher, (first,))
    items = [{"type": "compaction", "encrypted_content": cipher}, last]
    with client.websocket_connect("/v1/responses?model=public-model", headers={"Authorization": f"Bearer {_KEY}"}) as ws:
        ws.send_json({"type": "response.create", "model": "public-model", "input": items})
        assert ws.receive_json()["type"] == ("response.completed" if same_key else "error")
    sent = [json.loads(frame)["input"] for frame in dialer.upstream.sent]
    assert sent == ([items, [first, last]] if same_key else [items])


@pytest.mark.parametrize("previous,already_output", [("resp_cached", False), ("resp_missing", False), ("resp_cached", True)])
def test_websocket_old_response_id_replays_only_complete_unstarted_turn(previous, already_output):
    class OldIDUpstream(FakeUpstreamWebSocket):
        async def send(self, message):
            self.sent.append(message)
            payload = json.loads(message)
            if payload.get("previous_response_id"):
                if already_output:
                    await self.responses.put(json.dumps({"type": "response.output_text.delta", "delta": "started"}))
                event = {"type": "error", "error": {"code": "previous_response_not_found"}}
            else:
                event = {
                    "type": "response.completed",
                    "response": {"id": "resp_cached", "model": payload["model"], "output": [
                        {"type": "message", "role": "assistant", "content": "Remembered"},
                    ]},
                }
            await self.responses.put(json.dumps(event))

    class Dialer(FakeWebSocketDialer):
        def __init__(self):
            self.upstream = OldIDUpstream()
            self.requests = []

    dialer = Dialer()
    client, control = setup_gateway(lambda _: httpx.Response(500), websocket_dialer=dialer)
    policy = control.resolution.policy.model_copy(update={"transport": TransportPolicy(websocket="enabled")})
    enabled = control.resolution.candidates[0].model_copy(update={"policy": policy, "websocket_enabled": True})
    control.resolution = control.resolution.model_copy(
        update={"policy": policy, "candidates": (enabled,), "websocket_enabled": True}
    )
    with client.websocket_connect("/v1/responses?model=public-model", headers={"Authorization": f"Bearer {_KEY}"}) as socket:
        socket.send_json({"type": "response.create", "model": "public-model", "input": "Remember A"})
        assert socket.receive_json()["type"] == "response.completed"
        socket.send_json({
            "type": "response.create", "model": "public-model", "input": "Repeat A", "previous_response_id": previous,
        })
        if already_output:
            assert socket.receive_json()["delta"] == "started"
        assert socket.receive_json()["type"] == (
            "response.completed" if previous == "resp_cached" and not already_output else "error"
        )
    sent = [json.loads(item) for item in dialer.upstream.sent]
    if previous == "resp_cached" and not already_output:
        assert len(sent) == 3
        assert "previous_response_id" not in sent[-1]
        assert sent[-1]["input"] == [
            {"role": "user", "content": "Remember A"},
            {"type": "message", "role": "assistant", "content": "Remembered"},
            {"role": "user", "content": "Repeat A"},
        ]
    else:
        assert len(sent) == 2
    assert len(dialer.requests) == 1


@pytest.mark.parametrize(
    ("base", "expected"),
    (
        ("https://open.bigmodel.cn/api/coding/paas/v4", "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions"),
        ("https://api.z.ai/api/coding/paas/v4/", "https://api.z.ai/api/coding/paas/v4/chat/completions"),
        ("https://api.z.ai.example.com/api/coding/paas/v4", "https://api.z.ai.example.com/api/coding/paas/v4/v1/chat/completions"),
    ),
)
def test_glm_coding_plan_keeps_exact_upstream_chat_route(base: str, expected: str) -> None:
    client, control = setup_gateway(lambda _: httpx.Response(200))
    with client:
        candidate: Final = control.resolution.candidates[0].model_copy(
            update=MappingProxyType({"channel": "openai_compatible", "supplier": "openai_compatible", "api_base": base}),
        )
        assert upstream_url(candidate, "/v1/chat/completions") == expected

@pytest.mark.parametrize("base", ("https://open.bigmodel.cn/api/paas/v4", "https://api.z.ai/api/paas/v4/"))
@pytest.mark.parametrize("stream", (False, True))
def test_glm_standard_chat_preserves_tools_reasoning_and_stream(base, stream, monkeypatch):
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )
    seen = []

    def upstream(request):
        seen.append(request)
        assert str(request.url) == base.rstrip("/") + "/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == "glm-5.3"
        assert body["max_tokens"] == 256
        assert "max_completion_tokens" not in body
        assert body["thinking"] == {"type": "enabled"}
        assert body["reasoning_effort"] == "high"
        assert body["tools"][0]["function"]["name"] == "weather"
        assert body["tool_choice"] == "auto"
        assert request.headers["authorization"] == "Bearer fixture-standard-key"
        if stream:
            events = [
                {
                    "id": "chat-glm",
                    "model": "glm-5.3",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {"name": "weather", "arguments": "{}"},
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                },
                {"id": "chat-glm", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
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
                "model": "glm-5.3",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "reasoning_content": "use tool",
                            "tool_calls": [
                                {"id": "call_1", "type": "function", "function": {"name": "weather", "arguments": "{}"}}
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            },
        )

    client, control = setup_gateway(upstream)
    candidate = control.resolution.candidates[0].model_copy(
        update={
            "channel": "openai_compatible",
            "supplier": "openai_compatible",
            "api_base": base,
            "api_key": "fixture-standard-key",
            "enabled_models": ("glm-5.3",),
            "credentials": (),
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (candidate,)})
    with client:
        conflict = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_KEY}"},
            json={"model": "glm-5.3", "messages": [], "max_tokens": 128, "max_completion_tokens": 256})
        assert conflict.status_code == 400
        assert conflict.json()["error"].get("code") == "conflicting_token_limits", conflict.text
        assert seen == []
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={
                "model": "glm-5.3",
                "messages": [{"role": "user", "content": "weather?"}],
                "stream": stream,
                "max_completion_tokens": 256,
                "thinking": {"type": "enabled"},
                "reasoning_effort": "high",
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "weather",
                            "description": "weather",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                "tool_choice": "auto",
            },
        )
    assert response.status_code == 200, response.text
    assert len(seen) == 1
    if stream:
        assert response.text.count("[DONE]") == 1
        assert '"name":"weather"' in response.text.replace(" ", "")
    else:
        assert response.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "weather"
        assert response.json()["choices"][0]["message"]["reasoning_content"] == "use tool"


@pytest.mark.parametrize(
    "effort_in,expected_present,expected_value",
    [
        ({"effort": "high", "summary": "auto"}, True, "high"),
        ({"summary": "auto"}, False, None),
    ],
)
def test_glm_chat_unwraps_reasoning_effort_dict_and_maps_developer_role(
    effort_in: dict[str, str], expected_present: bool, expected_value: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )
    seen: list[dict[str, object]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"id": "chat-glm", "model": "glm-5.3", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]},
        )

    client, control = setup_gateway(upstream)
    candidate = control.resolution.candidates[0].model_copy(
        update={
            "channel": "openai_compatible",
            "supplier": "openai_compatible",
            "api_base": "https://open.bigmodel.cn/api/paas/v4",
            "api_key": "fixture-standard-key",
            "enabled_models": ("glm-5.3",),
            "credentials": (),
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (candidate,)})
    with client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={
                "model": "glm-5.3",
                "messages": [{"role": "developer", "content": "rules"}, {"role": "user", "content": "hi"}],
                "reasoning_effort": effort_in,
            },
        )
    assert response.status_code == 200
    assert len(seen) == 1
    sent = seen[0]
    assert sent["messages"] == [{"role": "system", "content": "rules"}, {"role": "user", "content": "hi"}]
    if expected_present:
        assert sent["reasoning_effort"] == expected_value
    else:
        assert "reasoning_effort" not in sent


@pytest.mark.parametrize(
    "api_base,effort_in,expected_effort,expected_thinking",
    [
        ("https://open.bigmodel.cn/api/paas/v4", "xhigh", "high", None),
        ("https://open.bigmodel.cn/api/paas/v4", "max", "high", None),
        ("https://open.bigmodel.cn/api/paas/v4", "minimal", "low", None),
        ("https://open.bigmodel.cn/api/paas/v4", "none", None, {"type": "disabled"}),
        ("https://api.deepseek.com/v1", "xhigh", "xhigh", None),
    ],
)
def test_compatible_chat_strips_thinking_blocks_drops_glm_web_search_and_normalizes_effort(
    api_base: str,
    effort_in: str,
    expected_effort: str | None,
    expected_thinking: dict[str, str] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )
    seen: list[dict[str, object]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"id": "chat-ok", "model": "model-a", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]},
        )

    client, control = setup_gateway(upstream)
    candidate = control.resolution.candidates[0].model_copy(
        update={
            "channel": "openai_compatible",
            "supplier": "openai_compatible",
            "api_base": api_base,
            "api_key": "fixture-standard-key",
            "enabled_models": ("model-a",),
            "credentials": (),
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (candidate,)})
    with client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={
                "model": "model-a",
                "messages": [
                    {"role": "user", "content": "hi"},
                    {
                        "role": "assistant",
                        "content": "step 1",
                        "reasoning_content": "thought",
                        "thinking_blocks": [{"type": "thinking", "thinking": "thought"}],
                    },
                    {"role": "user", "content": "next"},
                ],
                "reasoning_effort": effort_in,
                "web_search_options": {},
            },
        )
    assert response.status_code == 200
    assert len(seen) == 1
    sent = seen[0]
    assert "thinking_blocks" not in sent["messages"][1]
    assert sent["messages"][1]["reasoning_content"] == "thought"
    if "bigmodel.cn" in api_base:
        assert "web_search_options" not in sent
    else:
        assert "web_search_options" in sent
    assert sent.get("reasoning_effort") == expected_effort
    assert sent.get("thinking") == expected_thinking


@pytest.mark.parametrize(
    ("base", "chat", "standard"),
    (
        ("https://open.bigmodel.cn/api/paas/v4", True, True),
        ("https://api.z.ai/api/paas/v4/", True, True),
        ("https://open.bigmodel.cn/api/coding/paas/v4", True, False),
        ("https://api.z.ai/api/coding/paas/v4/", True, False),
        ("https://fixture.example/v1", False, False),
    ),
)
def test_glm_base_detection_separates_token_limits_from_reasoning_whitelist(base, chat, standard):
    from litellm.proxy.management_endpoints.account_pool_routing import (
        is_glm_chat_api_base,
        is_glm_standard_api_base,
    )

    assert is_glm_chat_api_base(base) is chat
    assert is_glm_standard_api_base(base) is standard


@pytest.mark.parametrize("base", ("https://open.bigmodel.cn/api/coding/paas/v4", "https://api.z.ai/api/coding/paas/v4/"))
def test_glm_coding_plan_translates_completion_token_limit(base, monkeypatch):
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )
    seen = []

    def upstream(request):
        seen.append(request)
        body = json.loads(request.content)
        assert body["max_tokens"] == 256
        assert "max_completion_tokens" not in body
        return httpx.Response(
            200,
            json={
                "id": "chat-glm",
                "model": "glm-5.3",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
            },
        )

    client, control = setup_gateway(upstream)
    candidate = control.resolution.candidates[0].model_copy(
        update={
            "channel": "openai_compatible",
            "supplier": "openai_compatible",
            "api_base": base,
            "api_key": "fixture-coding-key",
            "enabled_models": ("glm-5.3",),
            "credentials": (),
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (candidate,)})
    with client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": 256},
        )
    assert response.status_code == 200, response.text
    assert len(seen) == 1


@pytest.mark.parametrize(
    "endpoint,fields",
    [
        (
            "responses",
            {
                "input": "weather?",
                "reasoning": {"effort": "high"},
                "tools": [{"type": "function", "name": "weather", "parameters": {"type": "object", "properties": {}}}],
            },
        ),
        (
            "messages",
            {
                "messages": [{"role": "user", "content": "weather?"}],
                "max_tokens": 1024,
                "thinking": {"type": "enabled", "budget_tokens": 512},
                "tools": [{"name": "weather", "input_schema": {"type": "object", "properties": {}}}],
            },
        ),
    ],
)
def test_glm_unverified_protocol_is_not_silently_converted_or_reported_success(endpoint, fields, monkeypatch):
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.validate_url", lambda url: (url, None)
    )
    seen = []

    def upstream(request):
        seen.append(request)
        assert str(request.url) == f"https://api.z.ai/api/paas/v4/{endpoint}"
        assert json.loads(request.content) == {"model": "glm-5.3", **fields}
        return httpx.Response(
            404, json={"error": {"message": "Endpoint not supported", "code": "unsupported_endpoint"}}
        )

    client, control = setup_gateway(upstream)
    candidate = control.resolution.candidates[0].model_copy(
        update={
            "channel": "openai_compatible",
            "supplier": "openai_compatible",
            "api_base": "https://api.z.ai/api/paas/v4",
            "api_key": "fixture-standard-key",
            "enabled_models": ("glm-5.3",),
            "credentials": (),
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (candidate,)})
    with client:
        response = client.post(
            f"/v1/{endpoint}", headers={"Authorization": f"Bearer {_KEY}"}, json={"model": "glm-5.3", **fields}
        )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unsupported_endpoint"
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_gateway_resources_reuse_isolated_bounded_clients_and_drain_cleanup():
    from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources, managed_cleanup

    seen = []
    created = []

    def factory(proxy=None):
        def upstream(request):
            seen.append((proxy, request.headers.get("cookie"), request.headers.get("authorization")))
            return httpx.Response(200, headers={"set-cookie": "shared=forbidden; Path=/"})
        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        created.append(client)
        return client

    resources = GatewayHTTPResources(factory, factory, proxy_limit=1)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def finish():
        entered.set()
        await release.wait()
        assert not resources.control.is_closed
        await resources.control.post("https://control.test/finish", headers={"authorization": "Bearer manager"})

    with resources.bind():
        async with resources.upstream(None) as direct:
            await direct.get("https://upstream.test", headers={"authorization": "Bearer first"})
            await direct.get("https://upstream.test", headers={"authorization": "Bearer second"})
        async with resources.upstream(None) as reused:
            assert reused is direct
        async with resources.upstream("http://proxy-a") as first:
            async with resources.upstream("http://proxy-a") as same:
                assert same is first
            async def borrow_other():
                async with resources.upstream("http://proxy-b") as other:
                    assert other is not first
                    await other.get("https://upstream.test", headers={"authorization": "Bearer other"})
            pending = asyncio.create_task(borrow_other())
            await asyncio.sleep(0)
            assert not pending.done()
            assert not first.is_closed
        await asyncio.wait_for(pending, 1)
        assert first.is_closed
        assert len(resources.proxies) == 1
        cleanup = asyncio.create_task(managed_cleanup(finish()))
        await entered.wait()
        cleanup.cancel()
        await asyncio.sleep(0)
        cleanup.cancel()
        closing = asyncio.create_task(resources.aclose())
        await asyncio.sleep(0)
        assert not closing.done()
        assert not resources.control.is_closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await cleanup
        await closing
    assert all(client.is_closed for client in created)
    assert all(cookie is None for _, cookie, _ in seen)
    assert [auth for proxy, _, auth in seen if proxy is None] == ["Bearer first", "Bearer second", "Bearer manager"]


def test_gateway_lifespan_reuses_clients_and_resolves_session_once():
    _, original = setup_gateway(lambda _: httpx.Response(200))
    clients = []
    resolves = []

    class CountingControl(Control):
        async def resolve(self, request):
            resolves.append(request)
            return await super().resolve(request)

    control = CountingControl(original.resolution)
    def client_factory():
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"output": [{"content": "ok"}]})))
        clients.append(client)
        return client

    app = FastAPI()
    app.add_middleware(
        lambda app, **kwargs: _dispatch_card(AccountPoolGatewayMiddleware(app, **kwargs)),
        control_factory=lambda _: control, client_factory=client_factory,
    )
    with TestClient(app) as client:
        for _ in range(2):
            response = client.post("/v1/responses", headers={"Authorization": f"Bearer {_KEY}", "session-id": "fixture"},
                                   json={"model": "public-model", "input": "fixture"})
            assert response.status_code == 200
        assert len(clients) == 2
        assert len(resolves) == 2
        assert all(request.session_hash is not None for request in resolves)
        assert all(not client.is_closed for client in clients)
        assert len(control.acquisitions) == 2
        assert len(control.finished) == 2
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_finish_attempt_times_out_logging_but_still_reports(monkeypatch):
    from litellm.proxy.management_endpoints import account_pool_gateway_forwarder as module
    from litellm.proxy.management_endpoints.account_pool_gateway_contracts import AcquireRequest
    from litellm.proxy.management_endpoints.account_pool_gateway_resources import managed_cleanup

    _, control = setup_gateway(lambda _: httpx.Response(200))
    lease = await control.acquire(AcquireRequest(
        card_key=_KEY, account_id=control.resolution.card_id, request_id=uuid4(), model="model-a",
        card_version=1, policy_version=1, account_version=1, account_policy_version=1, timeout_seconds=120, attempt=1,
    ))
    async def send(message):
        pass

    class StalledLog:
        def prepare(self, result):
            return result

        def persistence_failed(self, result):
            return result.model_copy(update={"spend_sync_state": "failed"})

        async def persist(self, result):
            await asyncio.Event().wait()

    attempt = module.Attempt(lease, "/v1/responses", send, log=StalledLog())
    original_timeout = asyncio.timeout
    monkeypatch.setattr(module.asyncio, "timeout", lambda seconds: original_timeout(0.02 if seconds == 5 else seconds))
    await asyncio.wait_for(managed_cleanup(module.finish_attempt(control, attempt)), 1)
    assert len(control.finished) == 1
    assert control.finished[0].lease_id == lease.lease_id
    assert len(control.log_updates) == 1 and control.log_updates[0].spend_sync_state == "failed"


@pytest.mark.asyncio
async def test_gateway_absolute_deadline_covers_dns_before_upstream_send(monkeypatch):
    import time

    from starlette.requests import Request

    from litellm.proxy.management_endpoints import account_pool_gateway_forwarder as module

    _, control = setup_gateway(lambda _: httpx.Response(200))
    account = control.resolution.candidates[0].model_copy(update={
        "channel": "openai_compatible", "supplier": "openai_compatible", "api_base": "https://public.test/v1",
    })
    resolution = control.resolution.model_copy(update={"candidates": (account,)})
    selected = routes(resolution, "model-a", "/v1/responses", Headers())
    assert not isinstance(selected, Rejected)
    lease = await control.acquire(AcquireRequest(
        card_key=_KEY, account_id=account.id, request_id=uuid4(), model="model-a",
        card_version=1, policy_version=1, account_version=2, account_policy_version=1, timeout_seconds=120, attempt=1,
    ))
    request = Request({"type": "http", "path": "/v1/responses", "method": "POST", "headers": [], "query_string": b""})
    messages = []
    async def send(message):
        messages.append(message)
    def slow_dns(destination):
        time.sleep(0.08)
        return destination, None
    monkeypatch.setattr(module, "validate_url", slow_dns)
    attempt = module.Attempt(lease, "/v1/responses", send)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("expired lease sent upstream"))) as client:
        await module.execute(request, {"model": "model-a"}, selected[0], resolution, client, attempt, None, 120,
                             lease_deadline=asyncio.get_running_loop().time() + 0.02)
    assert attempt.result.http_status == 504
    assert attempt.result.upstream_code == "request_timeout"
    assert not getattr(request.state, "account_pool_upstream_attempted", False)
    assert messages[0]["status"] == 504


@pytest.mark.asyncio
async def test_internal_gateway_uses_one_shared_admission_slot(monkeypatch):
    from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources
    from litellm.proxy.management_endpoints.account_pool_integration import INTERNAL_PREFIX, PoolIdentity, create_ticket

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)
    _, original = setup_gateway(lambda _: httpx.Response(200))
    class InternalControl(Control):
        async def resolve(self, request):
            return self.resolution.model_copy(update={"candidates": self.resolution.candidates[:1]})
    control = InternalControl(original.resolution)
    resources = GatewayHTTPResources(lambda: httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"output": [{"content": "ok"}]})
    )))
    for _ in range(99):
        await resources.admission.acquire()
    async def ordinary(scope, receive, send):
        pytest.fail("internal request escaped gateway")
    middleware = AccountPoolGatewayMiddleware(ordinary, control_factory=lambda _: control, resources=resources)
    ticket = create_ticket(PoolIdentity(key_hash="fixture", request_id=uuid4()), control.resolution.card_id)
    body = json.dumps({"model": "model-a", "input": "fixture"}).encode()
    delivered = False
    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}
    messages = []
    async def send(message):
        messages.append(message)
    scope = {"type": "http", "path": INTERNAL_PREFIX + str(control.resolution.card_id) + "/v1/responses",
             "method": "POST", "query_string": b"", "headers": [(b"authorization", ("Bearer " + ticket).encode()),
             (b"content-type", b"application/json")]}
    try:
        await asyncio.wait_for(middleware(scope, receive, send), 1)
        assert messages[0]["status"] == 200
        assert resources.admission._value == 1
        assert len(control.acquisitions) == len(control.finished) == 1
    finally:
        await resources.aclose()


@pytest.mark.asyncio
async def test_gateway_shared_clients_reuse_real_local_tcp_connections():
    from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources

    connections = []
    requests = []
    handlers = set()

    async def server_request(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        connections.append(writer)
        try:
            while True:
                raw = await reader.readuntil(b"\r\n\r\n")
                requests.append(raw)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nSet-Cookie: blocked=yes; Path=/\r\n\r\nok")
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(server_request, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/fixture"
    resources = GatewayHTTPResources()
    try:
        for client in (resources.control, resources.direct):
            for auth in ("first", "second"):
                response = await client.get(url, headers={"authorization": f"Bearer {auth}"})
                assert response.status_code == 200
        for _ in range(2):
            async with resources.upstream(f"http://127.0.0.1:{port}") as proxy:
                assert (await proxy.get("http://upstream.invalid/fixture")).status_code == 200
        assert len(connections) == 3
        assert len(requests) == 6
        assert not any(b"\r\ncookie:" in raw.lower() for raw in requests)
        assert b"Bearer first" in requests[0] and b"Bearer second" in requests[1]
    finally:
        await resources.aclose()
        server.close()
        await server.wait_closed()
        if handlers:
            await asyncio.gather(*tuple(handlers))


@pytest.mark.asyncio
async def test_gateway_shutdown_cancellation_drains_before_closing_clients():
    from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources, managed_cleanup

    resources = GatewayHTTPResources(lambda: httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200)
    )))
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = []

    async def finish():
        entered.set()
        await release.wait()
        assert not resources.control.is_closed
        assert (await resources.control.post("https://control.test/finish")).status_code == 200
        finished.append(True)

    with resources.bind():
        cleanup = asyncio.create_task(managed_cleanup(finish()))
        await entered.wait()
        closing = asyncio.create_task(resources.aclose())
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done()
        assert not resources.control.is_closed
        release.set()
        await cleanup
        with pytest.raises(asyncio.CancelledError):
            await closing
    assert finished == [True]
    assert resources.control.is_closed and resources.direct.is_closed
    assert not resources.cleanup_tasks
    await resources.aclose()


@pytest.mark.asyncio
async def test_gateway_slow_body_cannot_exhaust_shared_admission():
    from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources

    _, control = setup_gateway(lambda _: httpx.Response(200))
    resources = GatewayHTTPResources(lambda: httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200)
    )))
    for _ in range(99):
        await resources.admission.acquire()
    started = asyncio.Event()
    async def slow_receive():
        started.set()
        await asyncio.Event().wait()
    async def ordinary(scope, receive, send):
        pytest.fail("pool request escaped gateway")
    async def discard(message):
        pass
    middleware = AccountPoolGatewayMiddleware(ordinary, control_factory=lambda _: control, resources=resources)
    body_scope = {"type": "http", "path": "/v1/responses", "method": "POST", "query_string": b"",
                  "headers": [(b"authorization", b"Bearer cpk_invalid-but-well-shaped-key"),
                              (b"content-type", b"application/json")]}
    slow = asyncio.create_task(_dispatch_card(middleware)(body_scope, slow_receive, discard))
    try:
        await started.wait()
        assert resources.admission._value == 1
        messages = []
        async def send(message):
            messages.append(message)
        models_scope = {**body_scope, "path": "/v1/models", "method": "GET",
                        "headers": [(b"authorization", f"Bearer {_KEY}".encode())]}
        await asyncio.wait_for(_dispatch_card(middleware)(models_scope, slow_receive, send), 0.5)
        assert messages[0]["status"] == 200
        assert not control.acquisitions
    finally:
        slow.cancel()
        with pytest.raises(asyncio.CancelledError):
            await slow
        for _ in range(99):
            resources.admission.release()
        await resources.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_key", (False, True))
async def test_gateway_body_timeout_is_bounded_and_keeps_auth_error_priority(valid_key, monkeypatch):
    from litellm.proxy.management_endpoints import account_pool_gateway as module
    from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources

    _, original = setup_gateway(lambda _: httpx.Response(200))
    resolutions = []
    class CountingControl(Control):
        async def resolve(self, request):
            resolutions.append(request)
            return await super().resolve(request)
    control = CountingControl(original.resolution)
    resources = GatewayHTTPResources(lambda: httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200)
    )))
    async def ordinary(scope, receive, send):
        pytest.fail("pool request escaped gateway")
    async def receive():
        await asyncio.Event().wait()
    messages = []
    async def send(message):
        messages.append(message)
    key = _KEY if valid_key else "cpk_invalid-but-well-shaped-key"
    scope = {"type": "http", "path": "/v1/responses", "method": "POST", "query_string": b"",
             "headers": [(b"authorization", f"Bearer {key}".encode()), (b"content-type", b"application/json")]}
    middleware = AccountPoolGatewayMiddleware(ordinary, control_factory=lambda _: control, resources=resources)
    original_timeout = asyncio.timeout
    monkeypatch.setattr(module.asyncio, "timeout", lambda seconds: original_timeout(0.02 if seconds == 10 else seconds))
    try:
        await asyncio.wait_for(_dispatch_card(middleware)(scope, receive, send), 1)
        assert messages[0]["status"] == (408 if valid_key else 401)
        assert len(resolutions) == 1
        assert resources.admission._value == 100
        assert not control.acquisitions
    finally:
        await resources.aclose()


@pytest.mark.parametrize("body", (b"{}", b'{"model":12}'))
def test_gateway_invalid_key_keeps_priority_over_body_model_validation(body):
    client, control = setup_gateway(lambda _: pytest.fail("invalid key sent upstream"))
    with client:
        response = client.post("/v1/responses", content=body, headers={
            "authorization": "Bearer cpk_invalid-but-well-shaped-key", "content-type": "application/json",
        })
    assert response.status_code == 401
    assert not control.acquisitions


@pytest.mark.asyncio
async def test_gateway_repeated_cancellation_drains_http_response_close_once():
    from starlette.requests import Request

    from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import forward
    from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources

    delivered = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = []
    class SlowCloseStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.output_text.delta","delta":"fixture"}\n\n'
            await asyncio.Event().wait()
        async def aclose(self):
            closing.set()
            await release.wait()
            closed.append(True)
    upstream = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=SlowCloseStream())
    _, control = setup_gateway(lambda _: upstream)
    resources = GatewayHTTPResources(lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda _: upstream)))
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}
    request = Request({"type": "http", "path": "/v1/responses", "method": "POST", "headers": [],
                       "query_string": b"", "asgi": {"spec_version": "2.4"},
                       "state": {"account_pool_standard_accounting": True}}, receive)
    async def send(message):
        if message["type"] == "http.response.body" and b"fixture" in message.get("body", b""):
            delivered.set()
    selected = routes(control.resolution, "model-a", "/v1/responses", Headers())
    assert not isinstance(selected, Rejected)
    with resources.bind():
        task = asyncio.create_task(forward(request, {"model": "model-a", "input": "fixture", "stream": True},
                                          _KEY, None, control.resolution, selected, control, resources.direct, send))
        try:
            await asyncio.wait_for(delivered.wait(), 2)
            task.cancel()
            await asyncio.wait_for(closing.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert not closed
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert closed == [True]
            assert len(control.finished) == 1
            assert not resources.direct.is_closed
            assert not resources.cleanup_tasks
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await resources.aclose()


@pytest.mark.asyncio
async def test_gateway_lru_cancellation_finishes_retired_transport_close():
    from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources

    started = asyncio.Event()
    release = asyncio.Event()
    closed = []
    class SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(200)
        async def aclose(self):
            started.set()
            await release.wait()
            closed.append(True)
    def direct():
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    resources = GatewayHTTPResources(direct, lambda _: httpx.AsyncClient(transport=SlowTransport()), proxy_limit=1)
    async with resources.upstream("http://proxy-a"):
        pass
    async def evict():
        async with resources.upstream("http://proxy-b"):
            pytest.fail("cancelled eviction borrowed another client")
    task = asyncio.create_task(evict())
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not closed
        assert resources.cleanup_tasks
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed == [True]
        assert not resources.cleanup_tasks
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await resources.aclose()


@pytest.mark.asyncio
async def test_gateway_proxy_borrow_returns_before_waiting_for_notification():
    from contextlib import AsyncExitStack

    from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources

    def factory(*args):
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    resources = GatewayHTTPResources(factory, factory)
    stack = AsyncExitStack()
    await stack.enter_async_context(resources.upstream("http://proxy-a"))
    await resources.available.acquire()
    task = asyncio.create_task(stack.aclose())
    try:
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert resources.proxies["http://proxy-a"][1] == 0
    finally:
        resources.available.release()
        await resources.aclose()


@pytest.mark.asyncio
async def test_gateway_shutdown_client_close_has_one_total_deadline(monkeypatch):
    from litellm.proxy.management_endpoints import account_pool_gateway_resources as module

    cancelled = []
    class StalledTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(200)
        async def aclose(self):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)
    resources = module.GatewayHTTPResources(lambda: httpx.AsyncClient(transport=StalledTransport()))
    original_timeout = asyncio.timeout
    monkeypatch.setattr(module.asyncio, "timeout", lambda seconds: original_timeout(0.02 if seconds == 5 else seconds))
    await asyncio.wait_for(resources.aclose(), 1)
    assert len(cancelled) == 2
    assert resources.control.is_closed and resources.direct.is_closed
    assert not resources.cleanup_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/v1/responses", "/v1/realtime"])
async def test_websocket_disconnect_cleanup_preserves_parent_cancel_scope(endpoint):
    import anyio

    _, control = setup_gateway(lambda _: httpx.Response(500))
    policy = control.resolution.policy.model_copy(update={"transport": TransportPolicy(websocket="enabled")})
    account = control.resolution.candidates[0].model_copy(update={"policy": policy, "websocket_enabled": True})
    resolution = control.resolution.model_copy(
        update={"policy": policy, "candidates": (account,), "websocket_enabled": True}
    )
    inbound = asyncio.Queue()
    await inbound.put({"type": "websocket.connect"})
    drained = asyncio.Event()

    async def receive():
        return await inbound.get()

    async def send(message):
        if message["type"] == "websocket.accept":
            await inbound.put({"type": "websocket.disconnect", "code": 1000})

    selected = routes(resolution, "model-a", endpoint, Headers(), websocket=True)
    assert not isinstance(selected, Rejected)
    websocket = WebSocket(
        {"type": "websocket", "path": endpoint, "query_string": b"model=model-a", "headers": [], "scheme": "ws"},
        receive, send,
    )
    with anyio.CancelScope() as scope:
        class CancellingUpstream(FakeUpstreamWebSocket):
            async def recv(self):
                try:
                    return await super().recv()
                except asyncio.CancelledError:
                    scope.cancel()
                    drained.set()
                    raise

        class Dialer(FakeWebSocketDialer):
            def __init__(self):
                self.upstream = CancellingUpstream()
                self.requests = []

        await forward_websocket(websocket, _KEY, "model-a", None, resolution, selected, control, Dialer())
        await anyio.lowlevel.checkpoint()
    assert scope.cancelled_caught
    assert drained.is_set()
    assert len(control.finished) == 1


def test_compatible_identity_dedicated_signing_key_survives_manager_token_rotation(compatible_identity_http, monkeypatch):
    base, path, card = "https://compatible.test/v1", "/v1/chat/completions", uuid4()
    body = {"model": "model-a", "metadata": {"litellm_user_id": "alpha"}, "messages": []}
    monkeypatch.setenv("ACCOUNT_POOL_IDENTITY_SIGNING_KEY", "dedicated-identity-key-" * 2)
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "manager-token-one-" * 4)
    _, first = compatible_identity_http(base, path, body, False, True, card, verified=True)
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "manager-token-two-" * 4)
    _, second = compatible_identity_http(base, path, body, False, True, card, verified=True)
    assert first["metadata"]["litellm_user_id"] == second["metadata"]["litellm_user_id"]


@pytest.mark.parametrize("status", [500, 502, 529, 429])
def test_client_tool_failover_switches_cards_on_transient_errors(status: int) -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if len(calls) <= 2:
            return httpx.Response(status, json={"error": {"message": "upstream transient error"}})
        return httpx.Response(200, json={"id": "resp_ok"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=2)
    payload = {
        "model": "model-a",
        "input": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
    }
    with client:
        result = client.post("/v1/responses", json=payload, headers={"Authorization": f"Bearer {_KEY}"})
    assert result.status_code == 200
    assert len(calls) == 3
    assert calls[0] == calls[1] and calls[1] != calls[2]
    assert control.finished[1].switched_account is True


def test_internal_forward_client_tool_generic_502_exposes_retry_exhausted(monkeypatch) -> None:
    from litellm.proxy.management_endpoints.account_pool_integration import (
        INTERNAL_PREFIX,
        ForwardRetryPolicy,
        PoolIdentity,
        create_ticket,
    )

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "test-only-manager-token-" * 3)

    def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"error": {"message": "bad gateway without code"}})

    _, original = setup_gateway(upstream, retry=True, max_attempts=1)

    class InternalControl(Control):
        async def resolve(self, request: ResolveRequest) -> Resolution:
            return self.resolution

    control = InternalControl(original.resolution)
    account = control.resolution.candidates[0]
    ticket = create_ticket(
        PoolIdentity(key_hash="caller", request_id=uuid4(), protocol="chat"),
        account.id,
        ForwardRetryPolicy(rate_limit=0, timeout=0, server_error=0, backoff_ms=0),
    )
    app = FastAPI()
    app.add_middleware(
        AccountPoolGatewayMiddleware,
        control_factory=lambda _: control,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    with TestClient(app) as client:
        response = client.post(
            f"{INTERNAL_PREFIX}{account.id}/v1/chat/completions",
            headers={"Authorization": f"Bearer {ticket}"},
            json={
                "model": "model-a",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
            },
        )
    assert response.status_code == 502
    assert response.headers.get("x-account-pool-failure") == "upstream_unavailable"
    assert response.headers.get("x-account-pool-rebuild") == "retry-exhausted"


def test_remote_protocol_error_before_response_switches_cards() -> None:
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("peer closed connection without sending response", request=request)
        return httpx.Response(200, json={"id": "resp_ok"})

    client, control = setup_gateway(upstream, retry=True, max_attempts=1)
    with client:
        result = client.post(
            "/v1/responses", json={"model": "model-a", "input": "hello"}, headers={"Authorization": f"Bearer {_KEY}"}
        )
    assert result.status_code == 200
    assert len(calls) == 2 and calls[0] != calls[1]
    assert control.finished[0].switched_account is True


@pytest.mark.parametrize("stream", [False, True])
def test_kimi_reasoning_cache_restores_observed_content_without_fabricating(stream: bool) -> None:
    sent_bodies: list[dict[str, object]] = []
    turn = 0

    def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content)
        sent_bodies.append(body)
        if turn == 1:
            if stream:
                sse = (
                    'data: {"id":"1","choices":[{"index":0,"delta":{"role":"assistant","reasoning_content":"Step 1 reasoning","tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"lookup","arguments":""}}]}}]}\n\n'
                    'data: {"id":"1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"q\\":\\"x\\"}"}}]}}]}\n\n'
                    'data: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
                    'data: [DONE]\n\n'
                )
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
            return httpx.Response(
                200,
                json={
                    "id": "chat_1",
                    "choices": [{
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "reasoning_content": "Step 1 reasoning",
                            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": '{"q":"x"}'}}],
                        },
                        "finish_reason": "tool_calls",
                    }],
                },
            )
        return httpx.Response(
            200,
            json={"id": "chat_2", "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]},
        )

    client, _ = setup_gateway(upstream)
    with client:
        r1 = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={"model": "model-a", "stream": stream, "messages": [{"role": "user", "content": "go"}]},
        )
        assert r1.status_code == 200
        if stream:
            _ = r1.text
        r2 = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={
                "model": "model-a",
                "messages": [
                    {"role": "user", "content": "go"},
                    {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": '{"q":"x"}'}}]},
                    {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
                    {"role": "assistant", "content": "unseen", "tool_calls": [{"id": "call_unseen", "type": "function", "function": {"name": "other", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "call_unseen", "content": "ok2"},
                ],
            },
        )
        assert r2.status_code == 200
    second_msgs = sent_bodies[1]["messages"]
    assert second_msgs[1]["reasoning_content"] == "Step 1 reasoning"
    assert "reasoning_content" not in second_msgs[3]


@pytest.mark.parametrize("stream", [False, True])
def test_reasoning_cache_isolates_same_key_sessions_and_refuses_ambiguous_collision(stream: bool) -> None:
    sent_bodies: list[dict[str, object]] = []
    turn = 0

    def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content)
        sent_bodies.append(body)
        reasoning = (
            "Thought A"
            if turn == 1
            else "Thought B"
            if turn == 2
            else "Thought ambig 1"
            if turn == 5
            else "Thought ambig 2"
            if turn == 6
            else ""
        )
        if not reasoning:
            return httpx.Response(
                200,
                json={"id": f"chat_{turn}", "choices": [{"index": 0, "message": {"role": "assistant", "content": "final"}, "finish_reason": "stop"}]},
            )
        if stream:
            sse = (
                'data: {"id":"1","choices":[{"index":0,"delta":{"role":"assistant","reasoning_content":'
                + json.dumps(reasoning)
                + ',"content":"OK"}}]}\n\n'
                'data: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                'data: [DONE]\n\n'
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
        return httpx.Response(
            200,
            json={
                "id": f"chat_{turn}",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK", "reasoning_content": reasoning}, "finish_reason": "stop"}],
            },
        )

    client, _ = setup_gateway(upstream)
    with client:
        # Case 1: Identical prompt & identical reply under different x-session-id -> isolated per session
        for sess in ("sess-alpha", "sess-beta"):
            res = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {_KEY}", "x-session-id": sess},
                json={"model": "model-a", "stream": stream, "messages": [{"role": "user", "content": "same prompt"}]},
            )
            assert res.status_code == 200
            if stream:
                _ = res.text

        r_alpha = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}", "x-session-id": "sess-alpha"},
            json={
                "model": "model-a",
                "messages": [
                    {"role": "user", "content": "same prompt"},
                    {"role": "assistant", "content": "OK"},
                    {"role": "user", "content": "follow up"},
                ],
            },
        )
        assert r_alpha.status_code == 200
        r_beta = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}", "x-session-id": "sess-beta"},
            json={
                "model": "model-a",
                "messages": [
                    {"role": "user", "content": "same prompt"},
                    {"role": "assistant", "content": "OK"},
                    {"role": "user", "content": "follow up"},
                ],
            },
        )
        assert r_beta.status_code == 200

        # Case 2: No x-session-id, identical prompt & identical reply with conflicting thoughts -> ambiguous, do not guess
        for prompt in ("shared prompt", "shared prompt"):
            res = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {_KEY}"},
                json={"model": "model-a", "stream": stream, "messages": [{"role": "user", "content": prompt}]},
            )
            assert res.status_code == 200
            if stream:
                _ = res.text
        r_ambig = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_KEY}"},
            json={
                "model": "model-a",
                "messages": [
                    {"role": "user", "content": "shared prompt"},
                    {"role": "assistant", "content": "OK"},
                    {"role": "user", "content": "next"},
                ],
            },
        )
        assert r_ambig.status_code == 200

    assert sent_bodies[2]["messages"][1]["reasoning_content"] == "Thought A"
    assert sent_bodies[3]["messages"][1]["reasoning_content"] == "Thought B"
    assert "reasoning_content" not in sent_bodies[6]["messages"][1]


def test_reasoning_cache_disambiguates_unsessioned_replies_by_context_prefix() -> None:
    from litellm.proxy.management_endpoints.account_pool_reasoning_cache import ReasoningCache

    cache = ReasoningCache()
    cache.remember(
        "key-1",
        "kimi-k2",
        {"role": "assistant", "content": "Done", "reasoning_content": "Reason topic A"},
        context_messages=[{"role": "user", "content": "Topic A"}],
    )
    cache.remember(
        "key-1",
        "kimi-k2",
        {"role": "assistant", "content": "Done", "reasoning_content": "Reason topic B"},
        context_messages=[{"role": "user", "content": "Topic B"}],
    )

    restored_a = cache.restore(
        "key-1",
        "kimi-k2",
        {
            "messages": [
                {"role": "user", "content": "Topic A"},
                {"role": "assistant", "content": "Done"},
                {"role": "user", "content": "next"},
            ]
        },
    )
    restored_b = cache.restore(
        "key-1",
        "kimi-k2",
        {
            "messages": [
                {"role": "user", "content": "Topic B"},
                {"role": "assistant", "content": "Done"},
                {"role": "user", "content": "next"},
            ]
        },
    )
    assert restored_a is not None and restored_a["messages"][1]["reasoning_content"] == "Reason topic A"
    assert restored_b is not None and restored_b["messages"][1]["reasoning_content"] == "Reason topic B"


@pytest.mark.parametrize("entry", ["empty", "other-scope", "other-model", "expired"])
def test_reasoning_cache_miss_does_not_traverse_messages(entry: str) -> None:
    from litellm.proxy.management_endpoints.account_pool_reasoning_cache import ReasoningCache

    class UnreadMessages(list):
        def __iter__(self):
            raise AssertionError("an unrelated or expired cache must not scan the conversation")

    cache = ReasoningCache(clock=lambda: 0.0, ttl_seconds=0 if entry == "expired" else 60)
    if entry != "empty":
        cache.remember(
            "other" if entry == "other-scope" else "scope",
            "other" if entry == "other-model" else "model",
            {"role": "assistant", "content": "reply", "reasoning_content": "original"},
        )
    payload = {"messages": UnreadMessages([{"role": "assistant", "content": "reply"}])}
    assert cache.restore("scope", "model", payload) is None


def test_reasoning_cache_restores_long_conversation_in_one_prefix_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.proxy.management_endpoints import account_pool_reasoning_cache as module

    cache = module.ReasoningCache()
    history = []
    for index in range(60):
        history.append({"role": "user", "content": f"question {index}"})
        reply = {"role": "assistant", "content": "same reply", "reasoning_content": f"reason {index}"}
        cache.remember("scope", "model", reply, context_messages=history)
        history.append(reply)
    stripped = [{key: value for key, value in item.items() if key != "reasoning_content"} for item in history]
    normalizations = 0
    original = module._content_text

    def counted(content):
        nonlocal normalizations
        normalizations += 1
        return original(content)

    monkeypatch.setattr(module, "_content_text", counted)
    assert cache.restore("scope", "model", {"messages": stripped}) == {"messages": history}
    assert normalizations <= 2 * len(history)
    assert cache.restore("scope", "model", {"messages": [{"role": "user", "content": "other"}, *stripped[1:]]}) is None


def test_claude_signature_lineage_remembers_and_precleans_rejected_thinking_block() -> None:
    sent_bodies: list[dict[str, object]] = []
    attempt_no = 0

    def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal attempt_no
        attempt_no += 1
        body = json.loads(request.content)
        sent_bodies.append(body)
        if attempt_no == 1:
            return httpx.Response(
                400,
                json={"error": {"type": "invalid_request_error", "message": "Invalid signature in thinking block"}},
            )
        return httpx.Response(
            200,
            json={"id": "msg_ok", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"},
        )

    client, _ = setup_gateway(upstream)
    headers = {"Authorization": f"Bearer {_KEY}", "x-claude-code-session-id": "claude-sess-1"}
    tools = [{"type": "bash_20250124", "name": "bash"}, {"type": "text_editor_20250429", "name": "str_replace_based_edit_tool"}]
    with client:
        r1 = client.post(
            "/v1/messages",
            headers=headers,
            json={
                "model": "model-a",
                "max_tokens": 1024,
                "thinking": {"type": "enabled", "budget_tokens": 512},
                "tools": tools,
                "messages": [
                    {"role": "user", "content": "run"},
                    {"role": "assistant", "content": [
                        {"type": "thinking", "thinking": "stale", "signature": "sig_bad_1"},
                        {"type": "tool_use", "id": "tu_1", "name": "bash", "input": {"command": "pwd"}},
                    ]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "/"}]},
                ],
            },
        )
        assert r1.status_code == 200
        assert len(sent_bodies) == 2
        r2 = client.post(
            "/v1/messages",
            headers=headers,
            json={
                "model": "model-a",
                "max_tokens": 1024,
                "thinking": {"type": "enabled", "budget_tokens": 512},
                "tools": tools,
                "messages": [
                    {"role": "user", "content": "run"},
                    {"role": "assistant", "content": [
                        {"type": "thinking", "thinking": "stale", "signature": "sig_bad_1"},
                        {"type": "tool_use", "id": "tu_1", "name": "bash", "input": {"command": "pwd"}},
                    ]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "/"}]},
                    {"role": "assistant", "content": [
                        {"type": "thinking", "thinking": "fresh", "signature": "sig_good_2"},
                        {"type": "tool_use", "id": "tu_2", "name": "str_replace_based_edit_tool", "input": {}},
                    ]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_2", "content": "done"}]},
                ],
            },
        )
        assert r2.status_code == 200
    assert len(sent_bodies) == 3
    third_body = sent_bodies[2]
    assert third_body["thinking"] == {"type": "enabled", "budget_tokens": 512}
    assert third_body["messages"][1]["content"] == [{"type": "tool_use", "id": "tu_1", "name": "bash", "input": {"command": "pwd"}}]
    assert third_body["messages"][3]["content"][0]["signature"] == "sig_good_2"


def test_subscription_expired_switches_immediately_without_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.asyncio.sleep",
        fake_sleep,
    )
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["authorization"])
        if len(calls) == 1:
            return httpx.Response(402, json={"error": {"code": "subscription_expired", "message": "expired"}})
        return httpx.Response(200, json={"id": "resp_ok", "output": [{"content": "ok"}]})

    client, control = setup_gateway(upstream, retry=True, max_attempts=3)
    with client:
        result = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 200
    assert len(calls) == 2
    assert len(control.acquisitions) == 2
    assert control.acquisitions[0].account_id != control.acquisitions[1].account_id
    assert slept == []
    assert control.finished[0].failure_reason == "subscription_expired"
    assert control.finished[0].switched_account is True


def test_single_card_cooldown_fails_fast_without_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.asyncio.sleep",
        fake_sleep,
    )
    client, control = setup_gateway(lambda _: pytest.fail("cooldown must not call upstream"))
    control.resolution = control.resolution.model_copy(update={"candidates": control.resolution.candidates[:1]})

    async def cooling_acquire(_: AcquireRequest) -> AcquireRejected:
        return AcquireRejected(reason="cooldown", retry_after_seconds=60)

    control.acquire = cooling_acquire  # type: ignore[method-assign]
    with client:
        result = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 429
    assert result.headers["retry-after"] == "60"
    assert slept == []


def test_retry_wait_budget_caps_cumulative_same_card_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.asyncio.sleep",
        fake_sleep,
    )
    client, control = setup_gateway(
        lambda _: httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}}, headers={"retry-after": "8"}),
        retry=True,
        max_attempts=4,
    )
    control.resolution = control.resolution.model_copy(update={"candidates": control.resolution.candidates[:1]})
    with client:
        result = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "retry_deadline_exceeded"
    assert slept == [8]
    assert len(control.acquisitions) == 2


def test_http_preflight_rejections_emit_reason_and_card_quota_exhaustion_returns_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone

    from litellm.proxy.management_endpoints.account_pool_gateway_contracts import (
        CandidateModelQuota,
        CandidateQuotaWindow,
    )

    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_gateway_forwarder.asyncio.sleep",
        fake_sleep,
    )
    client, control = setup_gateway(lambda _: pytest.fail("preflight rejection must not call upstream"))
    control.resolution = control.resolution.model_copy(update={"candidates": control.resolution.candidates[:1]})

    async def busy_acquire(_: AcquireRequest) -> AcquireRejected:
        return AcquireRejected(reason="concurrency")

    control.acquire = busy_acquire  # pyright: ignore[reportAttributeAccessIssue]  # 测试替身覆盖并发满准入
    with client:
        busy = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert busy.status_code == 503
    assert busy.headers["retry-after"] == "1"
    assert busy.headers["x-account-pool-preflight"] == "rejected"
    assert busy.headers["x-account-pool-preflight-reason"] == "concurrency"
    assert slept == [0.15]

    now: Final = datetime.now(timezone.utc)
    exhausted_card = control.resolution.candidates[0].model_copy(
        update={
            "remaining_percent": 0,
            "quota_observed_at": now,
            "quota_windows": (CandidateQuotaWindow(name="5 hour", remaining_percent=0, window_minutes=300),),
            "model_quotas": (
                CandidateModelQuota(
                    model="model-a",
                    remaining_percent=80,
                    observed_at=now,
                    windows=(CandidateQuotaWindow(name="5 hour", remaining_percent=80, window_minutes=300),),
                ),
            ),
        }
    )
    control.resolution = control.resolution.model_copy(update={"candidates": (exhausted_card,)})
    with client:
        depleted = client.post(
            "/v1/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": f"Bearer {_KEY}"},
        )
    assert depleted.status_code == 429
    assert depleted.json()["error"]["code"] == "account_pool_quota_exhausted"


def test_websocket_briefly_waits_once_on_transient_concurrency_before_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.websockets import WebSocketDisconnect

    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_websocket.asyncio.sleep",
        fake_sleep,
    )
    dialer: Final = FakeWebSocketDialer()
    client, control = setup_gateway(lambda _: httpx.Response(500), websocket_dialer=dialer)
    enabled_policy: Final = control.resolution.policy.model_copy(
        update={"transport": TransportPolicy(websocket="enabled")}
    )
    enabled_candidate: Final = control.resolution.candidates[0].model_copy(
        update={
            "policy": control.resolution.candidates[0].policy.model_copy(
                update={"transport": TransportPolicy(websocket="enabled")}
            ),
            "websocket_enabled": True,
        }
    )
    control.resolution = control.resolution.model_copy(
        update={"policy": enabled_policy, "candidates": (enabled_candidate,), "websocket_enabled": True}
    )
    original_acquire = control.acquire
    attempts = {"count": 0}

    async def transient_concurrency(request: AcquireRequest):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return AcquireRejected(reason="concurrency")
        return await original_acquire(request)

    control.acquire = transient_concurrency  # pyright: ignore[reportAttributeAccessIssue]  # 测试替身模拟瞬时并发满
    with client.websocket_connect(
        "/v1/responses?model=public-model",
        headers={"Authorization": f"Bearer {_KEY}"},
    ) as socket:
        socket.send_json({"type": "response.create", "model": "public-model", "input": "hello"})
        response = socket.receive_json()
    assert response["response"]["model"] == "public-model"
    assert attempts["count"] == 2
    assert slept == [0.15]

    always_busy_attempts = {"count": 0}

    async def always_busy(_: AcquireRequest) -> AcquireRejected:
        always_busy_attempts["count"] += 1
        return AcquireRejected(reason="concurrency")

    slept.clear()
    control.acquire = always_busy  # pyright: ignore[reportAttributeAccessIssue]  # 测试替身模拟持续并发满
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(
            "/v1/responses?model=public-model",
            headers={"Authorization": f"Bearer {_KEY}"},
        ):
            pass
    assert closed.value.code == 1013
    assert always_busy_attempts["count"] == 2
    assert slept == [0.15]
