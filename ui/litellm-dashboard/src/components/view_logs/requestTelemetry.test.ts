import { describe, expect, it } from "vitest";
import type { LogEntry } from "./columns";
import { buildOpenCodeEventJson, extractRequestTelemetry, formatDurationCompact } from "./requestTelemetry";

const baseLog = (overrides: Partial<LogEntry> = {}): LogEntry => ({
  request_id: "01a2a2e2-b21b-75c8-b82f-109dbc3f5e4a",
  api_key: "key-1",
  team_id: "team-1",
  model: "kimi-k3.2-flash",
  model_id: "model-1",
  custom_llm_provider: "opencode",
  call_type: "acompletion",
  spend: 0,
  total_tokens: 3879,
  prompt_tokens: 53,
  completion_tokens: 3826,
  startTime: "2026-12-23T12:31:35.451Z",
  endTime: "2026-12-23T12:32:06.424Z",
  completionStartTime: "2026-12-23T12:31:37.337Z",
  request_duration_ms: 30973,
  cache_hit: "false",
  session_id: "ses_73f92d41808a49",
  user: "acc_01",
  messages: [],
  response: { choices: [{ finish_reason: "stop" }] },
  ...overrides,
});

describe("requestTelemetry", () => {
  it("extracts full telemetry and strips sensitive headers from requestHeaders", () => {
    const log = baseLog({
      metadata: {
        status: "success",
        additional_usage_values: {
          cache_creation_input_tokens: 10240,
          completion_tokens_details: { reasoning_tokens: 2567 },
        },
        request_telemetry: {
          path: "/inference/go/openai/v1/chat/completions",
          method: "POST",
          stream: true,
          protocol: "openai-chat",
          http_status_code: 200,
          finish_reason: "stop",
          user_agent: "deepseek-harness/0.2.2",
          request_headers: {
            accept: "application/json",
            "content-type": "application/json",
            "x-opencode-session": "ses_73f92d41808a49",
            authorization: "Bearer secret",
            "x-api-key": "sk-secret",
            cookie: "session=secret",
          },
        },
      },
    });
    const telemetry = extractRequestTelemetry(log);
    expect(telemetry.outcome).toBe("succeeded");
    expect(telemetry.httpStatus).toBe(200);
    expect(telemetry.finishReason).toBe("stop");
    expect(telemetry.path).toBe("/inference/go/openai/v1/chat/completions");
    expect(telemetry.method).toBe("POST");
    expect(telemetry.stream).toBe(true);
    expect(telemetry.protocol).toBe("openai-chat");
    expect(telemetry.ttftMs).toBe(1886);
    expect(telemetry.reasoningTokens).toBe(2567);
    expect(telemetry.cacheWriteTokens).toBe(10240);
    expect(telemetry.requestHeaders).toEqual({
      accept: "application/json",
      "content-type": "application/json",
      "x-opencode-session": "ses_73f92d41808a49",
    });

    const json = buildOpenCodeEventJson(log);
    expect(json.event.id).toBe(log.request_id);
    expect(json.event.statusCode).toBe(200);
    expect(json.event.reasoningTokens).toBe(2567);
    expect(json.event.finish).toEqual({ reason: "stop" });
    expect(json.event.requestHeaders).not.toHaveProperty("authorization");
    expect(json.event.attemptCount).toBe(1);
  });

  it("falls back cleanly for legacy logs and failed status codes", () => {
    const failed = baseLog({
      call_type: "anthropic_messages",
      response: {},
      metadata: {
        status: "failure",
        error_information: {
          error_code: "403",
          error_class: "PermissionDeniedError",
          error_message: "Account disabled",
        },
      },
    });
    const telemetry = extractRequestTelemetry(failed);
    expect(telemetry.outcome).toBe("failed");
    expect(telemetry.httpStatus).toBe(403);
    expect(telemetry.protocol).toBe("anthropic-messages");
    expect(telemetry.errorClass).toBe("PermissionDeniedError");
    expect(telemetry.errorMessage).toBe("Account disabled");
    expect(formatDurationCompact(30973)).toBe("30.97 s");
  });
});
