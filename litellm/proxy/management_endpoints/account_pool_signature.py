"""识别签名拒绝并重建无工具副作用的完整请求，不生成签名或恢复上游隐藏状态。"""

import hashlib
import re
import time
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, Field, JsonValue, TypeAdapter

from litellm.litellm_core_utils.signature_recovery import (
    recover_signature_history,
    signature_recovery_reason,
    visible_reasoning,
)
from litellm.llms.anthropic.common_utils import (
    is_anthropic_invalid_thinking_block_error,
)
from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import EncryptedContentAffinityCheck

if TYPE_CHECKING:
    from litellm import Router


class _PoolModelInfo(BaseModel):
    account_pool_environment_id: str | None = None


class _PoolDeployment(BaseModel):
    model_info: _PoolModelInfo | None = Field(default_factory=_PoolModelInfo)


_DEPLOYMENTS: Final = TypeAdapter(tuple[_PoolDeployment, ...])
_PAYLOAD: Final = TypeAdapter(dict[str, JsonValue])
_HISTORY_FIELDS: Final = frozenset(
    ("input", "messages", "tools", "functions", "previous_response_id", "conversation", "background", "thinking")
)


class SignatureLineage:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock: Final = clock
        self.entries: Mapping[tuple[str, str], float] = MappingProxyType({})

    def _thinking_signatures(self, payload: Mapping[str, JsonValue]) -> tuple[str, ...]:
        messages: Final = payload.get("messages")
        if not isinstance(messages, list):
            return ()
        return tuple(
            signature
            for message in messages
            if isinstance(message, dict)
            and message.get("role") == "assistant"
            and isinstance(content := message.get("content"), list)
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "thinking"
            and isinstance(signature := block.get("signature"), str)
            and signature
        )

    def _clean_messages(self, scope: str, payload: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
        messages: Final = payload.get("messages")
        if not isinstance(messages, list):
            return None
        now: Final = self.clock()
        rejected: Final = {
            signature
            for signature in self._thinking_signatures(payload)
            if self.entries.get((scope, "thinking:" + hashlib.sha256(signature.encode()).hexdigest()), 0) > now
        }
        if not rejected or signature_recovery_reason(payload) is not None:
            return None
        rebuilt: Final[list[JsonValue]] = []
        changed = False
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                rebuilt.append(message)
                continue
            content: Final = message.get("content")
            if not isinstance(content, list):
                rebuilt.append(message)
                continue
            kept: Final[list[JsonValue]] = [
                block
                for block in content
                if not (
                    isinstance(block, dict)
                    and block.get("type") == "thinking"
                    and isinstance(sig := block.get("signature"), str)
                    and sig in rejected
                )
            ]
            if len(kept) == len(content):
                rebuilt.append(message)
                continue
            changed = True
            if kept:
                rebuilt.append({**message, "content": kept})
            elif message.get("tool_calls") or message.get("refusal"):
                rebuilt.append({**message, "content": None})
            else:
                rebuilt.append({**message, "content": [{"type": "text", "text": ""}]})
        if not changed:
            return None
        last_assistant: Final = next(
            (
                item
                for item in reversed(rebuilt)
                if isinstance(item, dict) and item.get("role") == "assistant"
            ),
            None,
        )
        last_has_tools: Final = bool(
            last_assistant is not None
            and (
                last_assistant.get("tool_calls")
                or isinstance(last_content := last_assistant.get("content"), list)
                and any(isinstance(block, dict) and block.get("type") == "tool_use" for block in last_content)
            )
        )
        last_has_thinking: Final = bool(
            last_assistant is not None
            and isinstance(last_content := last_assistant.get("content"), list)
            and any(
                isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking")
                for block in last_content
            )
        )
        omit_top_thinking: Final = last_has_tools and not last_has_thinking
        return {
            **{key: value for key, value in payload.items() if not (omit_top_thinking and key == "thinking")},
            "messages": rebuilt,
        }

    def clean(self, scope: str, payload: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
        cleaned_messages: Final = self._clean_messages(scope, payload)
        if cleaned_messages is not None:
            return cleaned_messages
        history: Final = payload.get("input")
        if not isinstance(history, list):
            return None
        rejected: Final = tuple(
            index for index, item in enumerate(history)
            if isinstance(item, dict) and item.get("type") == "reasoning"
            and isinstance(ciphertext := item.get("encrypted_content"), str)
            and self.entries.get((scope, hashlib.sha256(ciphertext.encode()).hexdigest()), 0) > self.clock()
        )
        if not rejected:
            return None
        return {**payload, "input": [
            kept for index, item in enumerate(history)
            if (kept := visible_reasoning(item) if index in rejected and isinstance(item, dict) else item) is not None
        ]}

    def remember(self, scope: str, payload: Mapping[str, JsonValue], error: JsonValue) -> None:
        if not signature_error(error):
            return
        now: Final = self.clock()
        message_sigs: Final = self._thinking_signatures(payload)
        if message_sigs:
            active: Final = {key: expiry for key, expiry in self.entries.items() if expiry > now}  # mutable-ok: rebuild MappingProxyType snapshot
            for sig in message_sigs:
                active[(scope, "thinking:" + hashlib.sha256(sig.encode()).hexdigest())] = now + 3600
            trimmed: Final = tuple(active.items())[-1024:]
            self.entries = MappingProxyType(dict(trimmed))
            return
        history: Final = payload.get("input")
        if not isinstance(history, list):
            return
        candidates: Final = tuple(
            (index, ciphertext) for index, item in enumerate(history)
            if isinstance(item, dict) and item.get("type") == "reasoning"
            and isinstance(ciphertext := item.get("encrypted_content"), str) and ciphertext
        )
        param: Final = self._param(error)
        matched: Final = re.fullmatch(r"input(?:\[(\d+)\]|\.(\d+))(?:\.encrypted_content)?", param) if param else None
        selected: Final = tuple(
            ciphertext for index, ciphertext in candidates
            if matched is not None and index == int(matched.group(1) or matched.group(2))
            or param is None and len(candidates) == 1
        )
        if len(selected) != 1:
            return
        active_entries: Final = tuple((key, expiry) for key, expiry in self.entries.items() if expiry > now)[-1023:]
        self.entries = MappingProxyType({
            **dict(active_entries), (scope, hashlib.sha256(selected[0].encode()).hexdigest()): now + 3600,
        })

    def remember_stream(self, scope: str, payload: Mapping[str, JsonValue], data: bytes) -> None:
        for line in data.splitlines():
            self._remember_stream_line(scope, payload, line)

    def _remember_stream_line(self, scope: str, payload: Mapping[str, JsonValue], line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        try:
            self.remember(scope, payload, _PAYLOAD.validate_json(line[5:].strip()))
        except ValueError:
            return

    def _param(self, error: JsonValue) -> str | None:
        if not isinstance(error, dict):
            return None
        param: Final = error.get("param")
        return param if isinstance(param, str) else self._param(error.get("error", error.get("response")))


def foreign_history_recovery(payload: Mapping[str, object], router: "Router") -> dict[str, JsonValue]:
    from litellm._logging import verbose_proxy_logger
    from litellm.proxy.management_endpoints.account_pool_integration import pool_identity

    identity: Final = pool_identity.get()
    model: Final = payload.get("model")
    if identity is None or not isinstance(model, str):
        return {}
    origin: Final = EncryptedContentAffinityCheck._extract_model_id_from_input(payload.get("input"))  # pyright: ignore[reportPrivateUsage]  # Reuse the native marker decoder.
    if origin is None or router.get_deployment(model_id=origin) is not None:
        return {}
    candidates: Final = _DEPLOYMENTS.validate_python(router.get_model_list(model_name=model) or [])
    if not any(item.model_info is not None and item.model_info.account_pool_environment_id for item in candidates):
        return {}
    history: Final = _PAYLOAD.validate_python({key: value for key, value in payload.items() if key in _HISTORY_FIELDS})
    recovered: Final = recover_signature_history(history)
    if recovered is None:
        return {}
    verbose_proxy_logger.info("Account pool signature recovery: foreign origin; request_id=%s", identity.request_id)
    return {key: value for key, value in recovered.items() if key in ("input", "messages", "tools")}


def signature_error(error: JsonValue) -> bool:
    if isinstance(error, dict):
        return error.get("code") in ("thinking_signature_invalid", "invalid_encrypted_content") or any(
            signature_error(error.get(key)) for key in ("error", "message", "response")
        )
    return isinstance(error, str) and (
        "thinking_signature_invalid" in error.lower()
        or "invalid_encrypted_content" in error.lower()
        or is_anthropic_invalid_thinking_block_error(error)
    )


def safe_signature_recovery(payload: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    return recover_signature_history(payload)


def signature_recovery_message(reason: str | None) -> str:
    category: Final = (reason or "no_removable_state").split(":", 1)[0]
    explanation: Final = {
        "image_result_unavailable": "历史图片生成记录缺少可读取的完整图片结果，不能丢弃图片后继续会话",
        "encrypted_compaction": "会话包含加密的压缩上下文，当前上游无法读取，不能直接删除而丢失上下文",
        "server_item_reference": "会话引用了原上游保存的消息，当前上游无法读取这些消息",
        "server_state_required": "请求依赖原上游保存的会话状态，无法在当前上游重建",
        "incomplete_history": "客户端没有携带可用于重建会话的完整历史",
        "unpaired_tool_history": "工具调用和结果不完整，无法安全重试",
        "out_of_order_tool_history": "工具调用和结果顺序不正确，无法安全重试",
        "server_or_unknown_tools": "请求包含服务端工具或尚未支持的工具，无法安全重试",
        "unsupported_content": "会话包含尚未支持的历史内容格式",
        "unsupported_history": "会话包含尚未支持的消息或工具格式",
        "retry_exhausted": "已在同一卡片清理旧思考状态并重试一次，上游仍拒绝",
        "output_started": "本次响应已开始输出，为避免重复执行已停止重试",
        "preflight_limit": "响应预读达到总字节上限，未能在安全恢复窗口内完整解析思考状态错误，当前响应不能安全重新执行",
        "preflight_timeout": "响应预读已超过恢复时限，当前响应不能安全重新执行",
        "no_removable_state": "请求中没有可安全清理的旧思考状态，无法通过清理历史自动重试",
    }.get(category, "原会话的思考状态无法由当前上游验证")
    return f"思考状态校验失败：{explanation}。请新建会话，或回到原中转站继续原会话。恢复原因：{reason or 'no_removable_state'}"
