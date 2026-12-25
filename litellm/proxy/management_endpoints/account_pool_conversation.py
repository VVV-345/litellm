"""Responses 可见历史的短期加密缓存与安全迁移，不保存上游签名。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, TypeVar, cast

import httpx
from nacl.exceptions import CryptoError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError

from litellm._logging import verbose_proxy_logger
from litellm.caching.dual_cache import DualCache
from litellm.caching.in_memory_cache import InMemoryCache
from litellm.exceptions import MidStreamFallbackError, RateLimitError, ServiceUnavailableError
from litellm.litellm_core_utils.signature_recovery import (
    CODEX_CLIENT_ITEMS,
    classify_history_item_diagnostic,
    degrade_history_item,
    image_history_message,
    merge_visible_history,
    portable_history_item,
    signature_recovery_reason,
    visible_agent_message,
    visible_reasoning,
    web_search_tool,
)
from litellm.proxy._types import ProxyException
from litellm.proxy.common_utils.encrypt_decrypt_utils import decrypt_value, encrypt_value
from litellm.proxy.management_endpoints.account_pool_failover import (
    exception_failure,
    exception_header,
    exception_previous_response_missing,
)
from litellm.proxy.management_endpoints.account_pool_integration import PoolIdentity, pool_identity
from litellm.proxy.management_endpoints.account_pool_native_routing import (
    RoutingSnapshot,
    cooldown_failed_deployment,
    deplete_failed_deployment,
    deployment_blocked,
    exhausted_snapshot,
    now_utc,
    quota_depleted,
    quota_failover_exclusions,
    snapshot_for,
    unavailable_reason,
    unavailable_snapshot,
)
from litellm.proxy.management_endpoints.account_pool_native_routing import snapshots as quota_snapshots
from litellm.proxy.management_endpoints.account_pool_retry import has_server_reference
from litellm.proxy.management_endpoints.account_pool_session import (
    AccountPoolSessionUnavailableError,
    has_signed_history,
)
from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator
from litellm.responses.utils import ResponsesAPIRequestUtils
from litellm.router_utils.add_retry_fallback_headers import get_hidden_params_dict
from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import (
    EncryptedContentAffinityCheck,
    EncryptedContentOriginUnavailableError,
)
from litellm.types.llms.openai import ResponseCompletedEvent, ResponsesAPIResponse, ResponsesAPIStreamingResponse
from litellm.types.router import RouterRateLimitError, RouterRateLimitErrorBasic

if TYPE_CHECKING:
    from litellm import Router

_JSON: Final = TypeAdapter(dict[str, JsonValue])
_METADATA: Final = TypeAdapter(dict[str, object])
_INPUT: Final = TypeAdapter(list[dict[str, JsonValue]])
_EXCLUSIONS: Final = TypeAdapter(tuple[str, ...])
_DEPLOYMENTS: Final = TypeAdapter(tuple[Mapping[str, object], ...])
_FIELDS: Final = frozenset(("input", "tools", "functions", "background", "conversation", "store", "truncation", "instructions", "extra_body"))
_MAX_BYTES: Final = 1024 * 1024
_TTL: Final = 7 * 24 * 60 * 60
_COMPACTION_TTL: Final = 3600
_MAX_FALLBACKS: Final = 5
_Result = TypeVar("_Result")


def _conversation_max_bytes() -> int:
    raw: Final = os.getenv("ACCOUNT_POOL_CONVERSATION_MAX_BYTES", "").strip()
    if not raw:
        return _MAX_BYTES
    try:
        parsed: Final = int(raw)
    except ValueError:
        return _MAX_BYTES
    return max(64 * 1024, min(8 * 1024 * 1024, parsed))


def _degraded_continuation_enabled() -> bool:
    return os.getenv("ACCOUNT_POOL_DEGRADED_CONTINUATION", "true").strip().lower() not in ("0", "false", "no", "off")


def _degrade_unknown_items_enabled() -> bool:
    return os.getenv("ACCOUNT_POOL_CONVERSATION_DEGRADE_UNKNOWN_ITEMS", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


class ConversationRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    input: tuple[Mapping[str, JsonValue], ...]
    deployment_id: str
    expires_at: float
    context: dict[str, JsonValue] = Field(default_factory=dict)


class _ConversationError(ProxyException):
    def to_dict(self) -> dict[str, object]:
        return {"message": self.message, "type": self.type, "param": self.param, "code": self.openai_code}


class ConversationUnavailableError(_ConversationError):
    def __init__(self, reason: str | None = None, *, quota: bool = False) -> None:
        origin: Final = "原账号额度已耗尽" if quota else "原账号暂不可用"
        history: Final = MappingProxyType({
            "cache_miss": "未找到完整对话历史",
            "missing_parent_history": "未找到完整对话历史",
            "expired_record": "对话历史已过期",
            "cache_error": "暂时无法读取对话历史",
            "invalid_record": "对话历史记录无效",
            "incomplete_history": "对话历史不完整",
            "server_side_reference": "对话包含无法安全恢复的上游引用",
            "compaction_miss": "未找到该压缩块对应的完整历史",
            "item_reference": "无法从本会话历史还原引用的消息",
            "unknown_item": "历史中有无法跨账号还原的输入项",
            "unsupported_tool": "无法确认历史工具调用已经安全完成",
        }).get(reason or "", "无法安全重建完整对话历史")
        super().__init__(  # pyright: ignore[reportUnknownMemberType]  # The existing ProxyException constructor has an untyped optional field.
            message=f"{origin}，{history}；请重新发送完整历史或开启新会话。",
            type="account_pool_error", param="previous_response_id", code=422,
            headers={"x-account-pool-retryable": "false"},  # mutable-ok: ProxyException expects dict[str, str] headers.
            openai_code="account_pool_conversation_unavailable",
        )


class _PreviousResponseNotFound(_ConversationError):
    def __init__(self) -> None:
        super().__init__(  # pyright: ignore[reportUnknownMemberType]  # ProxyException has an untyped optional field.
            message="当前站点无法使用这个 previous_response_id。请去掉旧 ID 并重发完整的可见历史；没有完整历史时请开启新会话。",
            type="invalid_request_error", param="previous_response_id", code=400, openai_code="previous_response_not_found",
        )


# 只在本进程短暂保留归属、条数和带密钥的摘要，不能据此恢复正文，也不写 Redis。
_HISTORY_PROOFS: Final = InMemoryCache(max_size_in_memory=1024, default_ttl=600)


@dataclass(frozen=True, slots=True)
class _HistoryProof:
    size: int
    digest: bytes
    deployment_id: str


def _history_digest(
    key: str, items: tuple[Mapping[str, JsonValue], ...], context: Mapping[str, JsonValue],
) -> bytes:
    # 消息的 type=message 可省略；工具 ID、调用参数和结果必须原样匹配。
    visible: Final = tuple(
        tuple(sorted((k, v) for k, v in item.items() if not (k == "type" and v == "message"))) for item in items
    )
    data: Final = json.dumps(
        (visible, context.get("instructions"), context.get("tools")), sort_keys=True, separators=(",", ":"),
    ).encode()
    return hmac.digest(key.encode(), data, "sha256")


class ConversationStore:
    def __init__(self, cache: DualCache, secret: str) -> None:
        self.cache: Final = cache
        self.secret: Final = secret

    def key(self, identity: PoolIdentity, model: str, response_id: str) -> str:
        material: Final = _JSON.dump_json(
            _JSON.validate_python(MappingProxyType({"key": identity.key_hash, "model": model, "response": response_id}))
        )
        return "account-pool-conversation:v1:" + hmac.new(self.secret.encode(), material, hashlib.sha256).hexdigest()

    def verified_input(
        self, identity: PoolIdentity, model: str, previous: str, request: Mapping[str, JsonValue],
    ) -> tuple[str, tuple[Mapping[str, JsonValue], ...]] | None:
        raw: Final = request.get("input")
        if not isinstance(raw, list):
            return None
        key: Final = self.key(identity, model, previous)
        proof: Final = _HISTORY_PROOFS.get_cache(key)  # pyright: ignore[reportUnknownMemberType]  # Narrow below.
        if not isinstance(proof, _HistoryProof):
            return None
        expanded: Final = compaction_history.expand(identity.key_hash, raw)
        current: Final = visible_input(expanded if expanded is not None else raw, allow_web_search=True)
        if not current or len(current) <= proof.size:
            return None
        digest: Final = _history_digest(key, current[:proof.size], request)
        return (proof.deployment_id, current) if hmac.compare_digest(proof.digest, digest) else None

    async def load_with_status(
        self, identity: PoolIdentity, model: str, response_id: str
    ) -> tuple[ConversationRecord | None, str | None]:
        max_bytes: Final = _conversation_max_bytes()
        try:
            cached: Final = cast(  # cast-ok: Validate untyped cache data below.
                object,
                await self.cache.async_get_cache(  # pyright: ignore[reportUnknownMemberType]  # Untyped DualCache key.
                    self.key(identity, model, response_id), raise_on_error=True
                ),
            )
        except Exception:
            verbose_proxy_logger.warning("Account pool conversation cache unavailable; recovery disabled")
            return None, "cache_error"
        if cached is None:
            return None, "cache_miss"
        if not isinstance(cached, str) or len(cached) > max_bytes * 2:
            return None, "invalid_record"
        try:
            record: Final = ConversationRecord.model_validate_json(
                decrypt_value(base64.b64decode(cached, validate=True), self.secret)
            )
        except (ValueError, CryptoError):
            verbose_proxy_logger.warning("Account pool conversation cache record invalid; recovery disabled")
            return None, "invalid_record"
        if record.expires_at <= time.time():
            return None, "expired_record"
        return record, None

    async def load(self, identity: PoolIdentity, model: str, response_id: str) -> ConversationRecord | None:
        record, _ = await self.load_with_status(identity, model, response_id)
        return record

    async def save(self, identity: PoolIdentity, model: str, response_id: str, record: ConversationRecord) -> bool:
        serialized: Final = record.model_dump_json()

        if len(serialized.encode()) > _conversation_max_bytes():
            verbose_proxy_logger.warning("Account pool conversation not retained; reason=history_too_large")
            return False
        try:
            encrypted: Final = base64.b64encode(encrypt_value(serialized, self.secret)).decode()
            key: Final = self.key(identity, model, response_id)
            memory: Final = self.cache.in_memory_cache
            if self.cache.redis_cache is None and not memory.check_value_size(encrypted):
                verbose_proxy_logger.warning("Account pool conversation not retained; reason=encrypted_history_too_large")
                return False
            await self.cache.async_set_cache(key, encrypted, ttl=_TTL)  # pyright: ignore[reportUnknownMemberType]  # Untyped DualCache key.
            # 缓存写入可能静默失败；共享缓存存在时不能只用本机副本确认迁移成功。
            backend: Final = self.cache.redis_cache or self.cache
            if await backend.async_get_cache(key, raise_on_error=True) != encrypted:  # pyright: ignore[reportUnknownMemberType]  # Untyped cache API.
                verbose_proxy_logger.warning("Account pool conversation not retained; reason=write_unconfirmed")
                return False
        except Exception:
            verbose_proxy_logger.warning("Account pool conversation cache write failed; response not retained")
            return False
        return True

    async def remove(self, identity: PoolIdentity, model: str, response_id: str) -> None:
        key: Final = self.key(identity, model, response_id)
        _HISTORY_PROOFS.delete_cache(key)  # pyright: ignore[reportUnknownMemberType]  # Drop matching local proof on forward record removal.
        try:
            await self.cache.async_delete_cache(key)  # pyright: ignore[reportUnknownMemberType]  # Existing cache accepts typed string keys.
        except Exception:  # noqa: BLE001  # Best-effort cleanup; stale cache entry still expires by TTL.
            verbose_proxy_logger.warning("Account pool conversation cache delete failed")

    async def migrate(
        self,
        identity: PoolIdentity,
        model: str,
        *,
        previous_response_id: str,
        previous_deployment_id: str,
        response_id: str,
        record: ConversationRecord,
    ) -> bool:
        saved: Final = await self.save(identity, model, response_id, record)
        if saved and previous_response_id != response_id and previous_deployment_id != record.deployment_id:
            await self.remove(identity, model, previous_response_id)
        return saved


class CompactionHistoryCache:
    """短期缓存本网关经手的 /v1/responses/compact 可见历史，跨卡时可无损展开本网关生成的压缩块。"""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        max_entries: int = 256,
        ttl_seconds: float = _COMPACTION_TTL,
    ) -> None:
        self.clock: Final = clock
        self.max_entries: Final = max_entries
        self.ttl_seconds: Final = ttl_seconds
        self.entries: Mapping[str, tuple[tuple[Mapping[str, JsonValue], ...], float]] = MappingProxyType({})

    @staticmethod
    def _entry_key(scope: str, encrypted_content: str) -> str:
        # 网关收到的是原始密文，客户端回传时可能附带 LiteLLM 的部署路由标记。
        unwrap: Final = ResponsesAPIRequestUtils._unwrap_encrypted_content_with_model_id  # pyright: ignore[reportPrivateUsage]  # 复用原生路由标记解码。
        ciphertext: Final = unwrap(encrypted_content)[1]
        digest: Final = hashlib.sha256(ciphertext.encode()).hexdigest()
        return hashlib.sha256(f"{scope}:{digest}".encode()).hexdigest()

    def remember(
        self,
        scope: str,
        encrypted_content: str,
        items: tuple[Mapping[str, JsonValue], ...],
    ) -> None:
        if not scope or not encrypted_content or not items:
            return
        serialized: Final = _INPUT.dump_json([dict(item) for item in items])
        if len(serialized) > _conversation_max_bytes():
            return
        now: Final = self.clock()
        active: Final = {
            key: entry for key, entry in self.entries.items() if entry[1] > now
        }  # mutable-ok: bounded snapshot rebuilt into MappingProxyType
        active[self._entry_key(scope, encrypted_content)] = (items, now + self.ttl_seconds)
        trimmed: Final = tuple(active.items())[-self.max_entries :]
        self.entries = MappingProxyType(dict(trimmed))

    def expand(self, scope: str, raw_input: object) -> list[dict[str, JsonValue]] | None:
        if not scope or not isinstance(raw_input, list):
            return None
        try:
            items: Final = _INPUT.validate_python(raw_input)
        except ValidationError:
            return None
        if not any(item.get("type") in ("compaction", "context_compaction") for item in items):
            return None
        now: Final = self.clock()
        expanded: Final[list[dict[str, JsonValue]]] = []
        for item in items:
            if item.get("type") in ("compaction", "context_compaction"):
                ciphertext = item.get("encrypted_content")
                if not isinstance(ciphertext, str) or not ciphertext:
                    return None
                cached = self.entries.get(self._entry_key(scope, ciphertext))
                if cached is None or cached[1] <= now:
                    return None
                expanded.extend(dict(entry) for entry in cached[0])
            else:
                expanded.append(item)
        return expanded


compaction_history: Final = CompactionHistoryCache()


def _visible_item(item: Mapping[str, JsonValue]) -> Mapping[str, JsonValue] | None:
    if item.get("type") == "web_search_call":
        return item
    if item.get("type") == "agent_message":
        return visible_agent_message(item)
    kind: Final = item.get("type")
    keep_status: Final = isinstance(kind, str) and kind in CODEX_CLIENT_ITEMS
    return readable_reasoning(item) if item.get("type") == "reasoning" else MappingProxyType({
        key: content for key, content in item.items()
        if key not in ("encrypted_content", "signature", "thought_signature", "thoughtSignature", "thinking_blocks")
        and (key != "status" or keep_status)
        and content is not None
    })


def parent_delta(
    parent: tuple[Mapping[str, JsonValue], ...], items: tuple[Mapping[str, JsonValue], ...],
) -> tuple[Mapping[str, JsonValue], ...]:
    # 只合并恰好引用已验证父轮末尾的前缀；未知、错序和夹在新输入里的引用仍须拒绝。
    if not parent or not items or items[0].get("type") != "item_reference":
        return items
    count: Final = next((i for i, item in enumerate(items) if item.get("type") != "item_reference"), len(items))
    ids: Final = tuple(item.get("id") for item in items[:count])
    if (
        count >= len(items) or count > len(parent)
        or not all(isinstance(value, str) and value for value in ids)
        or len(frozenset(ids)) != count or ids != tuple(item.get("id") for item in parent[-count:])
        or any(len(item) != 2 for item in items[:count])
    ):
        return items
    return items[count:]


def visible_input(
    value: object,
    *,
    lenient: bool = False,
    allow_web_search: bool = False,
    degrade_unknown: bool = False,
) -> tuple[Mapping[str, JsonValue], ...] | None:
    return _parse_input(value, allow_web_search=allow_web_search, degrade_unknown=degrade_unknown)[0]


def _parse_input(
    value: object,
    *,
    allow_web_search: bool,
    parent: tuple[Mapping[str, JsonValue], ...] = (),
    degrade_unknown: bool = False,
) -> tuple[tuple[Mapping[str, JsonValue], ...] | None, tuple[int, str, str, str] | None]:
    if isinstance(value, str):
        return ((MappingProxyType({"role": "user", "content": value}),) if value else None), None
    try:
        items: Final = _INPUT.validate_python(value)
    except ValidationError:
        return None, (-1, "unknown_item", "other", "invalid_item_shape")
    delta: Final = parent_delta(parent, tuple(items)) if parent else items
    normalized: Final = tuple(
        image_history_message(item) if item.get("type") == "image_generation_call" else item for item in delta
    )
    search: Final = allow_web_search and any(item.get("type") == "web_search_call" for item in items)
    kept: Final[list[Mapping[str, JsonValue]]] = []  # mutable-ok: local accumulator converted to tuple before returning.
    degraded_types: Final[list[str]] = []  # mutable-ok: local accumulator used only for diagnostic log summary.
    start: Final = len(items) - len(delta)
    for offset, item in enumerate(normalized):
        index: Final = start + offset
        raw_item: Final = items[index]
        if item is None or not portable_item(item, allow_web_search=search):
            # 只记录位置和固定白名单分类，不回显客户端自定义 type、ID、正文或密文。
            kind: Final = raw_item.get("type")
            safe_type, sub_reason = classify_history_item_diagnostic(raw_item, allow_web_search=search)
            if degrade_unknown:
                degraded, _ = degrade_history_item(raw_item, allow_web_search=search)
                if degraded is not None and portable_item(degraded, allow_web_search=search):
                    kept_degraded: Final = _visible_item(degraded)
                    if kept_degraded is not None:
                        kept.append(kept_degraded)
                        degraded_types.append(safe_type)
                        continue
            if kind in ("compaction", "context_compaction"):
                return None, (index, "compaction_miss", safe_type, sub_reason)
            if kind == "item_reference":
                return None, (index, "item_reference", safe_type, sub_reason)
            if isinstance(kind, str) and kind in CODEX_CLIENT_ITEMS:
                return None, (index, "unsupported_tool", safe_type, sub_reason)
            return None, (index, "unknown_item", safe_type, sub_reason)
        visible: Final = _visible_item(item)
        if visible is not None:
            kept.append(visible)
    if degraded_types:
        verbose_proxy_logger.info(
            "Account pool conversation degraded unsupported items; count=%s item_types=%s",
            len(degraded_types),
            ",".join(sorted(frozenset(degraded_types))),
        )
    return tuple(kept), None


def readable_reasoning(item: Mapping[str, JsonValue]) -> Mapping[str, JsonValue] | None:
    return visible_reasoning(item)


def compatible_reasoning_input(router: Router, payload: Mapping[str, object], selected: str) -> list[dict[str, JsonValue]] | None:
    raw_input: Final = payload.get("input")
    if not isinstance(raw_input, list) or payload.get("previous_response_id"):
        return None
    try:
        items: Final = _INPUT.validate_python(raw_input)
    except ValidationError:
        return None
    if not any(item.get("type") == "reasoning" and item.get("encrypted_content") for item in items):
        return None
    history: Final = visible_input(items)
    if history is None:
        return None
    portable: Final = _JSON.validate_python({**{key: value for key, value in payload.items() if key in _FIELDS}, "input": _INPUT.validate_python(history)})
    if signature_recovery_reason(portable) is not None:
        return None
    deployment: Final = router.get_deployment(model_id=selected)
    boundary: Final = EncryptedContentAffinityCheck._encryption_boundary_key(deployment.litellm_params) if deployment is not None else None  # pyright: ignore[reportPrivateUsage]  # Share the authoritative encryption-boundary comparison.

    def keep(item: dict[str, JsonValue]) -> Mapping[str, JsonValue] | None:
        if item.get("type") != "reasoning" or not item.get("encrypted_content"):
            return item
        origin: Final = EncryptedContentAffinityCheck._extract_model_id_from_input([item])  # pyright: ignore[reportPrivateUsage]  # Decode both native marker formats.
        source: Final = router.get_deployment(model_id=origin) if origin else None
        same: Final = origin == selected or boundary is not None and source is not None and EncryptedContentAffinityCheck._encryption_boundary_key(source.litellm_params) == boundary  # pyright: ignore[reportPrivateUsage]  # Preserve only matching backend credentials.
        return item if same else readable_reasoning(item)

    return [dict(kept) for item in items if (kept := keep(item)) is not None]


def portable_item(item: Mapping[str, JsonValue], *, allow_web_search: bool = False) -> bool:
    return portable_history_item(item, allow_web_search=allow_web_search)


def retry_exhausted(error: BaseException, depth: int = 0) -> bool:
    headers: Final = getattr(error, "headers", None)
    response: Final = getattr(error, "response", None)
    if (
        isinstance(headers, (Mapping, httpx.Headers))
        and cast(Mapping[str, object], headers).get("x-account-pool-rebuild") == "retry-exhausted"  # cast-ok: Only compare the opaque exception header value after checking the mapping protocol.
        or isinstance(response, httpx.Response)
        and response.headers.get("x-account-pool-rebuild") == "retry-exhausted"
    ):
        return True
    previous: Final = error.__cause__ or error.__context__
    return depth < 5 and previous is not None and retry_exhausted(previous, depth + 1)


def _migration_enabled(
    snapshot: RoutingSnapshot | None, *, quota: bool, preflight_account: bool = False
) -> bool:
    if snapshot is None:
        return True
    if quota:
        return snapshot.quota_switch_project
    return snapshot.fallback_enabled or (preflight_account and snapshot.quota_switch_project)


class Conversation:
    def __init__(
        self,
        identity: PoolIdentity,
        model: str,
        request: Mapping[str, JsonValue],
        history: tuple[Mapping[str, JsonValue], ...] | None,
        origin: str | None,
        store: ConversationStore,
        visible: tuple[Mapping[str, JsonValue], ...] | None,
        complete_history: bool,
        previous_response_id: str | None = None,
        lookup_reason: str | None = None,
        input_failure: tuple[int, str, str, str] | None = None,
    ) -> None:
        self.identity: Final = identity
        self.model: Final = model
        self.request: Final = request
        self.history: Final = history
        self.origin: Final = origin
        self.store: Final = store
        self.visible: Final = visible
        self.complete_history: Final = complete_history
        self.previous_response_id: Final = previous_response_id
        self.lookup_reason: Final = lookup_reason
        self.input_failure: Final = input_failure
        self.relaxed: Final = identity.card_id is None and _degraded_continuation_enabled()

    @classmethod
    def _verified_conversation(
        cls,
        router: Router,
        identity: PoolIdentity,
        model: str,
        store: ConversationStore,
        request: Mapping[str, JsonValue],
        previous_id: str | None,
    ) -> Conversation | None:
        if previous_id is None or identity.card_id is not None:
            return None
        verified: Final = store.verified_input(identity, model, previous_id, request)
        if verified is None or router.get_deployment(verified[0]) is None:
            return None
        deployment, full_input = verified
        verbose_proxy_logger.info(
            "Account pool verified client history; request_id=%s phase=load", identity.request_id,
        )
        return cls(identity, model, request, full_input, deployment, store, full_input, True, previous_id)

    @classmethod
    async def start(cls, router: Router, payload: Mapping[str, object]) -> Conversation | None:
        # Stateful Responses recovery remains the default; stateless bypass is opt-in.
        if os.getenv("FORCE_STATELESS_MODE", "false").lower() == "true":
            return None
        identity: Final = pool_identity.get()
        model: Final = payload.get("model")
        secret: Final = os.getenv("ACCOUNT_POOL_MANAGER_TOKEN", "")
        relaxed: Final = identity is not None and identity.card_id is None and _degraded_continuation_enabled()
        if (
            identity is None
            or not isinstance(model, str)
            or len(secret) < 32
            or (payload.get("extra_body") and not relaxed)
        ):
            return None
        if not relaxed:
            deployments: Final = router.get_model_list(model_name=model) or ()
            if not any(
                (snapshot := snapshot_for(item, quota_snapshots.values)) is not None
                and (snapshot.quota_switch_project or snapshot.fallback_enabled)
                for item in deployments
            ):
                return None
        try:
            request: Final = _JSON.validate_python(
                MappingProxyType({key: value for key, value in payload.items() if key in _FIELDS})
            )
        except ValidationError:
            return None
        store: Final = ConversationStore(router.cache, secret)
        previous: Final = payload.get("previous_response_id")
        previous_id: Final = previous if isinstance(previous, str) else None
        if (verified_conversation := cls._verified_conversation(router, identity, model, store, request, previous_id)) is not None:
            return verified_conversation
        lookup: Final = (
            await store.load_with_status(identity, model, previous_id) if previous_id is not None else (None, None)
        )
        record: Final = lookup[0]
        lookup_reason: Final = lookup[1]
        if lookup_reason is not None:
            verbose_proxy_logger.info(
                "Account pool conversation lookup unavailable; request_id=%s phase=load reason=%s",
                identity.request_id,
                lookup_reason,
            )
        origin: Final = (
            record.deployment_id
            if record is not None
            else ResponsesAPIRequestUtils.get_model_id_from_response_id(previous_id)
            if previous_id is not None
            else EncryptedContentAffinityCheck._extract_model_id_from_input(payload.get("input"))  # pyright: ignore[reportPrivateUsage]  # Share the native affinity marker parser.
        )
        cached: Final = (
            visible_input(_INPUT.validate_python(record.input), allow_web_search=True) if record is not None else None
        )
        raw_input: Final = request.get("input")
        expanded_compaction: Final = (
            compaction_history.expand(identity.key_hash, raw_input)
            if cached is None and isinstance(raw_input, list)
            else None
        )
        replay_input: Final = (
            [
                item for item in raw_input
                if not isinstance(item, dict) or item.get("type") not in ("compaction", "context_compaction")
            ]
            if cached is not None and isinstance(raw_input, list)
            else expanded_compaction
            if expanded_compaction is not None
            else raw_input
        )
        current, input_failure = _parse_input(
            replay_input,
            allow_web_search=True,
            parent=cached if relaxed and cached else (),
            degrade_unknown=relaxed and _degrade_unknown_items_enabled(),
        )
        history: Final = (
            None
            if current is None or record is not None and cached is None
            else merge_visible_history(cached or (), current)
            if record is not None
            else current
            if previous is None
            else None
        )
        context: Final = {**(record.context if record is not None else {}), **request}
        return cls(
            identity, model, context, history, origin, store, current, record is not None or previous is None,
            previous_id, lookup_reason, input_failure,
        )

    def _search_history(self) -> bool:
        return any(item.get("type") == "web_search_call" for item in self.history or ())

    def _replay_block_reason(self) -> str | None:
        extra: Final = self.request.get("extra_body")
        if isinstance(extra, dict) and any(key in extra for key in (*_FIELDS, "previous_response_id")):
            return "unsupported_extra_body_state"
        if self.history is None:
            if self.lookup_reason is not None:
                return self.lookup_reason
            if self.visible is None:
                return "unsupported_input"
            return "unsupported_parent_history" if self.complete_history else "missing_parent_history"
        if not self.complete_history:
            return "incomplete_history"
        if self.request.get("truncation") == "auto":
            return "automatic_truncation"
        restored: Final = _JSON.validate_python({**self.request, "input": _INPUT.validate_python(self.history)})
        search: Final = self._search_history()
        if has_server_reference(restored):
            return "server_side_reference"
        return signature_recovery_reason(restored, allow_web_search=search)

    def _history_replayable(self) -> bool:
        return self._replay_block_reason() is None

    def can_replay(self, router: Router, payload: Mapping[str, object]) -> bool:
        if (
            self.history is None
            or payload.get("disable_fallbacks")
            or payload.get("max_fallbacks", router.max_fallbacks) == 0
        ):
            return False
        if not has_signed_history(payload) and not self.relaxed:
            return False
        return self._history_replayable()

    def _migration_blocked_error(
        self,
        payload: Mapping[str, object],
        reason: str | None,
        *,
        phase: str,
        quota: bool,
        origin_reason: str | None = None,
    ) -> _ConversationError:
        issue: Final = self.input_failure if reason == "unsupported_input" else None
        verbose_proxy_logger.warning(
            "Account pool conversation migration blocked; request_id=%s phase=%s reason=%s%s%s",
            self.identity.request_id, phase, reason or "missing_history",
            f" origin_reason={origin_reason}" if origin_reason is not None else "",
            (
                f" input_index={issue[0]} detail={issue[1]} item_type={issue[2]} sub_reason={issue[3]}"
                if issue is not None
                else ""
            ),
        )
        if isinstance(payload.get("previous_response_id"), str):
            return _PreviousResponseNotFound()
        return ConversationUnavailableError(issue[1] if issue is not None else reason, quota=quota)

    def preempt(self, router: Router, payload: Mapping[str, object]) -> Mapping[str, object] | None:
        # 缓存未命中不能判断跨站。只有 ID 明确指向本站未配置的部署，才在选卡前结束。
        if (
            self.identity.card_id is None
            and not self.complete_history
            and self.origin is not None
            and isinstance(payload.get("previous_response_id"), str)
            and router.get_deployment(self.origin) is None
            and any(
                snapshot_for(item, quota_snapshots.values) is not None
                for item in router.get_model_list(model_name=self.model) or ()
            )
        ):
            raise _PreviousResponseNotFound()
        if self.identity.card_id is not None or not self.relaxed or self.origin is None:
            return None
        if payload.get("disable_fallbacks") or payload.get("max_fallbacks", router.max_fallbacks) == 0:
            return None
        deployments: Final = _DEPLOYMENTS.validate_python(router.get_model_list(model_name=self.model) or ())
        origin: Final = next((item for item in deployments if deployment_id(item) == self.origin), None)
        origin_snapshot: Final = snapshot_for(origin, quota_snapshots.values) if origin is not None else None
        # 原卡已下线、禁用、进入模型冷却、订阅过期或耗尽时，都可以提前迁移到健康卡。
        origin_reason: Final = (
            "missing_deployment"
            if origin is None
            else "blocked"
            if deployment_blocked(origin)
            else unavailable_reason(origin_snapshot, self.model, now_utc()) if origin_snapshot is not None else None
        )
        if origin_reason is None or not _migration_enabled(origin_snapshot, quota=origin_reason == "quota_exhausted"):
            return None
        excluded: Final = self._excluded(payload, deployments, self.origin)
        if not any(deployment_id(item) not in excluded for item in deployments):
            return None
        replay_reason: Final = self._replay_block_reason()
        if replay_reason is not None or self.history is None:
            raise self._migration_blocked_error(
                payload,
                replay_reason,
                phase="preempt",
                quota=origin_reason == "quota_exhausted",
                origin_reason=origin_reason,
            )
        input_items: Final = self.history
        verbose_proxy_logger.info(
            "Account pool preemptive migration; request_id=%s degraded=%s",
            self.identity.request_id,
            not self.complete_history,
        )
        return self._rebuilt(payload, input_items, excluded)

    def _rebuilt(
        self,
        payload: Mapping[str, object],
        input_items: tuple[Mapping[str, JsonValue], ...],
        excluded: tuple[str, ...],
    ) -> Mapping[str, object]:
        raw_metadata: Final = payload.get("litellm_metadata")
        metadata: Final = _METADATA.validate_python(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
        metadata["account_pool_signed_continuation"] = False
        inputs: Final = _INPUT.validate_python(input_items)
        tools: Final = self.request.get("tools")
        search_declaration: Final[Mapping[str, object]] = (
            _search_declaration(inputs, tools, payload.get("tool_choice")) if self._search_history() else {}
        )
        return MappingProxyType(
            {
                **MappingProxyType({
                    key: value
                    for key, value in payload.items()
                    if key not in (
                        "previous_response_id",
                        "_encrypted_content_affinity_pinned",
                        "_conversation_origin_deployment_id",
                    )
                }),
                **({"litellm_metadata": metadata} if metadata else {}),
                **{key: value for key, value in self.request.items() if key in ("instructions", "tools")},
                "input": inputs,
                **search_declaration,
                "_excluded_deployment_ids": excluded,
                "disable_fallbacks": True,
                "num_retries": 0,
            }
        )

    def rebuild(
        self,
        router: Router,
        payload: Mapping[str, object],
        error: Exception,
        *,
        migrated: bool = False,
    ) -> Mapping[str, object] | None:
        if self.identity.card_id is not None:
            return None
        deployments: Final = _DEPLOYMENTS.validate_python(router.get_model_list(model_name=self.model) or ())
        failed: Final = getattr(error, "failed_deployment_id", None) or self.origin
        origin: Final = (
            next((item for item in deployments if deployment_id(item) == failed), None)
            if isinstance(failed, str)
            else None
        )
        snapshot: Final = snapshot_for(origin, quota_snapshots.values) if origin is not None else None

        if self.relaxed:
            if not migrated and (
                payload.get("disable_fallbacks") or payload.get("max_fallbacks", router.max_fallbacks) == 0
            ):
                return None
            if not self._relaxed_trigger(error, snapshot) or not _migration_enabled(
                snapshot,
                quota=exhausted_snapshot(error, deployments, self.model) is not None,
                preflight_account=(
                    exception_failure(error) == "account_unavailable"
                    and exception_header(error, "x-account-pool-preflight") == "rejected"
                ),
            ):
                return None
            relaxed_excluded: Final = self._excluded(payload, deployments, failed)
            if not any(deployment_id(item) not in relaxed_excluded for item in deployments):
                return None
            replay_reason: Final = self._replay_block_reason()
            if replay_reason is not None or self.history is None:
                raise self._migration_blocked_error(
                    payload, replay_reason, phase="recovery", quota=exception_failure(error) == "quota_exhausted"
                ) from error
            if exception_failure(error) == "quota_exhausted":
                deplete_failed_deployment(error, deployments, self.model)
            else:
                cooldown_failed_deployment(error, deployments, self.model)
            input_items: Final = self.history
            verbose_proxy_logger.warning(
                "Account pool conversation degraded migration; request_id=%s degraded=%s",
                self.identity.request_id,
                not self.complete_history,
            )
            return self._rebuilt(payload, input_items, relaxed_excluded)

        if origin is None or snapshot is None or not isinstance(failed, str):
            return None
        depleted_before_call: Final = (
            isinstance(error, (RouterRateLimitError, RouterRateLimitErrorBasic, ServiceUnavailableError))
            and getattr(error, "failed_deployment_id", None) is None
            and quota_depleted(snapshot, self.model, now_utc())
        )
        quota_migration: Final = snapshot.quota_switch_project and (
            exhausted_snapshot(error, deployments, self.model) is not None or depleted_before_call
        )
        if not quota_migration and not (
            snapshot.fallback_enabled
            and (
                isinstance(error, EncryptedContentOriginUnavailableError)
                or retry_exhausted(error) or unavailable_snapshot(error, deployments) is not None
            )
        ):
            return None
        excluded: Final = self._excluded(payload, deployments, failed)
        if not any(deployment_id(item) not in excluded for item in deployments):
            return None
        if not migrated and not self.can_replay(router, payload):
            verbose_proxy_logger.info(
                "Account pool conversation migration blocked; request_id=%s phase=recovery reason=%s",
                self.identity.request_id,
                self._replay_block_reason() or "policy_or_attempt_limit",
            )
            if (
                isinstance(payload.get("previous_response_id"), str)
                and not payload.get("disable_fallbacks")
                and payload.get("max_fallbacks", router.max_fallbacks) != 0
            ):
                raise _PreviousResponseNotFound() from error
            return None
        history: Final = self.history if self._history_replayable() else ()
        if not history:
            return None
        if quota_migration or exception_failure(error) == "quota_exhausted":
            deplete_failed_deployment(error, deployments, self.model)
        else:
            cooldown_failed_deployment(error, deployments, self.model)
        verbose_proxy_logger.info("Account pool conversation migration; request_id=%s", self.identity.request_id)
        return self._rebuilt(payload, history, excluded)

    def _relaxed_trigger(
        self,
        error: Exception,
        snapshot: RoutingSnapshot | None,
    ) -> bool:
        if isinstance(error, MidStreamFallbackError) and (not error.is_pre_first_chunk or error.generated_content):
            return False
        if exception_header(error, "x-account-pool-rebuild") == "disabled":
            return False
        if exception_header(error, "x-account-pool-preflight") == "rejected":
            return True
        if isinstance(
            error,
            (
                AccountPoolSessionUnavailableError,
                EncryptedContentOriginUnavailableError,
                RateLimitError,
                RouterRateLimitError,
                RouterRateLimitErrorBasic,
            ),
        ):
            return True
        failure: Final = exception_failure(error)
        if failure == "request_rejected":
            return False
        raw_failure: Final = exception_header(error, "x-account-pool-failure")
        if (
            failure
            in (
                "quota_exhausted",
                "rate_limit",
                "account_unavailable",
                "model_unavailable",
                "subscription_expired",
            )
            or raw_failure in ("rate_limit", "rate_limited", "budget_exhausted")
        ):
            return True
        if failure == "upstream_unavailable" and retry_exhausted(error):
            return True
        return (
            isinstance(error, ServiceUnavailableError)
            and snapshot is not None and quota_depleted(snapshot, self.model, now_utc())
        )

    def _excluded(
        self,
        payload: Mapping[str, object],
        deployments: tuple[Mapping[str, object], ...],
        failed: object,
    ) -> tuple[str, ...]:
        previous_excluded: Final = payload.get("_excluded_deployment_ids")
        base: Final = (
            *(_EXCLUSIONS.validate_python(previous_excluded) if previous_excluded is not None else ()),
            *(identifier for item in deployments
              if (identifier := deployment_id(item)) is not None
              and (deployment_blocked(item) or (self._search_history() and not _accepts_search_history(item)))),
        )
        if not isinstance(failed, str):
            return base
        origin: Final = next((item for item in deployments if deployment_id(item) == failed), None)
        if origin is None:
            return (*base, failed) if failed not in base else base
        return quota_failover_exclusions(deployments, failed, base, self.model)

    async def recover(
        self,
        router: Router,
        payload: Mapping[str, object],
        error: Exception,
        invoke: Callable[[Mapping[str, object]], Awaitable[_Result]],
        *,
        remaining: int = 10,
        migrated: bool = False,
        fallback_remaining: int | None = None,
    ) -> _Result:
        configured_fallbacks: Final = payload.get("max_fallbacks", router.max_fallbacks)
        fallback_limit: Final = (
            min(_MAX_FALLBACKS, configured_fallbacks) if isinstance(configured_fallbacks, int) else _MAX_FALLBACKS
        )
        fallback_budget: Final = fallback_limit - int(migrated) if fallback_remaining is None else fallback_remaining
        raw_attempts: Final = exception_header(error, "x-account-pool-attempt")
        used: Final = (
            min(10, max(1, int(raw_attempts))) if raw_attempts and raw_attempts.isdecimal()
            else 0 if isinstance(error, EncryptedContentOriginUnavailableError) else 1
        )
        excluded_before: Final = payload.get("_excluded_deployment_ids")
        failed: Final = getattr(error, "failed_deployment_id", None) or self.origin
        if migrated and isinstance(excluded_before, (tuple, list)) and failed in excluded_before:
            raise error
        budget: Final = min(remaining, self.identity.attempt_limit) - used
        missing: Final = (
            not migrated and isinstance(payload.get("previous_response_id"), str) and exception_previous_response_missing(error)
        )
        if missing and (
            self.history is None or not self._history_replayable() or has_server_reference(list(self.history))
        ):
            raise _PreviousResponseNotFound() from error
        router_timeout: Final = getattr(router, "timeout", None)
        effective_deadline: Final = (
            max(self.identity.retry_deadline, self.identity.started_at + router_timeout)
            if not self.identity.retry_deadline_explicit
            and isinstance(router_timeout, (int, float))
            and math.isfinite(router_timeout)
            and router_timeout > 0
            else self.identity.retry_deadline
        )
        if budget <= 0 or time.time() >= effective_deadline:
            raise error
        if missing and self.history is not None:
            deployments: Final = _DEPLOYMENTS.validate_python(router.get_model_list(model_name=self.model) or ())
            eligible: Final = next((item for item in deployments if deployment_id(item) == failed), None)
            eligible_snapshot: Final = snapshot_for(eligible, quota_snapshots.values) if eligible is not None else None
            origin_unavailable: Final = (
                eligible is None
                or eligible_snapshot is None
                or deployment_blocked(eligible)
                or unavailable_reason(eligible_snapshot, self.model, now_utc()) is not None
            )
            if (
                not isinstance(failed, str)
                or isinstance(excluded_before, (tuple, list)) and failed in excluded_before
                or (not origin_unavailable and self._search_history() and not _accepts_search_history(eligible))
            ):
                raise error
            if not origin_unavailable:
                excluded: Final = tuple(
                    identifier for item in deployments if (identifier := deployment_id(item)) is not None
                    and identifier != failed
                )
                target_payload: Final = self._rebuilt(payload, self.history, excluded)
                next_attempt_limit: Final = 1
                next_migrated: Final = False
                next_fallback_remaining: Final = fallback_budget
                reraise_missing: Final = True
            else:
                if eligible is None or eligible_snapshot is None:
                    raise error
                fallback_excluded: Final = self._excluded(payload, deployments, failed)
                if not any(deployment_id(item) not in fallback_excluded for item in deployments) or fallback_budget <= 0:
                    raise error
                target_payload = self._rebuilt(payload, self.history, fallback_excluded)
                next_attempt_limit = budget
                next_migrated = True
                next_fallback_remaining = fallback_budget - 1
                reraise_missing = False
            token_once: Final = pool_identity.set(self.identity.model_copy(update={"attempt_limit": next_attempt_limit}))
            try:
                return await invoke(target_payload)
            except Exception as next_error:
                if reraise_missing and exception_previous_response_missing(next_error):
                    raise
                return await self.recover(
                    router,
                    payload if reraise_missing else target_payload,
                    next_error,
                    invoke,
                    remaining=budget,
                    migrated=next_migrated,
                    fallback_remaining=next_fallback_remaining,
                )
            finally:
                pool_identity.reset(token_once)
        if fallback_budget <= 0:
            raise error
        rebuilt: Final = self.rebuild(router, payload, error, migrated=migrated)
        if rebuilt is None:
            raise error
        token: Final = pool_identity.set(self.identity.model_copy(update={"attempt_limit": budget}))
        try:
            return await invoke(rebuilt)
        except Exception as next_error:
            return await self.recover(
                router, rebuilt, next_error, invoke, remaining=budget, migrated=True,
                fallback_remaining=fallback_budget - 1,
            )
        finally:
            pool_identity.reset(token)

    async def complete(
        self, response: ResponsesAPIResponse, *, fallback_deployment_id: str | None = None
    ) -> None:
        if self.history is None or response.status != "completed":
            return
        if (
            self.request.get("background")
            or self.request.get("conversation")
            or self.request.get("truncation") == "auto"
        ):
            return
        resolved_deployment_id: Final = _response_deployment_id(response, fallback_deployment_id)
        output: Final = visible_input(response.model_dump(mode="json").get("output"), allow_web_search=True)
        if resolved_deployment_id is None or output is None:
            return
        items: Final = (*self.history, *output)
        if items and self.identity.card_id is None:
            key: Final = self.store.key(self.identity, self.model, response.id)
            proof: Final = _HistoryProof(len(items), _history_digest(key, items, self.request), resolved_deployment_id)
            _HISTORY_PROOFS.set_cache(key, proof)  # pyright: ignore[reportUnknownMemberType]  # Opaque local value.
        if self.request.get("store") is False:
            return
        record: Final = ConversationRecord(
            input=items,
            deployment_id=resolved_deployment_id,
            expires_at=time.time() + _TTL,
            context=_JSON.validate_python(
                MappingProxyType({key: value for key, value in self.request.items() if key in ("instructions", "tools")})
            ),
        )
        if (
            self.previous_response_id is not None
            and self.origin is not None
            and resolved_deployment_id != self.origin
        ):
            await self.store.migrate(
                self.identity,
                self.model,
                previous_response_id=self.previous_response_id,
                previous_deployment_id=self.origin,
                response_id=response.id,
                record=record,
            )
            return
        await self.store.save(self.identity, self.model, response.id, record)


class ConversationStream(BaseResponsesAPIStreamingIterator):
    def __init__(self, source: AsyncIterator[ResponsesAPIStreamingResponse], conversation: Conversation) -> None:
        self.source: Final = source
        self.conversation: Final = conversation
        self.buffer: tuple[ResponsesAPIStreamingResponse, ...] = ()

    async def prepare(self) -> None:
        try:
            for _ in range(32):
                event = await anext(self.source)
                self.buffer = (*self.buffer, event)
                if getattr(event, "type", None) not in ("response.created", "response.in_progress"):
                    return
        except StopAsyncIteration:
            return
        except asyncio.CancelledError:
            await self.aclose()
            raise
        except Exception as error:
            if isinstance(error, MidStreamFallbackError) and not error.generated_content:
                error.is_pre_first_chunk = True
            model_id: Final = get_hidden_params_dict(self.source).get("model_id")
            if isinstance(model_id, str) and not getattr(error, "failed_deployment_id", None):
                error.failed_deployment_id = model_id  # pyright: ignore[reportAttributeAccessIssue]  # Router failure contract stamps the selected deployment on provider exceptions.
            await self.aclose()
            raise

    def __getattr__(self, name: str) -> object:
        value: Final = cast(  # cast-ok: Delegate native stream attributes as opaque objects.
            object, getattr(self.source, name)
        )
        return value

    def __aiter__(self) -> ConversationStream:
        return self

    async def __anext__(self) -> ResponsesAPIStreamingResponse:
        if self.buffer:
            event = self.buffer[0]
            self.buffer = self.buffer[1:]
        else:
            event = await anext(self.source)
        if isinstance(event, ResponseCompletedEvent):
            source_model_id: Final = get_hidden_params_dict(self.source).get("model_id")
            await self.conversation.complete(
                event.response,
                fallback_deployment_id=source_model_id if isinstance(source_model_id, str) and source_model_id else None,
            )
        return event

    async def aclose(self) -> None:
        close: Final = cast(  # cast-ok: Optional native stream cleanup protocol.
            Callable[[], Awaitable[None]] | None,  # mutable-ok: Callable syntax needs brackets.
            getattr(self.source, "aclose", None),
        )
        if close is not None:
            await close()
        else:
            response: Final = getattr(self.source, "response", None)
            if isinstance(response, httpx.Response):
                await response.aclose()


def _accepts_search_history(deployment: Mapping[str, object]) -> bool:
    snapshot: Final = snapshot_for(deployment, quota_snapshots.values)
    return snapshot is not None and snapshot.web_search_history


def _search_declaration(
    items: list[dict[str, JsonValue]], tools: JsonValue, choice: object,
) -> Mapping[str, object]:
    top: Final = tools if isinstance(tools, list) else []
    extra: Final = tuple(
        (index, declared) for index, item in enumerate(items)
        if item.get("type") == "additional_tools" and isinstance(declared := item.get("tools"), list)
    )
    if any(web_search_tool(tool) for tool in (*top, *(tool for _, entries in extra for tool in entries))):
        return {}
    tool: Final = {"type": "web_search", "external_web_access": False}
    inhibit: Final = (
        {"tool_choice": "none"} if not top and not any(entries for _, entries in extra) and choice in (None, "auto", "none")
        else {}
    )
    # Responses Lite 的历史工具定义位于 input，保持压缩触发项的原始位置。
    if extra:
        index, entries = extra[-1]
        return {**inhibit, "input": [*items[:index], {**items[index], "tools": [*entries, tool]}, *items[index + 1:]]}
    return {**inhibit, "tools": [*top, tool]}


def _response_deployment_id(
    response: ResponsesAPIResponse, fallback_deployment_id: str | None = None
) -> str | None:
    encoded: Final = ResponsesAPIRequestUtils.get_model_id_from_response_id(response.id)
    if encoded is not None:
        return encoded
    hidden: Final = get_hidden_params_dict(response).get("model_id")
    if isinstance(hidden, str) and hidden:
        return hidden
    metadata: Final = getattr(response, "litellm_metadata", None)
    info: Final = _METADATA.validate_python(metadata).get("model_info") if isinstance(metadata, Mapping) else None
    routed: Final = _METADATA.validate_python(info).get("id") if isinstance(info, Mapping) else None
    if isinstance(routed, str) and routed:
        return routed
    return fallback_deployment_id


def deployment_id(deployment: Mapping[str, object]) -> str | None:
    info: Final = deployment.get("model_info")
    value: Final = _JSON.validate_python(info).get("id") if isinstance(info, Mapping) else None
    return value if isinstance(value, str) else None
