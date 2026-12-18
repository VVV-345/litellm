"""本模块只接收 LiteLLM 已授权的内部转发，公共密钥走标准鉴权和请求处理。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from types import MappingProxyType
from typing import Final, TypedDict, cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
from fastapi import HTTPException
from pydantic import JsonValue, TypeAdapter
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketState
from typing_extensions import NotRequired, ReadOnly

from litellm.proxy.management_endpoints.account_pool_control_health import ControlHealth
from litellm.proxy.management_endpoints.account_pool_gateway_client import ControlError, GatewayControl, ManagerControl
from litellm.proxy.management_endpoints.account_pool_gateway_contracts import (
    AcquireRejected,
    AcquireRequest,
    FinishRequest,
    Lease,
    LogStatusRequest,
    Resolution,
    ResolveRequest,
)
from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import forward
from litellm.proxy.management_endpoints.account_pool_gateway_resources import GatewayHTTPResources, http_client
from litellm.proxy.management_endpoints.account_pool_integration import (
    INTERNAL_PREFIX,
    ForwardTicket,
    pool_identity,
    verify_ticket,
)
from litellm.proxy.management_endpoints.account_pool_reasoning_cache import ReasoningCache
from litellm.proxy.management_endpoints.account_pool_routing import Rejected, routes
from litellm.proxy.management_endpoints.account_pool_session import session_identifier
from litellm.proxy.management_endpoints.account_pool_signature import SignatureLineage
from litellm.proxy.management_endpoints.account_pool_timing import RequestTiming
from litellm.proxy.management_endpoints.account_pool_websocket import (
    DefaultWebSocketDialer,
    WebSocketDialer,
    forward_websocket,
)

_BODY: Final = TypeAdapter(dict[str, JsonValue])
_PATHS: Final = frozenset(
    ("/v1/messages", "/v1/chat/completions", "/v1/responses", "/v1/responses/compact", "/v1/images/generations")
)
_WEBSOCKET_PATHS: Final = frozenset(("/v1/responses", "/v1/realtime"))
_MAX_BODY: Final = 16 * 1024 * 1024
_NO_STORE_HEADERS: Final = MappingProxyType({"Cache-Control": "no-store"})


class _ModelEntry(TypedDict):
    id: ReadOnly[str]
    object: ReadOnly[str]
    created: ReadOnly[int]
    owned_by: ReadOnly[str]


class _ModelList(TypedDict):
    object: ReadOnly[str]
    data: ReadOnly[tuple[_ModelEntry, ...]]


class _ErrorDetail(TypedDict):
    message: ReadOnly[str]
    type: ReadOnly[str]
    code: NotRequired[ReadOnly[str]]


class _ErrorEnvelope(TypedDict):
    error: ReadOnly[_ErrorDetail]


class TrustedControl:
    def __init__(self, control: GatewayControl, ticket: ForwardTicket) -> None:
        self.control: Final = control
        self.ticket: Final = ticket

    def identity_fields(self) -> dict[str, object]:
        identity: Final = self.ticket.identity
        return {
            "card_key": "",
            "trusted_card_id": self.ticket.account_id,
            "trusted_key_id": identity.binding_id or uuid5(NAMESPACE_URL, identity.key_hash),
            "binding_id": identity.binding_id,
        }

    async def resolve(self, request: ResolveRequest) -> Resolution:
        resolved: Final = await self.control.resolve(
            ResolveRequest.model_validate({**request.model_dump(), **self.identity_fields()})
        )
        timeout: Final = self.ticket.timeout_seconds
        if timeout is None:
            return resolved
        return resolved.model_copy(
            update={
                "policy": resolved.policy.model_copy(
                    update={
                        "transport": resolved.policy.transport.model_copy(update={"request_timeout_seconds": timeout})
                    }
                ),
                "candidates": tuple(
                    candidate.model_copy(
                        update={
                            "policy": candidate.policy.model_copy(
                                update={
                                    "transport": candidate.policy.transport.model_copy(
                                        update={"request_timeout_seconds": timeout}
                                    )
                                }
                            )
                        }
                    )
                    for candidate in resolved.candidates
                ),
            }
        )

    async def acquire(self, request: AcquireRequest) -> Lease | AcquireRejected:
        return await self.control.acquire(
            AcquireRequest.model_validate({**request.model_dump(), **self.identity_fields()})
        )

    async def finish(self, request: FinishRequest) -> None:
        await self.control.finish(request)

    async def log_status(self, request: LogStatusRequest) -> None:
        await self.control.log_status(request)


def manager_control(client: httpx.AsyncClient) -> GatewayControl:
    token: Final = os.getenv("ACCOUNT_POOL_MANAGER_TOKEN", "")
    if len(token) < 32:
        raise ControlError(503, reason="configuration")
    return ManagerControl(client, os.getenv("ACCOUNT_POOL_MANAGER_URL", "http://account-pool:8091"), token)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, ""))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, ""))
    except ValueError:
        return default


class AccountPoolGatewayMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        control_factory: Callable[[httpx.AsyncClient], GatewayControl] = manager_control,
        client_factory: Callable[[], httpx.AsyncClient] = http_client,
        websocket_dialer: WebSocketDialer | None = None,
        signature_lineage: SignatureLineage | None = None,
        resources: GatewayHTTPResources | None = None,
        health: ControlHealth | None = None,
        reasoning_cache: ReasoningCache | None = None,
    ) -> None:
        self.app: Final = app
        self.control_factory: Final = control_factory
        self.client_factory: Final = client_factory
        self.websocket_dialer: Final = websocket_dialer or DefaultWebSocketDialer()
        self.signature_lineage: Final = signature_lineage or SignatureLineage()
        self.reasoning_cache: Final = reasoning_cache or ReasoningCache()
        self.resources = resources
        self.health: Final = health or ControlHealth(
            failures=_env_int("ACCOUNT_POOL_CONTROL_BREAKER_FAILURES", 3),
            open_seconds=_env_float("ACCOUNT_POOL_CONTROL_BREAKER_SECONDS", 30.0),
        )

    def _control(self, client: httpx.AsyncClient) -> GatewayControl:
        control: Final = self.control_factory(client)
        # TrustedControl 保留自身类型，内部转发路径的计数在构建 ticket 时完成。
        return control if isinstance(control, TrustedControl) else self.health.wrap(control)

    @asynccontextmanager
    async def http_clients(self) -> AsyncIterator[GatewayHTTPResources]:
        if self.resources is not None:
            async with self.resources.admission:
                with self.resources.bind():
                    yield self.resources
            return
        resources: Final = GatewayHTTPResources(self.client_factory)
        try:
            async with resources.admission:
                with resources.bind():
                    yield resources
        finally:
            await resources.aclose()

    async def lifespan(self, scope: Scope, receive: Receive, send: Send) -> None:
        resources: Final = GatewayHTTPResources(self.client_factory)
        self.resources = resources
        try:
            with resources.bind():
                await self.app(scope, receive, send)
        finally:
            await resources.aclose()
            self.resources = None

    def _attach_signature_lineage(self, scope: Scope) -> None:
        state: Final[dict[str, object]] = cast(
            dict[str, object], scope.setdefault("state", {})
        )  # cast-ok: ASGI state is a mutable string-keyed mapping.
        state.setdefault("account_pool_signature_lineage", self.signature_lineage)
        state.setdefault("account_pool_reasoning_cache", self.reasoning_cache)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.lifespan(scope, receive, send)
            return
        self._attach_signature_lineage(scope)
        ingress_started: Final = time.perf_counter()
        reset: Final = pool_identity.set(None)
        try:
            if scope["type"] in ("http", "websocket") and scope.get("path", "").startswith(INTERNAL_PREFIX):
                await self.internal(scope, receive, send)
            else:

                async def track_outcome(message: Message) -> None:
                    if message["type"] == "http.response.start":
                        scope.setdefault("state", {})["account_pool_http_status"] = message["status"]
                    if (
                        message["type"] == "http.response.start"
                        and message["status"] >= 400
                        and os.getenv("ACCOUNT_POOL_MANAGER_TOKEN")
                        and scope.get("path") in _PATHS
                    ):
                        request_id: Final = scope.get("state", {}).get("account_pool_request_id")
                        if isinstance(request_id, UUID):
                            from litellm.proxy.management_endpoints.account_pool_full_logs import full_log_store

                            try:
                                await asyncio.to_thread(full_log_store().reject_request, request_id)
                            except Exception:
                                from litellm._logging import verbose_proxy_logger

                                verbose_proxy_logger.warning(
                                    "Account pool final outcome persistence failed: %s", request_id
                                )
                    await send(message)
                    if message["type"] == "http.response.body" and not message.get("more_body", False):
                        final_id: Final = scope.get("state", {}).get("account_pool_request_id")
                        if isinstance(final_id, UUID):
                            RequestTiming(final_id, started=ingress_started).report(
                                cast(int, scope["state"].get("account_pool_http_status", 500))
                            )

                await self.app(scope, receive, track_outcome)
        finally:
            pool_identity.reset(reset)

    async def internal(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            account, _, path = scope["path"][len(INTERNAL_PREFIX) :].partition("/")
            ticket: Final = verify_ticket(
                Headers(scope=scope).get("authorization", "").removeprefix("Bearer "), UUID(account)
            )
            forwarded_scope: Final[Scope] = {
                **scope,
                "path": "/" + path,
                "raw_path": ("/" + path).encode(),
                "headers": [
                    *(
                        item
                        for item in scope["headers"]
                        if item[0].decode().lower() not in dict(ticket.identity.headers)
                    ),
                    *((name.encode(), value.encode()) for name, value in ticket.identity.headers),
                ],
                "state": {
                    **scope.get("state", {}),
                    "account_pool_request_id": ticket.identity.request_id,
                    "account_pool_standard_accounting": True,
                    "account_pool_retry_policy": ticket.retry_policy,
                    "account_pool_request_started_at": ticket.identity.started_at,
                    "account_pool_retry_deadline": ticket.identity.retry_deadline,
                    "account_pool_retry_deadline_explicit": ticket.identity.retry_deadline_explicit,
                    "account_pool_attempt_limit": ticket.identity.attempt_limit,
                    "account_pool_model_test": ticket.identity.model_test,
                    "account_pool_conversation_replay": ticket.conversation_replay,
                    "account_pool_key_hash": ticket.identity.key_hash,
                },
            }
            gateway: Final = AccountPoolGatewayMiddleware(
                self.app,
                lambda client: TrustedControl(self.health.wrap(self.control_factory(client)), ticket),
                self.client_factory,
                self.websocket_dialer,
                self.signature_lineage,
                resources=self.resources,
                health=self.health,
                reasoning_cache=self.reasoning_cache,
            )
            if scope["type"] == "websocket":
                await gateway._dispatch_websocket(forwarded_scope, receive, send, "internal-forward-key")
            else:
                await gateway._dispatch_http(forwarded_scope, receive, send, "internal-forward-key")
        except (HTTPException, ValueError) as error:
            if scope["type"] == "websocket":
                await WebSocket(scope, receive, send).close(code=1008)
            else:
                await error_response(
                    error.status_code if isinstance(error, HTTPException) else 400,
                    "Invalid internal account pool request",
                )(scope, receive, send)

    async def _dispatch_websocket(self, scope: Scope, receive: Receive, send: Send, key: str) -> None:
        websocket: Final = WebSocket(scope, receive, send)
        if not 16 <= len(key) <= 256:
            await websocket.close(code=1008, reason="Invalid account pool key")
            return
        await self.websocket(websocket, key)

    async def _dispatch_http(self, scope: Scope, receive: Receive, send: Send, key: str) -> None:
        self._attach_signature_lineage(scope)
        if not 16 <= len(key) <= 256:
            await error_response(401, "Invalid account pool key")(scope, receive, send)
            return
        request: Final = Request(scope, receive)
        headers: Final = request.headers
        path: Final = request.url.path
        if path == "/v1/models" and request.method == "GET":
            await self.models(request, key, send)
            return
        # 卡片 Key 不可降级到普通鉴权或管理接口，只允许明确支持的协议路径。
        if path not in _PATHS or request.method != "POST":
            await error_response(403, "This endpoint is not available to account pool keys")(scope, receive, send)
            return
        if headers.get("content-encoding", "identity") != "identity":
            await error_response(415, "Compressed request bodies are not supported")(scope, receive, send)
            return
        if headers.get("content-type", "").split(";")[0].strip() != "application/json":
            await error_response(415, "Use application/json")(scope, receive, send)
            return
        if not self.health.available():
            await self._control_unavailable(scope, receive, send)
            return
        try:
            try:
                async with asyncio.timeout(10):
                    payload: Final = await read_payload(request)
                model: Final = payload.get("model")
                if not isinstance(model, str) or not model.strip() or len(model) > 256:
                    raise ValueError("Invalid model")
                session: Final = session_hash(headers, model, payload)
            except (ValueError, OverflowError, TimeoutError):
                async with self.http_clients() as clients:
                    error_control: Final = self.control_factory(clients.control)
                    if not isinstance(error_control, TrustedControl):
                        await error_control.resolve(ResolveRequest(card_key=key))
                raise
            async with self.http_clients() as clients:
                control: Final = self._control(clients.control)
                metadata: Final = payload.get("litellm_metadata")
                degraded: Final = request.headers.get("x-account-pool-degraded-continuation") or (
                    metadata.get("account_pool_degraded_continuation") if isinstance(metadata, dict) else None
                )
                if degraded:
                    request.state.account_pool_degraded_continuation = str(degraded)
                async def dispatch(admission_deadline: float | None = None) -> None:
                    timing: Final = RequestTiming(getattr(request.state, "account_pool_request_id", None) or uuid4())
                    with timing.phase("resolve"):
                        resolution: Final = await control.resolve(ResolveRequest(card_key=key, session_hash=session))
                    timing.report(200)
                    image_tools: Final = payload.get("tools")
                    has_images: Final = isinstance(image_tools, list) and any(
                        isinstance(item, dict) and item.get("type") == "image_generation" for item in image_tools
                    )
                    from litellm.proxy.management_endpoints.account_pool_protocols import request_protocol

                    if isinstance(control, TrustedControl):
                        ingress_protocol: Final = control.ticket.identity.protocol
                        allowed_protocols: Final = resolution.policy.transport.supported_protocols
                        if ingress_protocol is not None and allowed_protocols is not None and ingress_protocol not in allowed_protocols:
                            await error_response(403, "This protocol is disabled for this account", "account_pool_protocol_disabled")(scope, receive, send)
                            return
                        if resolution.policy.transport.passthrough_enabled and ingress_protocol != request_protocol(path):
                            await error_response(400, "Protocol passthrough requires the original request protocol", "account_pool_protocol_conversion_disabled")(scope, receive, send)
                            return
                    stream: Final = payload.get("stream") is True
                    selected: Final = routes(resolution, model, path, headers, has_images, stream)
                    if isinstance(selected, Rejected):
                        status: Final = (
                            429
                            if selected.code == "account_pool_quota_exhausted"
                            and not isinstance(control, TrustedControl)
                            else selected.status
                        )
                        await error_response(
                            status, selected.message, selected.code, preflight=True
                        )(scope, receive, send)
                        return
                    deadline: Final = time.time() + resolution.policy.transport.request_timeout_seconds
                    try:
                        await forward(
                            request, payload, key, session, resolution, selected, control, clients.direct, send,
                            admission_deadline=admission_deadline,
                        )
                    except ControlError as error:
                        if error.reason != "version_conflict":
                            raise
                        if admission_deadline is not None or time.time() >= deadline:
                            await error_response(409, "Account pool configuration changed")(scope, receive, send)
                            return
                        # 重新解析权限、协议和候选，绝不在旧快照上重复准入。
                        await dispatch(deadline)

                await dispatch()
        except ClientDisconnect:
            return
        except ControlError as error:
            await error_response(
                error.client_status,
                "Account pool key or control plane is unavailable",
                retry_after=self.health.retry_after_seconds(),
            )(scope, receive, send)
        except ValueError:
            await error_response(400, "Invalid account pool request body")(scope, receive, send)
        except OverflowError:
            await error_response(413, "Request body exceeds 16 MiB")(scope, receive, send)
        except TimeoutError:
            await error_response(408, "Account pool request body timed out")(scope, receive, send)
        except httpx.HTTPError:
            await error_response(503, "Account pool control plane is unavailable")(scope, receive, send)

    async def websocket(self, websocket: WebSocket, key: str) -> None:
        if websocket.url.path not in _WEBSOCKET_PATHS:
            await websocket.close(code=1008, reason="This endpoint is not available to account pool keys")
            return
        model: Final = websocket.query_params.get("model", "").strip()
        if not model or len(model) > 256:
            await websocket.close(code=1008, reason="A valid model query parameter is required")
            return
        if not self.health.available():
            await self._deny_websocket_control(websocket)
            return
        try:
            async with self.http_clients() as clients:
                control: Final = self._control(clients.control)
                session: Final = session_hash(websocket.headers, model)
                resolution: Final = await control.resolve(ResolveRequest(card_key=key, session_hash=session))
                selected: Final = routes(
                    resolution,
                    model,
                    websocket.url.path,
                    websocket.headers,
                    websocket=True,
                )
                if isinstance(selected, Rejected):
                    await websocket.close(code=1008, reason=selected.message)
                    return
                await forward_websocket(
                    websocket,
                    key,
                    model,
                    session,
                    resolution,
                    selected,
                    control,
                    self.websocket_dialer,
                )
        except ControlError as error:
            if websocket.application_state is WebSocketState.CONNECTING:
                await self._deny_websocket_control(websocket, error.client_status)
            else:
                await websocket.close(code=1013, reason="Account pool control plane is unavailable")
        except httpx.HTTPError:
            if websocket.application_state is WebSocketState.CONNECTING:
                await self._deny_websocket_control(websocket)
            else:
                await websocket.close(code=1011, reason="Account pool WebSocket request failed")
        except ValueError:
            await websocket.close(code=1011, reason="Account pool WebSocket request failed")

    async def _deny_websocket_control(self, websocket: WebSocket, status: int = 503) -> None:
        await websocket.send_denial_response(error_response(
            status, "Account pool control plane is unavailable", "control_plane_unavailable",
            retry_after=max(1, self.health.retry_after_seconds()) if status == 503 else 0,
        ))

    async def models(self, request: Request, key: str, send: Send) -> None:
        if not self.health.available():
            await error_response(
                503,
                "Account pool model catalog is unavailable",
                "control_plane_unavailable",
                retry_after=self.health.retry_after_seconds(),
            )(request.scope, request.receive, send)
            return
        try:
            async with self.http_clients() as clients:
                resolution: Final = await self._control(clients.control).resolve(ResolveRequest(card_key=key))
            models: Final = tuple(model_entry(name) for name in model_names(resolution))
            content: Final[_ModelList] = {"object": "list", "data": models}
            response: Final = JSONResponse(
                content,
                headers=_NO_STORE_HEADERS,
            )
            await response(request.scope, request.receive, send)
        except (ControlError, httpx.HTTPError, ValueError) as error:
            status: Final = error.client_status if isinstance(error, ControlError) else 503
            await error_response(status, "Account pool model catalog is unavailable")(
                request.scope, request.receive, send
            )

    async def _control_unavailable(self, scope: Scope, receive: Receive, send: Send) -> None:
        await error_response(
            503,
            "Account pool control plane is unavailable",
            "control_plane_unavailable",
            retry_after=self.health.retry_after_seconds(),
        )(scope, receive, send)


async def read_payload(request: Request) -> dict[str, JsonValue]:
    buffer: Final = io.BytesIO()
    async for chunk in request.stream():
        if buffer.tell() + len(chunk) > _MAX_BODY:
            raise OverflowError
        buffer.write(chunk)
    return _BODY.validate_json(buffer.getvalue())


def session_hash(headers: Headers, model: str, payload: Mapping[str, object] | None = None) -> str | None:
    session: Final = session_identifier(headers, payload or {})
    if not session:
        return None
    if len(session) > 512:
        raise ValueError("Session identifier is too long")
    return hashlib.sha256(f"{model}:{session}".encode()).hexdigest()


def model_names(resolution: Resolution) -> tuple[str, ...]:
    underlying: Final = frozenset(
        name
        for account in resolution.candidates
        for name in account.enabled_models
        if name not in account.policy.excluded_models and name not in resolution.policy.excluded_models
    )
    account_aliases: Final = frozenset(
        alias.alias
        for account in resolution.candidates
        for alias in account.policy.model_aliases
        if alias.target in account.enabled_models
        and alias.alias not in account.policy.excluded_models
        and alias.target not in account.policy.excluded_models
        and alias.alias not in resolution.policy.excluded_models
        and alias.target not in resolution.policy.excluded_models
    )
    aliases: Final = frozenset(
        alias.alias
        for alias in resolution.policy.model_aliases
        if alias.target in underlying | account_aliases and alias.alias not in resolution.policy.excluded_models
    )
    return tuple(sorted(underlying | account_aliases | aliases))


def model_entry(name: str) -> _ModelEntry:
    entry: Final[_ModelEntry] = {"id": name, "object": "model", "created": 0, "owned_by": "account-pool"}
    return entry


def error_response(
    status: int,
    message: str,
    code: str | None = None,
    *,
    preflight: bool = False,
    retry_after: int = 0,
) -> JSONResponse:
    plain: Final[_ErrorDetail] = {"message": message, "type": "account_pool_error"}
    classified: Final[_ErrorDetail] = {"message": message, "type": "account_pool_error", "code": code or ""}
    content: Final[_ErrorEnvelope] = {"error": classified if code else plain}
    classified_headers: Final = MappingProxyType(
        {
            **_NO_STORE_HEADERS,
            **({"x-account-pool-failure": code.removeprefix("account_pool_")} if code else {}),
            **({"x-account-pool-preflight": "rejected"} if preflight else {}),
            **({"Retry-After": str(retry_after)} if retry_after > 0 else {}),
        }
    )
    return JSONResponse(
        content,
        status_code=status,
        headers=classified_headers,
    )
