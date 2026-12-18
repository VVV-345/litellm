"""验证协议策略绑定已鉴权身份和所选卡片，不影响普通部署。"""
from uuid import uuid4

import pytest

import litellm
from litellm.main import responses_api_bridge_check
from litellm.proxy.management_endpoints.account_pool_integration import PoolIdentity, forwarding_base, pool_identity
from litellm.proxy.management_endpoints.account_pool_native_routing import (
    RoutingSnapshot,
    eligible_deployments,
    now_utc,
    snapshots,
)
from litellm.proxy.management_endpoints.account_pool_protocols import passthrough_for_base, request_protocol


@pytest.mark.parametrize("path, expected", [("/responses", "responses"), ("/v1/responses/compact", "responses"), ("/v1/chat/completions", "chat"), ("/v1/messages", "messages"), ("/v1/images/generations", "images"), ("/models", None)])
def test_protocol_paths(path, expected):
    assert request_protocol(path) == expected

def test_passthrough_disables_chat_bridge_only_for_authenticated_selected_card(monkeypatch):
    account = uuid4()
    monkeypatch.setattr(snapshots, "values", {str(account): RoutingSnapshot(passthrough_enabled=True)})
    monkeypatch.setattr(litellm, "route_all_chat_openai_to_responses", True)
    token = pool_identity.set(PoolIdentity(key_hash="test", request_id=uuid4(), protocol="chat"))
    try:
        assert passthrough_for_base(forwarding_base(account))
        info, model = responses_api_bridge_check("gpt-5.4", "openai", api_base=forwarding_base(account))
        assert info.get("mode") != "responses" and model == "gpt-5.4"
        assert responses_api_bridge_check("gpt-5.4", "openai", api_base="https://example.test/v1")[0]["mode"] == "responses"
    finally:
        pool_identity.reset(token)
    assert not passthrough_for_base(forwarding_base(account))

def test_virtual_key_prefilter_skips_cards_without_ingress_protocol():
    a, b = str(uuid4()), str(uuid4())
    deployments = [{"model_info": {"account_pool_environment_id": account}} for account in (a,b)]
    token = pool_identity.set(PoolIdentity(key_hash="test", request_id=uuid4(), protocol="responses"))
    try:
        values = {a: RoutingSnapshot(supported_protocols=("chat",)), b: RoutingSnapshot(supported_protocols=("responses",))}
        assert eligible_deployments(deployments, "shared", values, now_utc()) == [deployments[1]]
    finally:
        pool_identity.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "responses"])
async def test_real_router_and_sdk_keep_protocol_when_passthrough_enabled(monkeypatch, mode):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from litellm import Router

    calls = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"]))), self.headers["Authorization"]))
            data = ({"id": "chat_test", "object": "chat.completion", "created": 1, "model": "gpt-5.6", "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}
                    if mode == "chat" else {"id": "resp_test", "object": "response", "created_at": 1, "model": "gpt-5.6", "status": "completed", "output": [{"type": "message", "id": "msg_test", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "Hello", "annotations": []}]}], "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}})
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    account = uuid4()
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "x" * 32)
    monkeypatch.setenv("ACCOUNT_POOL_INTERNAL_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(litellm, "route_all_chat_openai_to_responses", True)
    monkeypatch.setattr(snapshots, "values", {str(account): RoutingSnapshot(passthrough_enabled=True)})
    router = Router(model_list=[{"model_name": "shared", "litellm_params": {"model": "openai/gpt-5.6", "api_key": "unused", "use_chat_completions_api": True}, "model_info": {"id": "card", "account_pool_environment_id": str(account)}}], num_retries=0)
    token = pool_identity.set(PoolIdentity(key_hash="virtual", request_id=uuid4(), protocol=mode))
    try:
        if mode == "chat":
            result = await router.acompletion(model="shared", messages=[{"role": "user", "content": "hi"}], disable_fallbacks=True)
            assert result.choices[0].message.content == "Hello"
        else:
            result = await router.aresponses(model="shared", input="hi", disable_fallbacks=True)
            assert result.status == "completed"
        assert len(calls) == 1
        assert calls[0][0].endswith("/chat/completions" if mode == "chat" else "/responses")
        assert calls[0][1]["model"] == "gpt-5.6"
        assert calls[0][2].startswith("Bearer ") and "unused" not in calls[0][2]
    finally:
        pool_identity.reset(token)
        router.discard()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("path", ["/v1/realtime", "/v1/responses", "/v1/messages", "/v1/images/generations"])
def test_empty_protocol_selection_rejects_http_and_websocket_paths(path):
    from starlette.datastructures import Headers

    from litellm.proxy.management_endpoints.account_pool_management_models import AccountPolicy, TransportPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import protocol_policy
    rejected = protocol_policy(AccountPolicy(transport=TransportPolicy(supported_protocols=())), path, Headers(), False)
    assert rejected is not None and rejected.code == "account_pool_protocol_disabled"


def test_codex_client_gate_matches_originators_after_normalization_and_blocks_compact_by_default():
    from starlette.datastructures import Headers

    from litellm.proxy.management_endpoints.account_pool_management_models import AccountPolicy, CodexPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import protocol_policy

    policy = AccountPolicy(
        codex=CodexPolicy(cli_only=True, allow_app_server=True, allow_app_server_clients=(" Codex_App ",))
    )
    assert policy.codex is not None and policy.codex.allow_app_server_clients == ("codex_app",)
    assert protocol_policy(policy, "/v1/responses", Headers({"originator": "CODEX_APP"}), False) is None
    assert protocol_policy(policy, "/v1/responses", Headers({"user-agent": "codex_cli_rs/1.0"}), False) is None
    denied = protocol_policy(policy, "/v1/responses", Headers({"user-agent": "curl/8.0"}), False)
    assert denied is not None and denied.status == 403
    compact = protocol_policy(AccountPolicy(codex=CodexPolicy()), "/v1/responses/compact", Headers(), False)
    assert compact is not None and compact.status == 403
    open_responses = protocol_policy(
        AccountPolicy(codex=CodexPolicy()), "/v1/responses", Headers({"user-agent": "curl/8.0"}), False
    )
    assert open_responses is None


@pytest.mark.asyncio
async def test_websocket_checks_each_turn_and_moves_before_output():
    import asyncio
    import json

    from starlette.datastructures import Headers
    from starlette.websockets import WebSocket

    from litellm.proxy.management_endpoints.account_pool_gateway_contracts import AcquireRejected
    from litellm.proxy.management_endpoints.account_pool_management_models import TransportPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import routes
    from litellm.proxy.management_endpoints.account_pool_websocket import forward_websocket
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import (
        FakeWebSocketDialer,
        setup_gateway,
    )

    dialer = FakeWebSocketDialer()
    _, control = setup_gateway(lambda _: None, retry=True, websocket_dialer=dialer)
    policy = control.resolution.policy.model_copy(update={"transport": TransportPolicy(websocket="enabled")})
    accounts = tuple(account.model_copy(update={"policy": policy, "websocket_enabled": True}) for account in control.resolution.candidates)
    control.resolution = control.resolution.model_copy(update={"policy": policy, "candidates": accounts, "websocket_enabled": True})
    first = accounts[0].id
    acquire = control.acquire
    async def acquire_turn(request):
        if len(control.finished) and request.account_id == first:
            control.acquisitions.append(request)
            return AcquireRejected(reason="model_cooldown")
        return await acquire(request)
    control.acquire = acquire_turn
    inbound = asyncio.Queue()
    outbound = asyncio.Queue()
    await inbound.put({"type": "websocket.connect"})
    socket = WebSocket({"type": "websocket", "path": "/v1/responses", "query_string": b"model=model-a", "headers": [], "scheme": "ws"}, inbound.get, outbound.put)
    selected = routes(control.resolution, "model-a", "/v1/responses", Headers(), websocket=True)
    task = asyncio.create_task(forward_websocket(socket, "test", "model-a", None, control.resolution, selected, control, dialer))
    assert (await asyncio.wait_for(outbound.get(), 3))["type"] == "websocket.accept"
    await inbound.put({"type": "websocket.receive", "text": json.dumps({"type": "response.create", "model": "model-a", "input": "one"})})
    await asyncio.wait_for(outbound.get(), 3)
    await inbound.put({"type": "websocket.receive", "text": json.dumps({"type": "response.create", "model": "model-a", "input": "two"})})
    await asyncio.wait_for(outbound.get(), 3)
    await inbound.put({"type": "websocket.disconnect", "code": 1000})
    await asyncio.wait_for(task, 2)
    assert [item.account_id for item in control.acquisitions] == [first, first, accounts[1].id]
    assert len(control.finished) == 2
    assert len(dialer.requests) == 2

@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', ['quota', 'quota_lifecycle', 'quota_no_b', 'visible', 'history', 'unknown', 'bound', 'paired_tools', 'web_search', 'signed_image', 'oversize', 'file_ref', 'instructions', 'context_changed', 'invalid_input', 'cancel'])
async def test_websocket_turn_recovery_boundaries(scenario):
    import asyncio
    import json
    from contextlib import asynccontextmanager

    from starlette.datastructures import Headers
    from starlette.websockets import WebSocket

    from litellm.proxy.management_endpoints.account_pool_gateway_contracts import AcquireRejected
    from litellm.proxy.management_endpoints.account_pool_management_models import TransportPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import routes
    from litellm.proxy.management_endpoints.account_pool_websocket import forward_websocket
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import Control, setup_gateway

    _, original = setup_gateway(lambda _: None, retry=True)
    policy = original.resolution.policy.model_copy(update={'transport': TransportPolicy(websocket='enabled')})
    accounts = tuple(account.model_copy(update={'policy': policy, 'websocket_enabled': True}) for account in original.resolution.candidates)
    class TurnControl(Control):
        async def acquire(self, request):
            if self.finished and scenario == 'quota_no_b' and request.account_id == accounts[1].id:
                self.acquisitions.append(request)
                return AcquireRejected(reason='model_cooldown', retry_after_seconds=30)
            if self.finished and scenario in ('history', 'unknown', 'paired_tools', 'web_search', 'signed_image', 'oversize', 'file_ref', 'instructions', 'context_changed') and request.account_id == accounts[0].id:
                self.acquisitions.append(request)
                return AcquireRejected(reason='model_cooldown')
            return await super().acquire(request)
    control = TurnControl(original.resolution.model_copy(update={'policy': policy, 'candidates': accounts[:1] if scenario == 'bound' else accounts, 'websocket_enabled': True}))
    class Upstream:
        subprotocol = None
        def __init__(self, index):
            self.index = index
            self.events = asyncio.Queue()
            self.sent = []
            self.closed = False
            self.create_received = asyncio.Event()
            self.cancel_forwarded = asyncio.Event()
        async def send(self, message):
            payload = json.loads(message)
            self.sent.append(payload)
            if scenario == 'cancel':
                if payload.get('type') == 'response.create':
                    self.create_received.set()
                elif payload.get('type') == 'response.cancel':
                    self.cancel_forwarded.set()
                    await self.events.put(json.dumps({'type': 'response.incomplete', 'response': {'id': 'resp_cancelled'}}))
                return
            if self.index == 0 and scenario in ('quota', 'quota_lifecycle', 'quota_no_b', 'visible', 'bound'):
                if scenario == 'visible':
                    await self.events.put(json.dumps({'type': 'response.output_text.delta', 'delta': 'visible'}))
                if scenario == 'quota_lifecycle':
                    await self.events.put(json.dumps({'type': 'response.created', 'response': {'id': 'discarded'}}))
                    await self.events.put(json.dumps({'type': 'response.in_progress'}))
                await self.events.put(json.dumps({'type': 'error', 'error': {'code': 'usage_limit_reached', 'message': 'exhausted'}}))
            else:
                output = ([{'type': 'reasoning', 'encrypted_content': 'foreign-secret', 'summary': [{'type': 'summary_text', 'text': 'visible reason'}]}, {'type': 'image_generation_call', 'status': 'completed', 'result': 'iVBORw0KGgo='}] if scenario == 'signed_image' else
                          [{'type': 'message', 'role': 'assistant', 'content': 'x' * (256 * 1024)}] if scenario == 'oversize' else
                          [{'type': 'future_output', 'payload': 'opaque'}] if scenario == 'unknown' else
                          [{'type': 'custom_tool_call', 'call_id': 'c1', 'name': 'custom', 'input': 'raw'}] if scenario == 'paired_tools' else
                          [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'reply'}]}])
                await self.events.put(json.dumps({'type': 'response.completed', 'response': {'id': f'resp_{self.index}', 'model': payload.get('model'), 'output': output}}))
        async def recv(self):
            return await self.events.get()
        async def close(self, code=1000, reason=''):
            self.closed = True
    class Dialer:
        def __init__(self):
            self.upstreams = []
        @asynccontextmanager
        async def connect(self, request):
            upstream = Upstream(len(self.upstreams))
            self.upstreams.append(upstream)
            try:
                yield upstream
            finally:
                await upstream.close()
    dialer = Dialer()
    inbound, outbound = asyncio.Queue(), asyncio.Queue()
    await inbound.put({'type': 'websocket.connect'})
    socket = WebSocket({'type': 'websocket', 'path': '/v1/responses', 'query_string': b'model=model-a', 'headers': [], 'scheme': 'ws'}, inbound.get, outbound.put)
    selected = routes(control.resolution, 'model-a', '/v1/responses', Headers(), websocket=True)
    task = asyncio.create_task(forward_websocket(socket, 'test', 'model-a', None, control.resolution, selected, control, dialer))
    await asyncio.wait_for(outbound.get(), 3)
    async def send(payload):
        await inbound.put({'type': 'websocket.receive', 'text': json.dumps({'type': 'response.create', 'model': 'model-a', **payload})})
    async def receive():
        frame = await asyncio.wait_for(outbound.get(), 3)
        assert frame['type'] == 'websocket.send'
        return json.loads(frame['text'])
    try:
        first_params = {'input': [{'role': 'user', 'content': 'one'}, 123]} if scenario == 'invalid_input' else {'input': 'one'}
        if scenario in ('instructions', 'context_changed'):
            first_params['instructions'] = 'old instructions'
        if scenario == 'web_search':
            first_params['tools'] = [{'type': 'web_search'}]
        if scenario == 'paired_tools':
            first_params['tools'] = [{'type': 'custom', 'name': 'custom', 'format': {'type': 'text'}}]
        await send(first_params)
        if scenario == 'cancel':
            await dialer.upstreams[0].create_received.wait()
            await inbound.put({'type': 'websocket.receive', 'text': json.dumps({'type': 'response.cancel'})})
            await asyncio.wait_for(dialer.upstreams[0].cancel_forwarded.wait(), 0.1)
        first = await receive()
        if scenario in ('history', 'unknown', 'paired_tools', 'web_search', 'signed_image', 'oversize', 'file_ref', 'instructions', 'context_changed'):
            delta = ([{'type': 'custom_tool_call_output', 'call_id': 'c1', 'output': 'result'}, {'role': 'user', 'content': 'two'}]
                     if scenario == 'paired_tools' else [{'role': 'user', 'content': 'two'}])
            if scenario == 'file_ref':
                delta = [{'role': 'user', 'content': [{'type': 'input_file', 'file_id': 'private-file'}]}]
            await send({'previous_response_id': first['response']['id'], 'input': delta, **({'instructions': 'new instructions'} if scenario == 'context_changed' else {})})
            second = await receive()
            if scenario == 'oversize':
                assert second['status'] == 400 and second['error']['code'] == 'previous_response_not_found'
                assert len(dialer.upstreams) == 1
            elif scenario in ('unknown', 'file_ref'):
                assert second['error']['code'] == 'account_pool_history_unavailable'
                assert len(dialer.upstreams) == 1
            else:
                assert second['type'] == 'response.completed'
                replay = dialer.upstreams[1].sent[0]
                assert 'previous_response_id' not in replay
                assert replay['input'][0] == {'role': 'user', 'content': 'one'}
                assert replay['input'][-1] == {'role': 'user', 'content': 'two'}
                assert len(replay['input']) == (4 if scenario in ('paired_tools', 'signed_image') else 3)
                if scenario == 'signed_image':
                    assert 'foreign-secret' not in json.dumps(replay)
                    assert replay['input'][1]['summary'][0]['text'] == 'visible reason'
                    assert replay['input'][2]['content'][1]['image_url'] == 'data:image/png;base64,iVBORw0KGgo='
                if scenario == 'web_search':
                    assert replay['tools'] == [{'type': 'web_search'}]
                if scenario == 'paired_tools':
                    assert replay['tools'][0]['name'] == 'custom'
                if scenario in ('instructions', 'context_changed'):
                    assert replay['instructions'] == ('new instructions' if scenario == 'context_changed' else 'old instructions')
        elif scenario == 'invalid_input':
            assert first['error']['code'] == 'invalid_request_error'
            assert dialer.upstreams[0].sent == []
        elif scenario == 'visible':
            assert first['delta'] == 'visible'
            assert (await receive())['error']['code'] == 'usage_limit_reached'
            assert len(dialer.upstreams) == 1
        elif scenario == 'bound':
            assert first['error']['code'] == 'usage_limit_reached'
            assert len(dialer.upstreams) == 1
        elif scenario == 'quota_no_b':
            assert first['error']['code'] == 'account_pool_no_eligible_accounts'
            assert first['error']['reasons'] == ['quota_exhausted', 'model_cooldown']
            assert first['error']['retry_after_seconds'] == 30
            assert len(dialer.upstreams) == 1
        elif scenario == 'cancel':
            assert first['type'] == 'response.incomplete'
            assert control.finished[-1].http_status == 499
        else:
            assert first['type'] == 'response.completed'
            assert len(dialer.upstreams) == 2
            assert control.finished[0].failure_reason == 'quota_exhausted'
    finally:
        await inbound.put({'type': 'websocket.disconnect', 'code': 1000})
        await asyncio.wait_for(task, 3)
    assert all(upstream.closed for upstream in dialer.upstreams)
    assert len(control.finished) == (2 if len(dialer.upstreams) == 2 else 1)


@pytest.mark.asyncio
async def test_websocket_continues_to_third_account_when_second_dial_fails():
    import asyncio
    import json
    from contextlib import asynccontextmanager

    from starlette.datastructures import Headers
    from starlette.websockets import WebSocket

    from litellm.proxy.management_endpoints.account_pool_management_models import TransportPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import routes
    from litellm.proxy.management_endpoints.account_pool_websocket import forward_websocket
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import (
        Control,
        candidate,
        setup_gateway,
    )

    _, original = setup_gateway(lambda _: None, retry=True, max_attempts=3)
    policy = original.resolution.policy.model_copy(update={'transport': TransportPolicy(websocket='enabled')})
    raw_accounts = (*original.resolution.candidates, candidate(uuid4()))
    accounts = tuple(account.model_copy(update={'policy': policy, 'websocket_enabled': True}) for account in raw_accounts)
    control = Control(original.resolution.model_copy(update={
        'policy': policy,
        'candidates': accounts,
        'websocket_enabled': True,
    }))

    class Upstream:
        subprotocol = None

        def __init__(self, index):
            self.index = index
            self.events = asyncio.Queue()
            self.sent = []
            self.closed = False

        async def send(self, message):
            payload = json.loads(message)
            self.sent.append(payload)
            if self.index == 0 and len(self.sent) == 2:
                event = {'type': 'error', 'error': {'code': 'usage_limit_reached'}}
            else:
                event = {
                    'type': 'response.completed',
                    'response': {
                        'id': 'resp_first' if self.index == 0 else 'resp_third',
                        'model': payload['model'],
                        'output': [{'type': 'message', 'role': 'assistant', 'content': 'reply'}],
                    },
                }
            await self.events.put(json.dumps(event))

        async def recv(self):
            return await self.events.get()

        async def close(self, code=1000, reason=''):
            self.closed = True

    class Dialer:
        def __init__(self):
            self.requests = []
            self.upstreams = []

        @asynccontextmanager
        async def connect(self, request):
            self.requests.append(request)
            index = len(self.requests) - 1
            if index == 1:
                raise OSError('second account unavailable')
            upstream = Upstream(index)
            self.upstreams.append(upstream)
            try:
                yield upstream
            finally:
                await upstream.close()

    dialer = Dialer()
    inbound, outbound = asyncio.Queue(), asyncio.Queue()
    await inbound.put({'type': 'websocket.connect'})
    socket = WebSocket(
        {'type': 'websocket', 'path': '/v1/responses', 'query_string': b'model=model-a', 'headers': [], 'scheme': 'ws'},
        inbound.get,
        outbound.put,
    )
    selected = routes(control.resolution, 'model-a', '/v1/responses', Headers(), websocket=True)
    assert tuple(route.account.id for route in selected) == tuple(account.id for account in accounts)
    task = asyncio.create_task(
        forward_websocket(socket, 'test', 'model-a', None, control.resolution, selected, control, dialer)
    )
    await asyncio.wait_for(outbound.get(), 3)

    async def send(payload):
        await inbound.put({'type': 'websocket.receive', 'text': json.dumps({'type': 'response.create', **payload})})

    async def receive():
        frame = await asyncio.wait_for(outbound.get(), 3)
        assert frame['type'] == 'websocket.send'
        return json.loads(frame['text'])

    try:
        await send({'model': 'model-a', 'input': 'one'})
        first = await receive()
        await send({'model': 'model-a', 'previous_response_id': first['response']['id'], 'input': 'two'})
        second = await receive()
        assert second['type'] == 'response.completed'
        assert len(dialer.requests) == 3
        assert [item.account_id for item in control.acquisitions] == [
            accounts[0].id,
            accounts[0].id,
            accounts[1].id,
            accounts[2].id,
        ]
        assert [item.http_status for item in control.finished] == [200, 429, 502, 200]
        assert dialer.upstreams[1].sent[0]['input'] == [
            {'role': 'user', 'content': 'one'},
            {'type': 'message', 'role': 'assistant', 'content': 'reply'},
            {'role': 'user', 'content': 'two'},
        ]
    finally:
        await inbound.put({'type': 'websocket.disconnect', 'code': 1000})
        await asyncio.wait_for(task, 3)


def test_realtime_url_and_internal_messages_auth_and_session_headers():
    from litellm.llms.openai.realtime.handler import OpenAIRealtime
    from litellm.llms.openai_like.messages.transformation import OpenAILikeAnthropicMessagesConfig
    from litellm.proxy.management_endpoints.account_pool_integration import CARD_ROUTES

    assert "/realtime" in CARD_ROUTES
    realtime = OpenAIRealtime()
    url = realtime._construct_url(
        "http://127.0.0.1:4000/account_pool/internal/forward/card-1/v1",
        {"model": "gpt-realtime"},
    )
    assert url == "ws://127.0.0.1:4000/account_pool/internal/forward/card-1/v1/realtime?model=gpt-realtime"

    config = OpenAILikeAnthropicMessagesConfig()
    headers, _ = config.validate_anthropic_messages_environment(
        headers={"x-api-key": "client-key", "authorization": "Bearer client-key"},
        model="claude-sonnet-4-5",
        messages=[],
        optional_params={},
        litellm_params={},
        api_key="internal-ticket-token",
        api_base="http://127.0.0.1:4000/account_pool/internal/forward/card-1/v1",
    )
    assert headers["authorization"] == "Bearer internal-ticket-token"
    assert "x-api-key" not in {k.lower() for k in headers}

@pytest.mark.parametrize("path", ["/v1/responses", "/v1/realtime"])
@pytest.mark.parametrize("enabled,verified", [(False, False), (True, False), (True, True)])
def test_compatible_ws_identity_only_affects_client_requests(monkeypatch, path, enabled, verified):
    import json

    from litellm.proxy.management_endpoints.account_pool_management_models import (
        CompatibleIdentityPolicy,
        TransportPolicy,
    )
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import (
        _KEY,
        FakeWebSocketDialer,
        setup_gateway,
    )

    dialer = FakeWebSocketDialer()
    reply = '{"type": "response.completed", "response": {"id": "server-issued", "output":[{"content":"ok"}], "metadata":{"user_id":"provider"}}}'

    async def acknowledge(message):
        dialer.upstream.sent.append(message)
        await dialer.upstream.responses.put(
            '{"type":"response.output_text.delta","delta":"active"}' if '"hold-cancel"' in str(message) else reply
        )

    monkeypatch.setattr(dialer.upstream, "send", acknowledge)
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_websocket.validate_url", lambda url: (url, None)
    )
    client, control = setup_gateway(lambda _: None, websocket_dialer=dialer)
    policy = control.resolution.policy.model_copy(
        update={
            "transport": TransportPolicy(websocket="enabled"),
            "compatible_identity": CompatibleIdentityPolicy(
                stable_client_identity=enabled, protect_user_identifiers=enabled, custom_metadata_verified=verified
            ),
        }
    )
    card = control.resolution.candidates[0].model_copy(
        update={
            "supplier": "openai_compatible",
            "channel": "openai_compatible",
            "api_base": "https://fixture.invalid/v1",
            "policy": policy,
            "websocket_enabled": True,
            "headers": (("User-Agent", "private-client"),),
        }
    )
    control.resolution = control.resolution.model_copy(
        update={"policy": policy, "candidates": (card,), "websocket_enabled": True}
    )
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "local-identity-test-key-" * 3)
    metadata = {"account_pool_card_id": "private-id", "user_id": "vendor-id", "opaque": "preserved"}
    params = {
        "user": "private-user",
        "metadata": metadata,
        "previous_response_id": "server-issued",
        "safety_identifier": "retain-safety",
        "input": "hi",
    }

    def assert_metadata(sent):
        assert sent["opaque"] == "preserved" and sent["user_id"] == "vendor-id"
        if enabled and verified:
            assert set(sent) == set(metadata)
            assert isinstance(sent["account_pool_card_id"], str) and sent["account_pool_card_id"]
            assert sent["account_pool_card_id"] != "private-id"
            return
        assert sent == {"opaque": "preserved", "user_id": "vendor-id"}

    with client.websocket_connect(path + "?model=model-a", headers={"Authorization": f"Bearer {_KEY}"}) as ws:
        control_frame = {"type": "response.cancel", "response_id": "supplier-response", "metadata": metadata,
                         "litellm_metadata": {"account_pool_card_id": "internal"}}

        def send_control():
            raw = json.dumps(control_frame, indent=2).encode()
            ws.send_bytes(raw)
            assert ws.receive_text() == reply
            sent = dialer.upstream.sent[-1]
            assert isinstance(sent, bytes)
            assert json.loads(sent) == {k: v for k, v in control_frame.items() if k != "litellm_metadata"}

        send_control()
        if path == "/v1/responses":
            ws.send_json({"type": "response.create", "input": "hold-cancel"})
            assert ws.receive_json()["type"] == "response.output_text.delta"
            send_control()
            for nested in (False, True):
                frame = {"type": "response.create", **({"response": params} if nested else params)}
                ws.send_json(frame)
                assert ws.receive_text() == reply
                sent = json.loads(dialer.upstream.sent[-1])
                body = sent["response"] if nested else sent
                assert_metadata(body["metadata"])
                assert body["previous_response_id"] == "server-issued" and body["safety_identifier"] == "retain-safety"
                assert body["user"] == "private-user"
        else:
            for frame, locate in (
                ({"type": "response.create", "response": {"metadata": metadata, "input": []}}, lambda f: f["response"]),
                (
                    {
                        "type": "session.update",
                        "session": {"tracing": {"group_id": "keep-group", "metadata": metadata}},
                    },
                    lambda f: f["session"]["tracing"],
                ),
            ):
                raw = json.dumps(frame, indent=2).encode()
                ws.send_bytes(raw)
                assert ws.receive_text() == reply
                sent = dialer.upstream.sent[-1]
                assert isinstance(sent, bytes)
                fields = locate(json.loads(sent))
                assert_metadata(fields["metadata"])
                assert fields == {**locate(frame), "metadata": fields["metadata"]}
            for raw in (
                b'{ "type":"response.cancel", "response_id":"provider" }',
                b'{ "type":"input_audio_buffer.append", "audio":"opaque" }',
                b'{ "type":"session.update", "session":{"tracing":"auto"} }',
                b"\x00\xfeopaque",
            ):
                ws.send_bytes(raw)
                assert ws.receive_text() == reply
                assert dialer.upstream.sent[-1] == raw
    assert [v for k, v in dialer.requests[0].headers if k.lower() == "user-agent"] == [
        "LiteLLM-Account-Pool" if enabled else "private-client"
    ]


@pytest.mark.asyncio
async def test_default_ws_dialer_handshake_emits_single_user_agent():
    import asyncio
    from uuid import uuid4

    from starlette.datastructures import Headers as StarletteHeaders
    from websockets.asyncio.server import serve

    from litellm.proxy.management_endpoints.account_pool_management_models import AccountPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import Route
    from litellm.proxy.management_endpoints.account_pool_websocket import (
        DefaultWebSocketDialer,
        WebSocketDialRequest,
        _websocket_request_headers,
    )
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import candidate

    seen_headers: list[tuple[str, str]] = []

    async def handle(ws):
        seen_headers.extend(ws.request.headers.raw_items())
        await ws.close(1000)

    account = candidate(uuid4()).model_copy(
        update={
            "supplier": "openai_compatible",
            "channel": "openai_compatible",
            "headers": (("User-Agent", "private-client"), ("X-Card-Custom", "keep-card")),
            "policy": AccountPolicy.model_validate({
                "compatible_identity": {"stable_client_identity": True, "protect_user_identifiers": True}
            }),
        }
    )

    class FakeWS:
        headers = StarletteHeaders({
            "user-agent": "inbound-client",
            "x-stainless-os": "Windows",
            "originator": "codex_cli_rs",
            "x-app": "cursor",
            "x-litellm-session-id": "gw-sess",
            "x-session-affinity": "aff-1",
        })

    wire_headers = _websocket_request_headers(FakeWS(), Route(account, "model-a", "single_account"), "secret")
    async with serve(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with DefaultWebSocketDialer().connect(
            WebSocketDialRequest(
                url=f"ws://127.0.0.1:{port}/v1/responses",
                headers=wire_headers,
                subprotocols=(),
                timeout_seconds=5,
                proxy_url=None,
            )
        ) as upstream:
            try:
                await asyncio.wait_for(upstream.recv(), 2)
            except Exception:
                pass
    assert [v for k, v in seen_headers if k.lower() == "user-agent"] == ["LiteLLM-Account-Pool"]
    lower_headers = {k.lower(): v for k, v in seen_headers}
    assert lower_headers.get("x-card-custom") == "keep-card"
    for blocked in ("x-stainless-os", "originator", "x-app", "x-litellm-session-id", "x-session-affinity"):
        assert blocked not in lower_headers


def test_compatible_ws_identity_closes_with_1013_when_signing_key_unconfigured(monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    from litellm.proxy.management_endpoints.account_pool_management_models import (
        CompatibleIdentityPolicy,
        TransportPolicy,
    )
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import (
        _KEY,
        FakeWebSocketDialer,
        setup_gateway,
    )

    dialer = FakeWebSocketDialer()
    monkeypatch.delenv("ACCOUNT_POOL_MANAGER_TOKEN", raising=False)
    monkeypatch.setattr(
        "litellm.proxy.management_endpoints.account_pool_websocket.validate_url", lambda url: (url, None)
    )
    client, control = setup_gateway(lambda _: None, websocket_dialer=dialer)
    policy = control.resolution.policy.model_copy(
        update={
            "transport": TransportPolicy(websocket="enabled"),
            "compatible_identity": CompatibleIdentityPolicy(
                protect_user_identifiers=True, custom_metadata_verified=True
            ),
        }
    )
    card = control.resolution.candidates[0].model_copy(
        update={
            "supplier": "openai_compatible",
            "channel": "openai_compatible",
            "api_base": "https://fixture.invalid/v1",
            "policy": policy,
            "websocket_enabled": True,
        }
    )
    control.resolution = control.resolution.model_copy(
        update={"policy": policy, "candidates": (card,), "websocket_enabled": True}
    )
    with client.websocket_connect("/v1/responses?model=model-a", headers={"Authorization": f"Bearer {_KEY}"}) as ws:
        ws.send_json({"type": "response.create", "metadata": {"account_pool_card_id": "private-id"}, "input": "hi"})
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
    assert exc.value.code == 1013
    assert dialer.upstream.sent == []
    assert len(control.acquisitions) == len(control.finished) == 1


@pytest.mark.parametrize("fallback_enabled", [True, False])
@pytest.mark.asyncio
async def test_websocket_failover_with_max_attempts_one_honors_fallback_enabled(fallback_enabled: bool) -> None:
    import asyncio
    import json
    from contextlib import asynccontextmanager

    from starlette.datastructures import Headers
    from starlette.websockets import WebSocket

    from litellm.proxy.management_endpoints.account_pool_management_models import RoutingPolicy, TransportPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import routes
    from litellm.proxy.management_endpoints.account_pool_websocket import forward_websocket
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import (
        Control,
        setup_gateway,
    )

    _, original = setup_gateway(lambda _: None, retry=fallback_enabled, max_attempts=1)
    policy = original.resolution.policy.model_copy(
        update={
            "routing": RoutingPolicy(fallback_enabled=fallback_enabled, max_attempts=1),
            "transport": TransportPolicy(websocket="enabled"),
        }
    )
    raw_accounts = original.resolution.candidates[:2]
    accounts = tuple(account.model_copy(update={"policy": policy, "websocket_enabled": True}) for account in raw_accounts)
    control = Control(
        original.resolution.model_copy(update={"policy": policy, "candidates": accounts, "websocket_enabled": True})
    )

    class BackupUpstream:
        subprotocol = None

        def __init__(self) -> None:
            self.events: asyncio.Queue[str] = asyncio.Queue()

        async def send(self, message: str) -> None:
            payload = json.loads(message)
            await self.events.put(
                json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_backup",
                            "model": payload["model"],
                            "output": [{"type": "message", "role": "assistant", "content": "ok"}],
                        },
                    }
                )
            )

        async def recv(self) -> str:
            return await self.events.get()

        async def close(self, code: int = 1000, reason: str = "") -> None:
            del code, reason

    class Dialer:
        def __init__(self) -> None:
            self.attempts = 0

        @asynccontextmanager
        async def connect(self, request):
            del request
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("primary dial unavailable")
            upstream = BackupUpstream()
            try:
                yield upstream
            finally:
                await upstream.close()

    dialer = Dialer()
    inbound, outbound = asyncio.Queue(), asyncio.Queue()
    await inbound.put({"type": "websocket.connect"})
    socket = WebSocket(
        {"type": "websocket", "path": "/v1/responses", "query_string": b"model=model-a", "headers": [], "scheme": "ws"},
        inbound.get,
        outbound.put,
    )
    selected = routes(control.resolution, "model-a", "/v1/responses", Headers(), websocket=True)
    assert not isinstance(selected, object) or hasattr(selected, "__len__")
    assert len(selected) == 2

    task = asyncio.create_task(
        forward_websocket(socket, "test", "model-a", None, control.resolution, selected, control, dialer)
    )
    first_frame = await asyncio.wait_for(outbound.get(), 3)
    if fallback_enabled:
        assert first_frame["type"] == "websocket.accept"
        await inbound.put(
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "response.create", "model": "model-a", "input": "hello"}),
            }
        )
        second_frame = await asyncio.wait_for(outbound.get(), 3)
        assert second_frame["type"] == "websocket.send"
        assert json.loads(second_frame["text"])["response"]["id"] == "resp_backup"
        assert [item.account_id for item in control.acquisitions] == [accounts[0].id, accounts[1].id]
    else:
        assert first_frame == {"type": "websocket.close", "code": 1011, "reason": "WebSocket upstream connection failed"}
        assert [item.account_id for item in control.acquisitions] == [accounts[0].id]
    await inbound.put({"type": "websocket.disconnect", "code": 1000})
    await asyncio.wait_for(task, 3)


@pytest.mark.asyncio
async def test_websocket_turn_failover_switches_cards_when_max_attempts_is_one() -> None:
    import asyncio
    import json
    from contextlib import asynccontextmanager

    from starlette.datastructures import Headers
    from starlette.websockets import WebSocket

    from litellm.proxy.management_endpoints.account_pool_management_models import RoutingPolicy, TransportPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import routes
    from litellm.proxy.management_endpoints.account_pool_websocket import forward_websocket
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import (
        Control,
        candidate,
        setup_gateway,
    )

    _, original = setup_gateway(lambda _: None, retry=True, max_attempts=1)
    policy = original.resolution.policy.model_copy(
        update={
            "routing": RoutingPolicy(fallback_enabled=True, max_attempts=1),
            "transport": TransportPolicy(websocket="enabled"),
        }
    )
    raw_accounts = (*original.resolution.candidates, candidate(uuid4()))
    accounts = tuple(account.model_copy(update={"policy": policy, "websocket_enabled": True}) for account in raw_accounts)
    control = Control(
        original.resolution.model_copy(update={"policy": policy, "candidates": accounts, "websocket_enabled": True})
    )

    class Upstream:
        subprotocol = None

        def __init__(self, index: int) -> None:
            self.index = index
            self.events: asyncio.Queue[str] = asyncio.Queue()

        async def send(self, message: str) -> None:
            payload = json.loads(message)
            event = (
                {"type": "error", "error": {"code": "usage_limit_reached"}}
                if self.index == 0
                else {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_second",
                        "model": payload["model"],
                        "output": [{"type": "message", "role": "assistant", "content": "switched"}],
                    },
                }
            )
            await self.events.put(json.dumps(event))

        async def recv(self) -> str:
            return await self.events.get()

        async def close(self, code: int = 1000, reason: str = "") -> None:
            del code, reason

    class Dialer:
        def __init__(self) -> None:
            self.requests: list[object] = []

        @asynccontextmanager
        async def connect(self, request):
            self.requests.append(request)
            upstream = Upstream(len(self.requests) - 1)
            try:
                yield upstream
            finally:
                await upstream.close()

    dialer = Dialer()
    inbound, outbound = asyncio.Queue(), asyncio.Queue()
    await inbound.put({"type": "websocket.connect"})
    socket = WebSocket(
        {"type": "websocket", "path": "/v1/responses", "query_string": b"model=model-a", "headers": [], "scheme": "ws"},
        inbound.get,
        outbound.put,
    )
    selected = routes(control.resolution, "model-a", "/v1/responses", Headers(), websocket=True)
    task = asyncio.create_task(
        forward_websocket(socket, "test", "model-a", None, control.resolution, selected, control, dialer)
    )
    await asyncio.wait_for(outbound.get(), 3)
    try:
        await inbound.put(
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "response.create", "model": "model-a", "input": "hello"}),
            }
        )
        frame = await asyncio.wait_for(outbound.get(), 3)
        assert frame["type"] == "websocket.send"
        assert json.loads(frame["text"])["response"]["id"] == "resp_second"
        assert [item.account_id for item in control.acquisitions] == [accounts[0].id, accounts[1].id]
    finally:
        await inbound.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, 3)


@pytest.mark.parametrize(
    ("error_payload", "expected_status", "expected_reason", "should_switch"),
    [
        ({"type": "error", "code": "rate_limit_exceeded"}, 429, "rate_limit", True),
        ({"type": "error", "code": "server_error"}, 500, "upstream_unavailable", True),
        ({"type": "error", "code": "overloaded_error"}, 503, "upstream_unavailable", True),
        ({"type": "error", "code": "invalid_request_error"}, 400, "request_rejected", False),
    ],
)
@pytest.mark.parametrize("fallback_enabled", [True, False])
@pytest.mark.asyncio
async def test_websocket_turn_classifies_errors_and_switches_retryable_failures(
    error_payload: dict[str, object],
    expected_status: int,
    expected_reason: str,
    should_switch: bool,
    fallback_enabled: bool,
) -> None:
    import asyncio
    import json
    from contextlib import asynccontextmanager

    from starlette.datastructures import Headers
    from starlette.websockets import WebSocket

    from litellm.proxy.management_endpoints.account_pool_management_models import RoutingPolicy, TransportPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import routes
    from litellm.proxy.management_endpoints.account_pool_websocket import forward_websocket
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import (
        Control,
        candidate,
        setup_gateway,
    )

    _, original = setup_gateway(lambda _: None, retry=fallback_enabled, max_attempts=1)
    policy = original.resolution.policy.model_copy(
        update={
            "routing": RoutingPolicy(fallback_enabled=fallback_enabled, max_attempts=1),
            "transport": TransportPolicy(websocket="enabled"),
        }
    )
    raw_accounts = (*original.resolution.candidates, candidate(uuid4()))
    accounts = tuple(account.model_copy(update={"policy": policy, "websocket_enabled": True}) for account in raw_accounts)
    control = Control(
        original.resolution.model_copy(update={"policy": policy, "candidates": accounts, "websocket_enabled": True})
    )

    class Upstream:
        subprotocol = None

        def __init__(self, index: int) -> None:
            self.index = index
            self.events: asyncio.Queue[str] = asyncio.Queue()

        async def send(self, message: str) -> None:
            payload = json.loads(message)
            event = (
                {"type": "error", "error": error_payload}
                if self.index == 0
                else {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_second",
                        "model": payload["model"],
                        "output": [{"type": "message", "role": "assistant", "content": "switched"}],
                    },
                }
            )
            await self.events.put(json.dumps(event))

        async def recv(self) -> str:
            return await self.events.get()

        async def close(self, code: int = 1000, reason: str = "") -> None:
            del code, reason

    class Dialer:
        def __init__(self) -> None:
            self.requests: list[object] = []

        @asynccontextmanager
        async def connect(self, request):
            self.requests.append(request)
            upstream = Upstream(len(self.requests) - 1)
            try:
                yield upstream
            finally:
                await upstream.close()

    dialer = Dialer()
    inbound, outbound = asyncio.Queue(), asyncio.Queue()
    await inbound.put({"type": "websocket.connect"})
    socket = WebSocket(
        {"type": "websocket", "path": "/v1/responses", "query_string": b"model=model-a", "headers": [], "scheme": "ws"},
        inbound.get,
        outbound.put,
    )
    selected = routes(control.resolution, "model-a", "/v1/responses", Headers(), websocket=True)
    task = asyncio.create_task(
        forward_websocket(socket, "test", "model-a", None, control.resolution, selected, control, dialer)
    )
    await asyncio.wait_for(outbound.get(), 3)
    try:
        await inbound.put(
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "response.create", "model": "model-a", "input": "hello"}),
            }
        )
        frame = await asyncio.wait_for(outbound.get(), 3)
        assert frame["type"] == "websocket.send"
        body = json.loads(frame["text"])
        expect_switched = should_switch and fallback_enabled
        if expect_switched:
            assert body["response"]["id"] == "resp_second"
            assert [item.account_id for item in control.acquisitions] == [accounts[0].id, accounts[1].id]
            assert control.finished[0].http_status == expected_status
            assert control.finished[0].failure_reason == expected_reason
            assert control.finished[0].retryable is True
            assert control.finished[0].switched_account is True
            assert control.finished[0].next_account_id == accounts[1].id
            assert control.finished[0].model_cooldown_seconds >= 15
        else:
            assert body["type"] == "error"
            assert [item.account_id for item in control.acquisitions] == [accounts[0].id]
            assert control.finished[0].http_status == expected_status
            assert control.finished[0].failure_reason == expected_reason
            assert control.finished[0].retryable is False
            assert control.finished[0].switched_account is False
    finally:
        await inbound.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, 3)


@pytest.mark.asyncio
async def test_websocket_does_not_switch_after_visible_output() -> None:
    import asyncio
    import json
    from contextlib import asynccontextmanager

    from starlette.datastructures import Headers
    from starlette.websockets import WebSocket

    from litellm.proxy.management_endpoints.account_pool_management_models import RoutingPolicy, TransportPolicy
    from litellm.proxy.management_endpoints.account_pool_routing import routes
    from litellm.proxy.management_endpoints.account_pool_websocket import forward_websocket
    from tests.test_litellm.proxy.management_endpoints.test_account_pool_gateway import (
        Control,
        candidate,
        setup_gateway,
    )

    _, original = setup_gateway(lambda _: None, retry=True, max_attempts=1)
    policy = original.resolution.policy.model_copy(
        update={
            "routing": RoutingPolicy(fallback_enabled=True, max_attempts=1),
            "transport": TransportPolicy(websocket="enabled"),
        }
    )
    raw_accounts = (*original.resolution.candidates, candidate(uuid4()))
    accounts = tuple(account.model_copy(update={"policy": policy, "websocket_enabled": True}) for account in raw_accounts)
    control = Control(
        original.resolution.model_copy(update={"policy": policy, "candidates": accounts, "websocket_enabled": True})
    )

    class Upstream:
        subprotocol = None

        def __init__(self) -> None:
            self.events: asyncio.Queue[str] = asyncio.Queue()

        async def send(self, message: str) -> None:
            del message
            await self.events.put(json.dumps({"type": "response.output_text.delta", "delta": "partial"}))
            await self.events.put(json.dumps({"type": "error", "error": {"code": "server_error"}}))

        async def recv(self) -> str:
            return await self.events.get()

        async def close(self, code: int = 1000, reason: str = "") -> None:
            del code, reason

    class Dialer:
        @asynccontextmanager
        async def connect(self, request):
            del request
            upstream = Upstream()
            try:
                yield upstream
            finally:
                await upstream.close()

    inbound, outbound = asyncio.Queue(), asyncio.Queue()
    await inbound.put({"type": "websocket.connect"})
    socket = WebSocket(
        {"type": "websocket", "path": "/v1/responses", "query_string": b"model=model-a", "headers": [], "scheme": "ws"},
        inbound.get,
        outbound.put,
    )
    selected = routes(control.resolution, "model-a", "/v1/responses", Headers(), websocket=True)
    task = asyncio.create_task(
        forward_websocket(socket, "test", "model-a", None, control.resolution, selected, control, Dialer())
    )
    await asyncio.wait_for(outbound.get(), 3)
    try:
        await inbound.put(
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "response.create", "model": "model-a", "input": "hello"}),
            }
        )
        delta_frame = await asyncio.wait_for(outbound.get(), 3)
        error_frame = await asyncio.wait_for(outbound.get(), 3)
        assert json.loads(delta_frame["text"])["type"] == "response.output_text.delta"
        assert json.loads(error_frame["text"])["type"] == "error"
        assert [item.account_id for item in control.acquisitions] == [accounts[0].id]
        assert control.finished[0].http_status == 500
        assert control.finished[0].failure_reason == "upstream_unavailable"
        assert control.finished[0].retryable is False
    finally:
        await inbound.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, 3)


def test_chat_only_for_base_prevents_responses_bridge_hijack(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.proxy.management_endpoints.account_pool_protocols import chat_only_for_base

    account = uuid4()
    monkeypatch.setattr(snapshots, "values", {str(account): RoutingSnapshot(supported_protocols=("chat",))})
    monkeypatch.setattr(litellm, "route_all_chat_openai_to_responses", True)
    token = pool_identity.set(PoolIdentity(key_hash="test", request_id=uuid4(), protocol="chat"))
    try:
        assert chat_only_for_base(forwarding_base(account))
        info, model = responses_api_bridge_check("gpt-5.4", "openai", api_base=forwarding_base(account))
        assert info.get("mode") != "responses" and model == "gpt-5.4"
    finally:
        pool_identity.reset(token)
    assert not chat_only_for_base(forwarding_base(account))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reasoning_param,expected_effort",
    [
        ({"effort": "high", "summary": "detailed"}, "high"),
        ({"summary": "detailed"}, None),
    ],
)
async def test_glm_responses_bridge_sends_string_or_omitted_reasoning_effort(
    monkeypatch: pytest.MonkeyPatch,
    reasoning_param: dict[str, str],
    expected_effort: str | None,
) -> None:
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from litellm import Router

    calls: list[tuple[str, dict[str, object]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            data = {
                "id": "chat_glm",
                "object": "chat.completion",
                "created": 1,
                "model": "glm-5.3",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    account = uuid4()
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "x" * 32)
    monkeypatch.setenv("ACCOUNT_POOL_INTERNAL_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(snapshots, "values", {str(account): RoutingSnapshot()})
    router = Router(
        model_list=[
            {
                "model_name": "glm-5.3",
                "litellm_params": {
                    "model": "openai/glm-5.3",
                    "api_key": "unused",
                    "allowed_openai_params": ["reasoning_effort", "thinking"],
                },
                "model_info": {
                    "id": "card-glm",
                    "managed_by": "account_pool",
                    "account_pool_environment_id": str(account),
                    "account_pool_glm_chat_api": True,
                    "account_pool_chat_completions_bridge": True,
                },
            }
        ],
        num_retries=0,
    )
    token = pool_identity.set(PoolIdentity(key_hash="virtual", request_id=uuid4(), protocol="responses"))
    try:
        result = await router.aresponses(model="glm-5.3", input="hi", reasoning=reasoning_param, disable_fallbacks=True)
        assert result.status == "completed"
        assert len(calls) == 1
        assert calls[0][0].endswith("/chat/completions")
        if expected_effort is not None:
            assert calls[0][1]["reasoning_effort"] == expected_effort
            assert isinstance(calls[0][1]["reasoning_effort"], str)
        else:
            assert "reasoning_effort" not in calls[0][1]
    finally:
        pool_identity.reset(token)
        router.discard()
        server.shutdown()
        server.server_close()
        thread.join()


def test_messages_chat_only_compatible_card_stays_on_chat_and_unwraps_reasoning() -> None:
    from litellm.llms.anthropic.experimental_pass_through.adapters.handler import (
        LiteLLMMessagesToCompletionTransformationHandler,
    )

    completion_kwargs, _ = LiteLLMMessagesToCompletionTransformationHandler._prepare_completion_kwargs(
        max_tokens=256,
        messages=[{"role": "user", "content": "hi"}],
        model="openai/deepseek-reasoner",
        thinking={"type": "enabled", "budget_tokens": 2048, "summary": "detailed"},
        top_k=40,
        extra_kwargs={
            "custom_llm_provider": "openai",
            "model_info": {
                "managed_by": "account_pool",
                "account_pool_chat_completions_bridge": True,
            },
        },
    )
    assert completion_kwargs["model"] == "openai/deepseek-reasoner"
    assert "responses/" not in completion_kwargs["model"]
    assert completion_kwargs["_skip_responses_api_bridge"] is True
    assert "top_k" not in completion_kwargs
    assert completion_kwargs["reasoning_effort"] == "medium"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "thinking_in,output_config,expected_thinking,expected_effort",
    [
        ({"type": "enabled", "budget_tokens": 2048}, None, {"type": "enabled"}, "medium"),
        ({"type": "disabled"}, None, {"type": "disabled"}, None),
        ({"type": "adaptive"}, {"effort": "max"}, {"type": "enabled"}, "high"),
    ],
)
async def test_glm_messages_bridge_converts_thinking_and_returns_thinking_block(
    monkeypatch: pytest.MonkeyPatch,
    thinking_in: dict[str, object],
    output_config: dict[str, object] | None,
    expected_thinking: dict[str, object],
    expected_effort: str | None,
) -> None:
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from litellm import Router

    calls: list[tuple[str, dict[str, object]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            data = {
                "id": "chat_glm_msg",
                "object": "chat.completion",
                "created": 1,
                "model": "glm-5.3",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Answer",
                            "reasoning_content": "step by step",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    account = uuid4()
    monkeypatch.setenv("ACCOUNT_POOL_MANAGER_TOKEN", "x" * 32)
    monkeypatch.setenv("ACCOUNT_POOL_INTERNAL_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(snapshots, "values", {str(account): RoutingSnapshot()})
    router = Router(
        model_list=[
            {
                "model_name": "glm-5.3",
                "litellm_params": {
                    "model": "openai/glm-5.3",
                    "api_key": "unused",
                    "allowed_openai_params": ["reasoning_effort", "thinking"],
                },
                "model_info": {
                    "id": "card-glm",
                    "managed_by": "account_pool",
                    "account_pool_environment_id": str(account),
                    "account_pool_glm_chat_api": True,
                    "account_pool_chat_completions_bridge": True,
                },
            }
        ],
        num_retries=0,
    )
    token = pool_identity.set(PoolIdentity(key_hash="virtual", request_id=uuid4(), protocol="messages"))
    try:
        kwargs: dict[str, object] = {
            "model": "glm-5.3",
            "max_tokens": 256,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": thinking_in,
            "disable_fallbacks": True,
        }
        if output_config is not None:
            kwargs["output_config"] = output_config
        result = await router.aanthropic_messages(**kwargs)
        assert len(calls) == 1
        assert calls[0][0].endswith("/chat/completions")
        sent = calls[0][1]
        assert sent["thinking"] == expected_thinking
        assert sent.get("reasoning_effort") == expected_effort
        assert result["content"][0] == {"type": "thinking", "thinking": "step by step", "signature": None}
        assert result["content"][1] == {"type": "text", "text": "Answer"}
    finally:
        pool_identity.reset(token)
        router.discard()
        server.shutdown()
        server.server_close()
        thread.join()
