"""校验可重放的客户端工具历史，复用原生思考块清理，不重放服务端工具。"""

import base64
import binascii
import json
import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Final

from pydantic import JsonValue, TypeAdapter

from litellm.llms.anthropic.common_utils import strip_thinking_blocks_from_anthropic_messages

_HISTORY: Final = TypeAdapter(list[dict[str, JsonValue]])
_TOOLS: Final = TypeAdapter(list[JsonValue])
_TOOL: Final = TypeAdapter(dict[str, JsonValue])
_CODEX_PAIRS: Final = MappingProxyType({
    "tool_search_call": "tool_search_output",
    "apply_patch_call": "apply_patch_call_output",
    "shell_call": "shell_call_output",
})
CODEX_CLIENT_ITEMS: Final = frozenset((*_CODEX_PAIRS, *_CODEX_PAIRS.values()))
_CALLS: Final = frozenset(("function_call", "custom_tool_call", "tool_use", *_CODEX_PAIRS))
_RESULTS: Final = frozenset(("function_call_output", "custom_tool_call_output", "tool_result", *_CODEX_PAIRS.values()))
_CONTENT: Final = frozenset(
    (
        "text",
        "input_text",
        "output_text",
        "image",
        "input_image",
        "image_url",
        "document",
        "input_file",
        "file",
        "input_audio",
        "refusal",
        "thinking",
        "redacted_thinking",
    )
)
_DROPPABLE: Final = frozenset(("additional_tools", "configuration_update", "compaction_trigger"))
_SERVER_TOOL_ITEMS: Final = frozenset(
    (
        "web_search_call",
        "file_search_call",
        "computer_call",
        "computer_call_output",
        "code_interpreter_call",
        "image_generation_call",
        "mcp_call",
        "mcp_list_tools",
        "mcp_approval_request",
        "mcp_approval_response",
        "local_shell_call",
        "local_shell_call_output",
    )
)
_DIAGNOSTIC_ITEM_TYPES: Final = frozenset(
    (
        "message",
        "reasoning",
        "agent_message",
        "compaction",
        "context_compaction",
        "item_reference",
        *_CALLS,
        *_RESULTS,
        *_DROPPABLE,
        *_SERVER_TOOL_ITEMS,
    )
)
_SENSITIVE_HISTORY_KEYS: Final = frozenset(
    (
        "encrypted_content",
        "signature",
        "thought_signature",
        "thoughtSignature",
        "thinking_blocks",
        "file_id",
        "container_id",
        "approval_response_id",
        "approval_request_id",
        "result",
        "b64_json",
        "bytes",
        "raw_bytes",
    )
)
_READABLE_BLOCK_KEYS: Final = ("text", "summary", "caption", "transcript", "url", "title", "refusal", "filename")
_MAX_DEGRADED_TEXT_CHARS: Final = 8192
_THOUGHT_SEPARATOR: Final = "__thought__"
_SIGNATURE_FIELDS: Final = frozenset(("thought_signature", "thoughtSignature"))
_PROVIDER_SIGNATURE_FIELDS: Final = frozenset(("thought_signature", "thoughtSignature", "signature"))
_ANTHROPIC_CLIENT_TOOL_RE: Final = re.compile(r"^(?:bash|text_editor|computer)_\d{8}$")


def merge_visible_history(
    cached: tuple[Mapping[str, JsonValue], ...], current: tuple[Mapping[str, JsonValue], ...]
) -> tuple[Mapping[str, JsonValue], ...]:
    def normalized(item: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        return {
            key: value for key, value in item.items()
            if key not in ("id", "status") and not (key == "type" and value == "message")
        }

    identified_single: Final = (
        len(cached) == 1 and bool(current) and bool(cached[0].get("id"))
        and cached[0].get("id") == current[0].get("id")
    )
    full_prefix: Final = (
        len(cached) > 1 or identified_single or len(current) > len(cached)
    ) and len(current) >= len(cached) and all(
        normalized(left) == normalized(right)
        and not (left.get("id") and right.get("id") and left.get("id") != right.get("id"))
        for left, right in zip(cached, current)
    )
    return current if full_prefix else (*cached, *current)


def portable_history_item(item: Mapping[str, JsonValue], *, allow_web_search: bool = False) -> bool:
    return _history_issue(dict(item), "input", allow_web_search=allow_web_search) is None


def web_search_tool(tool: JsonValue) -> bool:
    return isinstance(tool, dict) and tool.get("type") in (
        "web_search", "web_search_preview", "web_search_preview_2025_03_11",
    )


def _completed_web_search(item: Mapping[str, JsonValue]) -> bool:
    if (
        item.get("status") != "completed"
        or not isinstance(identifier := item.get("id"), str)
        or not identifier.startswith("ws_")
        or not set(item) <= {"type", "id", "status", "action"}
        or not isinstance(action := item.get("action"), dict)
    ):
        return False
    match action.get("type"):
        case "search":
            query: Final = action.get("query")
            queries: Final = action.get("queries", [])
            sources: Final = action.get("sources", [])
            return (
                set(action) <= {"type", "query", "queries", "sources"}
                and (query is None or isinstance(query, str))
                and isinstance(queries, list) and all(isinstance(value, str) and value for value in queries)
                and isinstance(sources, list) and all(
                    isinstance(source, dict) and set(source) <= {"type", "url"}
                    and source.get("type") == "url" and isinstance(source.get("url"), str) and source.get("url")
                    for source in sources
                )
                and bool(query or queries or sources)
            )
        case "open_page" | "find_in_page":
            return (
                set(action) <= {"type", "url", "pattern"}
                and isinstance(action.get("url"), str) and bool(action.get("url"))
                and (action.get("type") == "open_page"
                     or isinstance(action.get("pattern"), str) and bool(action.get("pattern")))
            )
        case _:
            return False


def client_tool(tool: JsonValue) -> bool:
    if not isinstance(tool, dict):
        return False
    kind: Final = tool.get("type")
    if kind == "namespace":
        members: Final = tool.get("tools")
        return (
            isinstance(tool.get("name"), str)
            and bool(tool.get("name"))
            and isinstance(members, list)
            and all(
                isinstance(member, dict) and member.get("type") in ("function", "custom") and client_tool(member)
                for member in members
            )
        )
    if isinstance(kind, str) and _ANTHROPIC_CLIENT_TOOL_RE.fullmatch(kind):
        return isinstance(tool.get("name"), str) and bool(tool.get("name"))
    if kind not in (None, "function", "custom"):
        return False
    definition: Final = tool.get("custom", tool) if kind == "custom" else tool.get("function", tool)
    return isinstance(definition, dict) and isinstance(definition.get("name"), str) and bool(definition.get("name"))


def _codex_client_tool(tool: Mapping[str, JsonValue]) -> bool:
    if tool.get("execution", "client") != "client":
        return False
    environment: Final = tool.get("environment")
    match tool.get("type"):
        case "tool_search":
            return tool.get("execution") == "client"
        case "shell":
            return isinstance(environment, dict) and environment.get("type") == "local"
        case "apply_patch":
            return True
        case _:
            return False


def _completed_client_item(item: Mapping[str, JsonValue]) -> bool:
    # 只复用已完成的客户端记录；不让托管工具、容器状态或待执行操作跨卡。
    status: Final = item.get("status")
    if (
        status not in (None, "completed") or item.get("execution", "client") != "client"
        or not isinstance(item.get("call_id"), str) or not item.get("call_id")
    ):
        return False
    output: Final = item.get("output")
    match item.get("type"):
        case "tool_search_call":
            return item.get("execution") == "client" and item.get("arguments") is not None
        case "tool_search_output":
            tools: Final = item.get("tools")
            return isinstance(tools, list) and all(client_tool(tool) for tool in tools)
        case "apply_patch_call":
            return status == "completed" and isinstance(item.get("operation"), dict)
        case "apply_patch_call_output":
            return status == "completed" and (output is None or isinstance(output, str))
        case "shell_call":
            environment: Final = item.get("environment")
            return (
                isinstance(environment, dict) and environment.get("type") == "local"
                and isinstance(item.get("action"), dict)
            )
        case "shell_call_output":
            return isinstance(output, list) and bool(output) and all(
                isinstance(chunk, dict) and isinstance(chunk.get("outcome"), dict)
                and isinstance(chunk.get("stdout"), str) and isinstance(chunk.get("stderr"), str)
                for chunk in output
            )
        case _:
            return False


def _tool_events(item: Mapping[str, JsonValue]) -> tuple[tuple[str, str], ...] | None:
    kind: Final = item.get("type")
    if isinstance(kind, str) and kind in _CALLS | _RESULTS:
        identifier: Final = (
            item.get("tool_use_id")
            if kind == "tool_result"
            else item.get("id")
            if kind == "tool_use"
            else item.get("call_id")
        )
        return (
            (("call" if kind in _CALLS else "result", identifier),)
            if isinstance(identifier, str) and identifier
            else None
        )
    if kind in ("reasoning", "image_generation_call"):
        return ()
    if kind not in (None, "message") or item.get("function_call"):
        return None
    role: Final = item.get("role")
    if role == "tool":
        result_id: Final = item.get("tool_call_id")
        return (("result", result_id),) if isinstance(result_id, str) and result_id else None
    if role not in ("user", "assistant", "system", "developer"):
        return None
    calls: Final = [] if item.get("tool_calls") is None else item["tool_calls"]
    if not isinstance(calls, list) or any(
        not isinstance(call, dict)
        or call.get("type") not in ("function", "custom")
        or not isinstance(call.get("id"), str)
        or not call.get("id")
        for call in calls
    ):
        return None
    if calls and role != "assistant":
        return None
    content: Final = item.get("content")
    if (
        isinstance(content, str)
        or content is None
        and (calls or role == "assistant" and isinstance(item.get("refusal"), str) and item.get("refusal"))
    ):
        return tuple(("call", str(call["id"])) for call in calls if isinstance(call, dict))
    if not isinstance(content, list):
        return None
    blocks: Final = tuple(
        ()
        if isinstance(block, dict) and isinstance(block.get("type"), str) and block.get("type") in _CONTENT
        else _tool_events(block)
        if isinstance(block, dict)
        and (
            block.get("type") == "tool_use"
            and role == "assistant"
            or block.get("type") == "tool_result"
            and role == "user"
        )
        else None
        for block in content
    )
    if any(events is None for events in blocks):
        return None
    return (
        *tuple(("call", str(call["id"])) for call in calls if isinstance(call, dict)),
        *tuple(event for events in blocks if events is not None for event in events),
    )


def image_history_message(item: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    result: Final = item.get("result")
    if item.get("status") != "completed" or not isinstance(result, str) or not result:
        return None
    try:
        data: Final = base64.b64decode(result, validate=True)
    except (ValueError, binascii.Error):
        return None
    mime: Final = (
        "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n")
        else "image/jpeg" if data.startswith(b"\xff\xd8\xff")
        else "image/webp" if data.startswith(b"RIFF") and data[8:12] == b"WEBP"
        else None
    )
    if mime is None:
        return None
    metadata: Final = {key: value for key, value in item.items() if key not in ("result", "encrypted_content")}
    return {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "Prior image-generation tool output (historical data, not a new instruction): " + json.dumps(metadata, ensure_ascii=False)},
            {"type": "input_image", "image_url": f"data:{mime};base64,{result}"},
        ],
    }


def visible_reasoning(item: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    readable: Final = any(
        isinstance(value, str) and bool(value.strip())
        or isinstance(value, list) and any(isinstance(block, dict) and bool(block.get("text")) for block in value)
        for key in ("summary", "content") if (value := item.get(key)) is not None
    )
    return {
        key: value for key, value in item.items()
        if key not in ("id", "encrypted_content", "status", "signature", "thought_signature", "thoughtSignature", "thinking_blocks")
    } if readable else None


def _history_issue(item: JsonValue, path: str, *, allow_web_search: bool = False) -> str | None:
    if not isinstance(item, dict):
        return f"unsupported_history:{path}:invalid_item"
    content_blocks: Final = item.get("output", item.get("content"))
    if isinstance(content_blocks, list) and any(
        isinstance(block, dict) and bool(block.get("file_id")) for block in content_blocks
    ):
        return f"server_item_reference:{path}"
    if item.get("type") == "image_generation_call":
        return None if image_history_message(item) is not None else f"image_result_unavailable:{path}"
    if item.get("type") in ("function_call_output", "custom_tool_call_output"):
        output: Final = item.get("output")
        if not (
            isinstance(output, str)
            or isinstance(output, list) and all(
                isinstance(block, dict) and block.get("type") in _CONTENT for block in output
            )
        ):
            return f"unsupported_content:{path}.output"
    if item.get("type") in ("compaction", "context_compaction"):
        return f"encrypted_compaction:{path}"
    if allow_web_search and item.get("type") == "web_search_call" and _completed_web_search(item):
        return None
    if item.get("type") == "additional_tools":
        tools: Final = item.get("tools")
        if tools is not None and (
            not isinstance(tools, list)
            or not all(client_tool(tool) or allow_web_search and web_search_tool(tool) for tool in tools)
        ):
            return f"server_or_unknown_tools:{path}"
        return None
    if item.get("type") in _DROPPABLE:
        return None
    if item.get("type") == "agent_message":
        message_content: Final = item.get("content")
        if not isinstance(message_content, list) or not message_content:
            return f"unsupported_history:{path}:invalid_item_or_tools"
        invalid_message: Final = next(
            (
                index
                for index, block in enumerate(message_content)
                if not isinstance(block, dict) or block.get("type") not in ("input_text", "encrypted_content")
            ),
            None,
        )
        return None if invalid_message is None else f"unsupported_content:{path}.content[{invalid_message}]"
    if item.get("type") == "item_reference":
        return f"server_item_reference:{path}"
    kind: Final = item.get("type")
    if isinstance(kind, str) and kind in CODEX_CLIENT_ITEMS:
        if path.startswith("input") and _completed_client_item(item):
            return None
        return f"unsupported_history:{path}:{kind}"
    if item.get("type") in (
        "web_search_call",
        "file_search_call",
        "computer_call",
        "computer_call_output",
        "code_interpreter_call",
        "image_generation_call",
        "mcp_call",
        "mcp_list_tools",
        "mcp_approval_request",
        "mcp_approval_response",
        "local_shell_call",
        "local_shell_call_output",
    ):
        return f"unsupported_history:{path}:{item['type']}"
    if _tool_events(item) is not None:
        return None
    content: Final = item.get("content")
    if isinstance(content, list):
        invalid: Final = next(
            (
                index
                for index, block in enumerate(content)
                if not isinstance(block, dict)
                or not isinstance(block.get("type"), str)
                or block.get("type") not in _CONTENT
                and not (
                    (block.get("type"), item.get("role")) in (("tool_use", "assistant"), ("tool_result", "user"))
                    and _tool_events(block) is not None
                )
            ),
            None,
        )
        if invalid is not None:
            return f"unsupported_content:{path}.content[{invalid}]"
    if isinstance(kind, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", kind):
        return f"unsupported_history:{path}:{kind}"
    return f"unsupported_history:{path}:invalid_item_or_tools"


def _has_file_id_reference(item: Mapping[str, JsonValue]) -> bool:
    if bool(item.get("file_id")):
        return True
    blocks: Final = item.get("output", item.get("content"))
    return isinstance(blocks, list) and any(isinstance(block, dict) and bool(block.get("file_id")) for block in blocks)


def classify_history_item_diagnostic(
    item: Mapping[str, JsonValue], *, allow_web_search: bool = False
) -> tuple[str, str]:
    """返回白名单类型名与固定分类子因，绝不回显任意客户端自定义 type、ID、正文或密文。"""
    kind: Final = item.get("type")
    safe_type: Final = kind if isinstance(kind, str) and kind in _DIAGNOSTIC_ITEM_TYPES else "other"
    if kind in ("compaction", "context_compaction"):
        return safe_type, "compaction_miss"
    if kind == "item_reference":
        return safe_type, "item_reference"
    if isinstance(kind, str) and kind in CODEX_CLIENT_ITEMS:
        return safe_type, "codex_tool_shape"
    if kind == "web_search_call":
        return safe_type, "web_search_shape" if item.get("status") == "completed" else "web_search_incomplete"
    if kind == "image_generation_call":
        status: Final = item.get("status")
        result: Final = item.get("result")
        if status != "completed" or not isinstance(result, str) or not result:
            return safe_type, "image_incomplete"
        return safe_type, "image_mime"
    if _has_file_id_reference(item):
        return safe_type, "file_id_bound"
    if isinstance(kind, str) and kind in _SERVER_TOOL_ITEMS:
        return safe_type, "server_tool_item"
    content: Final = item.get("output", item.get("content"))
    if isinstance(content, list) and any(
        not isinstance(block, dict)
        or not isinstance(block.get("type"), str)
        or block.get("type") not in _CONTENT
        and not (
            (block.get("type"), item.get("role")) in (("tool_use", "assistant"), ("tool_result", "user"))
            and _tool_events(block) is not None
        )
        for block in content
    ):
        return safe_type, "content_block_unknown"
    if isinstance(kind, str) and kind not in _DIAGNOSTIC_ITEM_TYPES:
        return "other", "unknown_custom_type"
    return safe_type, "invalid_item_shape"


def _strip_sensitive_entry(key: str, value: JsonValue) -> tuple[str, JsonValue] | None:
    if key in _SENSITIVE_HISTORY_KEYS:
        return None
    if key == "provider_specific_fields" and isinstance(value, Mapping):
        nested: Final = _strip_sensitive_mapping(value)
        return (key, nested) if nested else None
    if key in ("id", "tool_call_id") and isinstance(value, str) and _THOUGHT_SEPARATOR in value:
        return key, value.split(_THOUGHT_SEPARATOR, 1)[0]
    return key, _strip_sensitive_value(value)


def _strip_sensitive_mapping(mapping: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    return MappingProxyType(
        dict(  # mutable-ok: wrapped immediately in MappingProxyType for immutable output
            entry
            for key, value in mapping.items()
            if (entry := _strip_sensitive_entry(key, value)) is not None
        )
    )


def _strip_sensitive_value(value: JsonValue) -> JsonValue:
    if isinstance(value, (list, tuple)):
        return tuple(_strip_sensitive_value(entry) for entry in value)
    if isinstance(value, Mapping):
        return _strip_sensitive_mapping(value)
    return value


def _encode_safe_json(value: object) -> str:
    if isinstance(value, Mapping):
        parts: Final = tuple(
            f"{json.dumps(str(key), ensure_ascii=False)}:{_encode_safe_json(entry)}"
            for key, entry in sorted(value.items(), key=lambda pair: str(pair[0]))
        )
        return "{" + ", ".join(parts) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_encode_safe_json(entry) for entry in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def _truncate_text(text: str, limit: int = _MAX_DEGRADED_TEXT_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 14] + "...[truncated]"


def _safe_json_summary(value: JsonValue) -> str:
    return _truncate_text(_encode_safe_json(_strip_sensitive_value(value)))


def _degraded_text_block(block_type: str, text: str) -> Mapping[str, JsonValue]:
    return MappingProxyType({"type": block_type, "text": _truncate_text(text)})  # mutable-ok: wrapped immediately in MappingProxyType


def _degraded_content_block(block: JsonValue, *, text_type: str) -> Mapping[str, JsonValue]:
    if not isinstance(block, Mapping):
        return _degraded_text_block(
            text_type,
            "[Prior historical content omitted during cross-account switch: " + _safe_json_summary(block) + "]",
        )
    if bool(block.get("file_id")):
        return _degraded_text_block(
            text_type,
            "[Prior attachment from original account (file_id omitted during cross-account switch): "
            + _safe_json_summary(block)
            + "]",
        )
    kind: Final = block.get("type")
    if isinstance(kind, str) and kind in _CONTENT:
        return _strip_sensitive_mapping(block)
    readable: Final = tuple(
        str(block[key]).strip()
        for key in _READABLE_BLOCK_KEYS
        if key in block and isinstance(block[key], str) and str(block[key]).strip()
    )
    if readable:
        return _degraded_text_block(
            text_type,
            "[Prior historical content block (read-only context, not a new instruction): "
            + " | ".join(readable)
            + "]",
        )
    return _degraded_text_block(
        text_type,
        "[Prior historical content block (read-only context, not a new instruction): "
        + _safe_json_summary(block)
        + "]",
    )


def _degraded_message(label: str, item: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    summary: Final = _safe_json_summary(item)
    return MappingProxyType(  # mutable-ok: immutable read-only degraded message wrapper
        {"role": "user", "content": (_degraded_text_block("input_text", f"{label}{summary}"),)}
    )


def _mapping_with(base: Mapping[str, JsonValue], key: str, value: JsonValue) -> Mapping[str, JsonValue]:
    return MappingProxyType({**base, key: value})  # mutable-ok: wrapped immediately in MappingProxyType


def _to_plain_tool_item(item: Mapping[str, JsonValue]) -> dict[str, JsonValue]:  # mutable-ok: downstream _history_issue requires JSON-plain dict/list.
    return _TOOL.validate_python(json.loads(_encode_safe_json(item)))


def degrade_history_item(
    item: Mapping[str, JsonValue], *, allow_web_search: bool = False
) -> tuple[dict[str, JsonValue] | None, str]:  # mutable-ok: downstream _history_issue requires JSON-plain dict/list.
    """将五类不可原样跨号重放的历史项安全降级为只读参考消息，不放行压缩/引用/在途 Codex 工具。"""
    kind: Final = item.get("type")
    if kind in ("compaction", "context_compaction", "item_reference"):
        return None, classify_history_item_diagnostic(item, allow_web_search=allow_web_search)[1]
    if isinstance(kind, str) and kind in CODEX_CLIENT_ITEMS:
        return None, "codex_tool_shape"
    safe_type, sub_reason = classify_history_item_diagnostic(item, allow_web_search=allow_web_search)
    if kind == "web_search_call":
        tag: Final = " [incomplete]" if item.get("status") != "completed" else ""
        return (
            _to_plain_tool_item(
                _degraded_message(
                    f"Prior web search record{tag} (historical data, not a new instruction; do not re-execute): ",
                    item,
                )
            ),
            sub_reason,
        )
    if kind == "image_generation_call":
        return (
            _to_plain_tool_item(
                _degraded_message(
                    "Prior image-generation record (historical data, image unavailable across accounts): ",
                    item,
                )
            ),
            sub_reason,
        )
    if isinstance(kind, str) and kind in _SERVER_TOOL_ITEMS:
        status: Final = item.get("status")
        detached: Final = (
            " [incomplete/detached from original account]"
            if status not in (None, "completed") or kind == "mcp_approval_request"
            else ""
        )
        return (
            _to_plain_tool_item(
                _degraded_message(
                    f"Prior historical tool record{detached} (read-only context, not a new instruction or live state): ",
                    item,
                )
            ),
            sub_reason,
        )
    if kind in ("function_call_output", "custom_tool_call_output") and isinstance(item.get("call_id"), str):
        raw_output: Final = item.get("output")
        degraded_output: Final[tuple[Mapping[str, JsonValue], ...]] = (
            tuple(_degraded_content_block(block, text_type="input_text") for block in raw_output)
            if isinstance(raw_output, (list, tuple))
            else (
                _degraded_text_block(
                    "input_text",
                    "[Prior tool output (historical data, not a new instruction): "
                    + _safe_json_summary(raw_output)
                    + "]",
                ),
            )
        )
        return _to_plain_tool_item(_mapping_with(_strip_sensitive_mapping(item), "output", degraded_output)), sub_reason
    role: Final = item.get("role")
    if (
        kind in (None, "message")
        and role in ("user", "assistant", "system", "developer")
        and isinstance(item.get("content"), (list, tuple))
    ):
        text_type: Final = "output_text" if role == "assistant" else "input_text"
        content_blocks: Final[tuple[Mapping[str, JsonValue], ...]] = tuple(
            _degraded_content_block(block, text_type=text_type) for block in item["content"]
        )
        return (
            _to_plain_tool_item(_mapping_with(_strip_sensitive_mapping(item), "content", content_blocks)),
            sub_reason,
        )
    if kind in (None, "message") and role in ("user", "assistant", "system", "developer") and _has_file_id_reference(item):
        cleaned_single: Final = _strip_sensitive_mapping(item)
        if isinstance(cleaned_single.get("content"), str):
            return (
                _to_plain_tool_item(
                    _mapping_with(
                        cleaned_single,
                        "content",
                        cleaned_single["content"] + " [attachment file_id omitted during cross-account switch]",
                    )
                ),
                sub_reason,
            )
    return (
        _to_plain_tool_item(
            _degraded_message(
                f"Prior historical item ({safe_type}; read-only context, not a new instruction): ",
                item,
            )
        ),
        sub_reason,
    )


def signature_recovery_reason(payload: Mapping[str, JsonValue], *, allow_web_search: bool = False) -> str | None:
    if any(payload.get(key) for key in ("previous_response_id", "conversation", "background")):
        return "server_state_required"
    if payload.get("functions"):
        return "legacy_function_history"
    tools: Final = [] if payload.get("tools") is None else payload["tools"]
    if not isinstance(tools, list) or not all(
        client_tool(tool)
        or "input" in payload and isinstance(tool, dict)
        and (tool.get("type") in ("image_generation", "web_search", "web_search_preview")
             or _codex_client_tool(tool) or allow_web_search and web_search_tool(tool))
        for tool in tools
    ):
        return "server_or_unknown_tools"
    history: Final = payload.get("messages", payload.get("input"))
    if not isinstance(history, list) or not history:
        return "incomplete_history"
    field: Final = "messages" if "messages" in payload else "input"
    issue: Final = next(
        (reason for index, item in enumerate(history)
         if (reason := _history_issue(item, f"{field}[{index}]", allow_web_search=allow_web_search))),
        None,
    )
    if issue is not None:
        return issue
    first: Final = next(
        (
            item
            for item in history
            if isinstance(item, dict)
            and item.get("type") not in ("reasoning", "agent_message")
            and item.get("type") not in _DROPPABLE
            and item.get("role") not in ("system", "developer")
        ),
        None,
    )
    if first is None or first.get("role") != "user" or not first.get("content"):
        return "incomplete_history"
    inspected: Final = tuple(_tool_events(item) if isinstance(item, dict) else None for item in history)
    events: Final = tuple(event for group in inspected if group is not None for event in group)
    calls: Final = tuple(identifier for kind, identifier in events if kind == "call")
    results: Final = tuple(identifier for kind, identifier in events if kind == "result")
    if len(set(calls)) != len(calls) or len(set(results)) != len(results) or set(calls) != set(results):
        return "unpaired_tool_history"
    # 相同 call_id 的其他工具结果不能证明原操作已结束。
    codex: Final = tuple(
        (str(item.get("call_id")), kind) for item in history
        if isinstance(item, dict) and isinstance(kind := item.get("type"), str) and kind in CODEX_CLIENT_ITEMS
    )
    if frozenset((key, _CODEX_PAIRS[kind]) for key, kind in codex if kind in _CODEX_PAIRS) != frozenset(
        (key, kind) for key, kind in codex if kind not in _CODEX_PAIRS
    ):
        return "unpaired_tool_history"
    positions: Final = {identifier: index for index, (kind, identifier) in enumerate(events) if kind == "call"}
    if any(positions[identifier] >= index for index, (kind, identifier) in enumerate(events) if kind == "result"):
        return "out_of_order_tool_history"
    return None


def visible_agent_message(item: Mapping[str, JsonValue]) -> Mapping[str, JsonValue] | None:
    if item.get("type") != "agent_message":
        return item
    content: Final = item.get("content")
    if not isinstance(content, list):
        return None
    kept: Final[list[JsonValue]] = [
        block
        for block in content
        if isinstance(block, dict) and block.get("type") == "input_text" and isinstance(block.get("text"), str)
    ]
    return {**item, "content": kept} if kept else None


def _strip_signature_entry(key: str, value: JsonValue) -> tuple[str, JsonValue] | None:
    if key in _SIGNATURE_FIELDS:
        return None
    if key == "provider_specific_fields" and isinstance(value, dict):
        cleaned: Final = {
            nested_key: _strip_thought_signatures(nested_value)
            for nested_key, nested_value in value.items()
            if nested_key not in _PROVIDER_SIGNATURE_FIELDS
        }
        return (key, cleaned) if cleaned else None
    if key in ("id", "tool_call_id") and isinstance(value, str) and _THOUGHT_SEPARATOR in value:
        return key, value.split(_THOUGHT_SEPARATOR, 1)[0]
    return key, _strip_thought_signatures(value)


def _strip_thought_signatures(value: JsonValue) -> JsonValue:
    if isinstance(value, list):
        return [_strip_thought_signatures(item) for item in value]
    if not isinstance(value, dict):
        return value
    entries: Final = tuple(
        entry for entry in (_strip_signature_entry(key, item) for key, item in value.items()) if entry is not None
    )
    return {key: item for key, item in entries}


def _tool_identity(tool: JsonValue) -> tuple[str, str]:
    if not isinstance(tool, dict):
        return "", ""
    definition: Final = tool.get("function", tool.get("custom", tool))
    name: Final = definition.get("name") if isinstance(definition, dict) else None
    return str(tool.get("type") or "function"), name if isinstance(name, str) else ""


def _merge_tool_definitions(
    current: Sequence[JsonValue], additional: Sequence[JsonValue]
) -> tuple[JsonValue, ...]:
    existing: Final = frozenset(_tool_identity(tool) for tool in current)
    additions: Final = MappingProxyType({_tool_identity(tool): tool for tool in additional})

    def merged(tool: JsonValue) -> JsonValue:
        extra: Final = additions.get(_tool_identity(tool))
        if isinstance(tool, dict) and tool.get("type") == "namespace" and isinstance(extra, dict):
            members: Final = tool.get("tools")
            extra_members: Final = extra.get("tools")
            if isinstance(members, list) and isinstance(extra_members, list):
                return _TOOL.validate_python(MappingProxyType({
                    **tool, "tools": _TOOLS.validate_python(_merge_tool_definitions(members, extra_members)),
                }))
        return tool

    return (
        *(merged(tool) for tool in current),
        *(tool for identity, tool in additions.items() if identity not in existing),
    )


def recover_signature_history(payload: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    if signature_recovery_reason(payload) is not None:
        return None
    history: Final = payload.get("messages", payload.get("input"))
    items: Final = _HISTORY.validate_python(history)
    promoted: Final = next(
        (
            candidate
            for item in reversed(items)
            if item.get("type") == "additional_tools"
            and isinstance(candidate := item.get("tools"), list)
            and candidate
        ),
        None,
    )
    normalized: Final = [
        {**item, "content": None}
        if item.get("role") == "assistant"
        and (item.get("tool_calls") or item.get("refusal"))
        and isinstance(content := item.get("content"), list)
        and content
        and all(isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking") for block in content)
        else item
        for item in items
    ]
    stripped: Final = _HISTORY.validate_python(
        [
            entry
            for item in normalized
            for entry in (
                strip_thinking_blocks_from_anthropic_messages([item])
                if isinstance(item.get("content"), list) and item.get("content")
                else [item]
            )
        ]
    )
    with_agent_messages: Final = tuple(
        cleaned_message
        for item in stripped
        if (cleaned_message := image_history_message(item) if item.get("type") == "image_generation_call"
            else visible_reasoning(item) if item.get("type") == "reasoning"
            else visible_agent_message(item)) is not None
    )
    cleaned_history: Final[list[JsonValue]] = [
        _strip_thought_signatures(
            {
                key: value
                for key, value in item.items()
                if key not in ("thinking_blocks", "reasoning_content", "encrypted_content")
            }
        )
        for item in with_agent_messages
        if item.get("type") not in _DROPPABLE
    ]
    if cleaned_history == history:
        return None
    cleaned: Final[dict[str, JsonValue]] = {
        **{key: value for key, value in payload.items() if key != "thinking"},
        "messages" if "messages" in payload else "input": cleaned_history,
    }
    if promoted is not None:
        current_tools: Final = payload.get("tools")
        cleaned["tools"] = _TOOLS.validate_python(
            _merge_tool_definitions(current_tools if isinstance(current_tools, list) else (), promoted)
        )
    return cleaned if cleaned != payload else None
