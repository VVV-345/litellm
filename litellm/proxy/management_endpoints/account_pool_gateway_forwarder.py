"""本模块处理单次模型请求的转发、流式释放和有限重试，按全局开关独立保存完整日志。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack
from functools import cache, reduce
from types import MappingProxyType
from typing import Final, Protocol, TypedDict, cast
from urllib.parse import urlparse
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import anyio
import httpx
from openai.types.responses.response_create_params import ResponseInputParam
from pydantic import JsonValue, TypeAdapter, ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.types import Message, Send
from typing_extensions import NotRequired, ReadOnly

import litellm
from litellm._logging import redact_secrets, verbose_proxy_logger
from litellm.litellm_core_utils import token_counter as token_counter_module
from litellm.litellm_core_utils.signature_recovery import signature_recovery_reason
from litellm.litellm_core_utils.url_utils import validate_url
from litellm.proxy.common_utils.sse_keepalive import wrap_passthrough_sse_bytes_with_keepalive_pings
from litellm.proxy.management_endpoints.account_pool_compatible_identity import (
    identity_body,
    identity_client_headers,
    identity_headers,
)
from litellm.proxy.management_endpoints.account_pool_conversation import compaction_history, visible_input
from litellm.proxy.management_endpoints.account_pool_failover import (
    IMMEDIATE_FAILOVER_REASONS,
    MAX_RETRY_WAIT_SECONDS,
    UPSTREAM_CONNECT_TIMEOUT_SECONDS,
    Failure,
    capacity_request_scoped_retry_after,
    classify_failure,
    cooldown_exempt_upstream_code,
    failure_headers,
    is_capacity_shed,
    is_cloudflare_bot_block_response,
)
from litellm.proxy.management_endpoints.account_pool_gateway_client import ControlError, GatewayControl, VersionConflict
from litellm.proxy.management_endpoints.account_pool_gateway_contracts import (
    AcquireRejected,
    AcquireRejectionReason,
    AcquireRequest,
    FinishRequest,
    GatewayCredential,
    Lease,
    LogStatusRequest,
    Resolution,
    RoutingReason,
)
from litellm.proxy.management_endpoints.account_pool_gateway_resources import managed_cleanup, upstream_client
from litellm.proxy.management_endpoints.account_pool_reasoning_cache import ReasoningCache
from litellm.proxy.management_endpoints.account_pool_request_log import RequestLog
from litellm.proxy.management_endpoints.account_pool_retry import (
    RetryStream,
    StreamBootstrap,
    backoff_seconds,
    failover_rebuildable,
    replay_safe,
    retry_after,
    same_card_replay_safe,
)
from litellm.proxy.management_endpoints.account_pool_routing import (
    Route,
    is_glm_chat_api,
    upstream_url,
)
from litellm.proxy.management_endpoints.account_pool_session import SESSION_HEADERS, session_identifier
from litellm.proxy.management_endpoints.account_pool_signature import (
    SignatureLineage,
    safe_signature_recovery,
    signature_error,
    signature_recovery_message,
)
from litellm.proxy.management_endpoints.account_pool_stream import (
    EventStream,
    IncompleteStreamError,
    cache_usage_tokens,
    completed_response,
    empty_success,
    usage_tokens,
)
from litellm.proxy.management_endpoints.account_pool_timing import RequestTiming
from litellm.responses.litellm_completion_transformation.transformation import LiteLLMCompletionResponsesConfig
from litellm.types.llms.openai import (
    AllMessageValues,
    ChatCompletionNamedToolChoiceParam,
    ChatCompletionToolParam,
    ResponsesAPIOptionalRequestParams,
)
from litellm.types.utils import Message as LiteLLMMessage


class _TokenCounter(Protocol):
    def __call__(
        self,
        *,
        model: str,
        messages: Sequence[AllMessageValues | LiteLLMMessage],
        tools: Sequence[ChatCompletionToolParam] | None,
        tool_choice: ChatCompletionNamedToolChoiceParam | None,
        use_default_image_token_count: bool,
    ) -> int: ...


class _ResponsesRequestTransformer(Protocol):
    def __call__(
        self,
        model: str,
        input: str | ResponseInputParam,
        responses_api_request: ResponsesAPIOptionalRequestParams,
    ) -> Mapping[str, object]: ...


_JSON: Final = TypeAdapter(dict[str, JsonValue])
_HEADERS: Final = frozenset(
    (
        "content-type",
        "accept",
        "user-agent",
        "originator",
        "openai-beta",
        "anthropic-version",
        "anthropic-beta",
        "x-app",
        "x-client-request-id",
        "x-claude-code-session-id",
        "x-claude-code-agent-id",
        "x-claude-remote-session-id",
        "x-session-id",
        "x-litellm-session-id",
        "thread-id",
        "thread_id",
        "x-codex-turn-state",
        "x-session-affinity",
        "session-id",
        "session_id",
        "conversation_id",
        "x-codex-turn-metadata",
        "x-stainless-arch",
        "x-stainless-async",
        "x-stainless-lang",
        "x-stainless-os",
        "x-stainless-package-version",
        "x-stainless-read-timeout",
        "x-stainless-retry-count",
        "x-stainless-runtime",
        "x-stainless-runtime-version",
        "x-stainless-timeout",
    )
)
_RESPONSE_HEADERS: Final = frozenset(
    (
        "cache-control",
        "retry-after",
        "retry-after-ms",
        "request-id",
        "x-request-id",
        "openai-request-id",
        "anthropic-request-id",
        "openai-processing-ms",
        "openai-version",
        "x-should-retry",
    )
)
_RESPONSE_HEADER_PREFIXES: Final = ("x-ratelimit-", "ratelimit-", "anthropic-ratelimit-")
_SENSITIVE_ERROR_FIELDS: Final = frozenset(
    ("authorization", "api-key", "api_key", "token", "access_token", "refresh_token", "secret", "cookie")
)
_SAFE_CONNECT_FAILURES: Final = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
)
_UPSTREAM_TLS_HANDSHAKE_FAILED: Final = "upstream_tls_handshake_failed"
_MESSAGES: Final = TypeAdapter(list[AllMessageValues])
_CHAT_TOOLS: Final = TypeAdapter(list[ChatCompletionToolParam])
_TOOL_CHOICE: Final = TypeAdapter(ChatCompletionNamedToolChoiceParam)
_TOKEN_COUNTER: Final[_TokenCounter] = cast(
    _TokenCounter, token_counter_module.token_counter
)  # cast-ok: legacy token counter annotations expose broader optional inputs
_RESPONSES_TO_CHAT: Final[_ResponsesRequestTransformer] = cast(
    _ResponsesRequestTransformer,
    LiteLLMCompletionResponsesConfig.transform_responses_api_request_to_chat_completion_request,
)  # cast-ok: shared transformer returns a legacy dict with the validated fields read here
_CONFIGURATION_REJECTIONS: Final[frozenset[AcquireRejectionReason]] = frozenset(("configuration", "session"))
_TOKEN_BUDGET_REJECTIONS: Final[frozenset[AcquireRejectionReason]] = frozenset(("token_budget",))
_CONCURRENCY_REJECTIONS: Final[frozenset[AcquireRejectionReason]] = frozenset(("concurrency",))
_ADMISSION_WAIT_SECONDS: Final = 0.15
_MODEL_COOLDOWN_REJECTIONS: Final[frozenset[AcquireRejectionReason]] = frozenset(("model_cooldown",))
_EMPTY_HEADERS: Final[Mapping[str, str]] = MappingProxyType({})
_REBUILD_DISABLED_HEADERS: Final = MappingProxyType({"x-account-pool-rebuild": "disabled"})


class _DebugDetail(TypedDict):
    transport: ReadOnly[str]
    account_id: ReadOnly[str]
    supplier: ReadOnly[str]
    query_fields: ReadOnly[tuple[str, ...]]
    request_fields: ReadOnly[tuple[str, ...]]
    stream: ReadOnly[bool]


class _GatewayErrorDetail(TypedDict):
    message: ReadOnly[str]
    type: ReadOnly[str]
    code: NotRequired[ReadOnly[str]]


class _GatewayErrorEnvelope(TypedDict):
    error: ReadOnly[_GatewayErrorDetail]


@cache
def _responses_input_adapter() -> TypeAdapter[str | ResponseInputParam]:
    return TypeAdapter(str | ResponseInputParam)


@cache
def _responses_request_adapter() -> TypeAdapter[ResponsesAPIOptionalRequestParams]:
    return TypeAdapter(ResponsesAPIOptionalRequestParams)


class Attempt:
    def __init__(
        self, lease: Lease, endpoint: str, send: Send, detail: str | None = None, log: RequestLog | None = None
    ) -> None:
        self.timing: Final = RequestTiming(lease.request_id, lease.attempt)
        self.log: Final = log
        self.stream_state: Final = EventStream(
            responses_api=endpoint == "/v1/responses", anthropic_messages=endpoint == "/v1/messages"
        )
        self.result = FinishRequest(
            lease_id=lease.lease_id,
            endpoint=endpoint,
            http_status=499,
            stage="response",
            message="Request did not complete",
            detail=detail,
        )
        self.finished = False
        self.started = False
        self.downstream_disconnected = False
        self._send: Final = send
        self.request_id: Final = lease.request_id
        self.account_id: Final = lease.account_id
        self.key_id: Final = lease.key_id
        self.attempt_number: Final = lease.attempt
        self.signature_retry_count = 0
        self.signature_failure_reason: str | None = None

    def begin_finish(self) -> bool:
        if self.finished:
            return False
        self.finished = True
        return True

    def prepare_result(self) -> None:
        if self.log is not None:
            self.result = self.log.prepare(self.result)

    def mark_persistence_failure(self) -> None:
        if self.log is not None:
            self.result = self.log.persistence_failed(self.result)

    def mark_downstream_disconnected(self) -> None:
        self.downstream_disconnected = True

    async def send(self, message: Message) -> None:
        try:
            await self._send(message)
        except TimeoutError:
            raise
        except OSError:
            raise ClientDisconnect from None

    async def emit(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            self.started = True
            response_headers: Final = cast(Sequence[tuple[bytes, bytes]], message.get("headers", ()))
            header_names: Final = frozenset(name.lower() for name, _ in response_headers)
            request_id: Final = str(self.request_id).encode()
            outbound: Final[Message] = {
                **message,
                "headers": (
                    *response_headers,
                    *(((b"x-request-id", request_id),) if b"x-request-id" not in header_names else ()),
                    (b"x-account-pool-request-id", request_id),
                    (b"x-account-pool-account-id", str(self.account_id).encode()),
                    (b"x-account-pool-attempt", str(self.attempt_number).encode()),
                ),
            }
            await self.send(outbound)
            return
        await self.send(message)

    def outcome(self, status: int, message: str, **values: JsonValue) -> None:
        updated: Final = MappingProxyType(
            {
                **self.result.model_dump(mode="json"),
                "http_status": status,
                "message": message,
                **values,
            }
        )
        self.result = FinishRequest.model_validate(updated)

    def record_cost(self, cost_usd: float | None) -> None:
        if cost_usd is not None:
            self.result = self.result.model_copy(update=MappingProxyType({"cost_usd": cost_usd}))


async def close_upstream(resource: httpx.Response | AsyncExitStack) -> None:
    with anyio.CancelScope(shield=True):
        async with asyncio.timeout(5):
            await resource.aclose()


async def report(control: GatewayControl, result: FinishRequest) -> None:
    try:
        async with asyncio.timeout(10):
            await control.finish(result)
    except Exception as error:
        verbose_proxy_logger.warning(
            "Account pool completion event failed: request lease=%s type=%s", result.lease_id, error.__class__.__name__
        )


async def report_log_status(control: GatewayControl, result: FinishRequest) -> None:
    try:
        async with asyncio.timeout(3):
            await control.log_status(LogStatusRequest(
                lease_id=result.lease_id,
                full_log_state=result.full_log_state, spend_sync_state=result.spend_sync_state,
            ))
    except Exception:  # noqa: BLE001  # 仅回写日志状态，任意驱动故障都不能重复结算或改变已返回的响应。
        verbose_proxy_logger.warning("Account pool log status update failed: lease=%s", result.lease_id)


async def finish_attempt(control: GatewayControl, attempt: Attempt) -> None:
    if not attempt.begin_finish():
        return
    try:
        state: Final = attempt.stream_state
        signature_reason: Final = (
            ("output_started" if state.meaningful else state.signature_recovery_reason or "no_removable_state")
            if state.signature_rejected else attempt.signature_failure_reason
        )
        signature_result: Final = signature_reason or (
            ("recovered" if attempt.result.http_status < 400 else "retry_failed")
            if attempt.signature_retry_count else None
        )
        if signature_result is not None:
            detail: Final = (
                f"signature_recovery: {signature_result}; signature_retry_count={attempt.signature_retry_count}; "
                f"output_started={str(state.meaningful).lower()}; same_card=true"
            )
            attempt.outcome(
                attempt.result.http_status, attempt.result.message,
                detail=(detail + (f"; {attempt.result.detail}" if attempt.result.detail else ""))[:2000],
            )
        if attempt.log is not None:
            try:
                attempt.prepare_result()
            except (ValueError, TypeError, ArithmeticError, LookupError):
                verbose_proxy_logger.warning("Account pool usage preparation failed: lease=%s", attempt.result.lease_id)
    finally:
        await report(control, attempt.result)
    if attempt.log is not None:
        try:
            async with asyncio.timeout(5):
                attempt.result = await attempt.log.persist(attempt.result)
        except Exception:
            attempt.mark_persistence_failure()
            verbose_proxy_logger.warning("Account pool log cleanup failed: lease=%s", attempt.result.lease_id)
        await report_log_status(control, attempt.result)



def recorded_upstream_result(
    failure: Failure,
    headers: Mapping[str, str],
    payload: Mapping[str, object],
    status: int,
    extracted_code: str | None,
) -> tuple[int, str | None]:
    exempt: Final = cooldown_exempt_upstream_code(status, payload)
    if exempt is not None:
        return 0, exempt
    delay: Final = (
        capacity_request_scoped_retry_after(headers, payload)
        if is_capacity_shed(failure)
        else retry_after(headers)
    )
    return delay, extracted_code


def retry_allowed(resolution: Resolution, status: int) -> bool:
    return status in resolution.policy.routing.retryable_statuses


def retry_backoff(resolution: Resolution) -> int:
    return resolution.policy.routing.backoff_ms


def conversation_retry(request: Request) -> bool:
    return request.url.path == "/v1/responses" and getattr(
        request.state, "account_pool_conversation_replay", "disabled"
    ) == "safe"


def rebuild_headers(request: Request, resolution: Resolution, retryable: bool) -> dict[str, str]:
    return (
        {"x-account-pool-rebuild": "retry-exhausted"}
        if conversation_retry(request) and resolution.policy.routing.fallback_enabled and retryable
        else {}
    )


def degraded_headers(request: Request) -> dict[str, str]:
    value = getattr(request.state, "account_pool_degraded_continuation", None)
    return {"x-account-pool-degraded-continuation": str(value)} if value else {}


def _reasoning_scope(request: Request, key_id: UUID) -> str:
    key_hash: Final = getattr(request.state, "account_pool_key_hash", None)
    return str(key_hash) if isinstance(key_hash, str) and key_hash else str(key_id)


def _chat_reasoning_scope(request: Request, key_id: UUID, payload: Mapping[str, JsonValue]) -> str:
    base: Final = _reasoning_scope(request, key_id)
    session: Final = session_identifier(request.headers, payload)
    return f"{base}:session:{session}" if session is not None else base


def _restore_chat_reasoning(
    request: Request, key_id: UUID, body: dict[str, JsonValue], payload: Mapping[str, JsonValue] = MappingProxyType({})
) -> dict[str, JsonValue]:
    if request.url.path != "/v1/chat/completions":
        return body
    scope: Final = _chat_reasoning_scope(request, key_id, payload)
    request.state.account_pool_chat_reasoning = (scope, payload.get("messages"))  # rebind-ok: Starlette request state carries streaming reasoning scope
    cache: Final[object] = getattr(request.state, "account_pool_reasoning_cache", None)
    model: Final = body.get("model")
    if not isinstance(cache, ReasoningCache) or not isinstance(model, str):
        return body
    raw_model: Final = getattr(request.state, "account_pool_request_model", None) or model
    restored: Final = cache.restore(scope, str(raw_model), body)
    return restored if restored is not None else body


def _remember_chat_reasoning(
    request: Request,
    key_id: UUID,
    model: object,
    message: object,
    *,
    payload: Mapping[str, JsonValue] | None = None,
) -> None:
    if request.url.path != "/v1/chat/completions" or not isinstance(model, str) or not isinstance(message, Mapping):
        return
    cache: Final[object] = getattr(request.state, "account_pool_reasoning_cache", None)
    if isinstance(cache, ReasoningCache):
        saved: Final[object] = getattr(request.state, "account_pool_chat_reasoning", None)
        saved_scope: Final = saved[0] if isinstance(saved, tuple) and len(saved) == 2 else None
        saved_context: Final = saved[1] if isinstance(saved, tuple) and len(saved) == 2 else None
        scope: Final = (
            saved_scope
            if isinstance(saved_scope, str) and saved_scope
            else _chat_reasoning_scope(request, key_id, payload or MappingProxyType({}))
        )
        context_messages: Final = payload.get("messages") if payload is not None else saved_context
        cache.remember(
            scope,
            model,
            cast(Mapping[str, JsonValue], message),  # cast-ok: JSON assistant message read for reasoning cache
            context_messages=context_messages,
        )


def _remember_compaction_snapshot(
    request: Request, key_id: UUID, payload: Mapping[str, JsonValue], parsed: Mapping[str, JsonValue]
) -> None:
    if request.url.path != "/v1/responses/compact" or payload.get("store") is False:
        return
    scope: Final = _reasoning_scope(request, key_id)
    expanded: Final = compaction_history.expand(scope, payload.get("input"))
    source_input: Final = expanded if expanded is not None else payload.get("input")
    visible: Final = visible_input(source_input, allow_web_search=True)
    if not visible:
        return
    for container_key in ("output", "items"):
        entries: Final = parsed.get(container_key)
        if not isinstance(entries, list):
            continue
        for item in entries:
            if (
                isinstance(item, dict)
                and item.get("type") in ("compaction", "context_compaction")
                and isinstance(ciphertext := item.get("encrypted_content"), str)
                and ciphertext
            ):
                compaction_history.remember(scope, ciphertext, visible)


async def forward(
    request: Request,
    payload: dict[str, JsonValue],
    key: str,
    session: str | None,
    resolution: Resolution,
    selected: tuple[Route, ...],
    control: GatewayControl,
    client: httpx.AsyncClient,
    send: Send,
    *,
    admission_deadline: float | None = None,
) -> None:
    request_timeout: Final = resolution.policy.transport.request_timeout_seconds
    shared_deadline: Final = getattr(request.state, "account_pool_retry_deadline", None)
    deadline_explicit: Final = getattr(request.state, "account_pool_retry_deadline_explicit", True)
    started_at: Final = getattr(request.state, "account_pool_request_started_at", None)
    effective_shared: Final = (
        None
        if not isinstance(shared_deadline, (int, float))
        else shared_deadline
        if deadline_explicit or not isinstance(started_at, (int, float))
        else max(shared_deadline, started_at + request_timeout)
    )
    remaining: Final = min(
        float(request_timeout),
        effective_shared - time.time() if effective_shared is not None else request_timeout,
        admission_deadline - time.time() if admission_deadline is not None else request_timeout,
    )
    if remaining <= 0:
        exhausted_detail: Final[_GatewayErrorDetail] = {
            "message": "Retry deadline exhausted",
            "type": "account_pool_error",
            "code": "retry_deadline_exceeded",
        }
        exhausted_content: Final[_GatewayErrorEnvelope] = {"error": exhausted_detail}
        await JSONResponse(
            exhausted_content,
            status_code=503,
            headers=_REBUILD_DISABLED_HEADERS,
        )(request.scope, request.receive, send)
        return
    routing: Final = resolution.policy.routing
    migrated: Final = getattr(request.state, "account_pool_conversation_replay", "disabled") == "migrated"
    allow_retry: Final = not migrated and (same_card_replay_safe(payload) or conversation_retry(request))
    allow_failover: Final = not migrated and replay_safe(payload)
    failover_ready: Final = (
        not migrated
        and not getattr(request.state, "account_pool_model_test", False)
        and failover_rebuildable(payload)
    )
    configured_attempts: Final = min(
        routing.max_attempts, getattr(request.state, "account_pool_attempt_limit", 10),
        1 if getattr(request.state, "account_pool_model_test", False) else 10,
    )
    max_attempts: Final = configured_attempts if allow_retry else 1
    standard_accounting: Final = getattr(request.state, "account_pool_standard_accounting", False) is True
    bound_id: Final = (
        resolution.sticky_account_id
        if not standard_accounting and not allow_failover and resolution.sticky_account_id
        else resolution.card_id
    )
    scoped: Final = tuple(route for route in selected if route.account.id == bound_id)
    ordered: Final = (
        selected
        if resolution.sticky_account_id is not None and selected[0].account.id == resolution.sticky_account_id
        else (*scoped, *(route for route in selected if route.account.id != bound_id))
    )
    eligible: Final = (
        ordered if routing.fallback_enabled and (allow_failover or failover_ready)
        and not getattr(request.state, "account_pool_model_test", False) else scoped[:1]
    )
    request_id: Final = getattr(request.state, "account_pool_request_id", None) or uuid4()
    retry_stream: Final = (
        RetryStream(request, send, request_id) if payload.get("stream") is True and max_attempts > 1 else None
    )
    outbound: Final = send if retry_stream is None else retry_stream.emit
    operation: Final = forward_candidate(
        request,
        payload,
        key,
        session,
        resolution,
        eligible,
        control,
        client,
        outbound,
        request_id,
        route_index=0,
        attempt_number=1,
        max_attempts=max_attempts,
        rejection_reasons=frozenset[AcquireRejectionReason](),
        same_card_attempt=1,
        deadline=asyncio.get_running_loop().time() + remaining,
        failover_ready=failover_ready,
        retry_wait_budget=float(MAX_RETRY_WAIT_SECONDS),
    )
    try:
        completed, rejections, cooldown_seconds = (
            await operation if retry_stream is None
            else await retry_stream.run(operation, heartbeat_interval(resolution.sse_heartbeat_interval_seconds))
        )
    except (ClientDisconnect, OSError):
        return
    except (ControlError, httpx.HTTPError) as error:
        if retry_stream is None or not retry_stream.started:
            raise
        failure: Final[_GatewayErrorEnvelope] = {
            "error": {
                "message": "Account pool key or control plane is unavailable", "type": "service_unavailable_error",
            },
        }
        await JSONResponse(
            failure,
            status_code=error.client_status if isinstance(error, ControlError) else 503,
        )(request.scope, request.receive, outbound)
        return
    if completed:
        return
    budget_only: Final = rejections == _TOKEN_BUDGET_REJECTIONS
    cooling: Final = rejections == _MODEL_COOLDOWN_REJECTIONS
    external_cooldown: Final = cooling and not standard_accounting
    retry_after: Final = (
        cooldown_seconds if cooling else 1 if rejections == _CONCURRENCY_REJECTIONS else 0
    )
    status: Final = (
        409
        if rejections & _CONFIGURATION_REJECTIONS
        else 429
        if budget_only or external_cooldown
        else 503
    )
    message: Final = (
        "Account pool configuration changed"
        if "configuration" in rejections
        else "The session-bound account is unavailable"
        if "session" in rejections
        else "The requested model is temporarily cooling down"
        if cooling
        else "No bound account has available local token budget"
        if budget_only
        else "No bound account is currently available"
    )
    plain: Final[_GatewayErrorDetail] = {"message": message, "type": "account_pool_error"}
    classified: Final[_GatewayErrorDetail] = {
        "message": message,
        "type": "account_pool_error",
        "code": "account_pool_model_cooldown" if external_cooldown else "account_pool_account_unavailable",
    }
    content: Final[_GatewayErrorEnvelope] = {"error": classified if status == 503 or external_cooldown else plain}
    preflight_rejected_admission: Final = status in (429, 503) and not getattr(
        request.state, "account_pool_upstream_attempted", False
    )
    preflight_reason: Final = (
        "concurrency"
        if rejections == _CONCURRENCY_REJECTIONS
        else "model_cooldown"
        if cooling
        else "token_budget"
        if budget_only
        else None
    )
    response_headers: Final = MappingProxyType(
        {
            "x-request-id": str(request_id),
            **(failure_headers("account_unavailable") if status in (429, 503) else _EMPTY_HEADERS),
            **(MappingProxyType({"Retry-After": str(retry_after)}) if retry_after else _EMPTY_HEADERS),
            # 整个请求均未尝试发送上游时，才能承诺执行前拒绝。
            **(
                MappingProxyType({"x-account-pool-preflight": "rejected"})
                if preflight_rejected_admission
                else _EMPTY_HEADERS
            ),
            **(
                MappingProxyType({"x-account-pool-preflight-reason": preflight_reason})
                if preflight_rejected_admission and preflight_reason is not None
                else _EMPTY_HEADERS
            ),
        }
    )
    await JSONResponse(
        content,
        status_code=status,
        headers=response_headers,
    )(request.scope, request.receive, outbound)


async def forward_candidate(
    request: Request,
    payload: dict[str, JsonValue],
    key: str,
    session: str | None,
    resolution: Resolution,
    selected: tuple[Route, ...],
    control: GatewayControl,
    client: httpx.AsyncClient,
    send: Send,
    request_id: UUID,
    route_index: int,
    attempt_number: int,
    max_attempts: int,
    rejection_reasons: frozenset[AcquireRejectionReason],
    same_card_attempt: int = 1,
    deadline: float = float("inf"),
    failover_ready: bool = False,
    retry_wait_budget: float = float(MAX_RETRY_WAIT_SECONDS),
    admission_waited: bool = False,
    cooldown_seconds: int = 0,
) -> tuple[bool, frozenset[AcquireRejectionReason], int]:
    attempt_limit: Final = min(10, getattr(request.state, "account_pool_attempt_limit", 10))
    if route_index >= len(selected) or attempt_number > attempt_limit:
        return False, rejection_reasons, cooldown_seconds
    if (attempt_number > 1 or admission_waited) and asyncio.get_running_loop().time() >= deadline:
        return False, rejection_reasons, cooldown_seconds
    if await request.is_disconnected():
        return True, frozenset(), 0
    route: Final = selected[route_index]
    seconds: Final = min(
        resolution.policy.transport.request_timeout_seconds, route.account.policy.transport.request_timeout_seconds,
    )
    sticky_unavailable: Final = resolution.sticky_account_id is not None and all(
        item.account.id != resolution.sticky_account_id for item in selected
    )
    estimated_tokens: Final = (
        estimate_request_tokens(request.url.path, payload, route.model)
        if route.account.policy.routing.token_budget_limit is not None
        else 0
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
        estimated_tokens=estimated_tokens,
        attempt=attempt_number,
        routing_reason="same_account_retry"
        if same_card_attempt > 1
        else attempt_routing_reason(
            route, route_index, attempt_number, sticky_unavailable, "token_budget" in rejection_reasons
        ),
        allow_session_rebind=route_index > 0 or sticky_unavailable,
        model_test=getattr(request.state, "account_pool_model_test", False),
    )
    acquisition_timing: Final = RequestTiming(request_id, attempt_number)
    lease_deadline: Final = asyncio.get_running_loop().time() + seconds
    with acquisition_timing.phase("acquire"):
        lease: Final = await control.acquire(acquisition)
    acquisition_timing.report(409 if isinstance(lease, AcquireRejected) else 200)
    if isinstance(lease, AcquireRejected):
        if (
            isinstance(lease, VersionConflict) and attempt_number == 1
            and not getattr(request.state, "account_pool_upstream_attempted", False)
        ):
            raise ControlError(409, reason="version_conflict")
        if lease.reason in ("configuration", "session"):
            return False, rejection_reasons | frozenset((lease.reason,)), 0
        rejection: Final = (
            "model_cooldown"
            if lease.reason == "cooldown" and lease.retry_after_seconds > 0
            else lease.reason
        )
        delay_hint: Final = (
            min(cooldown_seconds or lease.retry_after_seconds, lease.retry_after_seconds)
            if rejection == "model_cooldown" and lease.retry_after_seconds else cooldown_seconds
        )
        reasons: Final = rejection_reasons | frozenset((rejection,))
        # 仅在整轮都没有获得租约时短等一次，仍由 Manager 重新检查所有限制。
        recheck: Final = (
            route_index + 1 == len(selected) and reasons == _CONCURRENCY_REJECTIONS
            and attempt_number == 1 and not getattr(request.state, "account_pool_upstream_attempted", False)
            and not admission_waited
            and asyncio.get_running_loop().time() + _ADMISSION_WAIT_SECONDS < deadline
        )
        if recheck:
            await asyncio.sleep(_ADMISSION_WAIT_SECONDS)
        return await forward_candidate(
            request,
            payload,
            key,
            session,
            resolution,
            selected,
            control,
            client,
            send,
            request_id,
            0 if recheck else route_index + 1,
            attempt_number,
            max_attempts,
            frozenset[AcquireRejectionReason]() if recheck else reasons,
            1,
            deadline,
            failover_ready,
            retry_wait_budget,
            admission_waited=admission_waited or recheck,
            cooldown_seconds=delay_hint,
        )
    same_card_retry: Final = same_card_attempt < max_attempts
    next_index: Final = route_index if same_card_retry else route_index + 1
    next_id: Final = (
        selected[next_index].account.id
        if attempt_number < attempt_limit and next_index < len(selected) and asyncio.get_running_loop().time() < deadline
        else None
    )
    alternate_id: Final = (
        selected[route_index + 1].account.id
        if attempt_number < attempt_limit and route_index + 1 < len(selected) else None
    )
    debug_detail: Final = (
        safe_debug_detail(request, payload, route) if resolution.policy.transport.debug_log_enabled else None
    )
    log: Final = RequestLog(
        lease,
        route,
        resolution,
        request.headers,
        payload,
        key,
        "sse" if payload.get("stream") else "http",
        standard_accounting=getattr(request.state, "account_pool_standard_accounting", False),
    )
    attempt: Final = Attempt(lease, request.url.path, send, debug_detail, log)
    try:
        with attempt.timing.phase("upstream_and_delivery"):
            completed: Final = await execute(
                request,
                payload,
                route,
                resolution,
                client,
                attempt,
                next_id,
                seconds,
                deadline,
                lease_deadline=lease_deadline,
                alternate_id=alternate_id,
                failover_ready=failover_ready,
            )
        switch_unavailable: Final = (
            not completed
            and attempt.result.failure_reason in IMMEDIATE_FAILOVER_REASONS
            and route_index + 1 < len(selected)
        )
        actual_next_index: Final = route_index + 1 if switch_unavailable else next_index
        if switch_unavailable:
            attempt.outcome(
                attempt.result.http_status,
                attempt.result.message,
                switched_account=True,
                next_account_id=str(selected[actual_next_index].account.id),
            )
    finally:
        with attempt.timing.phase("persist_and_release"):
            await managed_cleanup(finish_attempt(control, attempt))
        attempt.timing.report(attempt.result.http_status)
    if not completed:
        delay: Final = (
            0
            if actual_next_index != route_index
            else max(
                backoff_seconds(retry_backoff(resolution), same_card_attempt),
                attempt.result.retry_after_seconds if actual_next_index == route_index else 0,
                attempt.result.model_cooldown_seconds,
            )
        )
        if (
            delay > retry_wait_budget
            or asyncio.get_running_loop().time() + delay >= deadline
        ):
            deadline_reason: Final = attempt.result.failure_reason or "upstream_unavailable"
            await JSONResponse(
                {"error": {"message": "Retry deadline exhausted", "code": "retry_deadline_exceeded"}},
                status_code=503,
                headers={
                    "Retry-After": str(max(1, math.ceil(delay))),
                    **failure_headers(
                        deadline_reason,
                        exhausted=resolution.policy.routing.fallback_enabled,
                    ),
                },
            )(request.scope, request.receive, attempt.emit)
            return True, frozenset(), 0
        if delay > 0:
            await asyncio.sleep(delay)
        return await forward_candidate(
            request,
            payload,
            key,
            session,
            resolution,
            selected,
            control,
            client,
            send,
            request_id,
            actual_next_index,
            attempt_number + 1,
            max_attempts,
            frozenset[AcquireRejectionReason](),
            same_card_attempt + 1 if actual_next_index == route_index else 1,
            deadline,
            failover_ready,
            max(0.0, retry_wait_budget - delay),
        )
    return True, frozenset[AcquireRejectionReason](), 0


def _normalized_chat_payload(
    payload: Mapping[str, JsonValue],
    *,
    openai_compatible: bool,
    glm_chat: bool,
    glm_limit: bool,
    upstream_model: str,
) -> dict[str, JsonValue]:  # mutable-ok: JSON encoding requires a concrete object
    raw_effort: Final = payload.get("reasoning_effort")
    effort_value: Final = raw_effort.get("effort") if isinstance(raw_effort, Mapping) else raw_effort
    trimmed_effort: Final = (
        effort_value.strip() if isinstance(effort_value, str) and effort_value.strip() else None
    )
    glm_effort: Final = (
        (
            None
            if trimmed_effort == "none"
            else "high"
            if trimmed_effort in ("xhigh", "max")
            else "low"
            if trimmed_effort == "minimal"
            else trimmed_effort
        )
        if glm_chat
        else trimmed_effort
    )
    glm_disable_thinking: Final = glm_chat and trimmed_effort == "none" and "thinking" not in payload
    dropped_keys: Final = frozenset(
        name
        for name in (
            "max_completion_tokens" if glm_limit else None,
            "web_search_options" if glm_chat and "web_search_options" in payload else None,
            "reasoning_effort"
            if (isinstance(raw_effort, Mapping) and glm_effort is None) or (glm_chat and trimmed_effort == "none")
            else None,
        )
        if name is not None
    )
    raw_messages: Final = payload.get("messages")
    clean_messages: Final = (
        isinstance(raw_messages, list)
        and any(
            isinstance(message, Mapping)
            and (
                (openai_compatible and "thinking_blocks" in message)
                or (glm_chat and message.get("role") == "developer")
            )
            for message in raw_messages
        )
    )

    def _clean_message(message: JsonValue) -> JsonValue:
        if not isinstance(message, Mapping):
            return message
        pairs: Final = tuple(
            ("role", "system") if glm_chat and key == "role" and value == "developer" else (key, value)
            for key, value in message.items()
            if not openai_compatible or key != "thinking_blocks"
        )
        return dict(pairs)  # mutable-ok: JSON encoding requires a concrete object

    mapped_messages: Final = (
        [_clean_message(message) for message in raw_messages]  # mutable-ok: JSON encoding requires a concrete list
        if clean_messages and isinstance(raw_messages, list)
        else None
    )
    base_items: Final = tuple((name, value) for name, value in payload.items() if name not in dropped_keys)
    extra_items: Final = tuple(
        pair
        for pair in (
            ("max_tokens", payload["max_completion_tokens"]) if glm_limit else None,
            ("reasoning_effort", glm_effort) if glm_effort is not None and glm_effort != raw_effort else None,
            (
                ("thinking", {"type": "disabled"})  # mutable-ok: JSON encoding requires a concrete object
                if glm_disable_thinking
                else None
            ),
            ("messages", mapped_messages) if mapped_messages is not None else None,
        )
        if pair is not None
    )
    return {  # mutable-ok: JSON encoding requires a concrete object
        **dict(base_items),
        **dict(extra_items),
        "model": upstream_model,
    }


async def execute(
    request: Request,
    payload: dict[str, JsonValue],
    route: Route,
    resolution: Resolution,
    client: httpx.AsyncClient,
    attempt: Attempt,
    next_id: UUID | None,
    seconds: int,
    deadline: float = float("inf"),
    signature_recovered: bool = False,
    alternate_id: UUID | None = None,
    failover_ready: bool = False,
    lease_deadline: float | None = None,
) -> bool:
    read_seconds: Final = min(
        resolution.policy.transport.read_timeout_seconds or seconds,
        route.account.policy.transport.read_timeout_seconds or seconds,
    )
    recovery_payload: Final = safe_signature_recovery(payload) if not signature_recovered else None
    recovery_reason: Final = (
        "retry_exhausted" if signature_recovered else signature_recovery_reason(payload) or "no_removable_state"
    )
    attempt.stream_state.signature_recovery_reason = recovery_reason
    provider_header_names: Final = frozenset(name.lower() for name, _ in route.account.headers)
    client_headers: Final = identity_client_headers(
        route.account,
        tuple(
            (name, value)
            for name, value in upstream_request_headers(request.headers)
            if name.lower() not in provider_header_names
        ),
    )
    upstream_model: Final = (
        route.model.removeprefix(route.account.model_prefix)
        if route.account.model_prefix and route.model.startswith(route.account.model_prefix)
        else route.model
    )
    is_chat: Final = request.url.path == "/v1/chat/completions"
    openai_compatible: Final = route.account.supplier == "openai_compatible"
    glm_chat: Final = is_chat and is_glm_chat_api(route.account)
    glm_limit: Final = glm_chat and "max_completion_tokens" in payload
    if glm_limit and "max_tokens" in payload and payload["max_tokens"] != payload["max_completion_tokens"]:
        message: Final = "GLM max_tokens and max_completion_tokens must agree when both are supplied"
        attempt.outcome(400, message, upstream_code="conflicting_token_limits")
        await JSONResponse(
            {"error": {"message": message, "type": "invalid_request_error", "code": "conflicting_token_limits"}},
            status_code=400,
        )(request.scope, request.receive, attempt.emit)
        return True
    if isinstance(payload.get("model"), str):
        request.state.account_pool_request_model = payload["model"]
    raw_body: Final = (
        _normalized_chat_payload(
            payload,
            openai_compatible=openai_compatible,
            glm_chat=glm_chat,
            glm_limit=glm_limit,
            upstream_model=upstream_model,
        )
        if is_chat
        else {  # mutable-ok: JSON encoding requires a concrete object
            **payload,
            "model": upstream_model,
        }
    )
    body: Final = _restore_chat_reasoning(request, attempt.key_id, raw_body, payload)
    credential_session: Final = session_identifier(request.headers, payload)
    credential_identity: Final = (
        uuid5(NAMESPACE_URL, f"{attempt.key_id}:{credential_session}") if credential_session else attempt.request_id
    )
    forward_session: Final = credential_session is not None and route.account.supplier != "openai_compatible"
    strip_session_headers: Final = forward_session or route.account.supplier == "openai_compatible"
    credential: Final = select_gateway_credential(route.account.credentials, credential_identity, route.account.api_key)
    lineage: Final[object] = getattr(request.state, "account_pool_signature_lineage", None)
    lineage_scope: Final = hashlib.sha256(json.dumps((
        str(attempt.key_id), str(resolution.card_id), payload.get("model"), credential_session,
        str(route.account.id), hashlib.sha256(credential.api_key.encode()).hexdigest(),
    )).encode()).hexdigest() if credential_session else None
    filtered: Final = lineage.clean(lineage_scope, payload) if isinstance(lineage, SignatureLineage) and lineage_scope else None
    if filtered is not None:
        return await execute(
            request, filtered, route, resolution, client, attempt, next_id, seconds, deadline,
            signature_recovered=signature_recovered, alternate_id=alternate_id, failover_ready=failover_ready,
            lease_deadline=lease_deadline,
        )
    client_stack: Final = AsyncExitStack()
    expires_at: Final = lease_deadline if lease_deadline is not None else asyncio.get_running_loop().time() + seconds
    try:
        async with asyncio.timeout_at(expires_at):
            selected_client: Final = await client_stack.enter_async_context(upstream_client(client, credential.proxy_url))
            destination: Final = upstream_url(route.account, request.url.path)
            validated_destination, host_header = (
                await asyncio.to_thread(validate_url, destination)
                if route.account.supplier == "openai_compatible"
                else (destination, None)
            )
        provider_headers: Final = tuple(
            (name, value)
            for name, value in route.account.headers
            if name.lower() not in ("authorization", "host", "accept-encoding")
        )
        host_headers: Final = (("host", host_header),) if host_header is not None else ()
        headers: Final = (
            *(
                (name, value)
                for name, value in client_headers
                if not strip_session_headers or name.lower() not in SESSION_HEADERS
            ),
            *(
                (
                    (
                        ("x-claude-code-session-id" if request.url.path == "/v1/messages" else "session-id"),
                        str(credential_identity),
                    ),
                )
                if forward_session
                else ()
            ),
            *provider_headers,
            *host_headers,
            ("authorization", f"Bearer {credential.api_key}"),
            ("accept-encoding", "identity"),
        )
        async with asyncio.timeout_at(expires_at):
            upstream: Final = selected_client.build_request(
                "POST",
                validated_destination,
                params=tuple(request.query_params.multi_items()),
                headers=identity_headers(route.account, headers),
                content=json.dumps(
                    identity_body(route.account, request.url.path, body), separators=(",", ":"), ensure_ascii=False
                ).encode(),
                timeout=httpx.Timeout(
                    seconds,
                    connect=min(seconds, UPSTREAM_CONNECT_TIMEOUT_SECONDS),
                    read=read_seconds,
                    pool=min(seconds, UPSTREAM_CONNECT_TIMEOUT_SECONDS),
                ),
            )
            with attempt.timing.phase("upstream_headers"):
                if asyncio.get_running_loop().time() >= expires_at:
                    raise TimeoutError
                request.state.account_pool_upstream_attempted = True
                if signature_recovered:
                    attempt.signature_retry_count = 1
                response: Final = await selected_client.send(upstream, stream=True)
            try:
                cost_usd: Final = upstream_response_cost(response.headers)
                attempt.record_cost(cost_usd)
                if response.status_code >= 300:
                    error_payload, code = await upstream_error_payload(response, (credential.api_key,))
                    if response.status_code == 400 and isinstance(lineage, SignatureLineage) and lineage_scope:
                        lineage.remember(lineage_scope, payload, error_payload)
                    if (
                        response.status_code == 400 and recovery_payload is not None and signature_error(error_payload)
                        and asyncio.get_running_loop().time() < deadline
                    ):
                        await managed_cleanup(close_upstream(response))
                        return await execute(
                            request,
                            recovery_payload,
                            route,
                            resolution,
                            client,
                            attempt,
                            None,
                            seconds,
                            deadline,
                            signature_recovered=True,
                            lease_deadline=expires_at,
                            failover_ready=failover_ready,
                        )
                    if signature_error(error_payload):
                        attempt.signature_failure_reason = recovery_reason
                    if attempt.log is not None:
                        attempt.log.capture(json.dumps(error_payload).encode())
                        attempt.log.observe(error_payload)
                    public_status: Final = response.status_code if response.status_code >= 400 else 502
                    failure: Final = classify_failure(public_status, error_payload, response.headers)
                    retry_target: Final = next_id if failure.same_account else alternate_id
                    pre_execution: Final = failure.reason in IMMEDIATE_FAILOVER_REASONS
                    transient_failover: Final = (
                        failure.reason in ("rate_limit", "upstream_unavailable")
                        and retry_allowed(resolution, public_status)
                    )
                    conversation_recovery: Final = (
                        conversation_retry(request)
                        and resolution.policy.routing.fallback_enabled
                        and (pre_execution or transient_failover)
                    )
                    cross_allowed: Final = (
                        not (retry_target is not None and retry_target != route.account.id)
                        or replay_safe(payload)
                        or (failover_ready and (pre_execution or transient_failover))
                    )
                    retryable: Final = (
                        not signature_error(error_payload)
                        and failure.retryable
                        and (
                            retry_allowed(resolution, public_status)
                            or failure.reason in IMMEDIATE_FAILOVER_REASONS
                        )
                        and (
                            replay_safe(payload)
                            or code
                            in (
                                "server_error",
                                "internal_server_error",
                                "overloaded_error",
                                "overloaded",
                                "server_is_overloaded",
                                "rate_limit_exceeded",
                                "rate_limit_error",
                                "model_not_found",
                            )
                            or (failover_ready and (pre_execution or transient_failover))
                            or conversation_recovery
                        )
                        and cross_allowed
                        and asyncio.get_running_loop().time() < deadline
                    )
                    retry: Final = retry_target is not None and retryable
                    retry_after_seconds, reported_code = recorded_upstream_result(
                        failure, response.headers, error_payload, public_status, code
                    )
                    upstream_error_details: Final = error_payload.get("error")
                    tls_failure: Final = (
                        route.account.channel == "cliproxyapi"
                        and public_status == 500
                        and code == "internal_server_error"
                        and isinstance(upstream_error_details, dict)
                        and upstream_error_details.get("transport_error") == _UPSTREAM_TLS_HANDSHAKE_FAILED
                    )
                    attempt.outcome(
                        public_status,
                        "TLS handshake with upstream failed before an HTTP response."
                        if tls_failure
                        else f"Upstream HTTP {response.status_code}",
                        stage="upstream",
                        upstream_code=_UPSTREAM_TLS_HANDSHAKE_FAILED if tls_failure else reported_code,
                        failure_reason=failure.reason,
                        retryable=retry,
                        switched_account=retry and retry_target != route.account.id,
                        next_account_id=str(retry_target) if retry and retry_target != route.account.id else None,
                        retry_after_seconds=retry_after_seconds,
                        model_cooldown_seconds=failure.cooldown_seconds,
                        cost_usd=cost_usd,
                    )
                    if retry:
                        return False
                    await JSONResponse(
                        {
                            "error": {
                                "message": signature_recovery_message(recovery_reason),
                                "type": "invalid_request_error",
                                "code": code or "thinking_signature_invalid",
                            }
                        }
                        if signature_error(error_payload)
                        else error_payload,
                        status_code=public_status,
                        headers={
                            **public_response_headers(response.headers),
                            **rebuild_headers(request, resolution, retryable and not signature_recovered),
                            **failure_headers(
                                failure.reason,
                                exhausted=retryable
                                and not signature_recovered
                                and resolution.policy.routing.fallback_enabled,
                            ),
                            **(_REBUILD_DISABLED_HEADERS if signature_recovered else _EMPTY_HEADERS),
                        },
                    )(request.scope, request.receive, attempt.emit)
                    return True
                if payload.get("stream") is True:
                    if "text/event-stream" not in response.headers.get("content-type", ""):
                        raise ValueError("Upstream did not return an event stream")
                    if recovery_payload is not None:
                        bootstrap: Final = StreamBootstrap(
                            response.aiter_bytes(),
                            responses_api=request.url.path == "/v1/responses",
                            anthropic_messages=request.url.path == "/v1/messages",
                        )
                        bootstrap.state.signature_recovery_reason = attempt.stream_state.signature_recovery_reason
                        try:
                            await bootstrap.prepare(deadline)
                            if bootstrap.limit_reason is not None:
                                attempt.stream_state.signature_recovery_reason = bootstrap.limit_reason
                                bootstrap.state.signature_recovery_reason = bootstrap.limit_reason
                            if (
                                bootstrap.state.failed and not bootstrap.state.meaningful
                                and bootstrap.state.signature_rejected
                                and isinstance(lineage, SignatureLineage) and lineage_scope
                            ):
                                lineage.remember_stream(lineage_scope, payload, bootstrap.buffer.getvalue())
                            if (
                                bootstrap.state.failed
                                and not bootstrap.state.meaningful
                                and bootstrap.state.signature_rejected
                                and asyncio.get_running_loop().time() < deadline
                            ):
                                await bootstrap.close()
                                await managed_cleanup(close_upstream(response))
                                return await execute(
                                    request,
                                    recovery_payload,
                                    route,
                                    resolution,
                                    client,
                                    attempt,
                                    None,
                                    seconds,
                                    deadline,
                                    signature_recovered=True,
                                    lease_deadline=expires_at,
                                )
                            completed_with_history: Final = await guarded_stream_response(
                                request,
                                response,
                                payload,
                                route,
                                resolution,
                                attempt,
                                next_id,
                                cost_usd,
                                deadline,
                                bootstrap,
                                alternate_id=alternate_id,
                                failover_ready=failover_ready,
                            )
                            return completed_with_history
                        finally:
                            await bootstrap.close()
                    completed: Final = await guarded_stream_response(
                        request,
                        response,
                        payload,
                        route,
                        resolution,
                        attempt,
                        next_id,
                        cost_usd,
                        deadline,
                        signature_recovered=signature_recovered,
                        alternate_id=alternate_id,
                        failover_ready=failover_ready,
                    )
                    return completed
                else:
                    data: Final = await bounded_body(response, 32 * 1024 * 1024)
                    parsed: Final = _JSON.validate_json(data)
                    if 200 <= response.status_code < 300:
                        _remember_compaction_snapshot(request, attempt.key_id, payload, parsed)
                        choices: Final = parsed.get("choices")
                        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                            _remember_chat_reasoning(
                                request, attempt.key_id, payload.get("model"), choices[0].get("message"), payload=payload
                            )
                    if attempt.log is not None:
                        attempt.log.capture(data)
                        attempt.log.observe(parsed)
                    usage_in, usage_out = usage_tokens(parsed)
                    cache_read, cache_created = cache_usage_tokens(parsed)
                    attempt.outcome(
                        response.status_code,
                        "Request completed",
                        stage="response",
                        input_tokens=usage_in,
                        output_tokens=usage_out,
                        cache_read_input_tokens=cache_read,
                        cache_creation_input_tokens=cache_created,
                        cost_usd=cost_usd,
                    )
                    if empty_success(parsed, attempt.result.endpoint):
                        attempt.outcome(
                            502, "Upstream completed without output", stage="response",
                            upstream_code="empty_upstream_response", response_completed=False, retryable=False,
                        )
                        await JSONResponse(
                            {  # mutable-ok: JSONResponse requires a concrete JSON object
                                "error": {  # mutable-ok: nested JSON error must be serializable
                                    "code": "empty_upstream_response",
                                    "type": "upstream_error",
                                    "message": attempt.result.message,
                                }
                            },
                            status_code=502,
                        )(request.scope, request.receive, attempt.emit)
                        return True
                    public: Final = (
                        {**parsed, "model": payload["model"]}  # mutable-ok: JSON response requires a concrete object
                        if "model" in parsed
                        else parsed
                    )
                    await JSONResponse(
                        public,
                        status_code=response.status_code,
                        headers={**public_response_headers(response.headers), **degraded_headers(request)},
                    )(request.scope, request.receive, attempt.emit)
                    attempt.result = attempt.result.model_copy(update={
                        "response_completed": completed_response(parsed, responses_api=attempt.result.endpoint == "/v1/responses"),
                    })
                return True
            finally:
                await managed_cleanup(close_upstream(response))
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            cancelled_downstream: Final = (
                attempt.downstream_disconnected or await request.is_disconnected()
            )
            attempt.outcome(
                499, "Downstream disconnected" if cancelled_downstream else "Request cancelled internally",
                stage="response", upstream_code="downstream_disconnected" if cancelled_downstream else "internal_cancelled",
            )
        raise
    except (httpx.HTTPError, TimeoutError, ValueError, ClientDisconnect, OSError) as error:
        disconnected: Final = isinstance(error, ClientDisconnect)
        status: Final = (
            499 if disconnected else 504 if isinstance(error, (TimeoutError, httpx.TimeoutException)) else 502
        )
        failure_code: Final = (
            "downstream_disconnected"
            if disconnected
            else "upstream_read_timeout"
            if isinstance(error, httpx.ReadTimeout)
            else "upstream_connect_timeout"
            if isinstance(error, httpx.ConnectTimeout)
            else "upstream_pool_timeout"
            if isinstance(error, httpx.PoolTimeout)
            else "upstream_write_timeout"
            if isinstance(error, httpx.WriteTimeout)
            else "request_timeout"
            if isinstance(error, TimeoutError)
            else "stream_incomplete"
            if isinstance(error, IncompleteStreamError)
            else "upstream_invalid_response"
            if isinstance(error, (ValueError, httpx.DecodingError))
            else "upstream_connection_error"
        )
        safe_connection: Final = (
            isinstance(error, _SAFE_CONNECT_FAILURES)
            and not attempt.started
            and retry_allowed(resolution, status)
            and asyncio.get_running_loop().time() < deadline
        )
        retry_connection: Final = next_id is not None and safe_connection
        safe_detail: Final = (
            None
            if disconnected
            else _safe_transport_summary(error, proxy_url=credential.proxy_url)
        )
        log_detail: Final = (
            None
            if disconnected
            else _transport_error_detail(error, proxy_url=credential.proxy_url, secrets=(credential.api_key,))
        )
        if log_detail is not None:
            verbose_proxy_logger.warning(
                "Account pool upstream transport failure: account=%s status=%s code=%s detail=%s",
                route.account.id,
                status,
                failure_code,
                log_detail,
            )
        attempt.outcome(
            status,
            "Downstream disconnected" if disconnected else "Upstream connection or response failed",
            stage="response" if attempt.started else "connection",
            upstream_code=failure_code,
            detail=safe_detail,
            failure_reason="upstream_unavailable" if safe_connection else None,
            retryable=retry_connection,
            switched_account=retry_connection and next_id != route.account.id,
            next_account_id=str(next_id) if retry_connection and next_id != route.account.id else None,
        )
        if retry_connection:
            return False
        if not attempt.started and not disconnected:
            await JSONResponse(
                {"error": {"message": attempt.result.message}},
                status_code=status,
                headers=MappingProxyType(
                    {
                        **(
                            failure_headers(
                                "upstream_unavailable",
                                exhausted=not signature_recovered and resolution.policy.routing.fallback_enabled,
                            )
                            if safe_connection
                            else _EMPTY_HEADERS
                        ),
                        **(_REBUILD_DISABLED_HEADERS if signature_recovered else _EMPTY_HEADERS),
                    }
                ),
            )(
                request.scope,
                request.receive,
                attempt.emit,
            )
        elif attempt.started and not disconnected:
            stream_error: Final[dict[str, JsonValue]] = {
                "message": "Upstream stream interrupted",
                "code": failure_code,
                "status_code": status,
            }
            envelope: Final = attempt.stream_state.error_envelope(stream_error)
            await attempt.emit(
                {
                    "type": "http.response.body",
                    "more_body": False,
                    "body": attempt.stream_state.error_frame(envelope),
                }
            )
        return True
    finally:
        await managed_cleanup(close_upstream(client_stack))


def select_gateway_credential(
    credentials: tuple[GatewayCredential, ...],
    request_id: UUID,
    fallback_api_key: str,
) -> GatewayCredential:
    if not credentials:
        return GatewayCredential(api_key=fallback_api_key)
    total_weight: Final = sum(credential.weight for credential in credentials)
    selected: Final = request_id.int % total_weight
    boundary: int = 0
    for credential in credentials:
        boundary += credential.weight
        if selected < boundary:
            return credential
    return credentials[-1]


def upstream_request_headers(headers: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple((name, value) for name, value in headers.items() if name.lower() in _HEADERS)


def safe_debug_detail(request: Request, payload: Mapping[str, JsonValue], route: Route) -> str:
    def safe_names(values: Iterable[str]) -> tuple[str, ...]:
        return tuple(
            sorted(
                frozenset(
                    name[:80]
                    for name in values
                    if name.lower() not in _SENSITIVE_ERROR_FIELDS and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name)
                )
            )
        )

    detail: Final[_DebugDetail] = {
        "transport": "http",
        "account_id": str(route.account.id),
        "supplier": route.account.supplier,
        "query_fields": safe_names(request.query_params),
        "request_fields": safe_names(payload),
        "stream": payload.get("stream") is True,
    }
    return json.dumps(
        detail,
        separators=(",", ":"),
        sort_keys=True,
    )


async def bounded_body(response: httpx.Response, limit: int) -> bytes:
    buffer: Final = io.BytesIO()
    async for chunk in response.aiter_bytes():
        if buffer.tell() + len(chunk) > limit:
            raise ValueError("Upstream response is too large")
        buffer.write(chunk)
    return buffer.getvalue()


async def upstream_error_payload(
    response: httpx.Response,
    secrets: tuple[str, ...],
) -> tuple[dict[str, JsonValue], str | None]:
    try:
        raw: Final = await bounded_body(response, 65536)
    except ValueError:
        return {"error": {"message": f"Upstream HTTP {response.status_code}", "type": "upstream_error"}}, None
    try:
        data: Final = _JSON.validate_json(raw)
    except ValidationError:
        if response.status_code == 403 and is_cloudflare_bot_block_response(raw.decode("utf-8", "replace")):
            return {"error_name": "browser_signature_banned"}, None
        return {"error": {"message": f"Upstream HTTP {response.status_code}", "type": "upstream_error"}}, None
    safe: Final = _safe_error_value(data, secrets)
    if not isinstance(safe, dict):
        return {"error": {"message": f"Upstream HTTP {response.status_code}", "type": "upstream_error"}}, None
    error: Final = safe.get("error")
    code: Final = error.get("code") if isinstance(error, dict) else None
    normalized_code: Final = code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) else None
    return safe, normalized_code


def _safe_error_value(value: JsonValue, secrets: tuple[str, ...], key: str | None = None) -> JsonValue:
    if key is not None and key.lower() in _SENSITIVE_ERROR_FIELDS:
        return "[REDACTED]"
    if isinstance(value, str):
        return reduce(
            lambda redacted, secret: redacted.replace(secret, "[REDACTED]") if secret else redacted,
            secrets,
            redact_secrets(value),
        )
    if isinstance(value, list):
        return [_safe_error_value(item, secrets) for item in value]
    if isinstance(value, dict):
        return {name: _safe_error_value(item, secrets, name) for name, item in value.items()}
    return value


def _proxy_endpoint_label(proxy_url: str | None) -> str | None:
    if not proxy_url:
        return None
    try:
        parsed: Final = urlparse(proxy_url)
        port: Final = parsed.port
    except ValueError:
        return None
    hostname: Final = parsed.hostname
    if not hostname:
        return None
    return f"{hostname}:{port}" if port is not None else hostname


def _format_exception_text(error: BaseException, *, secrets: tuple[str, ...]) -> str:
    collapsed: Final = " ".join(str(error).split())
    scrubbed: Final = re.sub(r"(https?|socks5h?)://[^/\s@]+@", r"\1://[REDACTED]@", collapsed)
    redacted: Final = reduce(
        lambda text, secret: text.replace(secret, "[REDACTED]") if secret else text,
        secrets,
        redact_secrets(scrubbed),
    )
    return f"{error.__class__.__name__}: {redacted}" if redacted else error.__class__.__name__


def _exception_chain(
    error: BaseException | None,
    *,
    secrets: tuple[str, ...],
    seen: frozenset[int] = frozenset(),
    depth: int = 0,
) -> tuple[str, ...]:
    if error is None or id(error) in seen or depth >= 4:
        return ()
    part: Final = _format_exception_text(error, secrets=secrets)
    rest: Final = _exception_chain(
        error.__cause__,
        secrets=secrets,
        seen=seen | frozenset((id(error),)),
        depth=depth + 1,
    )
    return rest if rest and rest[0] == part else (part, *rest)


def _transport_error_detail(error: BaseException, *, proxy_url: str | None, secrets: tuple[str, ...]) -> str:
    summary: Final = " <- ".join(_exception_chain(error, secrets=secrets))
    proxy_label: Final = _proxy_endpoint_label(proxy_url)
    detail: Final = f"{summary} (proxy={proxy_label})" if proxy_label else summary
    return detail[:400]


def _exception_type_chain(
    error: BaseException | None,
    *,
    seen: frozenset[int] = frozenset(),
    depth: int = 0,
) -> tuple[str, ...]:
    if error is None or id(error) in seen or depth >= 4:
        return ()
    name: Final = error.__class__.__name__
    rest: Final = _exception_type_chain(error.__cause__, seen=seen | frozenset((id(error),)), depth=depth + 1)
    return rest if rest and rest[0] == name else (name, *rest)


_NETWORK_HINT_PATTERNS: Final[tuple[tuple[str, str], ...]] = (
    (r"name or service not known|temporary failure in name resolution|nodename nor servname|getaddrinfo|gaierror|errno -2\b|errno -3\b", "dns_resolution_failed"),
    (r"connection refused|errno 111\b|winerror 10061\b", "connection_refused"),
    (r"connection reset|errno 104\b|winerror 10054\b", "connection_reset"),
    (r"network is unreachable|no route to host|errno 101\b|errno 113\b", "network_unreachable"),
    (r"certificate|ssl|tls|handshake", "tls_handshake_failed"),
)


def _match_network_hint(
    error: BaseException | None,
    *,
    seen: frozenset[int] = frozenset(),
    depth: int = 0,
) -> str | None:
    if error is None or id(error) in seen or depth >= 4:
        return None
    if isinstance(error, httpx.ProxyError):
        return "proxy_connection_failed"
    text: Final = f"{error.__class__.__name__} {error}".lower()
    matched: Final = next((label for pattern, label in _NETWORK_HINT_PATTERNS if re.search(pattern, text)), None)
    if matched is not None:
        return matched
    return _match_network_hint(error.__cause__, seen=seen | frozenset((id(error),)), depth=depth + 1)


def _safe_transport_summary(error: BaseException, *, proxy_url: str | None) -> str:
    types: Final = " <- ".join(_exception_type_chain(error))
    hint: Final = _match_network_hint(error)
    proxy_label: Final = _proxy_endpoint_label(proxy_url)
    headline: Final = f"{hint}: {types}" if hint else types
    return f"{headline} (proxy={proxy_label})" if proxy_label else headline


def public_response_headers(headers: httpx.Headers) -> dict[str, str]:
    return {
        name: value
        for name, value in headers.multi_items()
        if name in _RESPONSE_HEADERS or name.startswith(_RESPONSE_HEADER_PREFIXES)
    }


def upstream_response_cost(headers: httpx.Headers) -> float | None:
    raw: Final = next((value for name, value in headers.multi_items() if name == "x-litellm-response-cost"), None)
    if raw is None or re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", raw) is None:
        return None
    try:
        value: Final = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def attempt_routing_reason(
    route: Route,
    route_index: int,
    attempt_number: int,
    sticky_unavailable: bool,
    budget_fallback: bool,
) -> RoutingReason:
    if attempt_number > 1:
        return "retry_failover"
    if route_index > 0:
        return "token_budget_fallback" if budget_fallback else "concurrency_fallback"
    if sticky_unavailable:
        return "session_rebind"
    return route.reason


def estimate_request_tokens(path: str, payload: Mapping[str, JsonValue], model: str) -> int:
    output_tokens: Final = requested_output_tokens(path, payload)
    if path == "/v1/images/generations":
        return output_tokens
    try:
        input_tokens: Final = (
            estimate_responses_input_tokens(payload, model)
            if path.startswith("/v1/responses")
            else estimate_chat_input_tokens(payload, model)
        )
    except (TypeError, ValueError):
        serialized: Final = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        return max(1, len(serialized)) + output_tokens
    return input_tokens + output_tokens


def estimate_chat_input_tokens(payload: Mapping[str, JsonValue], model: str) -> int:
    messages: Final = _MESSAGES.validate_python(payload.get("messages", ()))
    tools: Final = _CHAT_TOOLS.validate_python(payload.get("tools")) if payload.get("tools") is not None else None
    tool_choice_value: Final = payload.get("tool_choice")
    tool_choice: Final = (
        _TOOL_CHOICE.validate_python(tool_choice_value) if isinstance(tool_choice_value, dict) else None
    )
    return _TOKEN_COUNTER(
        model=model,
        messages=messages,
        tools=tools,
        tool_choice=tool_choice,
        use_default_image_token_count=True,
    )


def estimate_responses_input_tokens(payload: Mapping[str, JsonValue], model: str) -> int:
    request: Final = _responses_request_adapter().validate_python(payload)
    request_input: Final = _responses_input_adapter().validate_python(payload.get("input", ""))
    chat_request: Final = _RESPONSES_TO_CHAT(
        model,
        request_input,
        request,
    )
    messages: Final = _MESSAGES.validate_python(chat_request.get("messages", ()))
    tools_value: Final = chat_request.get("tools")
    tools: Final = _CHAT_TOOLS.validate_python(tools_value) if tools_value is not None else None
    tool_choice_value: Final = chat_request.get("tool_choice")
    tool_choice: Final = (
        _TOOL_CHOICE.validate_python(tool_choice_value) if isinstance(tool_choice_value, dict) else None
    )
    return _TOKEN_COUNTER(
        model=model,
        messages=messages,
        tools=tools,
        tool_choice=tool_choice,
        use_default_image_token_count=True,
    )


def requested_output_tokens(path: str, payload: Mapping[str, JsonValue]) -> int:
    fields: Final = (
        ("max_output_tokens",)
        if path.startswith("/v1/responses")
        else (
            "max_completion_tokens",
            "max_tokens",
        )
    )
    explicit: Final = tuple(
        value for field in fields for value in (payload.get(field),) if type(value) is int and value >= 0
    )
    if explicit:
        return max(explicit)
    return 0 if path == "/v1/images/generations" else 1024


async def guarded_stream_response(
    request: Request,
    response: httpx.Response,
    payload: Mapping[str, JsonValue],
    route: Route,
    resolution: Resolution,
    attempt: Attempt,
    next_id: UUID | None,
    cost_usd: float | None,
    deadline: float,
    prepared: StreamBootstrap | None = None,
    signature_recovered: bool = False,
    alternate_id: UUID | None = None,
    failover_ready: bool = False,
) -> bool:
    standard_accounting: Final = getattr(request.state, "account_pool_standard_accounting", False) is True
    if (next_id is None and not standard_accounting) or not (same_card_replay_safe(payload) or conversation_retry(request)):
        await stream_response(request, response, attempt, cost_usd, None if prepared is None else prepared.replay(),
                              resolution.sse_heartbeat_interval_seconds)
        return True
    bootstrap: Final = prepared or StreamBootstrap(
        response.aiter_bytes(),
        responses_api=request.url.path == "/v1/responses",
        anthropic_messages=request.url.path == "/v1/messages",
    )
    bootstrap.state.signature_recovery_reason = attempt.stream_state.signature_recovery_reason
    try:
        if prepared is None:
            await bootstrap.prepare(deadline)
            if bootstrap.limit_reason is not None:
                attempt.stream_state.signature_recovery_reason = bootstrap.limit_reason
                bootstrap.state.signature_recovery_reason = bootstrap.limit_reason
        if bootstrap.state.failed and not bootstrap.state.meaningful:
            if bootstrap.state.signature_rejected:
                attempt.signature_failure_reason = bootstrap.state.signature_recovery_reason
            if attempt.log is not None:
                attempt.log.capture(bootstrap.buffer.getvalue())
            failure: Final = classify_failure(
                bootstrap.state.error_status,
                bootstrap.state.error_info,
                response.headers,
            )
            retry_target: Final = next_id if failure.same_account else alternate_id
            pre_execution: Final = failure.reason in IMMEDIATE_FAILOVER_REASONS
            transient_failover: Final = (
                failure.reason in ("rate_limit", "upstream_unavailable")
                and retry_allowed(resolution, bootstrap.state.error_status)
            )
            conversation_recovery: Final = (
                conversation_retry(request)
                and resolution.policy.routing.fallback_enabled
                and (pre_execution or transient_failover)
            )
            cross_allowed: Final = (
                not (retry_target is not None and retry_target != route.account.id)
                or replay_safe(payload)
                or (failover_ready and (pre_execution or transient_failover))
            )
            retryable: Final = (
                failure.retryable
                and (
                    retry_allowed(resolution, bootstrap.state.error_status)
                    or failure.reason in IMMEDIATE_FAILOVER_REASONS
                )
                and (
                    replay_safe(payload)
                    or bootstrap.state.error_code
                    in (
                        "server_error",
                        "internal_server_error",
                        "overloaded_error",
                        "overloaded",
                        "server_is_overloaded",
                        "rate_limit_exceeded",
                        "rate_limit_error",
                        "model_not_found",
                    )
                    or (failover_ready and (pre_execution or transient_failover))
                    or conversation_recovery
                )
                and cross_allowed
                and asyncio.get_running_loop().time() < deadline
            )
            retry: Final = retry_target is not None and retryable
            retry_after_seconds, reported_code = recorded_upstream_result(
                failure,
                response.headers,
                bootstrap.state.error_info,
                bootstrap.state.error_status,
                bootstrap.state.error_code,
            )
            attempt.outcome(
                bootstrap.state.error_status,
                str(bootstrap.state.public_error()["message"]),
                stage="response",
                upstream_code=reported_code,
                failure_reason=failure.reason,
                retryable=retry,
                switched_account=retry and retry_target != route.account.id,
                next_account_id=str(retry_target) if retry and retry_target != route.account.id else None,
                retry_after_seconds=retry_after_seconds,
                model_cooldown_seconds=failure.cooldown_seconds,
            )
            if retry:
                return False
            if (
                not standard_accounting
                and next_id is not None
                and next_id != route.account.id
                and not cross_allowed
            ):
                await stream_response(
                    request,
                    response,
                    attempt,
                    cost_usd,
                    bootstrap.replay(),
                    resolution.sse_heartbeat_interval_seconds,
                )
                return True
            retry_after_header: Final = max(
                attempt.result.model_cooldown_seconds, attempt.result.retry_after_seconds
            )
            await JSONResponse(
                {"error": bootstrap.state.public_error()},
                status_code=bootstrap.state.error_status,
                headers={
                    **(
                        {"Retry-After": str(retry_after_header)}
                        if retry_after_header
                        else {}
                    ),
                    **rebuild_headers(request, resolution, retryable and not signature_recovered),
                    **failure_headers(
                        failure.reason,
                        exhausted=retryable and not signature_recovered and resolution.policy.routing.fallback_enabled,
                    ),
                    **(_REBUILD_DISABLED_HEADERS if signature_recovered else _EMPTY_HEADERS),
                },
            )(request.scope, request.receive, attempt.emit)
            return True
        await stream_response(request, response, attempt, cost_usd, bootstrap.replay(),
                              resolution.sse_heartbeat_interval_seconds)
        return True
    finally:
        await bootstrap.close()


def heartbeat_interval(override: float | None) -> float | None:
    return litellm.sse_keepalive_ping_interval_seconds if override is None else override


async def stream_response(
    request: Request,
    response: httpx.Response,
    attempt: Attempt,
    cost_usd: float | None,
    source: AsyncIterator[bytes] | None = None,
    heartbeat: float | None = None,
) -> None:
    state: Final = attempt.stream_state

    async def chunks() -> AsyncGenerator[bytes, None]:
        try:
            async for chunk in source if source is not None else response.aiter_bytes():
                if attempt.log is not None:
                    attempt.log.capture(chunk)
                for frame in state.feed(chunk):
                    if attempt.log is not None:
                        attempt.log.observe_frame(frame)
                    yield state.observe(frame)
                    if state.terminal:
                        break
                if state.terminal:
                    break
        except TimeoutError as error:
            raise httpx.ReadTimeout("Upstream read timed out") from error
        except OSError as error:
            raise httpx.ReadError("Upstream connection failed") from error
        final: Final = None if state.terminal else state.finish()
        if final is not None:
            if attempt.log is not None:
                attempt.log.observe_frame(final)
            yield state.observe(final)
        if not state.terminal:
            raise IncompleteStreamError("Upstream event stream ended before completion")
        if state.failed:
            failure: Final = classify_failure(state.error_status, state.error_info, response.headers)
            retry_after_seconds, reported_code = recorded_upstream_result(
                failure, response.headers, state.error_info, state.error_status, state.error_code
            )
            attempt.outcome(
                state.error_status,
                str(state.public_error()["message"]),
                stage="response",
                input_tokens=state.input_tokens,
                output_tokens=state.output_tokens,
                cache_read_input_tokens=state.cache_read_input_tokens,
                cache_creation_input_tokens=state.cache_creation_input_tokens,
                cost_usd=cost_usd,
                upstream_code=reported_code,
                failure_reason=failure.reason,
                retry_after_seconds=retry_after_seconds,
                model_cooldown_seconds=failure.cooldown_seconds,
            )
        else:
            attempt.outcome(
                response.status_code,
                "Request completed",
                stage="response",
                response_completed=state.completed,
                input_tokens=state.input_tokens,
                output_tokens=state.output_tokens,
                cache_read_input_tokens=state.cache_read_input_tokens,
                cache_creation_input_tokens=state.cache_creation_input_tokens,
                cost_usd=cost_usd,
            )
            captured_message: Final = state.captured_assistant_message()
            if captured_message is not None:
                _remember_chat_reasoning(
                    request,
                    attempt.key_id,
                    getattr(request.state, "account_pool_request_model", None) or attempt.result.model,
                    captured_message,
                )

    async def receive() -> Message:
        message: Final = await request.receive()
        if message["type"] == "http.disconnect":
            attempt.mark_downstream_disconnected()
        return message

    await StreamingResponse(
        wrap_passthrough_sse_bytes_with_keepalive_pings(
            chunks(), heartbeat_interval(heartbeat), {"content-type": "text/event-stream"}
        ),
        status_code=response.status_code,
        media_type="text/event-stream",
        headers={
            **public_response_headers(response.headers),
            **degraded_headers(request),
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )(request.scope, receive, attempt.emit)
    if attempt.downstream_disconnected and not state.terminal:
        attempt.outcome(499, "Downstream disconnected", stage="response", upstream_code="downstream_disconnected")
