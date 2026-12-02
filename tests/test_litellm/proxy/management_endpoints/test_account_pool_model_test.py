"""验证卡片连接测试的权限、固定路由与完整响应判定。"""
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.account_pool_integration import pool_identity
from litellm.proxy.management_endpoints.account_pool_model_test import create_model_test_router

CARD = uuid4()

class RouterDouble:
    def __init__(self, result: object):
        self.result = result
        self.calls = []
    def get_model_list(self, model_name=None):
        return [
            {"model_name": "test-model", "model_info": {"id": "other", "account_pool_environment_id": str(uuid4())}},
            {"model_name": "test-model", "model_info": {"id": "selected", "account_pool_environment_id": str(CARD)}},
        ]
    async def acompletion(self, **kwargs):
        self.calls.append((kwargs, pool_identity.get()))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result
    aresponses = acompletion
    aanthropic_messages = acompletion


def client_for(router, admin=True, greetings=(), chooser=None, settings_status=200):
    async def manager(method, path, body):
        if path == "/api/settings":
            return httpx.Response(settings_status, json={"values": {"model_test_greetings": greetings}})
        assert method == "GET" and path == f"/api/environments/{CARD}"
        return httpx.Response(200, json={"enabled": True, "enabled_models": ["test-model"]})
    def require_admin(user):
        if not admin:
            raise HTTPException(403)
    app = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(api_key="hashed-admin")
    options = {"choose_greeting": chooser} if chooser is not None else {}
    app.include_router(create_model_test_router(manager, require_admin, lambda: router, **options), prefix="/account_pool")
    return TestClient(app)


@pytest.mark.parametrize("mode", ["chat", "responses", "messages"])
@pytest.mark.parametrize("stream", [False, True])
def test_custom_greeting_chosen_once_for_each_model_test(mode, stream):
    choices = []
    def choose(values):
        choices.append(values)
        return values[-1]
    router = RouterDouble({})
    client = client_for(router, greetings=["你好", "请简短问候"], chooser=choose)
    response = client.post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model", "mode": mode, "stream": stream})
    assert response.status_code == 200
    assert choices == [("你好", "请简短问候")]
    assert len(router.calls) == 1
    kwargs = router.calls[0][0]
    assert (kwargs["input"] if mode == "responses" else kwargs["messages"][0]["content"]) == "请简短问候"


def test_greeting_settings_unavailable_does_not_silently_test_default():
    router = RouterDouble({})
    response = client_for(router, settings_status=503).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model"})
    assert response.status_code == 502
    assert router.calls == []


def test_greeting_contract_strips_blanks_and_limits_input():
    from account_pool.settings import AccountPoolSettings as ManagerSettings
    from pydantic import ValidationError

    from litellm.proxy.management_endpoints.account_pool_management_models import AccountPoolSettings
    for model in (ManagerSettings, AccountPoolSettings):
        assert model(model_test_greetings=["  你好  ", "", "  ", "Hello"]).model_test_greetings == ("你好", "Hello")
        with pytest.raises(ValidationError):
            model(model_test_greetings=["x" * 1001])
        with pytest.raises(ValidationError):
            model(model_test_greetings=["hello"] * 51)

@pytest.mark.parametrize("mode,result", [
    ("chat", {"choices": [{"message": {"content": "Hello"}, "finish_reason": "stop"}]}),
    ("responses", {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}]}),
    ("messages", {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Hello"}]}),
])
def test_selected_card_only_and_no_retry(mode, result):
    router = RouterDouble(result)
    response = client_for(router).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model", "mode": mode, "stream": False})
    assert response.status_code == 200
    assert response.json()["success"] is True
    kwargs, identity = router.calls[0]
    assert kwargs["model"] == "selected" and kwargs.get("specific_deployment") is not True
    assert kwargs["num_retries"] == 0 and kwargs["disable_fallbacks"] is True
    assert identity.card_id == CARD and identity.router_settings.num_retries == 0
    assert identity.router_settings.retry_policy.InternalServerErrorRetries == 0
    assert len(router.calls) == 1
    assert (kwargs["input"] if mode == "responses" else kwargs["messages"][0]["content"]) == "Hello. Reply briefly with Hello."
    assert pool_identity.get() is None

@pytest.mark.parametrize("mode,result", [
    ("chat", {"choices": []}),
    ("chat", {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}),
    ("chat", {"choices": [{"message": {"content": "hi"}, "finish_reason": "content_filter"}]}),
    ("responses", {"status": "incomplete", "output": []}),
    ("responses", {"status": "completed", "output": []}),
    ("messages", {"stop_reason": "tool_use", "content": [{"type": "text", "text": "Hello"}]}),
    ("messages", {"stop_reason": "end_turn", "content": []}),
])
def test_http200_is_not_success_without_complete_text(mode, result):
    response = client_for(RouterDouble(result)).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model", "mode": mode})
    assert response.json()["success"] is False


@pytest.mark.parametrize("mode,result", [
    ("chat", {"choices": [{"message": {"content": "Hello"}, "finish_reason": "length"}]}),
    ("chat", {"choices": [{"message": {"content": "", "reasoning_content": "thinking"}, "finish_reason": "stop"}]}),
    ("chat", {"choices": [{"message": {"content": "", "reasoning_content": "thinking"}, "finish_reason": "length"}]}),
])
def test_truncated_or_reasoning_only_chat_response_counts_as_complete_text(mode, result):
    response = client_for(RouterDouble(result)).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model", "mode": mode})
    assert response.json()["success"] is True
    assert response.json()["message"] == "Model returned a complete response"


def test_incomplete_response_message_names_the_upstream_reason():
    result = {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}
    response = client_for(RouterDouble(result)).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model"})
    body = response.json()
    assert body["success"] is False
    assert body["error_code"] == "incomplete_response"
    assert "finish_reason=length" in body["message"]

@pytest.mark.parametrize("mode,events,success", [
    ("chat", [{"choices": [{"delta": {"content": "Hello"}, "finish_reason": None}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]}], True),
    ("chat", [{"choices": [{"delta": {"content": "Hello"}, "finish_reason": None}]}, {"choices": [{"delta": {}, "finish_reason": "length"}]}], True),
    ("chat", [{"choices": [{"delta": {"content": "Hello"}, "finish_reason": None}]}], False),
    ("responses", [{"type": "response.completed", "response": {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}]}}], True),
    ("responses", [{"type": "response.output_text.delta", "delta": "Hello"}, {"type": "response.failed"}], False),
    ("messages", [b'event: content_block_delta\ndata: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello"}}\n\n', b'event: message_stop\ndata: {"type": "message_stop"}\n\n'], True),
    ("messages", [b'event: content_block_delta\ndata: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello"}}\n\n'], False),
    ("messages", [b'event: error\ndata: {"type": "error", "error": {"message": "boom"}}\n\n'], False),
])
def test_stream_must_complete(mode, events, success):
    async def stream() -> AsyncIterator[object]:
        for event in events:
            yield event
    response = client_for(RouterDouble(stream())).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model", "mode": mode, "stream": True})
    assert response.json()["success"] is success

@pytest.mark.parametrize("admin,model,status", [(False, "test-model", 403), (True, "missing", 400)])
def test_rejects_unauthorized_or_disabled_model(admin, model, status):
    router = RouterDouble({})
    response = client_for(router, admin).post(f"/account_pool/environments/{CARD}/test", json={"model": model})
    assert response.status_code == status and not router.calls

def test_error_does_not_expose_credentials():
    response = client_for(RouterDouble(RuntimeError("Bearer sk-secret https://private/?token=abc"))).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model"})
    assert response.json()["success"] is False
    assert "sk-secret" not in response.text and "private" not in response.text and "token=abc" not in response.text


def test_connection_error_detail_is_reported_after_redaction():
    error = RuntimeError(
        "Error code: 400 - {'error': {'message': 'unsupported parameter max_completion_tokens', "
        "'code': 'invalid_request_error'}} https://api.example.test/v1?api_key=sk-live-secret123456"
    )
    response = client_for(RouterDouble(error)).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model"})
    body = response.json()
    assert body["success"] is False
    assert body["error_code"] == "connection_test_failed"
    assert "unsupported parameter max_completion_tokens" in body["message"]
    assert "api.example.test" not in body["message"] and "sk-live-secret" not in body["message"]


@pytest.mark.parametrize("mode", ["chat", "responses"])
def test_real_router_resolves_card_by_deployment_id(monkeypatch, mode):
    import litellm
    from litellm import Router
    from litellm.types.llms.openai import ResponsesAPIResponse

    calls = []
    async def upstream(**kwargs):
        calls.append(kwargs)
        if mode == "chat":
            return litellm.ModelResponse(choices=[{"message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}])
        return ResponsesAPIResponse(id="resp_test", created_at=1, model="test-model", object="response", status="completed", output=[{"type": "message", "role": "assistant", "status": "completed", "id": "msg_test", "content": [{"type": "output_text", "text": "Hello", "annotations": []}]}])

    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "x" * 32)
    monkeypatch.setattr(litellm, "acompletion" if mode == "chat" else "aresponses", upstream)
    router = Router(model_list=[
        {"model_name": "test-model", "litellm_params": {"model": "openai/test-model", "api_key": "unused"}, "model_info": {"id": "other-id", "account_pool_environment_id": str(uuid4())}},
        {"model_name": "test-model", "litellm_params": {"model": "openai/test-model", "api_key": "unused"}, "model_info": {"id": "selected-id", "account_pool_environment_id": str(CARD)}},
    ], num_retries=0)
    try:
        response = client_for(router).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model", "mode": mode})
        assert response.json()["success"] is True, response.json()
        assert len(calls) == 1
        assert calls[0]["model_info"]["id"] == "selected-id"
    finally:
        router.discard()


@pytest.mark.parametrize("passed,restored,status", [(True, True, 200), (True, False, 409), (False, False, 409)])
@pytest.mark.parametrize("mode", ["chat", "responses"])
def test_access_only_model_test_verifies_then_synchronizes_exact_card(passed, restored, status, mode):
    import json

    events = []
    router = RouterDouble({"choices":[{"message":{"content":"Hello"},"finish_reason":"stop"}],
        "status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"Hello"}]}]})
    async def manager(method, path, body):
        if path.endswith("/access-token-fallback/verify"):
            assert method == "POST" and path == f"/api/environments/{CARD}/access-token-fallback/verify"
            assert json.loads(body) == {"model":"test-model", "confirmed":True}
            events.append("verify")
            return httpx.Response(200,json={"passed":passed,"restored":restored})
        if path == "/api/settings":
            return httpx.Response(200,json={"values":{}})
        return httpx.Response(200,json={"enabled":True,"enabled_models":["test-model"],
            "access_token_fallback":{"enabled":True,"active":False,"failure_source":"refresh","verified_models":[]}})
    async def synchronize():
        assert events == ["verify"]
        events.append("synchronize")
    def provider():
        assert events == ["verify", "synchronize"]
        return router
    app = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(api_key="hashed-admin")
    app.include_router(create_model_test_router(manager, lambda user: None, provider, synchronize=synchronize),prefix="/account_pool")
    response = TestClient(app).post(f"/account_pool/environments/{CARD}/test",json={"model":"test-model","mode":mode})
    assert response.status_code == status
    assert events == (["verify", "synchronize"] if restored else ["verify"])
    assert len(router.calls) == int(restored)
    if restored:
        assert response.json()["success"] is True
        assert router.calls[0][1].card_id == CARD
        assert router.calls[0][0]["model"] == "selected"


@pytest.mark.parametrize("expired", [False, True])
def test_access_model_test_reuses_current_proof_and_counts_verification_latency(expired):
    import asyncio
    from datetime import datetime, timedelta, timezone
    verified = []
    async def manager(method, path, body):
        if path.endswith("/access-token-fallback/verify"):
            verified.append(path)
            await asyncio.sleep(0.03)
            return httpx.Response(200, json={"passed": True, "restored": True})
        if path == "/api/settings":
            return httpx.Response(200, json={"values": {}})
        return httpx.Response(200, json={"enabled": True, "enabled_models": ["test-model"], "access_token_fallback": {
            "enabled": True, "active": True, "failure_source": "refresh", "verified_models": ["test-model"],
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=-1 if expired else 5)).isoformat(),
        }})
    async def sync():
        pass
    router = RouterDouble({"choices": [{"message": {"content": "Hello"}, "finish_reason": "stop"}]})
    app = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(api_key="hashed-admin")
    app.include_router(create_model_test_router(manager, lambda user: None, lambda: router, synchronize=sync), prefix="/account_pool")
    response = TestClient(app).post(f"/account_pool/environments/{CARD}/test", json={"model": "test-model"})
    assert response.json()["success"]
    assert len(verified) == int(expired)
    assert len(router.calls) == 1
    if expired:
        assert response.json()["elapsed_ms"] >= 25


@pytest.mark.parametrize("mode", ["chat", "responses", "messages"])
def test_model_test_keeps_internal_metadata_out_of_provider_payload(mode):
    router = RouterDouble({
        "choices": [{"message": {"content": "Hello"}, "finish_reason": "stop"}],
        "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}],
        "stop_reason": "end_turn", "content": [{"type": "text", "text": "Hello"}],
    })
    response = client_for(router).post(
        f"/account_pool/environments/{CARD}/test", json={"model": "test-model", "mode": mode}
    )
    assert response.json()["success"]
    parameters = router.calls[0][0]
    internal = "metadata" if mode == "chat" else "litellm_metadata"
    assert parameters[internal] == {"user_api_key":"hashed-admin","account_pool_model_test":True}
    if mode in ("responses", "messages"):
        assert "metadata" not in parameters


@pytest.mark.parametrize("fallback,appears", [(False, True), (False, False), (True, False)])
def test_missing_deployment_synchronizes_only_once(fallback, appears):
    router = RouterDouble({"choices": [{"message": {"content": "Hello"}, "finish_reason": "stop"}]})
    deployments = router.get_model_list()
    synchronize = AsyncMock()
    router.get_model_list = Mock(
        side_effect=lambda model_name: deployments if appears and synchronize.await_count else deployments[:1]
    )

    async def manager(method, path, body):
        if path == f"/api/environments/{CARD}":
            return httpx.Response(200, json={
                "enabled_models": ["test-model"], "enabled": True,
                "access_token_fallback": {"enabled": fallback, "failure_source": "refresh"},
            })
        if path.endswith("/access-token-fallback/verify"):
            assert fallback
            return httpx.Response(200, json={"passed": True, "restored": True})
        assert path == "/api/settings" and appears
        return httpx.Response(200, json={"values": {}})

    app = FastAPI()
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(api_key="hashed-admin")
    app.include_router(create_model_test_router(manager, lambda user: None, lambda: router, synchronize=synchronize))
    response = TestClient(app).post(f"/environments/{CARD}/test", json={"model": "test-model"})
    synchronize.assert_awaited_once_with()
    assert router.get_model_list.call_count == (1 if fallback else 2)
    if appears:
        assert response.status_code == 200 and response.json()["success"] is True
        assert router.calls[0][0]["model"] == "selected"
    else:
        assert response.status_code == 409
        assert response.json()["detail"] == "This account's model is not synchronized with the router"
        assert not router.calls
