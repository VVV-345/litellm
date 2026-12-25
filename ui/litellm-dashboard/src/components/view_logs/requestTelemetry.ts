/** 归一化请求日志遥测字段并组装与 OpenCode Console 一致的结构化事件 JSON。 */
import type { LogEntry } from "./columns";

export interface TelemetryAttemptItem {
  provider?: string;
  model?: string;
  account_id?: string;
  statusCode?: number | null;
  durationMs?: number | null;
  message?: string;
  reason?: string;
}

export interface NormalizedRequestTelemetry {
  outcome: "succeeded" | "failed";
  httpStatus: number | null;
  shortStatusLabel: string;
  errorCode: string | null;
  errorClass: string | null;
  errorMessage: string | null;
  finishReason: string | null;
  path: string | null;
  method: string | null;
  protocol: string | null;
  stream: boolean | null;
  requestedModel: string | null;
  model: string;
  provider: string | null;
  durationMs: number | null;
  ttftMs: number | null;
  inputTokens: number;
  outputTokens: number;
  reasoningTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  cost: number;
  userAgent: string | null;
  requestHeaders: Record<string, string>;
  sessionId: string | null;
  userId: string | null;
  requesterIp: string | null;
  poolRequestId: string | null;
}

const SENSITIVE_HEADER_KEYS = new Set([
  "authorization",
  "proxy-authorization",
  "x-api-key",
  "x-goog-api-key",
  "api-key",
  "cookie",
  "set-cookie",
  "x-litellm-api-key",
]);

const SAFE_HEADER_ALLOWLIST = new Set([
  "accept",
  "content-type",
  "user-agent",
  "x-session-id",
  "x-opencode-session",
  "x-request-id",
  "anthropic-version",
  "openai-beta",
  "x-stainless-lang",
  "x-stainless-os",
  "x-stainless-runtime",
]);

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

function asNonEmptyString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

function asPositiveInt(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.trunc(value) : 0;
}

function coerceHttpStatus(value: unknown): number | null {
  if (typeof value === "number" && Number.isInteger(value) && value >= 100 && value <= 599) return value;
  if (typeof value === "string" && /^\d{3}$/.test(value.trim())) {
    const parsed = Number(value.trim());
    if (parsed >= 100 && parsed <= 599) return parsed;
  }
  return null;
}

function inferProtocol(path: string | null, callType: string): string | null {
  const loweredPath = (path ?? "").toLowerCase();
  const loweredCall = (callType ?? "").toLowerCase();
  if (loweredPath.includes("/chat/completions") || loweredCall === "completion" || loweredCall === "acompletion") {
    return "openai-chat";
  }
  if (loweredPath.includes("/responses") || loweredCall === "responses" || loweredCall === "aresponses") {
    return "openai-responses";
  }
  if (loweredPath.includes("/messages") || loweredCall.includes("anthropic_messages")) {
    return "anthropic-messages";
  }
  if (loweredPath.includes("/embeddings") || loweredCall.includes("embedding")) {
    return "openai-embeddings";
  }
  if (loweredCall.includes("mcp")) return "mcp";
  return callType || null;
}

function inferFinishReason(response: unknown): string | null {
  const record = asRecord(response);
  const choices = record.choices;
  if (Array.isArray(choices) && choices.length > 0) {
    const first = asRecord(choices[0]);
    const finish = asNonEmptyString(first.finish_reason);
    if (finish) return finish;
  }
  const stopReason = asNonEmptyString(record.stop_reason);
  if (stopReason) return stopReason;
  const incomplete = asRecord(record.incomplete_details);
  const incompleteReason = asNonEmptyString(incomplete.reason);
  if (incompleteReason) return incompleteReason;
  if (record.status === "completed") return "stop";
  return null;
}

function sanitizeHeaders(raw: unknown): Record<string, string> {
  const record = asRecord(raw);
  const result: Record<string, string> = {};
  for (const [rawKey, rawValue] of Object.entries(record)) {
    const key = rawKey.toLowerCase();
    if (SENSITIVE_HEADER_KEYS.has(key) || !SAFE_HEADER_ALLOWLIST.has(key)) continue;
    const value = typeof rawValue === "string" ? rawValue.trim() : "";
    if (value) result[key] = value.slice(0, 512);
  }
  return result;
}

function shortStatusText(outcome: "succeeded" | "failed", httpStatus: number | null): string {
  if (outcome === "succeeded") return String(httpStatus ?? 200);
  if (httpStatus === 401) return "401";
  if (httpStatus === 403) return "403";
  if (httpStatus === 429) return "429";
  if (httpStatus != null) return String(httpStatus);
  return "ERR";
}

function parseUrlPath(endpoint: string | null): string | null {
  if (!endpoint) return null;
  if (endpoint.startsWith("/")) return endpoint.split("?")[0] || null;
  try {
    return new URL(endpoint).pathname || null;
  } catch {
    return null;
  }
}

export function extractRequestTelemetry(log: LogEntry): NormalizedRequestTelemetry {
  const metadata = asRecord(log.metadata);
  const telemetry = asRecord(metadata.request_telemetry);
  const errorInfo = asRecord(metadata.error_information);
  const additionalUsage = asRecord(metadata.additional_usage_values);
  const usageObject = asRecord(metadata.usage_object);
  const completionDetails = asRecord(additionalUsage.completion_tokens_details);
  const usageCompletionDetails = asRecord(usageObject.completion_tokens_details);
  const spendMeta = asRecord(metadata.spend_logs_metadata);
  const proxyRequest = asRecord(log.proxy_server_request);

  const failed = metadata.status === "failure" || log.status === "failure";
  const outcome: "succeeded" | "failed" = failed ? "failed" : "succeeded";
  const httpStatus =
    coerceHttpStatus(telemetry.http_status_code) ??
    coerceHttpStatus(metadata.http_status_code) ??
    coerceHttpStatus(errorInfo.error_code) ??
    (outcome === "succeeded" ? 200 : null);

  const path =
    asNonEmptyString(telemetry.path) ??
    parseUrlPath(asNonEmptyString(metadata.endpoint)) ??
    parseUrlPath(asNonEmptyString(log.api_base));
  const method = asNonEmptyString(telemetry.method)?.toUpperCase() ?? (path ? "POST" : null);
  const protocol = asNonEmptyString(telemetry.protocol) ?? inferProtocol(path, log.call_type);

  let stream: boolean | null = null;
  if (typeof telemetry.stream === "boolean") stream = telemetry.stream;
  else if (typeof proxyRequest.stream === "boolean") stream = proxyRequest.stream;

  const startMs = Date.parse(log.startTime);
  const endMs = Date.parse(log.endTime);
  const fallbackDuration = Number.isFinite(startMs) && Number.isFinite(endMs) && endMs >= startMs ? endMs - startMs : null;
  const durationMs = typeof log.request_duration_ms === "number" ? log.request_duration_ms : fallbackDuration;

  const completionStartMs = log.completionStartTime ? Date.parse(log.completionStartTime) : Number.NaN;
  const ttftMs =
    log.completionStartTime &&
    log.completionStartTime !== log.endTime &&
    Number.isFinite(completionStartMs) &&
    Number.isFinite(startMs) &&
    completionStartMs > startMs
      ? completionStartMs - startMs
      : null;

  const reasoningTokens =
    asPositiveInt(telemetry.reasoning_tokens) ||
    asPositiveInt(additionalUsage.reasoning_tokens) ||
    asPositiveInt(completionDetails.reasoning_tokens) ||
    asPositiveInt(usageCompletionDetails.reasoning_tokens);
  const cacheReadTokens = asPositiveInt(additionalUsage.cache_read_input_tokens);
  const cacheWriteTokens = asPositiveInt(additionalUsage.cache_creation_input_tokens);

  const headers = sanitizeHeaders(telemetry.request_headers);
  const userAgent = asNonEmptyString(telemetry.user_agent) ?? asNonEmptyString(metadata.user_agent) ?? headers["user-agent"] ?? null;
  const poolRequestId =
    asNonEmptyString(metadata.account_pool_request_id) ?? asNonEmptyString(spendMeta.account_pool_request_id);

  return {
    outcome,
    httpStatus,
    shortStatusLabel: shortStatusText(outcome, httpStatus),
    errorCode: asNonEmptyString(errorInfo.error_code),
    errorClass: asNonEmptyString(errorInfo.error_class),
    errorMessage: asNonEmptyString(errorInfo.error_message),
    finishReason: asNonEmptyString(telemetry.finish_reason) ?? inferFinishReason(log.response),
    path,
    method,
    protocol,
    stream,
    requestedModel:
      asNonEmptyString(telemetry.requested_model) ??
      asNonEmptyString(metadata.original_model_group) ??
      asNonEmptyString(log.model_group) ??
      (log.model || null),
    model: log.model,
    provider: asNonEmptyString(log.custom_llm_provider),
    durationMs,
    ttftMs,
    inputTokens: asPositiveInt(log.prompt_tokens),
    outputTokens: asPositiveInt(log.completion_tokens),
    reasoningTokens,
    cacheReadTokens,
    cacheWriteTokens,
    cost: typeof log.spend === "number" && Number.isFinite(log.spend) ? log.spend : 0,
    userAgent,
    requestHeaders: headers,
    sessionId: asNonEmptyString(log.session_id),
    userId: asNonEmptyString(log.user) ?? asNonEmptyString(log.end_user),
    requesterIp: asNonEmptyString(log.requester_ip_address) ?? asNonEmptyString(metadata.requester_ip_address),
    poolRequestId,
  };
}

function compactObject(source: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(Object.entries(source).filter(([, value]) => value !== undefined));
}

export function buildOpenCodeEventJson(
  log: LogEntry,
  attempts: readonly TelemetryAttemptItem[] = [],
): { event: Record<string, unknown> } {
  const telemetry = extractRequestTelemetry(log);
  const startMs = Date.parse(log.startTime);
  const endMs = Date.parse(log.endTime);
  const normalizedAttempts =
    attempts.length > 0
      ? attempts
      : [
          compactObject({
            provider: telemetry.provider ?? undefined,
            model: telemetry.model || undefined,
            statusCode: telemetry.httpStatus ?? undefined,
            durationMs: telemetry.durationMs ?? undefined,
          }),
        ];

  return {
    event: compactObject({
      id: log.request_id,
      requestID: log.request_id,
      startedAt: Number.isFinite(startMs) ? startMs : log.startTime,
      finishedAt: Number.isFinite(endMs) ? endMs : log.endTime,
      durationMs: telemetry.durationMs ?? undefined,
      outcome: telemetry.outcome,
      category: "inference",
      protocol: telemetry.protocol ?? undefined,
      path: telemetry.path ?? undefined,
      method: telemetry.method ?? undefined,
      stream: telemetry.stream ?? undefined,
      transport: "http",
      sessionID: telemetry.sessionId ?? undefined,
      userAgent: telemetry.userAgent ?? undefined,
      userID: telemetry.userId ?? undefined,
      requestedModel: telemetry.requestedModel ?? undefined,
      model: telemetry.model || undefined,
      provider: telemetry.provider ?? undefined,
      statusCode: telemetry.httpStatus ?? undefined,
      finish: telemetry.finishReason ? { reason: telemetry.finishReason } : undefined,
      timeToFirstTokenMs: telemetry.ttftMs ?? undefined,
      inputTokens: telemetry.inputTokens,
      outputTokens: telemetry.outputTokens,
      firstTokenAt:
        telemetry.ttftMs != null && Number.isFinite(startMs) ? startMs + telemetry.ttftMs : undefined,
      lastTokenAt: Number.isFinite(endMs) ? endMs : undefined,
      reasoningTokens: telemetry.reasoningTokens,
      cacheReadTokens: telemetry.cacheReadTokens,
      cacheWriteTokens: telemetry.cacheWriteTokens,
      cost: telemetry.cost,
      requesterIp: telemetry.requesterIp ?? undefined,
      error:
        telemetry.outcome === "failed"
          ? compactObject({
              code: telemetry.errorCode ?? undefined,
              class: telemetry.errorClass ?? undefined,
              message: telemetry.errorMessage ?? undefined,
            })
          : undefined,
      requestHeaders: Object.keys(telemetry.requestHeaders).length > 0 ? telemetry.requestHeaders : undefined,
      attemptCount: normalizedAttempts.length,
      attempts: normalizedAttempts,
    }),
  };
}

export function formatDurationCompact(durationMs: number | null): string {
  if (durationMs == null || !Number.isFinite(durationMs) || durationMs < 0) return "-";
  return `${(durationMs / 1000).toFixed(2)} s`;
}

export function formatStreamTimestamp(iso: string, language?: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat(language || undefined, {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(date);
  } catch {
    return iso;
  }
}

export function formatDetailTimestamp(iso: string, language?: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat(language || undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(date);
  } catch {
    return iso;
  }
}
