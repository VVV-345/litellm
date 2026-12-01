"""本模块增量解析有界 SSE 帧，识别结束、用量与错误，不持久化响应正文。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from pydantic import JsonValue, TypeAdapter

_JSON: Final = TypeAdapter(dict[str, JsonValue])
_DELIMITER: Final = re.compile(rb"\r?\n\r?\n")
_MAX_EVENT: Final = 4 * 1024 * 1024
_MAX_REASONING_BYTES: Final = 65536


def usage_tokens(data: dict[str, JsonValue]) -> tuple[int | None, int | None]:
    response: Final = data.get("response", data.get("message"))
    usage: Final = response.get("usage") if isinstance(response, dict) else data.get("usage")
    if not isinstance(usage, dict):
        return None, None
    input_value: Final = usage.get("input_tokens", usage.get("prompt_tokens"))
    output_value: Final = usage.get("output_tokens", usage.get("completion_tokens"))
    return (
        input_value if type(input_value) is int and input_value >= 0 else None,
        output_value if type(output_value) is int and output_value >= 0 else None,
    )


def cache_usage_tokens(data: dict[str, JsonValue]) -> tuple[int | None, int | None]:
    response: Final = data.get("response", data.get("message"))
    usage: Final = response.get("usage") if isinstance(response, dict) else data.get("usage")
    if not isinstance(usage, dict):
        return None, None
    details: Final = usage.get("input_tokens_details", usage.get("prompt_tokens_details"))
    read: Final = usage.get(
        "cache_read_input_tokens", details.get("cached_tokens") if isinstance(details, dict) else None
    )
    created: Final = usage.get(
        "cache_creation_input_tokens", 0 if isinstance(details, dict) and "cached_tokens" in details else None
    )
    return (
        read if type(read) is int and read >= 0 else None,
        created if type(created) is int and created >= 0 else None,
    )


class IncompleteStreamError(ValueError):
    pass


def completed_response(data: dict[str, JsonValue], *, responses_api: bool) -> bool:
    if data.get("error") is not None:
        return False
    if responses_api:
        return data.get("status") == "completed" and isinstance(data.get("output"), list) and bool(data["output"])
    choices: Final = data.get("choices")
    return isinstance(choices, list) and bool(choices) and all(
        isinstance(choice, dict) and choice.get("finish_reason") in ("stop", "tool_calls", "function_call")
        for choice in choices
    )


class EventStream:
    def __init__(self, *, responses_api: bool = False, anthropic_messages: bool = False) -> None:
        self.responses_api: Final = responses_api
        self.anthropic_messages: Final = anthropic_messages
        self.pending = b""
        self.terminal = False
        self.completed = False
        self.failed = False
        self.meaningful = False
        self.error_code: str | None = None
        self.error_type: str | None = None
        self.error_info: Mapping[str, JsonValue] = MappingProxyType({})
        self.error_status = 502
        self.signature_rejected = False
        self.signature_recovery_reason: str | None = None
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.cache_read_input_tokens: int | None = None
        self.cache_creation_input_tokens: int | None = None
        self.last_sequence_number = -1
        self._chat_reasoning_parts: list[str] = []  # mutable-ok: bounded per-stream accumulator
        self._chat_reasoning_bytes = 0
        self._chat_reasoning_overflow = False
        self._chat_content_parts: list[str] = []  # mutable-ok: bounded per-stream accumulator
        self._chat_content_bytes = 0
        self._chat_tool_calls: dict[int, dict[str, str]] = {}  # mutable-ok: bounded per-stream tool call accumulator

    def _observe_chat_delta(self, choices: JsonValue) -> None:
        if self.responses_api or self.anthropic_messages or not isinstance(choices, list) or not choices:
            return
        first: Final = choices[0]
        if not isinstance(first, dict):
            return
        delta: Final = first.get("delta")
        if not isinstance(delta, dict):
            return
        reasoning: Final = delta.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning and not self._chat_reasoning_overflow:
            size: Final = len(reasoning.encode("utf-8"))
            if self._chat_reasoning_bytes + size <= _MAX_REASONING_BYTES:
                self._chat_reasoning_parts.append(reasoning)
                self._chat_reasoning_bytes += size
            else:
                self._chat_reasoning_overflow = True
        content: Final = delta.get("content")
        if isinstance(content, str) and content:
            content_size: Final = len(content.encode("utf-8"))
            if self._chat_content_bytes + content_size <= _MAX_REASONING_BYTES:
                self._chat_content_parts.append(content)
                self._chat_content_bytes += content_size
        tool_calls: Final = delta.get("tool_calls")
        if isinstance(tool_calls, list):
            for entry in tool_calls:
                if not isinstance(entry, dict):
                    continue
                raw_index: Final = entry.get("index", 0)
                index: Final = raw_index if isinstance(raw_index, int) and raw_index >= 0 else 0
                slot: Final = self._chat_tool_calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                identifier: Final = entry.get("id")
                if isinstance(identifier, str) and identifier and len(slot["id"]) < 256:
                    slot["id"] += identifier
                function: Final = entry.get("function")
                if isinstance(function, dict):
                    name: Final = function.get("name")
                    if isinstance(name, str) and name and len(slot["name"]) < 256:
                        slot["name"] += name
                    arguments: Final = function.get("arguments")
                    if isinstance(arguments, str) and arguments and len(slot["arguments"]) + len(arguments) <= _MAX_REASONING_BYTES:
                        slot["arguments"] += arguments

    def captured_assistant_message(self) -> dict[str, JsonValue] | None:
        if (
            self.responses_api
            or self.anthropic_messages
            or self._chat_reasoning_overflow
            or not self._chat_reasoning_parts
        ):
            return None
        tool_calls: Final[list[JsonValue]] = [
            {
                "id": slot["id"],
                "type": "function",
                "function": {"name": slot["name"], "arguments": slot["arguments"]},
            }
            for _, slot in sorted(self._chat_tool_calls.items())
            if slot["name"] or slot["id"]
        ]
        return {
            "role": "assistant",
            "reasoning_content": "".join(self._chat_reasoning_parts),
            "content": "".join(self._chat_content_parts) if self._chat_content_parts else None,
            **({"tool_calls": tool_calls} if tool_calls else {}),
        }

    def feed(self, chunk: bytes) -> tuple[bytes, ...]:
        parts: Final = _DELIMITER.split(self.pending + chunk)
        if any(len(part) > _MAX_EVENT for part in parts):
            raise ValueError("Upstream event is too large")
        self.pending = parts[-1]
        return tuple(parts[:-1])

    def observe(self, frame: bytes) -> bytes:
        payload: Final = b"\n".join(line[5:].lstrip(b" ") for line in frame.splitlines() if line.startswith(b"data:"))
        if payload == b"[DONE]":
            if self.responses_api or self.anthropic_messages:
                return b""
            self.terminal = True
        elif payload:
            self.observe_payload(_JSON.validate_json(payload))
        if self.failed:
            error: Final = self.public_error()
            envelope: Final = self.error_envelope(error)
            return self.error_frame(envelope)
        return frame + b"\n\n"

    def error_frame(self, envelope: dict[str, JsonValue]) -> bytes:
        return (
            (b"event: error\n" if self.anthropic_messages else b"")
            + b"data: "
            + json.dumps(envelope).encode()
            + b"\n\n"
        )

    def error_envelope(self, error: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if self.anthropic_messages:
            return {"type": "error", "error": error}
        if not self.responses_api:
            return {"error": error}
        return {
            "type": "error",
            "sequence_number": self.last_sequence_number + 1,
            "message": error.get("message"),
            "code": error.get("code"),
            "param": error.get("param"),
            "error": error,
        }

    def public_error(self) -> dict[str, JsonValue]:
        from litellm.proxy.management_endpoints.account_pool_signature import signature_recovery_message

        message: Final = (
            signature_recovery_message("output_started" if self.meaningful else self.signature_recovery_reason)
            if self.signature_rejected
            else "Upstream rejected the prompt (invalid_prompt)"
            if self.error_code == "invalid_prompt"
            else "Upstream rejected the request: invalid_request_error content_policy_violation"
            if self.error_code == "content_policy_violation"
            else "Upstream stream reported an error"
        )
        return {
            "message": message,
            "type": self.error_type or ("invalid_request_error" if self.error_status == 400 else "upstream_error"),
            "code": self.error_code,
            "status_code": self.error_status,
        }

    def finish(self) -> bytes | None:
        if not self.pending:
            return None
        final: Final = self.pending
        self.pending = b""
        return final

    def observe_payload(self, event: dict[str, JsonValue]) -> None:
        response: Final = event.get("response")
        if self.responses_api and event.get("type") == "response.completed" and isinstance(response, dict):
            self.completed = completed_response(response, responses_api=True)
        elif not self.responses_api and not self.anthropic_messages and completed_response(event, responses_api=False):
            self.completed = True
        sequence_number: Final = event.get("sequence_number")
        if type(sequence_number) is int:
            self.last_sequence_number = max(self.last_sequence_number, sequence_number)
        kind: Final = event.get("type")
        choices: Final = event.get("choices")
        self._observe_chat_delta(choices)
        has_output: Final = not isinstance(choices, list) or any(
            isinstance(choice, dict)
            and (
                choice.get("finish_reason")
                or isinstance(delta := choice.get("delta"), dict)
                and any(value for key, value in delta.items() if key != "role")
            )
            for choice in choices
        )
        if (
            has_output
            and event.get("error") is None
            and kind
            not in (
                "response.created",
                "response.in_progress",
                "response.queued",
                "response.metadata",
                "message_start",
                "ping",
                "error",
                "response.failed",
                "response.incomplete",
            )
        ):
            self.meaningful = True
        input_count, output_count = usage_tokens(event)
        if input_count is not None:
            self.input_tokens = input_count
        if output_count is not None:
            self.output_tokens = output_count
        cache_read, cache_created = cache_usage_tokens(event)
        if cache_read is not None:
            self.cache_read_input_tokens = cache_read
        if cache_created is not None:
            self.cache_creation_input_tokens = cache_created
        if self.responses_api and event.get("type") == "response.incomplete":
            self.meaningful = True
        if event.get("type") in ("response.completed", "response.incomplete", "message_stop"):
            self.terminal = True
        if event.get("type") in ("error", "response.failed") or event.get("error") is not None:
            self.failed = True
            self.terminal = True
            nested: Final = response.get("error") if isinstance(response, dict) else event.get("error")
            error: Final = nested if isinstance(nested, dict) else event
            self.error_info = MappingProxyType(
                {
                    key: error[key]
                    for key in ("code", "type", "resets_in_seconds", "resets_at", "retry_after", "retry_after_seconds")
                    if key in error
                }
            )
            from litellm.proxy.management_endpoints.account_pool_signature import signature_error

            self.signature_rejected = signature_error(error)
            from litellm.proxy.management_endpoints.account_pool_failover import previous_response_missing

            code: Final = (
                "previous_response_not_found" if previous_response_missing(error) else error.get("code") or error.get("type")
            )
            self.error_code = code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) else None
            error_type: Final = error.get("type")
            self.error_type = (
                error_type
                if isinstance(error_type, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", error_type)
                else None
            )
            self.error_status = (
                429
                if self.error_code
                in (
                    "rate_limit_exceeded",
                    "rate_limit_error",
                    "insufficient_quota",
                    "quota_exceeded",
                    "quota_exhausted",
                    "usage_limit_reached",
                )
                else 401
                if self.error_code in ("authentication_error", "invalid_api_key")
                else 400
                if self.error_code
                in (
                    "invalid_request_error",
                    "invalid_request",
                    "context_length_exceeded",
                    "invalid_prompt",
                    "thinking_signature_invalid",
                    "invalid_encrypted_content",
                    "previous_response_not_found",
                    "content_policy_violation",
                )
                or self.error_type == "invalid_request_error"
                else 503
                if self.error_code in ("server_is_overloaded", "overloaded_error", "overloaded")
                else 502
            )
