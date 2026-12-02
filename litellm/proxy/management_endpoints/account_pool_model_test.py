"""管理员卡片连接测试，固定部署并验证完整响应，只返回脱敏后的上游诊断。"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Annotated, Final, Literal, Protocol
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from litellm.llms.anthropic.experimental_pass_through.messages.streaming_iterator import aclose_if_supported
from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.account_pool_integration import PoolIdentity, pool_identity
from litellm.proxy.management_endpoints.account_pool_management import ManagementRequest
from litellm.proxy.management_endpoints.account_pool_management_models import AccountPoolSettings
from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator
from litellm.types.router import RetryPolicy, UpdateRouterConfig


class AccountPoolModelTestRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    model: str = Field(min_length=1, max_length=256)
    mode: Literal["chat", "responses", "messages"] = "chat"
    stream: bool = False


class AccountPoolModelTestResult(BaseModel):
    model_config = ConfigDict(frozen=True)
    success: bool
    card_id: UUID
    model: str
    mode: Literal["chat", "responses", "messages"]
    stream: bool
    elapsed_ms: int
    message: str
    error_code: str | None = None


class _AccessFallback(BaseModel):
    enabled: bool = False
    active: bool = False
    failure_source: str | None = None
    verified_models: tuple[str, ...] = ()
    expires_at: AwareDatetime | None = None


class _AccessVerification(BaseModel):
    passed: bool
    restored: bool


class _Card(BaseModel):
    enabled: bool
    enabled_models: tuple[str, ...]
    access_token_fallback: _AccessFallback = Field(default_factory=_AccessFallback)


class _Settings(BaseModel):
    values: AccountPoolSettings


class _ModelInfo(BaseModel):
    id: str
    account_pool_environment_id: str | None = None


class _Deployment(BaseModel):
    model_name: str
    model_info: _ModelInfo


class _Message(BaseModel):
    content: str | None = None
    reasoning_content: str | None = None

    @property
    def text(self) -> str:
        return next(
            (
                value.strip()
                for value in (self.content, self.reasoning_content)
                if value is not None and value.strip()
            ),
            "",
        )


class _Choice(BaseModel):
    message: _Message | None = None
    delta: _Message | None = None
    finish_reason: str | None = None


class _Text(BaseModel):
    type: str
    text: str = ""


class _Output(BaseModel):
    type: str
    content: tuple[_Text, ...] = ()


class _Completion(BaseModel):
    choices: tuple[_Choice, ...] = ()
    status: str | None = None
    output: tuple[_Output, ...] = ()
    error: object | None = None


class _Event(_Completion):
    type: str = ""
    response: _Completion | None = None


class _AnthropicContentBlock(BaseModel):
    type: str = ""
    text: str | None = None
    thinking: str | None = None

    @property
    def has_text(self) -> bool:
        return any(value is not None and bool(value.strip()) for value in (self.text, self.thinking))


class _AnthropicMessage(BaseModel):
    stop_reason: str | None = None
    content: tuple[_AnthropicContentBlock, ...] = ()
    error: object | None = None


class ModelTestRouter(Protocol):
    def get_model_list(self, model_name: str | None = None) -> Sequence[Mapping[str, object]] | None: ...
    async def acompletion(self, **kwargs: object) -> object: ...
    async def aresponses(self, **kwargs: object) -> object: ...
    async def aanthropic_messages(self, **kwargs: object) -> object: ...  # kwargs-ok: matches Router.aanthropic_messages dynamic interface


def configured_router() -> ModelTestRouter | None:
    from litellm.proxy.proxy_server import llm_router

    return llm_router


async def synchronize_router() -> None:
    from litellm.proxy.management_endpoints.account_pool_reconciler import reconcile_configured_account_pool

    await reconcile_configured_account_pool()


_TEST_MAX_TOKENS: Final = 512
_TERMINAL_FINISH_REASONS: Final = frozenset(("stop", "length"))
_MAX_MESSAGE_CHARS: Final = 400
_REDACTIONS: Final = (
    (re.compile(r"\bhttps?://[^\s\"'<>]+"), "[url]"),
    (re.compile(r"(?i)\b(bearer)\s+[^\s\"',}]+"), r"\1 [redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9._-]{6,}"), "sk-[redacted]"),
    (
        re.compile(r"(?i)\b(api[_-]?key|key|token|secret|password)\b\s*[=:]\s*[^\s,;\"'}]+"),
        r"\1=[redacted]",
    ),
)


def _redact(text: str) -> str:
    redacted = text  # rebind-ok: sequential redaction over a bounded upstream excerpt
    for pattern, replacement in _REDACTIONS:
        redacted = pattern.sub(replacement, redacted)
    return redacted[:_MAX_MESSAGE_CHARS]


def _failure_message(error: Exception, timeout: bool) -> str:
    if timeout:
        return "Connection test timed out"
    detail: Final = _redact(str(error)).strip()
    return (
        f"Connection test failed: {detail}"
        if detail
        else "Connection test failed; inspect this account's request logs"
    )


_ANTHROPIC_TERMINAL_STOP_REASONS: Final = frozenset(("end_turn", "max_tokens", "stop_sequence"))
_SSE_DICT_ADAPTER: Final = TypeAdapter(Mapping[str, object])


def _parse_anthropic_sse_line(line: str) -> Mapping[str, object] | None:
    stripped: Final = line.strip()
    if not stripped.startswith("data:"):
        return None
    payload: Final = stripped[len("data:") :].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        parsed: Final = json.loads(payload)
    except ValueError:
        return None
    return _SSE_DICT_ADAPTER.validate_python(parsed) if isinstance(parsed, Mapping) else None


def _iter_anthropic_stream_events(chunk: object) -> tuple[Mapping[str, object], ...]:
    if isinstance(chunk, (bytes, bytearray, str)):
        text: Final = chunk.decode("utf-8", errors="ignore") if isinstance(chunk, (bytes, bytearray)) else chunk
        return tuple(
            event
            for line in text.splitlines()
            if (event := _parse_anthropic_sse_line(line)) is not None
        )
    if isinstance(chunk, Mapping):
        return (_SSE_DICT_ADAPTER.validate_python(chunk),)
    if isinstance(chunk, BaseModel):
        return (_SSE_DICT_ADAPTER.validate_python(chunk.model_dump()),)
    return ()


def _incomplete_reason(response: object, mode: Literal["chat", "responses", "messages"]) -> str | None:
    if mode == "messages":
        anthropic_msg: Final = _AnthropicMessage.model_validate(response, from_attributes=True)
        if anthropic_msg.error is not None:
            return "upstream error"
        if anthropic_msg.stop_reason not in _ANTHROPIC_TERMINAL_STOP_REASONS:
            return f"stop_reason={anthropic_msg.stop_reason or 'unknown'}"
        return None if any(block.has_text for block in anthropic_msg.content) else "no output text"
    parsed: Final = _Completion.model_validate(response, from_attributes=True)
    if parsed.error is not None:
        return "upstream error"
    if mode == "chat":
        if not parsed.choices:
            return "no choices"
        if any(
            choice.finish_reason in _TERMINAL_FINISH_REASONS
            and choice.message is not None
            and bool(choice.message.text)
            for choice in parsed.choices
        ):
            return None
        reasons: Final = ",".join(sorted(frozenset(str(choice.finish_reason) for choice in parsed.choices)))
        return f"finish_reason={reasons}"
    if parsed.status != "completed":
        return f"status={parsed.status or 'unknown'}"
    if not any(
        text.text.strip()
        for item in parsed.output
        if item.type == "message"
        for text in item.content
        if text.type == "output_text"
    ):
        return "no output text"
    return None


def _messages_mapping_has_text(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    return any(isinstance(value.get(key), str) and bool(str(value[key]).strip()) for key in ("text", "thinking"))


async def _completed_messages_stream(result: AsyncIterator[object]) -> str | None:
    has_text = False  # rebind-ok: bounded streaming validation state
    terminal: str | None = None
    async for chunk in result:
        for payload in _iter_anthropic_stream_events(chunk):
            if payload.get("error") is not None or payload.get("type") == "error":
                return "stream error"
            event_type: Final = payload.get("type")
            if event_type == "content_block_delta":
                has_text = has_text or _messages_mapping_has_text(payload.get("delta"))
            elif event_type == "content_block_start":
                has_text = has_text or _messages_mapping_has_text(payload.get("content_block"))
            elif event_type == "message_delta":
                delta: Final = payload.get("delta")
                stop_reason: Final = delta.get("stop_reason") if isinstance(delta, Mapping) else None
                if stop_reason is not None and stop_reason not in _ANTHROPIC_TERMINAL_STOP_REASONS:
                    return f"stop_reason={stop_reason}"
            elif event_type == "message_stop":
                terminal = "message_stop"
    if terminal is None:
        return "stream ended without a terminal event"
    return None if has_text else "stream ended without text"


async def _completed(result: object, request: AccountPoolModelTestRequest) -> str | None:
    """完整响应返回 None，否则返回可安全展示的失败原因。"""
    if not request.stream:
        return _incomplete_reason(result, request.mode)
    if not isinstance(result, AsyncIterator):
        return "response is not streamable"
    has_text = False  # rebind-ok: bounded streaming validation state
    terminal: str | None = None
    try:
        if request.mode == "messages":
            return await _completed_messages_stream(result)
        async for chunk in result:
            event: Final = _Event.model_validate(chunk, from_attributes=True)
            if event.error is not None:
                return "stream error"
            if event.type in ("error", "response.failed", "response.incomplete"):
                return event.type
            if request.mode == "responses":
                if event.type == "response.completed" and event.response is not None:
                    reason: Final = _incomplete_reason(event.response, request.mode)
                    if reason is not None:
                        return reason
                    terminal = "completed"
                continue
            has_text = has_text or any(choice.delta is not None and bool(choice.delta.text) for choice in event.choices)
            for choice in event.choices:
                if choice.finish_reason in _TERMINAL_FINISH_REASONS:
                    terminal = choice.finish_reason
                elif choice.finish_reason is not None:
                    return f"finish_reason={choice.finish_reason}"
        if terminal is None:
            return "stream ended without a terminal event"
        return None if request.mode == "responses" or has_text else "stream ended without text"
    finally:
        await aclose_if_supported(result)
        if isinstance(result, BaseResponsesAPIStreamingIterator):
            await result.response.aclose()


async def _resolve_test_deployment(
    router_provider: Callable[[], ModelTestRouter | None],
    synchronize: Callable[[], Awaitable[None]],
    model: str,
    card_id: UUID,
    *,
    sync_before_lookup: bool,
) -> tuple[ModelTestRouter, _Deployment]:
    lookups: Final = (True,) if sync_before_lookup else (False, True)
    for synchronize_first in lookups:
        if synchronize_first:
            await synchronize()
        llm_router: Final = router_provider()
        if llm_router is None:
            raise HTTPException(503, "Model routing is not ready")
        deployments: Final = (
            _Deployment.model_validate(item) for item in (llm_router.get_model_list(model_name=model) or ())
        )
        selected: Final = next(
            (
                item for item in deployments
                if item.model_name == model and item.model_info.account_pool_environment_id == str(card_id)
            ),
            None,
        )
        if selected is not None:
            return llm_router, selected
    raise HTTPException(409, "This account's model is not synchronized with the router")


def create_model_test_router(
    request_manager: ManagementRequest,
    require_admin: Callable[[UserAPIKeyAuth], None],
    router_provider: Callable[[], ModelTestRouter | None] = configured_router,
    choose_greeting: Callable[[tuple[str, ...]], str] = random.choice,
    synchronize: Callable[[], Awaitable[None]] = synchronize_router,
) -> APIRouter:
    router: Final = APIRouter()

    @router.post("/environments/{card_id}/test")
    async def test_model(
        card_id: UUID,
        request: AccountPoolModelTestRequest,
        user: Annotated[UserAPIKeyAuth, Depends(user_api_key_auth)],
    ) -> AccountPoolModelTestResult:
        require_admin(user)
        started: Final = time.perf_counter()
        response: Final = await request_manager("GET", f"/api/environments/{card_id}", None)
        if response.is_error:
            raise HTTPException(response.status_code, "Account is unavailable")
        try:
            card: Final = _Card.model_validate_json(response.content)
        except ValueError:
            raise HTTPException(502, "Account configuration is unavailable") from None
        if not card.enabled or request.model not in card.enabled_models:
            raise HTTPException(400, "Select an enabled model on this account")
        fallback: Final = card.access_token_fallback
        verify_access: Final = fallback.enabled and fallback.failure_source == "refresh" and (
            not fallback.active or request.model not in fallback.verified_models
            or fallback.expires_at is None or fallback.expires_at <= datetime.now(timezone.utc)
        )
        if verify_access:
            verification_response: Final = await request_manager(
                "POST", f"/api/environments/{card_id}/access-token-fallback/verify",
                json.dumps({"model": request.model, "confirmed": True}).encode(),
            )
            if verification_response.is_error:
                raise HTTPException(409, "Access-token verification is unavailable; inspect the account's credentials")
            try:
                verification: Final = _AccessVerification.model_validate_json(verification_response.content)
            except ValueError:
                raise HTTPException(502, "Access-token verification returned an invalid result") from None
            if not verification.passed or not verification.restored:
                raise HTTPException(409, "Access-token verification did not restore this model; inspect the credentials")
        llm_router, selected = await _resolve_test_deployment(
            router_provider, synchronize, request.model, card_id, sync_before_lookup=verify_access
        )
        settings_response: Final = await request_manager("GET", "/api/settings", None)
        if settings_response.is_error:
            raise HTTPException(502, "Model test settings are unavailable")
        try:
            settings: Final = _Settings.model_validate_json(settings_response.content).values
        except ValueError:
            raise HTTPException(502, "Model test settings are unavailable") from None
        greeting: Final = choose_greeting(settings.model_test_greetings or ("Hello. Reply briefly with Hello.",))
        identity: Final = PoolIdentity(
            key_hash=user.api_key or "master", request_id=uuid4(), card_id=card_id, model_test=True,
            protocol=request.mode,
            retry_deadline=time.time() + 30,
            router_settings=UpdateRouterConfig(
                num_retries=0, timeout=30, retry_after=0, model_group_retry_policy={},
                retry_policy=RetryPolicy(RateLimitErrorRetries=0, TimeoutErrorRetries=0, InternalServerErrorRetries=0),
            ),
        )
        reset: Final = pool_identity.set(identity)
        parameters: Final = {
            "model": selected.model_info.id, "stream": request.stream,
            "num_retries": 0, "max_retries": 0, "disable_fallbacks": True, "timeout": 30,
            "caching": False, "cache": {"no-cache": True, "no-store": True},
            ("metadata" if request.mode == "chat" else "litellm_metadata"): {
                "user_api_key": user.api_key, "account_pool_model_test": True,
            },
        }
        chat_messages: Final = [{"role": "user", "content": greeting}]
        try:
            async with asyncio.timeout(30):
                result: Final = (
                    await llm_router.acompletion(
                        **parameters, messages=chat_messages,
                        max_completion_tokens=_TEST_MAX_TOKENS,
                    )
                    if request.mode == "chat"
                    else await llm_router.aanthropic_messages(
                        **parameters, messages=chat_messages,
                        max_tokens=_TEST_MAX_TOKENS,
                    )
                    if request.mode == "messages"
                    else await llm_router.aresponses(
                        **parameters, input=greeting, max_output_tokens=_TEST_MAX_TOKENS, store=False,
                    )
                )
                reason: Final = await _completed(result, request)
            return AccountPoolModelTestResult(
                **request.model_dump(), card_id=card_id, success=reason is None,
                elapsed_ms=round((time.perf_counter() - started) * 1000),
                message="Model returned a complete response"
                if reason is None
                else f"Model did not return a complete text response: {reason}",
                error_code=None if reason is None else "incomplete_response",
            )
        except Exception as error:
            timeout: Final = isinstance(error, (TimeoutError, httpx.TimeoutException)) or getattr(error, "status_code", None) == 408
            status: Final = getattr(error, "status_code", None)
            return AccountPoolModelTestResult(
                **request.model_dump(), card_id=card_id, success=False,
                elapsed_ms=round((time.perf_counter() - started) * 1000),
                message=_failure_message(error, timeout),
                error_code="timeout" if timeout else f"http_{status}" if isinstance(status, int) else "connection_test_failed",
            )
        finally:
            pool_identity.reset(reset)

    return router
