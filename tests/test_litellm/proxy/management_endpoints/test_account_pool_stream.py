"""排队和元数据帧不算已有输出，真实增量才把门闩打开。"""

from typing import Final

from litellm.proxy.management_endpoints.account_pool_stream import EventStream


def test_queued_and_metadata_stay_meaningless_until_real_output() -> None:
    state: Final = EventStream(responses_api=True)
    state.observe_payload({"type": "response.queued"})
    assert state.meaningful is False
    state.observe_payload({"type": "response.metadata"})
    assert state.meaningful is False
    state.observe_payload({"type": "response.output_text.delta", "delta": "hello"})
    assert state.meaningful is True


def test_completed_response_requires_actual_content_not_an_empty_envelope() -> None:
    from litellm.proxy.management_endpoints.account_pool_stream import completed_response

    assert not completed_response({"status": "completed", "output": [{"type": "message"}]}, responses_api=True)
    assert not completed_response({"choices": [{"message": {"content": []}, "finish_reason": "stop"}]}, responses_api=False)
    for message in ({"refusal": "not available"}, {"audio": {"data": "audio"}}, {"tool_calls": [{"id": "tool"}]}):
        assert completed_response({"choices": [{"message": message, "finish_reason": "stop"}]}, responses_api=False)
    for item in ({"type": "function_call", "name": "read"}, {"type": "image_generation_call", "result": "png"}):
        assert completed_response({"status": "completed", "output": [item]}, responses_api=True)


def test_chat_tool_delta_survives_empty_final_delta_and_usage() -> None:
    stream: Final = EventStream()
    stream.observe_payload({"choices": [{"delta": {"tool_calls": [{"id": "call"}]}}]})
    stream.observe_payload({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    stream.observe_payload({"choices": [], "usage": {"completion_tokens": 12}})
    stream.observe(b"data: [DONE]")
    assert stream.completed and not stream.failed and stream.output_tokens == 12


def test_provisional_id_can_change_only_before_output() -> None:
    stream: Final = EventStream(responses_api=True)
    for identifier in ("provisional", "active"):
        stream.observe_payload({"type": "response.created", "response": {"id": identifier, "output": []}})
    stream.observe_payload({"type": "response.output_text.delta", "delta": "ok"})
    stream.observe_payload({"type": "response.completed", "response": {"id": "active", "status": "completed", "output": []}})
    assert stream.completed and not stream.failed
    conflict: Final = EventStream(responses_api=True)
    conflict.observe_payload({"type": "response.created", "response": {"id": "first"}})
    conflict.observe_payload({"type": "response.output_text.delta", "delta": "ok"})
    conflict.observe_payload({"type": "response.completed", "response": {"id": "other", "status": "completed", "output": []}})
    assert conflict.failed and not conflict.completed and conflict.error_code == "response_id_mismatch"
