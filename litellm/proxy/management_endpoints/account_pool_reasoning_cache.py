"""短期缓存网关观察到的真实 reasoning_content，仅在客户端漏传时按指纹原值回补，绝不伪造。"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterator, Mapping
from types import MappingProxyType
from typing import Final

from pydantic import JsonValue


def _content_text(content: JsonValue) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    )


def _tool_signature(tool_calls: JsonValue) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    if not isinstance(tool_calls, list):
        return (), ()
    ids: Final = tuple(
        sorted(
            identifier
            for call in tool_calls
            if isinstance(call, dict)
            and isinstance(identifier := call.get("id"), str)
            and identifier
        )
    )
    calls: Final = tuple(
        (name, arguments if isinstance(arguments, str) else "")
        for call in tool_calls
        if isinstance(call, dict)
        and isinstance(function := call.get("function"), dict)
        and isinstance(name := function.get("name"), str)
        and name
        for arguments in (function.get("arguments"),)
    )
    return ids, calls


class _ContextPrefix:
    def __init__(self) -> None:
        self._digest: Final = hashlib.sha256(b"[")
        self._empty = True

    def advance(self, item: object) -> None:
        if not isinstance(item, Mapping):
            return
        normalized: Final = (
            item.get("role"),
            _content_text(item.get("content")),
            _tool_signature(item.get("tool_calls")),
            item.get("tool_call_id") if isinstance(item.get("tool_call_id"), str) else "",
        )
        if not self._empty:
            self._digest.update(b",")
        self._digest.update(json.dumps(normalized, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        self._empty = False

    def fingerprint(self) -> str:
        if self._empty:
            return ""
        complete: Final = self._digest.copy()
        complete.update(b"]")
        return f"ctx:{complete.hexdigest()[:32]}:"


def _assistant_fingerprints(message: Mapping[str, JsonValue], context_prefix: str = "") -> tuple[str, ...]:
    if message.get("role") != "assistant":
        return ()
    ids, calls = _tool_signature(message.get("tool_calls"))
    text: Final = _content_text(message.get("content"))
    id_fp: Final = (
        (
            f"tc:{context_prefix}"
            + hashlib.sha256(json.dumps(ids, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest(),
        )
        if ids
        else ()
    )
    msg_fp: Final = (
        (
            f"msg:{context_prefix}"
            + hashlib.sha256(
                json.dumps((text, calls), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            ).hexdigest(),
        )
        if text or calls
        else ()
    )
    return (*id_fp, *msg_fp)


class ReasoningCache:
    """按调用方和会话前缀隔离、有 TTL 和条目/体积上限的无损推理原文缓存。"""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        max_entries: int = 512,
        ttl_seconds: float = 3600.0,
        max_reasoning_bytes: int = 65536,
    ) -> None:
        self.clock: Final = clock
        self.max_entries: Final = max_entries
        self.ttl_seconds: Final = ttl_seconds
        self.max_reasoning_bytes: Final = max_reasoning_bytes
        self.entries: Mapping[tuple[str, str, str], tuple[str | None, float]] = MappingProxyType({})

    def remember(
        self,
        scope: str,
        model: str,
        message: Mapping[str, JsonValue],
        *,
        context_messages: object = None,
    ) -> None:
        reasoning: Final = message.get("reasoning_content")
        if not scope or not model or not isinstance(reasoning, str) or not reasoning:
            return
        if len(reasoning.encode("utf-8")) > self.max_reasoning_bytes:
            return
        prefix: Final = _ContextPrefix()
        if isinstance(context_messages, (list, tuple)):
            for item in context_messages:
                prefix.advance(item)
        fingerprints: Final = _assistant_fingerprints(message, prefix.fingerprint())
        if not fingerprints:
            return
        now: Final = self.clock()
        expiry: Final = now + self.ttl_seconds
        live: Final = MappingProxyType({key: entry for key, entry in self.entries.items() if entry[1] > now})

        def _entry_for(fingerprint: str) -> tuple[str | None, float]:
            existing: Final = live.get((scope, model, fingerprint))
            if existing is None or existing[0] == reasoning:
                return (reasoning, expiry)
            # 同一前缀/指纹出现不同思考原文时直接标记歧义，宁可不补也不串会话。
            return (None, max(existing[1], expiry))

        merged: Final = MappingProxyType(
            {
                **live,
                **{(scope, model, fp): _entry_for(fp) for fp in fingerprints},
            }
        )
        trimmed: Final = tuple(merged.items())[-self.max_entries :]
        self.entries = MappingProxyType(dict(trimmed))

    def _matched_reasoning(
        self, scope: str, model: str, item: Mapping[str, JsonValue], context_prefix: str, now: float
    ) -> str | None:
        matches: Final = tuple(
            cached
            for fingerprint in _assistant_fingerprints(item, context_prefix)
            if (cached := self.entries.get((scope, model, fingerprint))) is not None and cached[1] > now
        )
        if any(cached[0] is None for cached in matches):
            return None
        return next((cached[0] for cached in matches if cached[0] is not None), None)

    def restore(
        self, scope: str, model: str, payload: Mapping[str, JsonValue]
    ) -> dict[str, JsonValue] | None:  # mutable-ok: JSON encoder requires concrete dict
        if not scope or not model:
            return None
        now: Final = self.clock()
        if not any(
            cached_scope == scope and cached_model == model and expiry > now
            for (cached_scope, cached_model, _), (_, expiry) in self.entries.items()
        ):
            return None
        raw_messages: Final = payload.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            return None

        def restored_messages() -> Iterator[JsonValue | Mapping[str, JsonValue]]:
            prefix: Final = _ContextPrefix()
            for item in raw_messages:
                if isinstance(item, dict) and item.get("role") == "assistant" and item.get("reasoning_content") is None:
                    matched: Final = self._matched_reasoning(scope, model, item, prefix.fingerprint(), now)
                    yield MappingProxyType({**item, "reasoning_content": matched}) if matched is not None else item
                else:
                    yield item
                prefix.advance(item)

        rebuilt: Final = tuple(restored_messages())
        if all(after is before for before, after in zip(raw_messages, rebuilt, strict=True)):
            return None
        return {  # mutable-ok: JSON encoder requires concrete dict
            **payload,
            "messages": [dict(entry) if isinstance(entry, Mapping) else entry for entry in rebuilt],  # mutable-ok: JSON encoder requires list
        }
