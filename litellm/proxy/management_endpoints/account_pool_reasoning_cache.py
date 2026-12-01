"""短期缓存网关观察到的真实 reasoning_content，仅在客户端漏传时按指纹原值回补，绝不伪造。"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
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


def _assistant_fingerprints(message: Mapping[str, JsonValue]) -> tuple[str, ...]:
    if message.get("role") != "assistant":
        return ()
    ids, calls = _tool_signature(message.get("tool_calls"))
    text: Final = _content_text(message.get("content"))
    id_fp: Final = (
        ("tc:" + hashlib.sha256(json.dumps(ids, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest(),)
        if ids
        else ()
    )
    msg_fp: Final = (
        (
            "msg:"
            + hashlib.sha256(
                json.dumps((text, calls), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            ).hexdigest(),
        )
        if text or calls
        else ()
    )
    return (*id_fp, *msg_fp)


class ReasoningCache:
    """按调用方隔离、有 TTL 和条目/体积上限的无损推理原文缓存。"""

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
        self.entries: Mapping[tuple[str, str, str], tuple[str, float]] = MappingProxyType({})

    def remember(self, scope: str, model: str, message: Mapping[str, JsonValue]) -> None:
        reasoning: Final = message.get("reasoning_content")
        if not scope or not model or not isinstance(reasoning, str) or not reasoning:
            return
        if len(reasoning.encode("utf-8")) > self.max_reasoning_bytes:
            return
        fingerprints: Final = _assistant_fingerprints(message)
        if not fingerprints:
            return
        now: Final = self.clock()
        expiry: Final = now + self.ttl_seconds
        merged: Final = (
            *((key, entry) for key, entry in self.entries.items() if entry[1] > now),
            *(((scope, model, fingerprint), (reasoning, expiry)) for fingerprint in fingerprints),
        )
        unique: Final = MappingProxyType(dict(merged))
        trimmed: Final = tuple(unique.items())[-self.max_entries :]
        self.entries = MappingProxyType(dict(trimmed))

    def _matched_reasoning(self, scope: str, model: str, item: Mapping[str, JsonValue], now: float) -> str | None:
        return next(
            (
                cached[0]
                for fingerprint in _assistant_fingerprints(item)
                if (cached := self.entries.get((scope, model, fingerprint))) is not None and cached[1] > now
            ),
            None,
        )

    def restore(
        self, scope: str, model: str, payload: Mapping[str, JsonValue]
    ) -> dict[str, JsonValue] | None:  # mutable-ok: JSON encoder requires concrete dict
        if not scope or not model:
            return None
        raw_messages: Final = payload.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            return None
        now: Final = self.clock()
        rebuilt: Final = tuple(
            MappingProxyType({**item, "reasoning_content": matched})
            if isinstance(item, dict)
            and item.get("role") == "assistant"
            and item.get("reasoning_content") is None
            and (matched := self._matched_reasoning(scope, model, item, now)) is not None
            else item
            for item in raw_messages
        )
        if all(after is before for before, after in zip(raw_messages, rebuilt, strict=True)):
            return None
        return {  # mutable-ok: JSON encoder requires concrete dict
            **payload,
            "messages": [dict(entry) if isinstance(entry, Mapping) else entry for entry in rebuilt],  # mutable-ok: JSON encoder requires list
        }
