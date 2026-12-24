"""本模块转发号池 WebSocket 帧并确保租约在所有断线路径释放。"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Literal, Protocol, TypedDict, cast
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState
from typing_extensions import ReadOnly
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.typing import Subprotocol

from litellm._logging import verbose_proxy_logger
from litellm.litellm_core_utils.signature_recovery import merge_visible_history, recover_signature_history
from litellm.litellm_core_utils.url_utils import validate_url
from litellm.proxy.management_endpoints.account_pool_compatible_identity import (
    identity_body,
    identity_client_headers,
    identity_headers,
)
from litellm.proxy.management_endpoints.account_pool_conversation import compaction_history, parent_delta
from litellm.proxy.management_endpoints.account_pool_failover import (
    ACCOUNT_POOL_QUOTA_CODES,
    CAPACITY_CODES,
    QUOTA_CODES,
    REQUEST_CODES,
    SUBSCRIPTION_EXPIRED_CODES,
    UPSTREAM_CONNECT_TIMEOUT_SECONDS,
    FailureReason,
    previous_response_missing,
)
from litellm.proxy.management_endpoints.account_pool_failover import number as parse_retry_number
from litellm.proxy.management_endpoints.account_pool_gateway_client import GatewayControl
from litellm.proxy.management_endpoints.account_pool_gateway_contracts import (
    AcquireRejected,
    AcquireRejectionReason,
    AcquireRequest,
    Candidate,
    FinishRequest,
    Resolution,
)
from litellm.proxy.management_endpoints.account_pool_gateway_forwarder import (
    attempt_routing_reason,
    estimate_request_tokens,
    report,
    report_log_status,
    select_gateway_credential,
    upstream_request_headers,
)
from litellm.proxy.management_endpoints.account_pool_gateway_resources import managed_cleanup
from litellm.proxy.management_endpoints.account_pool_request_log import RequestLog
from litellm.proxy.management_endpoints.account_pool_retry import failover_rebuildable, has_server_reference
from litellm.proxy.management_endpoints.account_pool_routing import Route, upstream_url
from litellm.proxy.management_endpoints.account_pool_stream import EventStream

_MAX_CROSS_CARD_ATTEMPTS: Final = 10
_CONCURRENCY_REJECTIONS: Final[frozenset[AcquireRejectionReason]] = frozenset(("concurrency",))
_ADMISSION_WAIT_SECONDS: Final = 0.15

_FRAME: Final = TypeAdapter(dict[str, JsonValue])
_SUBPROTOCOLS: Final = TypeAdapter(tuple[str, ...])
_MAX_MESSAGE: Final = 16 * 1024 * 1024
_MAX_HISTORY: Final = 256 * 1024
_HISTORY_ITEMS: Final = TypeAdapter(tuple[dict[str, JsonValue], ...])
_SENSITIVE_QUERY_FIELDS: Final = frozenset(("api_key", "key", "token", "access_token"))
_PRE_OUTPUT_EVENTS: Final = frozenset(("response.created", "response.in_progress", "response.queued", "ping"))
_WS_REQUEST_REJECTED_CODES: Final = REQUEST_CODES | frozenset(
    (
        "invalid_request_error",
        "invalid_request",
        "context_length_exceeded",
        "invalid_prompt",
        "thinking_signature_invalid",
        "invalid_encrypted_content",
        "previous_response_not_found",
        "content_policy_violation",
    )
)
_WS_MIGRATION_REASONS: Final = frozenset((
    "quota_exhausted", "account_unavailable", "model_unavailable", "subscription_expired",
))
_PREVIOUS_RESPONSE_NOT_FOUND_FRAME: Final = (
    '{"type":"error","status":400,"error":{"type":"invalid_request_error",'
    '"code":"previous_response_not_found","param":"previous_response_id",'
    '"message":"请去掉旧 ID 并重发完整的可见历史。"}}'
)
_WS_RATE_LIMIT_CODES: Final = frozenset(("rate_limit_exceeded", "rate_limit_error", "too_many_requests"))
_WS_ACCOUNT_UNAVAILABLE_CODES: Final = frozenset(
    ("auth_unavailable", "auth_not_found", "model_cooldown", "authentication_error", "invalid_api_key")
)
_WS_SERVER_ERROR_STATUS: Final = MappingProxyType(
    {
        "server_error": 500,
        "internal_server_error": 500,
        "api_error": 500,
        "bad_gateway": 502,
        "upstream_error": 502,
        "service_unavailable": 503,
        "gateway_timeout": 504,
    }
)
_WS_RETRYABLE_STATUS_NUMBERS: Final = frozenset((408, 500, 502, 503, 504))
_WS_CLIENT_ERROR_STATUS_NUMBERS: Final = frozenset((400, 404, 413, 422))
_WS_AUTH_STATUS_NUMBERS: Final = frozenset((401, 402, 403))


@dataclass(frozen=True, slots=True)
class _WebSocketErrorInfo:
    http_status: int
    failure_reason: FailureReason | None
    upstream_code: str | None
    retryable: bool
    cooldown_seconds: int
    retry_after_seconds: int = 0


def _ws_raw_status(error: Mapping[str, JsonValue]) -> int | None:
    for key in ("status", "status_code"):
        raw: Final = error.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return None


def _ws_retry_after(error: Mapping[str, JsonValue]) -> int:
    seconds: Final = max(
        parse_retry_number(error.get("retry_after")),
        parse_retry_number(error.get("retry_after_seconds")),
        parse_retry_number(error.get("resets_in_seconds")),
        0.0,
    )
    return min(86400, math.ceil(seconds))


def _classify_websocket_error(error: Mapping[str, JsonValue]) -> _WebSocketErrorInfo:
    raw_codes: Final = tuple(
        item for item in (error.get("code"), error.get("type")) if isinstance(item, str) and item
    )
    codes: Final = frozenset(raw_codes)
    upstream_code: Final = raw_codes[0] if raw_codes else None
    raw_status: Final = _ws_raw_status(error)
    retry_after: Final = _ws_retry_after(error)
    if previous_response_missing(error):
        return _WebSocketErrorInfo(400, "request_rejected", upstream_code or "previous_response_not_found", False, 0)
    if codes & (QUOTA_CODES | ACCOUNT_POOL_QUOTA_CODES):
        return _WebSocketErrorInfo(429, "quota_exhausted", upstream_code, True, max(60, retry_after), retry_after)
    if codes & _WS_REQUEST_REJECTED_CODES or raw_status in _WS_CLIENT_ERROR_STATUS_NUMBERS:
        status: Final = raw_status if raw_status in _WS_CLIENT_ERROR_STATUS_NUMBERS else 400
        return _WebSocketErrorInfo(status, "request_rejected", upstream_code, False, 0)
    if codes & SUBSCRIPTION_EXPIRED_CODES:
        return _WebSocketErrorInfo(402, "subscription_expired", upstream_code, True, 60)
    if "model_not_found" in codes:
        return _WebSocketErrorInfo(404, "model_unavailable", upstream_code, True, 60)
    if codes & _WS_ACCOUNT_UNAVAILABLE_CODES or raw_status in _WS_AUTH_STATUS_NUMBERS:
        auth_status: Final = raw_status if raw_status in _WS_AUTH_STATUS_NUMBERS else 401
        return _WebSocketErrorInfo(auth_status, "account_unavailable", upstream_code, True, 60)
    if codes & _WS_RATE_LIMIT_CODES or raw_status == 429:
        return _WebSocketErrorInfo(429, "rate_limit", upstream_code, True, max(15, retry_after), retry_after)
    if codes & CAPACITY_CODES or raw_status == 529:
        return _WebSocketErrorInfo(
            529 if raw_status == 529 else 503, "upstream_unavailable", upstream_code, True, max(15, retry_after), retry_after
        )
    matched_status: Final = next((_WS_SERVER_ERROR_STATUS[code] for code in codes if code in _WS_SERVER_ERROR_STATUS), None)
    if matched_status is not None or raw_status in _WS_RETRYABLE_STATUS_NUMBERS:
        server_status: Final = raw_status if raw_status in _WS_RETRYABLE_STATUS_NUMBERS else (matched_status or 500)
        return _WebSocketErrorInfo(server_status, "upstream_unavailable", upstream_code, True, max(15, retry_after), retry_after)
    return _WebSocketErrorInfo(502, None, upstream_code, False, 0)


class _WebSocketDebugDetail(TypedDict):
    transport: ReadOnly[str]
    account_id: ReadOnly[str]
    supplier: ReadOnly[str]
    query_fields: ReadOnly[tuple[str, ...]]


class _ModelUpdate(TypedDict, total=False):
    model: ReadOnly[JsonValue]


class _ResponseUpdate(TypedDict, total=False):
    response: ReadOnly[JsonValue]


class _SessionUpdate(TypedDict, total=False):
    session: ReadOnly[JsonValue]


class _ClientMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    type: str
    code: int = 1000
    text: str | None = None
    binary: bytes | None = Field(default=None, validation_alias="bytes")


@dataclass(frozen=True, slots=True)
class _UpstreamEvent:
    data: str | bytes


@dataclass(frozen=True, slots=True)
class _ResponseCancellation:
    data: str | bytes


_EMPTY_MODEL_UPDATE: Final[_ModelUpdate] = {}
_EMPTY_RESPONSE_UPDATE: Final[_ResponseUpdate] = {}
_EMPTY_SESSION_UPDATE: Final[_SessionUpdate] = {}


class UpstreamWebSocket(Protocol):
    subprotocol: str | None

    async def send(self, message: str | bytes) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self, code: int = 1000, reason: str = "") -> None: ...


@dataclass(frozen=True, slots=True)
class WebSocketDialRequest:
    url: str = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    subprotocols: tuple[Subprotocol, ...] = field(repr=False)
    timeout_seconds: int
    proxy_url: str | None = field(repr=False)


class WebSocketDialer(Protocol):
    def connect(self, request: WebSocketDialRequest) -> AbstractAsyncContextManager[UpstreamWebSocket]: ...


class DefaultWebSocketDialer:
    def connect(self, request: WebSocketDialRequest) -> AbstractAsyncContextManager[UpstreamWebSocket]:
        connection: Final = connect(
            request.url,
            additional_headers=request.headers,
            subprotocols=request.subprotocols or None,
            open_timeout=min(request.timeout_seconds, UPSTREAM_CONNECT_TIMEOUT_SECONDS),
            close_timeout=min(request.timeout_seconds, 10),
            max_size=_MAX_MESSAGE,
            max_queue=16,
            proxy=request.proxy_url,
        )
        return cast(  # cast-ok: websockets connect structurally implements this context-manager protocol
            AbstractAsyncContextManager[UpstreamWebSocket],
            connection,
        )


@dataclass(frozen=True, slots=True)
class _RelayResult:
    http_status: int
    message: str


class _Attempt:
    def __init__(self, lease_id: UUID, endpoint: str, detail: str | None) -> None:
        self.finished = False
        self.log_finished = False
        self.log: RequestLog | None = None
        self.result = FinishRequest(
            lease_id=lease_id,
            endpoint=endpoint,
            method="GET",
            http_status=499,
            stage="response",
            message="WebSocket downstream disconnected",
            detail=detail,
        )

    async def settle(self, control: GatewayControl, log: RequestLog) -> None:
        if self.finished:
            return
        self.finished = True
        try:
            self.result = (self.log or log).prepare(self.result)
        except (ValueError, TypeError, ArithmeticError, LookupError):
            verbose_proxy_logger.warning(
                "Account pool WebSocket usage preparation failed: lease=%s", self.result.lease_id
            )
        finally:
            await report(control, self.result)

    def mark_persistence_failure(self, log: RequestLog) -> None:
        self.result = (self.log or log).persistence_failed(self.result)

    def outcome(
        self,
        status: int,
        message: str,
        *,
        stage: Literal["connection", "upstream", "response"],
        retryable: bool = False,
        switched_account: bool = False,
        next_account_id: UUID | None = None,
    ) -> None:
        self.result = self.result.model_copy(
            update=MappingProxyType(
                {
                    "http_status": status,
                    "message": message,
                    "stage": stage,
                    "retryable": retryable,
                    "switched_account": switched_account,
                    "next_account_id": next_account_id,
                }
            )
        )


async def forward_websocket(
    websocket: WebSocket,
    key: str,
    public_model: str,
    session: str | None,
    resolution: Resolution,
    selected: tuple[Route, ...],
    control: GatewayControl,
    dialer: WebSocketDialer,
) -> None:
    request_id: Final = getattr(websocket.state, "account_pool_request_id", None) or uuid4()
    completed, rejections = await _forward_candidate(
        websocket,
        key,
        public_model,
        session,
        resolution,
        selected,
        control,
        dialer,
        request_id,
        route_index=0,
        attempt_number=1,
        rejection_reasons=frozenset[AcquireRejectionReason](),
    )
    if completed:
        return
    code: Final = 1008 if rejections & frozenset(("configuration", "session")) else 1013
    await websocket.close(code=code, reason="No bound account is currently available")


async def _forward_candidate(
    websocket: WebSocket,
    key: str,
    public_model: str,
    session: str | None,
    resolution: Resolution,
    selected: tuple[Route, ...],
    control: GatewayControl,
    dialer: WebSocketDialer,
    request_id: UUID,
    route_index: int,
    attempt_number: int,
    rejection_reasons: frozenset[AcquireRejectionReason],
    admission_waited: bool = False,
    admission_deadline: float | None = None,
) -> tuple[bool, frozenset[AcquireRejectionReason]]:
    if route_index >= len(selected):
        return False, rejection_reasons
    route: Final = selected[route_index]
    seconds: Final = min(
        resolution.policy.transport.request_timeout_seconds,
        route.account.policy.transport.request_timeout_seconds,
    )
    sticky_unavailable: Final = resolution.sticky_account_id is not None and all(
        item.account.id != resolution.sticky_account_id for item in selected
    )
    acquisition: Final = AcquireRequest(
        card_key=key,
        session_hash=session,
        account_id=route.account.id,
        request_id=request_id,
        model=route.model,
        card_version=resolution.card_version,
        policy_version=resolution.policy_version,
        account_version=route.account.environment_version,
        account_policy_version=route.account.policy_version,
        timeout_seconds=seconds,
        attempt=attempt_number,
        routing_reason=attempt_routing_reason(
            route,
            route_index,
            attempt_number,
            sticky_unavailable,
            "token_budget" in rejection_reasons,
        ),
        allow_session_rebind=route_index > 0 or sticky_unavailable,
    )
    debug_detail: Final = (
        _safe_debug_detail(websocket, route) if resolution.policy.transport.debug_log_enabled else None
    )
    now_monotonic: Final = asyncio.get_running_loop().time()
    deadline: Final = now_monotonic + seconds
    effective_admission_deadline: Final = deadline if admission_deadline is None else admission_deadline
    lease: Final = await control.acquire(acquisition)
    if isinstance(lease, AcquireRejected):
        if lease.reason in ("configuration", "session"):
            return False, rejection_reasons | frozenset((lease.reason,))
        reasons: Final = rejection_reasons | frozenset((lease.reason,))
        # 建连尚未发往上游且整轮仅因并发满被拒时，与 HTTP 保持一致短等一次再重新准入。
        recheck: Final = (
            route_index + 1 == len(selected)
            and reasons == _CONCURRENCY_REJECTIONS
            and attempt_number == 1
            and not admission_waited
            and asyncio.get_running_loop().time() + _ADMISSION_WAIT_SECONDS < effective_admission_deadline
        )
        if recheck:
            await asyncio.sleep(_ADMISSION_WAIT_SECONDS)
        elif not resolution.policy.routing.fallback_enabled:
            return False, reasons
        return await _forward_candidate(
            websocket,
            key,
            public_model,
            session,
            resolution,
            selected,
            control,
            dialer,
            request_id,
            0 if recheck else route_index + 1,
            attempt_number,
            frozenset[AcquireRejectionReason]() if recheck else reasons,
            admission_waited=admission_waited or recheck,
            admission_deadline=effective_admission_deadline,
        )
    log: Final = RequestLog(
        lease,
        route,
        resolution,
        websocket.headers,
        {"model": public_model},
        key,
        "websocket",
        standard_accounting=getattr(websocket.state, "account_pool_standard_accounting", False),
        connection_id=f"ws-{uuid4()}",
    )
    attempt: Final = _Attempt(lease.lease_id, websocket.url.path, debug_detail)
    fallback: Final = (
        resolution.policy.routing.fallback_enabled
        and attempt_number < _MAX_CROSS_CARD_ATTEMPTS
        and route_index + 1 < len(selected)
    )
    try:
        # 建连与进入首轮对话前保留总时限防占坑不放；/v1/responses 进入对话轮次后撤销总时限改按单轮续租。
        async with asyncio.timeout_at(deadline) as session_timeout:
            completed: Final = await _connect_and_relay(
                websocket,
                public_model,
                resolution,
                selected,
                dialer,
                request_id,
                route_index,
                seconds,
                route,
                fallback,
                attempt,
                log,
                key,
                session,
                control,
                on_turn_started=lambda: session_timeout.reschedule(None),
            )
    except TimeoutError:
        attempt.outcome(504, "WebSocket request timed out", stage="response")
        await websocket.close(code=1001, reason="WebSocket request timed out")
        return True, frozenset[AcquireRejectionReason]()
    except asyncio.CancelledError:
        attempt.outcome(499, "WebSocket request cancelled", stage="response")
        raise
    except WebSocketDisconnect:
        attempt.outcome(499, "WebSocket downstream disconnected", stage="response")
        return True, frozenset[AcquireRejectionReason]()
    except Exception:
        attempt.outcome(502, "WebSocket forwarding failed", stage="connection")
        raise
    finally:
        await _finish_attempt(control, attempt, log)
    if completed:
        return True, frozenset[AcquireRejectionReason]()
    return await _forward_candidate(
        websocket,
        key,
        public_model,
        session,
        resolution,
        selected,
        control,
        dialer,
        request_id,
        route_index + 1,
        attempt_number + 1,
        frozenset[AcquireRejectionReason](),
    )


async def _finish_attempt(control: GatewayControl, attempt: _Attempt, log: RequestLog) -> None:
    await managed_cleanup(_finish_attempt_work(control, attempt, log))


async def _finish_attempt_work(control: GatewayControl, attempt: _Attempt, log: RequestLog) -> None:
    await attempt.settle(control, log)
    if attempt.log_finished:
        return
    attempt.log_finished = True
    try:
        async with asyncio.timeout(5):
            attempt.result = await (attempt.log or log).persist(attempt.result)
    except Exception:
        attempt.mark_persistence_failure(log)
        verbose_proxy_logger.warning("Account pool WebSocket log cleanup failed: lease=%s", attempt.result.lease_id)
    await report_log_status(control, attempt.result)



async def _connect_and_relay(
    websocket: WebSocket,
    public_model: str,
    resolution: Resolution,
    selected: tuple[Route, ...],
    dialer: WebSocketDialer,
    request_id: UUID,
    route_index: int,
    seconds: int,
    route: Route,
    fallback: bool,
    attempt: _Attempt,
    log: RequestLog,
    key: str,
    session: str | None,
    control: GatewayControl,
    on_turn_started: Callable[[], None] | None = None,
) -> bool:
    credential: Final = select_gateway_credential(route.account.credentials, request_id, route.account.api_key)
    upstream_model: Final = (
        route.model.removeprefix(route.account.model_prefix)
        if route.account.model_prefix and route.model.startswith(route.account.model_prefix)
        else route.model
    )
    raw_subprotocols: Final[object] = websocket.scope.get("subprotocols", ())
    request: Final = WebSocketDialRequest(
        url=await _websocket_url(websocket, route, upstream_model),
        headers=_websocket_request_headers(
            websocket,
            route,
            credential.api_key,
        ),
        subprotocols=tuple(Subprotocol(value) for value in _SUBPROTOCOLS.validate_python(raw_subprotocols)),
        timeout_seconds=seconds,
        proxy_url=credential.proxy_url,
    )
    try:
        async with dialer.connect(request) as upstream:
            await websocket.accept(
                subprotocol=upstream.subprotocol if upstream.subprotocol in request.subprotocols else None,
                headers=((b"x-account-pool-request-id", str(request_id).encode()),),
            )
            outcome: Final = (
                await _ResponsesRelay(
                    websocket, upstream, public_model, upstream_model, key, session,
                    resolution, selected, control, dialer, request_id, route_index, attempt, log,
                    on_turn_started=on_turn_started,
                ).run()
                if websocket.url.path.rstrip("/").endswith("/responses")
                else await _relay(websocket, upstream, public_model, upstream_model, route.account, log)
            )
            attempt.outcome(outcome.http_status, outcome.message, stage="response")
            return True
    except (OSError, TimeoutError, WebSocketException):
        if websocket.application_state is WebSocketState.CONNECTED:
            attempt.outcome(502, "WebSocket upstream connection failed", stage="connection")
            await websocket.close(code=1011, reason="WebSocket upstream connection failed")
            return True
        attempt.outcome(
            502,
            "WebSocket upstream connection failed",
            stage="connection",
            retryable=fallback,
            switched_account=fallback,
            next_account_id=selected[route_index + 1].account.id if fallback else None,
        )
        if fallback:
            return False
        await websocket.close(code=1011, reason="WebSocket upstream connection failed")
        return True


def _history_items(value: object) -> tuple[dict[str, JsonValue], ...] | None:
    try:
        return _HISTORY_ITEMS.validate_python(value)
    except ValueError:
        return None


def _event_fields(value: str | bytes) -> dict[str, JsonValue]:
    try:
        return _FRAME.validate_json(value)
    except ValueError:
        return {}


class _ResponsesRelay:
    def __init__(
        self,
        websocket: WebSocket,
        upstream: UpstreamWebSocket,
        public_model: str,
        upstream_model: str,
        key: str,
        session: str | None,
        resolution: Resolution,
        selected: tuple[Route, ...],
        control: GatewayControl,
        dialer: WebSocketDialer,
        request_id: UUID,
        route_index: int,
        attempt: _Attempt,
        log: RequestLog,
        *,
        on_turn_started: Callable[[], None] | None = None,
    ) -> None:
        self.on_turn_started = on_turn_started
        self.websocket = websocket
        self.upstream = upstream
        self.public_model = public_model
        self.upstream_model = upstream_model
        self.subprotocol = upstream.subprotocol
        self.key = key
        self.session = session
        self.resolution = resolution
        self.selected = selected
        self.control = control
        self.dialer = dialer
        self.request_id = request_id
        self.route_index = route_index
        self.attempt = attempt
        self.log = log
        self.history: tuple[str, dict[str, JsonValue]] | None = None
        self.complete_history = False
        self.request_resend = False
        self.frames: asyncio.Queue[_ClientMessage] = asyncio.Queue(maxsize=16)
        self.cancellations: asyncio.Queue[str | bytes] = asyncio.Queue(maxsize=16)
        self.turn_active = False
        self.cancelled = False
        self.output_visible = False
        self.lifecycle_frames: tuple[str | bytes, ...] = ()
        self.turn_failure_reasons: tuple[str, ...] = ()
        self.turn_retry_after_seconds: tuple[int, ...] = ()
        self.disconnected = asyncio.Event()
        self.stack = AsyncExitStack()
        self.pending = asyncio.create_task(upstream.recv())

    async def _read(self) -> None:
        try:
            while await self._read_frame():
                pass
        finally:
            self.disconnected.set()

    async def _read_frame(self) -> bool:
        message: Final = _ClientMessage.model_validate(await self.websocket.receive())
        if message.type == "websocket.disconnect":
            self.disconnected.set()
        data: Final = message.text if message.text is not None else message.binary
        if (
            self.turn_active
            and isinstance(data, (str, bytes))
            and _event_fields(data).get("type") == "response.cancel"
        ):
            await self.cancellations.put(data)
            return True
        await self.frames.put(message)
        return not self.disconnected.is_set()

    async def _recv(self) -> str | bytes:
        while True:
            match await self._wait_for_event():
                case _ResponseCancellation(data):
                    await self._forward_cancel(data)
                case _UpstreamEvent(data):
                    return data

    async def _forward_cancel(self, data: str | bytes) -> None:
        rewritten: Final = _rewrite_model(
            data, self.public_model, self.upstream_model, strict=True, outbound_account=self.selected[self.route_index].account
        )
        self.cancelled = True
        self.log.observe_websocket(rewritten, incoming=True)
        await self.upstream.send(rewritten)

    async def _wait_for_event(self) -> _UpstreamEvent | _ResponseCancellation:
        cancellation: Final = asyncio.create_task(self.cancellations.get())
        disconnected: Final = asyncio.create_task(self.disconnected.wait())
        try:
            done, _ = await asyncio.wait(
                (self.pending, cancellation, disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if disconnected in done:
                raise WebSocketDisconnect(1000)
            if cancellation in done:
                return _ResponseCancellation(cancellation.result())
            result: Final = self.pending.result()
            self.pending = asyncio.create_task(self.upstream.recv())
            return _UpstreamEvent(result)
        finally:
            await _cancel_relay_tasks(cancellation, disconnected)

    async def _next_frame(self) -> _ClientMessage:
        frame: Final = asyncio.create_task(self.frames.get())
        try:
            while True:
                done, _ = await asyncio.wait((frame, self.pending), return_when=asyncio.FIRST_COMPLETED)
                if frame in done:
                    return frame.result()
                await self._forward_pending()
        finally:
            await _cancel_relay_tasks(frame)

    async def _forward_pending(self) -> None:
        data: Final = self.pending.result()
        if _message_size(data) > _MAX_MESSAGE:
            raise WebSocketException("WebSocket upstream message exceeds 16 MiB")
        self.log.observe_websocket(data)
        public: Final = _rewrite_model(data, self.upstream_model, self.public_model, strict=False)
        if isinstance(public, str):
            await self.websocket.send_text(public)
        else:
            await self.websocket.send_bytes(public)
        self.pending = asyncio.create_task(self.upstream.recv())

    async def run(self) -> _RelayResult:
        reader: Final = asyncio.create_task(self._read())
        try:
            async with self.stack:
                while True:
                    if (result := await self._frame()) is not None:
                        return result
        except WebSocketDisconnect:
            return _RelayResult(200, "WebSocket downstream disconnected")
        except ConnectionClosed as error:
            code: Final = _safe_close_code(error.code)
            if self.websocket.client_state is not WebSocketState.DISCONNECTED:
                await self.websocket.close(code=code)
            return _RelayResult(200 if code in (1000, 1001) else 502, "WebSocket upstream disconnected")
        finally:
            await _cancel_relay_tasks(reader, self.pending)

    async def _frame(self) -> _RelayResult | None:
        frame: Final = await self._next_frame()
        if frame.type == "websocket.disconnect":
            return _RelayResult(200, "WebSocket downstream disconnected")
        data: Final = frame.text if frame.text is not None else frame.binary
        if not isinstance(data, (str, bytes)):
            return None
        if _message_size(data) > _MAX_MESSAGE:
            await self.websocket.close(code=1009, reason="Message too large")
            self.attempt.outcome(413, "WebSocket message exceeds 16 MiB", stage="response")
            return _RelayResult(413, "WebSocket message exceeds 16 MiB")
        try:
            rewritten: Final = _rewrite_model(
                data, self.public_model, self.upstream_model, strict=True, outbound_account=self.selected[self.route_index].account
            )
            payload: Final = _FRAME.validate_json(rewritten)
        except ValueError:
            await self.websocket.close(code=1008, reason="Invalid response frame or routed model")
            self.attempt.outcome(400, "WebSocket frame changes the routed model", stage="response")
            return _RelayResult(400, "WebSocket frame changes the routed model")
        if payload.get("type") != "response.create":
            await self.upstream.send(rewritten)
            return None
        nested: Final = payload.get("response")
        params: Final = nested if isinstance(nested, dict) else payload
        raw_input: Final = params.get("input", [])
        # 仅为恢复副本展开同一网关 Key 的快照。首发仍走原帧，不改原卡的增量语义。
        key_hash: Final = getattr(self.websocket.state, "account_pool_key_hash", None)
        compaction_scope: Final = (
            str(key_hash) if isinstance(key_hash, str) and key_hash else str(self.resolution.key_id)
        )
        expanded: Final = compaction_history.expand(compaction_scope, raw_input)
        current: Final = _history_items(
            [{"role": "user", "content": raw_input}] if isinstance(raw_input, str)
            else expanded if expanded is not None else raw_input
        )
        if current is None:
            await self._error("invalid_request_error", "Response input must contain only JSON objects")
            self.attempt.outcome(400, "Invalid response input", stage="response")
            return _RelayResult(400, "Invalid response input")
        previous: Final = params.get("previous_response_id")
        record: Final = self.history[1] if self.history is not None and self.history[0] == previous else {}
        cached: Final = _HISTORY_ITEMS.validate_python(record.get("input", []))
        history: Final = merge_visible_history(cached, parent_delta(cached, current))
        context: Final = {key: value for key, value in record.items() if key != "input"}
        portable: Final = {
            **context,
            **{key: value for key, value in params.items() if key not in ("previous_response_id", "type")},
        }
        portable_payload: Final[dict[str, JsonValue]] = {**portable, "input": [dict(item) for item in history]}
        # 未知父轮的增量即使在原卡成功，也不能充当下一轮的完整历史。
        self.complete_history = (
            (not previous or bool(cached)) and params.get("truncation") != "auto"
            and not params.get("conversation") and not params.get("background")
        )
        self.request_resend = isinstance(previous, str) and bool(previous) and not cached
        self.turn_active = True
        try:
            recovered: Final = await self._turn(payload, portable_payload)
        finally:
            self.turn_active = False
            while not self.cancellations.empty():
                self.cancellations.get_nowait()
        if not recovered:
            return _RelayResult(502, "WebSocket turn cannot be recovered safely")

    async def _acquire(self, index: int, attempt_number: int, estimated_tokens: int) -> AcquireRejected | None:
        route: Final = self.selected[index]
        seconds: Final = min(
            self.resolution.policy.transport.request_timeout_seconds,
            route.account.policy.transport.request_timeout_seconds,
        )
        lease: Final = await self.control.acquire(
            AcquireRequest(
                card_key=self.key,
                session_hash=self.session,
                account_id=route.account.id,
                request_id=self.request_id,
                model=route.model,
                card_version=self.resolution.card_version,
                policy_version=self.resolution.policy_version,
                account_version=route.account.environment_version,
                account_policy_version=route.account.policy_version,
                timeout_seconds=seconds,
                attempt=attempt_number,
                estimated_tokens=estimated_tokens,
                allow_session_rebind=index != self.route_index,
            )
        )
        if isinstance(lease, AcquireRejected):
            return lease
        self.attempt.result = _Attempt(
            lease.lease_id,
            self.websocket.url.path,
            _safe_debug_detail(self.websocket, route) if self.resolution.policy.transport.debug_log_enabled else None,
        ).result
        self.attempt.finished = False
        self.attempt.log_finished = False
        self.log = RequestLog(
            lease,
            route,
            self.resolution,
            self.websocket.headers,
            {"model": self.public_model},
            self.key,
            "websocket",
            standard_accounting=getattr(self.websocket.state, "account_pool_standard_accounting", False),
            connection_id=self.log.session_id,
        )
        self.attempt.log = self.log
        if index == self.route_index:
            return None
        credential: Final = select_gateway_credential(route.account.credentials, self.request_id, route.account.api_key)
        model: Final = (
            route.model.removeprefix(route.account.model_prefix) if route.account.model_prefix else route.model
        )
        request: Final = WebSocketDialRequest(
            url=await _websocket_url(self.websocket, route, model),
            headers=_websocket_request_headers(self.websocket, route, credential.api_key),
            subprotocols=tuple(
                Subprotocol(value)
                for value in _SUBPROTOCOLS.validate_python(self.websocket.scope.get("subprotocols", ()))
            ),
            timeout_seconds=seconds,
            proxy_url=credential.proxy_url,
        )
        await _cancel_relay_tasks(self.pending)
        await self.upstream.close()
        self.upstream = await self.stack.enter_async_context(self.dialer.connect(request))
        if self.upstream.subprotocol != self.subprotocol:
            await self.upstream.close(code=1002, reason="Incompatible upstream subprotocol")
            raise WebSocketException("Incompatible upstream subprotocol")
        self.pending = asyncio.create_task(self.upstream.recv())
        self.route_index = index
        self.upstream_model = model
        return None

    async def _turn(self, original: dict[str, JsonValue], portable: dict[str, JsonValue]) -> bool:
        if self.on_turn_started is not None:
            self.on_turn_started()
            self.on_turn_started = None
        # 同一连接内，每轮独立计数；同一轮的尝试共用请求 ID。
        if self.attempt.finished:
            self.request_id = uuid4()
        self.turn_failure_reasons = ()
        self.turn_retry_after_seconds = ()
        initial_index: Final = self.route_index
        allowed: Final = self.resolution.policy.routing.fallback_enabled
        limit: Final = min(len(self.selected), _MAX_CROSS_CARD_ATTEMPTS) if allowed else 1
        indices: Final = (initial_index, *(index for index in range(len(self.selected)) if index != initial_index))[
            :limit
        ]
        recovered: Final = recover_signature_history(portable) or portable
        safe: Final = self.complete_history and not has_server_reference(portable) and failover_rebuildable(recovered)
        self.request_resend = self.request_resend and len(indices) > 1
        for admission_pass in range(2):
            self.turn_failure_reasons = ()
            self.turn_retry_after_seconds = ()
            for number, index in enumerate(indices, 1):
                if (
                    result := await self._candidate(
                        original, portable, recovered, safe, initial_index, indices, number, index
                    )
                ) is not None:
                    return result
            # 本轮尚未向任何上游发送请求且整轮仅因并发满被拒时，短等一次再重新准入。
            if (
                admission_pass == 0
                and self.attempt.finished
                and frozenset(self.turn_failure_reasons) == _CONCURRENCY_REJECTIONS
            ):
                await asyncio.sleep(_ADMISSION_WAIT_SECONDS)
                continue
            break
        reasons: Final = tuple(dict.fromkeys(self.turn_failure_reasons))
        if reasons == ("quota_exhausted",):
            await self._error(
                "account_pool_quota_exhausted", "No bound account is currently available", reasons=reasons
            )
            return False
        retry_after_seconds: Final = min(
            (seconds for seconds in self.turn_retry_after_seconds if seconds > 0), default=None
        )
        await self._error(
            "account_pool_no_eligible_accounts",
            "No eligible account is currently available",
            reasons=reasons,
            retry_after_seconds=retry_after_seconds,
        )
        return False

    async def _candidate(
        self, original: dict[str, JsonValue], portable: dict[str, JsonValue], recovered: dict[str, JsonValue],
        safe: bool, initial_index: int, indices: tuple[int, ...], number: int, index: int,
    ) -> bool | None:
        migrated: Final = index != initial_index
        if migrated and not safe:
            await self._error(
                "account_pool_history_unavailable", "Complete portable history is required to switch accounts"
            )
            return False
        if self.attempt.finished or migrated:
            try:
                rejection: Final = await self._acquire(
                    index, number, estimate_request_tokens("/v1/responses", portable, self.selected[index].model)
                )
                if rejection is not None:
                    self.turn_failure_reasons = (*self.turn_failure_reasons, rejection.reason)
                    self.turn_retry_after_seconds = (*self.turn_retry_after_seconds, rejection.retry_after_seconds)
                    if self.request_resend and rejection.reason in ("cooldown", "model_cooldown"):
                        await self._request_full_history(rejection.reason)
                        return True
                    return None
            except (OSError, TimeoutError, WebSocketException, ConnectionClosed):
                self.turn_failure_reasons = (*self.turn_failure_reasons, "upstream_connection_error")
                connection_next_account: Final = (
                    self.selected[indices[number]].account.id if number < len(indices) else None
                )
                self.attempt.outcome(
                    502,
                    "WebSocket upstream connection failed",
                    stage="connection",
                    retryable=connection_next_account is not None,
                    switched_account=connection_next_account is not None,
                    next_account_id=connection_next_account,
                )
                await _finish_attempt(self.control, self.attempt, self.log)
                if connection_next_account is None:
                    await self._error("account_pool_account_unavailable", "WebSocket upstream connection failed")
                    return False
                return None
        nested: Final = original.get("response")
        source: Final = (
            {**recovered, "model": self.upstream_model}
            if migrated
            else (nested if isinstance(nested, dict) else original)
        )
        def frame(params: Mapping[str, JsonValue]) -> str | bytes:
            account: Final = self.selected[index].account
            outgoing: Final = (
                MappingProxyType(
                    {**original, "response": identity_body(account, "/v1/responses", params)}
                )
                if isinstance(nested, dict)
                else MappingProxyType({**params, "type": "response.create"})
            )
            protected: Final = identity_body(account, "/v1/responses", outgoing)
            serialized: Final = dict(protected) if isinstance(protected, MappingProxyType) else protected  # mutable-ok: json.dumps requires a concrete dict
            return _rewrite_model(json.dumps(serialized), self.public_model, self.upstream_model, strict=True)

        wire: Final = frame(source)
        retry_wire: Final = (
            frame({**recovered, "model": self.upstream_model})
            if not migrated and safe and isinstance(source.get("previous_response_id"), str)
            else None
        )
        self.log.observe_websocket(wire, incoming=True)
        seconds: Final = min(
            self.resolution.policy.transport.request_timeout_seconds,
            self.selected[index].account.policy.transport.request_timeout_seconds,
        )
        next_account: Final = self.selected[indices[number]].account.id if safe and number < len(indices) else None
        async with asyncio.timeout(seconds):
            await self.upstream.send(wire)
            result: Final = await self._events(portable, next_account, retry_wire)
        if result:
            return True
        return None if self.attempt.result.retryable and self.attempt.result.switched_account else False

    async def _events(
        self, portable: dict[str, JsonValue], next_account: UUID | None, retry_wire: str | bytes | None = None,
    ) -> bool:
        self.output_visible = False
        self.cancelled = False
        self.lifecycle_frames = ()
        state: Final = EventStream(responses_api=True)
        while (result := await self._event(portable, next_account, state, recover_old_id=retry_wire is not None)) is None:
            pass
        if result == "previous_response_not_found" and retry_wire is not None:
            self.log.observe_websocket(retry_wire, incoming=True)
            await self.upstream.send(retry_wire)
            return await self._events(portable, next_account)
        return result is True

    async def _request_full_history(self, reason: str) -> None:
        # 保留原卡真实失败原因用于结算，只向客户端发送补发信号。
        self.lifecycle_frames = ()
        verbose_proxy_logger.info(
            "Account pool WebSocket requesting full history; request_id=%s reason=%s", self.request_id, reason,
        )
        await self.websocket.send_text(_PREVIOUS_RESPONSE_NOT_FOUND_FRAME)

    async def _handle_error_event(
        self,
        data: str | bytes,
        error: Mapping[str, JsonValue],
        next_account: UUID | None,
        retry: bool,
    ) -> bool:
        classified: Final = _classify_websocket_error(error)
        status_allowed: Final = (
            classified.failure_reason in _WS_MIGRATION_REASONS
            or classified.http_status in self.resolution.policy.routing.retryable_statuses
        )
        can_switch: Final = retry and not self.output_visible and classified.retryable and status_allowed
        if classified.failure_reason is not None:
            self.turn_failure_reasons = (*self.turn_failure_reasons, classified.failure_reason)
        if classified.retry_after_seconds > 0:
            self.turn_retry_after_seconds = (*self.turn_retry_after_seconds, classified.retry_after_seconds)
        self.attempt.result = self.attempt.result.model_copy(
            update=MappingProxyType(
                {
                    "http_status": classified.http_status,
                    "failure_reason": classified.failure_reason,
                    "upstream_code": classified.upstream_code,
                    "model_cooldown_seconds": classified.cooldown_seconds,
                    "retry_after_seconds": classified.retry_after_seconds,
                    "retryable": can_switch,
                    "switched_account": can_switch,
                    "next_account_id": next_account if can_switch else None,
                }
            )
        )
        if can_switch:
            await _finish_attempt(self.control, self.attempt, self.log)
            return False
        await managed_cleanup(self.attempt.settle(self.control, self.log))
        if (
            self.request_resend and not self.output_visible and not self.cancelled
            and classified.failure_reason is not None and classified.failure_reason in _WS_MIGRATION_REASONS
        ):
            await self._request_full_history(classified.failure_reason)
        else:
            await self._emit_frames(data)
        await _finish_attempt(self.control, self.attempt, self.log)
        return True

    async def _emit_frames(self, data: str | bytes) -> None:
        frames: Final = (*self.lifecycle_frames, data)
        self.lifecycle_frames = ()
        for frame in frames:
            await self._send_upstream_event(frame)
        self.output_visible = True

    def _save_completed_history(
        self, response_fields: Mapping[str, JsonValue], portable: Mapping[str, JsonValue]
    ) -> None:
        identifier: Final = response_fields.get("id")
        output: Final = response_fields.get("output")
        inputs: Final = portable.get("input")
        self.history = None
        if not (self.complete_history and isinstance(identifier, str) and isinstance(output, list) and isinstance(inputs, list)):
            return
        items: Final = _history_items((*inputs, *output))
        record: Final[dict[str, JsonValue]] = {
            **{
                key: value
                for key, value in portable.items()
                if key not in ("generate", "client_metadata", "stream_options")
            },
            "input": [dict(item) for item in items] if items is not None else [],
        }
        if items and len(json.dumps(record).encode()) <= _MAX_HISTORY:
            self.history = (identifier, record)

    async def _event(
        self, portable: Mapping[str, JsonValue], next_account: UUID | None, state: EventStream, *, recover_old_id: bool,
    ) -> bool | Literal["previous_response_not_found"] | None:
        retry: Final = next_account is not None and not self.cancelled
        data: Final = await self._recv()
        if _message_size(data) > _MAX_MESSAGE:
            await self.websocket.close(code=1009, reason="Message too large")
            return False
        event: Final = _event_fields(data)
        response: Final = event.get("response")
        response_fields: Final = response if isinstance(response, dict) else {}
        error: Final = event.get("error") if event.get("type") == "error" else response_fields.get("error")
        self.log.observe_websocket(data)
        if recover_old_id and not self.output_visible and not self.cancelled and previous_response_missing(error):
            return "previous_response_not_found"
        event_type: Final = event.get("type")
        is_cancelled_incomplete: Final = event_type == "response.incomplete" and self.cancelled
        if event_type in ("error", "response.failed", "response.incomplete") and not is_cancelled_incomplete and isinstance(error, Mapping):
            return await self._handle_error_event(data, error, next_account, retry)
        state.observe_payload(event)
        if (retry or recover_old_id or self.request_resend) and not self.output_visible and event_type in _PRE_OUTPUT_EVENTS:
            self.lifecycle_frames = (*self.lifecycle_frames, data)
            return None
        if state.error_code in ("empty_upstream_response", "response_id_mismatch") and not (
            state.error_code == "empty_upstream_response" and portable.get("generate") is False
        ):
            message: Final = str(state.public_error()["message"])
            self.attempt.outcome(502, message, stage="response")
            await _finish_attempt(self.control, self.attempt, self.log)
            await self._error(state.error_code, message)
            if state.error_code == "response_id_mismatch":
                await self.websocket.close(code=1011)
                return False
            return True
        await self._settle_terminal(event_type, False)
        await self._emit_frames(data)
        if event_type == "response.completed":
            self._save_completed_history(response_fields, portable)
            self.attempt.outcome(200, "WebSocket response completed", stage="response")
            await _finish_attempt(self.control, self.attempt, self.log)
            return True
        if event_type in ("error", "response.failed", "response.incomplete"):
            if is_cancelled_incomplete:
                self.attempt.outcome(499, "WebSocket response cancelled", stage="response")
            else:
                self.attempt.outcome(502, "WebSocket response failed", stage="response")
            await _finish_attempt(self.control, self.attempt, self.log)
            return True
        return None

    async def _settle_terminal(self, event_type: JsonValue, quota: bool) -> None:
        # 终止帧可见前结算租约，日志在发帧后保存，下一请求不再撞上旧槽位。
        if event_type == "response.completed":
            self.attempt.outcome(200, "WebSocket response completed", stage="response")
        elif event_type == "response.incomplete" and self.cancelled:
            self.attempt.outcome(499, "WebSocket response cancelled", stage="response")
        elif event_type in ("error", "response.failed", "response.incomplete") and not quota:
            self.attempt.outcome(502, "WebSocket response failed", stage="response")
        else:
            return
        await managed_cleanup(self.attempt.settle(self.control, self.log))

    async def _send_upstream_event(self, data: str | bytes) -> None:
        public: Final = _rewrite_model(data, self.upstream_model, self.public_model, strict=False)
        if isinstance(public, str):
            await self.websocket.send_text(public)
        else:
            await self.websocket.send_bytes(public)

    async def _error(
        self,
        code: str,
        message: str,
        *,
        reasons: tuple[str, ...] = (),
        retry_after_seconds: int | None = None,
    ) -> None:
        detail: Final[dict[str, JsonValue]] = {
            "code": code,
            "message": message,
            **({"reasons": list(reasons)} if reasons else {}),
            **({"retry_after_seconds": retry_after_seconds} if retry_after_seconds is not None else {}),
        }
        await self.websocket.send_text(json.dumps({"type": "error", "error": detail}))


async def _websocket_url(websocket: WebSocket, route: Route, upstream_model: str) -> str:
    destination: Final = upstream_url(route.account, websocket.url.path)
    validated: Final = (
        (await asyncio.to_thread(validate_url, destination))[0]
        if route.account.supplier == "openai_compatible"
        else destination
    )
    parsed: Final = urlsplit(validated)
    query: Final = tuple(
        (name, upstream_model if name == "model" else value) for name, value in websocket.query_params.multi_items()
    )
    effective_query: Final = query if any(name == "model" for name, _ in query) else (*query, ("model", upstream_model))
    scheme: Final = "wss" if parsed.scheme == "https" else "ws"
    return urlunsplit((scheme, parsed.netloc, parsed.path, urlencode(effective_query), ""))


async def _cancel_relay_tasks(*tasks: asyncio.Task[object]) -> None:
    async def cancel_and_wait() -> None:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # gather 自身被取消时可能丢失父取消域，必须由独立清理任务排空子任务。
    await managed_cleanup(cancel_and_wait())


async def _relay(
    websocket: WebSocket,
    upstream: UpstreamWebSocket,
    public_model: str,
    upstream_model: str,
    account: Candidate,
    log: RequestLog | None = None,
) -> _RelayResult:
    downstream_task: Final = asyncio.create_task(
        _downstream_to_upstream(websocket, upstream, public_model, upstream_model, account, log)
    )
    upstream_task: Final = asyncio.create_task(
        _upstream_to_downstream(websocket, upstream, public_model, upstream_model, log)
    )
    try:
        done, _ = await asyncio.wait((downstream_task, upstream_task), return_when=asyncio.FIRST_COMPLETED)
    finally:
        # 超时和取消同样要终止两个方向，不能在归还租约后继续转发。
        await _cancel_relay_tasks(downstream_task, upstream_task)
    results: Final = await asyncio.gather(*done, return_exceptions=True)
    error: Final = next((item for item in results if isinstance(item, BaseException)), None)
    if error is not None:
        raise error
    result: Final = results[0]
    if not isinstance(result, _RelayResult):
        raise RuntimeError("WebSocket relay returned an invalid result")
    return result


async def _downstream_to_upstream(
    websocket: WebSocket,
    upstream: UpstreamWebSocket,
    public_model: str,
    upstream_model: str,
    account: Candidate,
    log: RequestLog | None = None,
) -> _RelayResult:
    try:
        while True:
            message: Final = _ClientMessage.model_validate(  # pyright: ignore[reportGeneralTypeIssues]  # loop-local frame
                await websocket.receive()
            )
            if message.type == "websocket.disconnect":
                code: Final = (  # pyright: ignore[reportGeneralTypeIssues]  # loop-local close code
                    message.code
                )
                await upstream.close(code=_safe_close_code(code))
                return _RelayResult(200 if code in (1000, 1001) else 499, "WebSocket downstream disconnected")
            data: Final = (  # pyright: ignore[reportGeneralTypeIssues]  # loop-local payload
                message.text if message.text is not None else message.binary
            )
            if not isinstance(data, (str, bytes)):
                continue
            if _message_size(data) > _MAX_MESSAGE:
                await upstream.close(code=1009, reason="Message too large")
                await websocket.close(code=1009, reason="Message too large")
                return _RelayResult(413, "WebSocket message exceeds 16 MiB")
            try:
                rewritten: Final = _rewrite_model(  # pyright: ignore[reportGeneralTypeIssues]  # loop-local frame
                    data, public_model, upstream_model, strict=True, outbound_account=account, realtime=True
                )
            except ValueError:
                await upstream.close(code=1008, reason="Routed model cannot be changed")
                if websocket.client_state is not WebSocketState.DISCONNECTED:
                    await websocket.close(code=1008, reason="Routed model cannot be changed")
                return _RelayResult(400, "WebSocket frame changes the routed model")
            if log is not None:
                log.observe_websocket(rewritten, incoming=True)
            await upstream.send(rewritten)
    except WebSocketDisconnect as error:
        await upstream.close(code=_safe_close_code(error.code))
        return _RelayResult(200 if error.code in (1000, 1001) else 499, "WebSocket downstream disconnected")


async def _upstream_to_downstream(
    websocket: WebSocket,
    upstream: UpstreamWebSocket,
    public_model: str,
    upstream_model: str,
    log: RequestLog | None = None,
) -> _RelayResult:
    try:
        while True:
            data: Final = await upstream.recv()  # pyright: ignore[reportGeneralTypeIssues]  # loop-local frame
            if _message_size(data) > _MAX_MESSAGE:
                await websocket.close(code=1009, reason="Message too large")
                return _RelayResult(502, "WebSocket upstream message exceeds 16 MiB")
            if log is not None:
                log.observe_websocket(data)
            public: Final = _rewrite_model(  # pyright: ignore[reportGeneralTypeIssues]  # loop-local frame
                data, upstream_model, public_model, strict=False
            )
            if isinstance(public, str):
                await websocket.send_text(public)
            else:
                await websocket.send_bytes(public)
    except ConnectionClosed as error:
        code: Final = _safe_close_code(error.code)
        if websocket.client_state is not WebSocketState.DISCONNECTED:
            await websocket.close(code=code)
        return _RelayResult(200 if code in (1000, 1001) else 502, "WebSocket upstream disconnected")


def _realtime_identity(account: Candidate, payload: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    response: Final = payload.get("response")
    if payload.get("type") == "response.create" and isinstance(response, dict):
        outgoing: Final = identity_body(account, "/v1/realtime", response)
        return payload if outgoing is response else MappingProxyType({**payload, "response": outgoing})
    session: Final = payload.get("session")
    if payload.get("type") == "session.update" and isinstance(session, dict):
        tracing: Final = session.get("tracing")
        if isinstance(tracing, dict):
            trace: Final = identity_body(account, "/v1/realtime", tracing)
            if trace is tracing:
                return payload
            updated_session: Final = {**session, "tracing": trace}  # mutable-ok: downstream model check expects a dict session
            return MappingProxyType({**payload, "session": updated_session})
    return payload


def _rewrite_model(
    message: str | bytes, expected: str, replacement: str, *, strict: bool,
    outbound_account: Candidate | None = None, realtime: bool = False,
) -> str | bytes:
    raw: Final = message.encode() if isinstance(message, str) else message
    try:
        payload: Final = _FRAME.validate_json(raw)
    except ValueError:
        return message
    envelope: Final[Mapping[str, JsonValue]] = (
        MappingProxyType({k: v for k, v in payload.items() if k != "litellm_metadata"})
        if "litellm_metadata" in payload and (realtime or payload.get("type") != "response.create")
        and outbound_account is not None and outbound_account.supplier == "openai_compatible"
        else payload
    )
    outbound: Final = _realtime_identity(outbound_account, envelope) if realtime and outbound_account else envelope
    direct_model: Final = outbound.get("model")
    response: Final = outbound.get("response")
    session: Final = outbound.get("session")
    nested_model: Final = response.get("model") if isinstance(response, dict) else None
    session_model: Final = session.get("model") if isinstance(session, dict) else None
    if strict and any(
        value not in (None, expected, replacement) for value in (direct_model, nested_model, session_model)
    ):
        raise ValueError("WebSocket frame changes the routed model")
    rewritten_response: Final = _rewrite_nested_model(response, expected, replacement)
    rewritten_session: Final = _rewrite_nested_model(session, expected, replacement)
    replacement_model_update: Final[_ModelUpdate] = {"model": replacement}
    model_update: Final = replacement_model_update if direct_model == expected else _EMPTY_MODEL_UPDATE
    replacement_response_update: Final[_ResponseUpdate] = {"response": rewritten_response}
    response_update: Final[_ResponseUpdate] = (
        replacement_response_update if rewritten_response is not response else _EMPTY_RESPONSE_UPDATE
    )
    replacement_session_update: Final[_SessionUpdate] = {"session": rewritten_session}
    session_update: Final[_SessionUpdate] = (
        replacement_session_update if rewritten_session is not session else _EMPTY_SESSION_UPDATE
    )
    rewritten: Final = {  # mutable-ok: protocol frames must preserve arbitrary provider-defined JSON fields
        **outbound,
        **model_update,
        **response_update,
        **session_update,
    }
    if rewritten == payload:
        return message
    encoded: Final = json.dumps(rewritten, separators=(",", ":"), ensure_ascii=False)
    return encoded if isinstance(message, str) else encoded.encode()


def _rewrite_nested_model(value: JsonValue, expected: str, replacement: str) -> JsonValue:
    if not isinstance(value, dict) or value.get("model") != expected:
        return value
    return {**value, "model": replacement}  # mutable-ok: JSON serialization requires a concrete mapping


def _message_size(message: str | bytes) -> int:
    return len(message.encode()) if isinstance(message, str) else len(message)


def _safe_debug_detail(websocket: WebSocket, route: Route) -> str:
    query_fields: Final = tuple(
        sorted(
            frozenset(
                name[:80]
                for name in websocket.query_params
                if name.lower() not in _SENSITIVE_QUERY_FIELDS
                and name.replace("-", "").replace("_", "").replace(".", "").isalnum()
            )
        )
    )
    detail: Final[_WebSocketDebugDetail] = {
        "transport": "websocket",
        "account_id": str(route.account.id),
        "supplier": route.account.supplier,
        "query_fields": query_fields,
    }
    return json.dumps(
        detail,
        separators=(",", ":"),
        sort_keys=True,
    )


def _websocket_request_headers(websocket: WebSocket, route: Route, api_key: str) -> tuple[tuple[str, str], ...]:
    provider_header_names: Final = frozenset(name.lower() for name, _ in route.account.headers)
    client_headers: Final = identity_client_headers(
        route.account,
        tuple(
            (name, value)
            for name, value in upstream_request_headers(websocket.headers)
            if name.lower() not in provider_header_names
        ),
    )
    provider_headers: Final = tuple(
        (name, value)
        for name, value in route.account.headers
        if name.lower() not in ("authorization", "host", "accept-encoding")
    )
    return identity_headers(route.account, (*client_headers, *provider_headers, ("authorization", f"Bearer {api_key}")))


def _safe_close_code(code: int) -> int:
    return code if code == 1000 or 1001 <= code <= 1014 else 1011


__all__ = (
    "DefaultWebSocketDialer",
    "UpstreamWebSocket",
    "WebSocketDialRequest",
    "WebSocketDialer",
    "forward_websocket",
)
