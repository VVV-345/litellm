"""本模块在网关采集有界对话与用量，独立保存完整正文并生成日常日志字段。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from functools import lru_cache, reduce
from types import MappingProxyType
from typing import Final, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import JsonValue, TypeAdapter
from starlette.datastructures import Headers

from litellm._logging import redact_secrets, verbose_proxy_logger
from litellm.proxy.management_endpoints.account_pool_accounting import (
    PriceSnapshot,
    estimate_cost,
    price_snapshot,
    sync_spend,
)
from litellm.proxy.management_endpoints.account_pool_full_logs import FullLogRecord, full_log_store
from litellm.proxy.management_endpoints.account_pool_gateway_contracts import FinishRequest, Lease, Resolution
from litellm.proxy.management_endpoints.account_pool_routing import Route
from litellm.proxy.management_endpoints.account_pool_session import session_identifier
from litellm.proxy.management_endpoints.account_pool_stream import cache_usage_tokens, usage_tokens
from litellm.types.llms.openai import REASONING_EFFORT

_VALUE: Final[TypeAdapter[JsonValue]] = TypeAdapter(JsonValue)
_JSON: Final = TypeAdapter(dict[str, JsonValue])
_REASONING_EFFORT: Final = TypeAdapter(REASONING_EFFORT)
_SECRET_FIELDS: Final = frozenset(
    (
        "authorization",
        "cookie",
        "set-cookie",
        "api_key",
        "api-key",
        "x-api-key",
        "x-goog-api-key",
        "access_token",
        "refresh_token",
        "id_token",
        "client_secret",
        "password",
        "secret",
        "proxy-authorization",
        "encrypted_content",
        "signature",
        "thought_signature",
        "thoughtsignature",
    )
)


@lru_cache(maxsize=64)
def _redaction_pattern(extra_fields: tuple[str, ...]) -> re.Pattern[str]:
    sensitive_names: Final = "|".join(re.escape(name) for name in sorted(_SECRET_FIELDS | frozenset(extra_fields)))
    return re.compile(
        rf'(?i)(["\']?(?:{sensitive_names})["\']?\s*[:=]\s*["\']?)'
        rf'(?:(?:Bearer|Basic|Token)\s+)?[^"\'\s,}}]+'
    )


_COOKIE_LINE_RE: Final = re.compile(r'(?i)(["\']?(?:set-)?cookie["\']?\s*[:=]\s*["\']?)[^\r\n"\'}]+')
_TOKEN_PREFIX_RE: Final = re.compile(r"\b(?:cpk_|sk-)[A-Za-z0-9_-]{12,}\b")


def conversation_id(headers: Headers, key_id: str, payload: Mapping[str, object] | None = None) -> str | None:
    session: Final = session_identifier(headers, payload or {})
    if not session or len(session) > 512:
        return None
    return "pool-" + hashlib.sha256(f"{key_id}:{session}".encode()).hexdigest()


def clean_content(value: JsonValue, secrets: tuple[str, ...], extra_fields: tuple[str, ...] = ()) -> JsonValue:
    if isinstance(value, dict):
        return {
            name: "[REDACTED]"
            if name.lower() in _SECRET_FIELDS or name.casefold() in extra_fields
            else clean_content(item, secrets, extra_fields)
            for name, item in value.items()
        }
    if isinstance(value, list):
        return [clean_content(item, secrets, extra_fields) for item in value]
    if not isinstance(value, str):
        return value
    scrubbed: Final = redact_secrets(reduce(lambda text, secret: text.replace(secret, "[REDACTED]"), secrets, value))
    if scrubbed.startswith("data:") and ";base64," in scrubbed[:200]:
        return "[附件内联数据未保存]"
    if scrubbed.startswith(("https://", "http://")):
        try:
            url: Final = urlsplit(scrubbed)
        except ValueError:
            return "[无效链接]"
        return urlunsplit((url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, "", ""))
    key_scrubbed: Final = _COOKIE_LINE_RE.sub(r"\1[REDACTED]", _TOKEN_PREFIX_RE.sub("[REDACTED]", scrubbed))
    return _redaction_pattern(extra_fields).sub(r"\1[REDACTED]", key_scrubbed)


def session_title(payload: JsonValue) -> str | None:
    if not isinstance(payload, dict):
        return None
    metadata: Final = payload.get("metadata")
    title: Final = next(
        (
            value
            for source in (metadata, payload)
            if isinstance(source, dict)
            for name in ("session_title", "conversation_title")
            if isinstance(value := source.get(name), str) and value.strip()
        ),
        None,
    )
    inputs: Final = payload.get("messages", payload.get("input"))
    content: Final = (
        inputs
        if isinstance(inputs, str)
        else next(
            (
                message.get("content")
                for message in inputs
                if isinstance(message, dict) and message.get("role") == "user"
            ),
            None,
        )
        if isinstance(inputs, list)
        else None
    )
    text: Final = title or (
        content
        if isinstance(content, str)
        else " ".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") in ("text", "input_text")
            and isinstance(block.get("text"), str)
        )
        if isinstance(content, list)
        else ""
    )
    return " ".join(text.split())[:120] or None


def _requested_reasoning(payload: Mapping[str, JsonValue]) -> tuple[REASONING_EFFORT | None, int | None]:
    reasoning: Final = payload.get("reasoning")
    output_config: Final = payload.get("output_config")
    thinking: Final = payload.get("thinking")
    raw_effort: Final = payload.get("reasoning_effort")
    candidates: Final = (
        reasoning.get("effort") if isinstance(reasoning, dict) else None,
        output_config.get("effort") if isinstance(output_config, dict) else None,
        raw_effort.get("effort") if isinstance(raw_effort, Mapping) else raw_effort,
    )
    budget: Final = thinking.get("budget_tokens") if isinstance(thinking, dict) else None
    tokens: Final = budget if type(budget) is int and 0 < budget <= 2_147_483_647 else None
    for value in candidates:
        if isinstance(value, str):
            try:
                return _REASONING_EFFORT.validate_python(value), tokens
            except ValueError:
                continue
    return None, tokens


class RequestLog:
    def __init__(
        self,
        lease: Lease,
        route: Route,
        resolution: Resolution,
        headers: Headers,
        payload: dict[str, JsonValue],
        key: str,
        transport: Literal["http", "sse", "websocket"],
        standard_accounting: bool = False,
        connection_id: str | None = None,
    ) -> None:
        self.lease: Final = lease
        self.key: Final = key
        self.transport: Final = transport
        self.standard_accounting: Final = standard_accounting
        self.enabled: Final = resolution.full_logging_enabled
        self.skip_failed: Final = resolution.full_log_skip_failed
        self.keep_success: Final = resolution.full_log_success_enabled
        self.sample_percent: Final = resolution.full_log_sample_percent
        self.max_content: Final = resolution.full_log_max_body_kb * 1024
        self.redact_fields: Final = tuple(field.casefold() for field in resolution.log_redact_fields)
        self.session_id: Final = conversation_id(headers, str(lease.key_id), payload) or connection_id
        self.proxy_endpoint: Final = route.account.proxy_endpoint
        self.requested_model: Final = str(payload.get("model", lease.model))
        self.reasoning: Final = _requested_reasoning(payload)
        self.secrets: Final = tuple(
            value
            for value in (
                key,
                route.account.api_key,
                *(item.api_key for item in route.account.credentials),
                *(value for name, value in route.account.headers if name.lower() in _SECRET_FIELDS),
            )
            if value
        )
        try:
            requested_price: Final = price_snapshot(str(lease.account_id), self.requested_model)
            self.price = (
                requested_price
                if requested_price.source != "unknown"
                else price_snapshot(str(lease.account_id), lease.model)
            )
        except Exception:  # noqa: BLE001  # 计价组件故障不能阻止转发已取得租约的请求。
            self.price = PriceSnapshot(model=lease.model, model_id="")
        self.truncated = self.enabled and len(_VALUE.dump_json(payload)) > self.max_content
        self.request: Final = self._bounded_request(payload) if self.enabled else None
        self.response = io.BytesIO() if self.enabled else None
        self.client_frames = io.BytesIO() if self.enabled and transport == "websocket" else None
        self.usage: dict[str, JsonValue] | None = None
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.cache_read: int | None = None
        self.cache_creation: int | None = None
        self.responses: frozenset[str] = frozenset()
        self.failure = False
        self.finished = False
        requested_tier: Final = payload.get("service_tier")
        self.service_tier: str | None = requested_tier if isinstance(requested_tier, str) else None
        self.websocket_cost = 0.0
        self.websocket_cost_known = True
        self.websocket_pending = False

    def _bounded_request(self, payload: JsonValue) -> JsonValue:
        if self.truncated:
            return {"truncated": True, "message": "请求正文超过采集上限，未保存正文"}
        return clean_content(payload, self.secrets, self.redact_fields)

    def capture(self, data: bytes, *, incoming: bool = False) -> None:
        buffer: Final = self.client_frames if incoming else self.response
        if buffer is None:
            return
        room: Final = max(0, self.max_content - buffer.tell())
        if len(data) > room:
            self.truncated = True
        buffer.write(data[:room])

    def observe(self, event: dict[str, JsonValue]) -> None:
        response: Final = event.get("response")
        message: Final = event.get("message")
        source: Final = response if isinstance(response, dict) else message if isinstance(message, dict) else event
        usage: Final = source.get("usage")
        tier: Final = source.get("service_tier")
        if isinstance(tier, str):
            self.service_tier = tier
        if event.get("type") in ("error", "response.failed", "response.incomplete") or event.get("error"):
            self.failure = True
        if event.get("type") in ("response.completed", "response.done", "message_stop"):
            self.finished = True
        if self.transport == "websocket":
            if event.get("type") not in (
                "response.done",
                "response.completed",
                "response.failed",
                "response.incomplete",
            ):
                return
            self.websocket_pending = False
            identifier: Final = source.get("id")
            if not isinstance(identifier, str) or identifier in self.responses:
                return
            self.responses = self.responses | frozenset((identifier,))
            if not isinstance(usage, dict):
                self.websocket_cost_known = False
                return
        if not isinstance(usage, dict):
            return
        self.usage = {**(self.usage or {}), **usage}
        inputs, outputs = usage_tokens({"usage": usage})
        read, created = cache_usage_tokens({"usage": usage})
        if self.transport == "websocket":
            priced: Final = estimate_cost(
                FinishRequest(
                    lease_id=self.lease.lease_id,
                    endpoint="/v1/responses",
                    http_status=200,
                    message="done",
                    input_tokens=inputs,
                    output_tokens=outputs,
                    cache_read_input_tokens=read,
                    cache_creation_input_tokens=created,
                ),
                self.price,
                usage,
                tier if isinstance(tier, str) else None,
            )
            self.websocket_cost += priced.cost_usd or 0.0
            self.websocket_cost_known = self.websocket_cost_known and priced.cost_usd is not None
        self.input_tokens = self._counter(self.input_tokens, inputs)
        self.output_tokens = self._counter(self.output_tokens, outputs)
        self.cache_read = self._counter(self.cache_read, read)
        self.cache_creation = self._counter(self.cache_creation, created)

    def _counter(self, previous: int | None, value: int | None) -> int | None:
        if value is None:
            return previous
        return (previous or 0) + value if self.transport == "websocket" else value

    def observe_frame(self, frame: bytes) -> None:
        payload: Final = b"\n".join(line[5:].lstrip(b" ") for line in frame.splitlines() if line.startswith(b"data:"))
        if payload == b"[DONE]":
            self.finished = True
            return
        if payload:
            self.observe(_JSON.validate_json(payload))

    def observe_websocket(self, data: str | bytes, *, incoming: bool = False) -> None:
        raw: Final = data.encode() if isinstance(data, str) else data
        self.capture(raw + b"\n", incoming=incoming)
        try:
            if incoming:
                if _JSON.validate_json(raw).get("type") == "response.create":
                    self.websocket_pending = True
            else:
                self.observe(_JSON.validate_json(raw))
        except ValueError:
            return

    def _body(self, buffer: io.BytesIO | None) -> JsonValue:
        if buffer is None:
            return None
        raw: Final = buffer.getvalue().decode("utf-8", errors="replace")
        try:
            return clean_content(_VALUE.validate_json(raw), self.secrets, self.redact_fields)
        except ValueError:
            events: Final = tuple(
                line[5:].strip() if line.startswith("data:") else line.strip()
                for line in raw.splitlines()
                if (line.startswith("data:") or self.transport == "websocket") and line.strip() != "data: [DONE]"
            )
            return (
                [self._clean_event(event) for event in events if event]
                if events
                else clean_content(raw, self.secrets, self.redact_fields)
            )

    def _clean_event(self, raw: str) -> JsonValue:
        try:
            return clean_content(_VALUE.validate_json(raw), self.secrets, self.redact_fields)
        except ValueError:
            return clean_content(raw, self.secrets, self.redact_fields)

    def prepare(self, result: FinishRequest) -> FinishRequest:
        enriched: Final = result.model_copy(
            update={
                "cost_usd": result.cost_usd,
                "spend_sync_state": "standard" if self.standard_accounting else result.spend_sync_state,
                "session_id": self.session_id,
                "proxy_endpoint": self.proxy_endpoint,
                "reasoning_effort": self.reasoning[0],
                "reasoning_budget_tokens": self.reasoning[1],
                "input_tokens": self.input_tokens if self.input_tokens is not None else result.input_tokens,
                "output_tokens": self.output_tokens if self.output_tokens is not None else result.output_tokens,
                "cache_read_input_tokens": self.cache_read
                if self.cache_read is not None
                else result.cache_read_input_tokens,
                "cache_creation_input_tokens": self.cache_creation
                if self.cache_creation is not None
                else result.cache_creation_input_tokens,
            }
        )
        upstream_estimate: Final = estimate_cost(enriched, self.price, self.usage, self.service_tier)
        estimate: Final = (
            estimate_cost(enriched.model_copy(update={"cost_usd": None}), self.price, self.usage, self.service_tier)
            if self.standard_accounting
            else upstream_estimate
        )
        estimate_with_fallback: Final = (
            upstream_estimate
            if estimate.cost_usd is None and upstream_estimate.cost_usd is not None
            else estimate
        )
        priced: Final = (
            estimate_with_fallback.model_copy(
                update={
                    "cost_usd": self.websocket_cost
                    if self.websocket_cost_known and self.responses and not self.websocket_pending
                    else None,
                    "cost_source": self.price.source
                    if self.websocket_cost_known and self.responses and not self.websocket_pending
                    else "unknown",
                }
            )
            if self.transport == "websocket"
            else estimate_with_fallback
        )
        return priced

    async def finish(self, result: FinishRequest) -> FinishRequest:
        return await self.persist(self.prepare(result))

    async def persist(self, result: FinishRequest) -> FinishRequest:
        synced: Final = await self._sync(result)
        return await self._save_full(synced) if self._keep_full(synced) else synced

    def persistence_failed(self, result: FinishRequest) -> FinishRequest:
        return result.model_copy(update=MappingProxyType({
            "full_log_state": "failed" if self._keep_full(result) else "disabled",
            "spend_sync_state": "standard" if self.standard_accounting else (
                "failed" if result.spend_sync_state == "pending" else result.spend_sync_state
            ),
        }))

    def _keep_full(self, result: FinishRequest) -> bool:
        return self.enabled and (
            not self.skip_failed
            if self.incomplete(result)
            else self.keep_success
            and int(hashlib.sha256((self.session_id or str(self.lease.request_id)).encode()).hexdigest()[:8], 16) % 100
            < self.sample_percent
        )

    def incomplete(self, result: FinishRequest) -> bool:
        return (
            result.http_status >= 400
            or self.failure
            or self.websocket_pending
            or (self.transport != "http" and not self.finished)
        )

    async def _sync(self, result: FinishRequest, retries: int = 2) -> FinishRequest:
        if self.standard_accounting:
            return result.model_copy(update={"spend_sync_state": "standard"})
        try:
            state: Final = await asyncio.wait_for(
                sync_spend(self.lease, result, self.requested_model, self.key), timeout=10
            )
            return FinishRequest.model_validate({**result.model_dump(), "spend_sync_state": state})
        except Exception:  # noqa: BLE001  # 隔离数据库驱动故障，仍须保存日常摘要并释放租约。
            if retries:
                await asyncio.sleep(0.2)
                return await self._sync(result, retries - 1)
            verbose_proxy_logger.warning("Account pool Usage sync failed: event=%s", self.lease.lease_id)
            return result.model_copy(update={"spend_sync_state": "failed"})

    def _build_and_append_full(self, saved: FinishRequest) -> None:
        record: Final = FullLogRecord(
            event_id=self.lease.lease_id,
            request_id=self.lease.request_id,
            card_id=self.lease.card_id,
            account_id=self.lease.account_id,
            key_id=self.lease.key_id,
            session_id=self.session_id,
            session_title=session_title(self.request),
            started_at=self.lease.started_at,
            finished_at=datetime.now(timezone.utc),
            model=self.lease.model,
            requested_model=self.requested_model,
            attempt=self.lease.attempt,
            result=saved,
            transport=self.transport,
            incomplete=self.incomplete(saved),
            truncated=self.truncated,
            skip_failed=self.skip_failed,
            request=self._body(self.client_frames) if self.client_frames else self.request,
            response=self._body(self.response),
        )
        full_log_store().append(record)

    async def _save_full(self, result: FinishRequest) -> FinishRequest:
        saved: Final = result.model_copy(
            update=MappingProxyType({"full_log_state": "truncated" if self.truncated else "stored"})
        )
        try:
            await asyncio.to_thread(self._build_and_append_full, saved)
        except Exception:  # noqa: BLE001  # 正文持久化故障不能改变已经发送的上游结果。
            verbose_proxy_logger.warning("Account pool full log persistence failed: event=%s", self.lease.lease_id)
            return result.model_copy(update={"full_log_state": "failed"})
        return saved
