/** 本文件从三种上游响应结构提取本轮可读消息，并提供纯净对话去重与导出工具。 */
import type { FullLogRecord } from "./fullLogsApi";
type ObjectValue = Record<string, unknown>;
const object = (value: unknown): ObjectValue =>
  value && typeof value === "object" && !Array.isArray(value) ? (value as ObjectValue) : {};
const array = (value: unknown): unknown[] => (Array.isArray(value) ? value : []);
export const readableContent = (value: unknown): string => {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(readableContent).filter(Boolean).join("\n");
  const item = object(value);
  if (typeof item.text === "string") return item.text;
  if (item.content != null) return readableContent(item.content);
  return value == null ? "" : JSON.stringify(value, null, 2);
};

export function protocolEvents(value: unknown): ObjectValue[] {
  if (Array.isArray(value)) return value.flatMap(protocolEvents);
  if (typeof value !== "string") return [object(value)];
  try {
    const parsed: unknown = JSON.parse(value);
    return Array.isArray(parsed) ? parsed.flatMap(protocolEvents) : [object(parsed)];
  } catch {
    /* SSE bodies are parsed frame by frame below. */
  }
  return value.split(/\r?\n/).flatMap((line) => {
    const raw = line.startsWith("data:") ? line.slice(5).trim() : line.trim();
    try {
      return [object(JSON.parse(raw))];
    } catch {
      return [];
    }
  });
}

export type ConversationBlock = {
  kind: "text" | "thinking" | "tool_call" | "tool_result" | "attachment" | "other";
  text: string;
  name?: string;
  id?: string;
  data?: unknown;
};
export type ConversationMessage = { role: string; blocks: ConversationBlock[] };

function contentBlocks(value: unknown): ConversationBlock[] {
  if (typeof value === "string") return value ? [{ kind: "text", text: value }] : [];
  if (Array.isArray(value)) return value.flatMap(contentBlocks);
  const block = object(value);
  const type = String(block.type ?? "");
  if (["text", "input_text", "output_text", "summary_text"].includes(type))
    return [{ kind: "text", text: String(block.text ?? "") }];
  if (type === "thinking") return [{ kind: "thinking", text: String(block.thinking ?? "") }];
  if (type === "redacted_thinking" || (type === "reasoning" && !readableContent(block.summary)))
    return [{ kind: "other", text: "上游仅返回加密推理，无法还原为思考文本", data: { type: "unavailable_reasoning" } }];
  if (type === "reasoning") return [{ kind: "thinking", text: readableContent(block.summary) }];
  if (["tool_use", "function_call", "custom_tool_call"].includes(type))
    return [
      {
        kind: "tool_call",
        text: readableContent(block.arguments ?? block.input),
        name: String(block.name ?? "工具"),
        id: String(block.call_id ?? block.id ?? ""),
        data: block.arguments ?? block.input,
      },
    ];
  if (["tool_result", "function_call_output", "custom_tool_call_output"].includes(type))
    return [
      {
        kind: "tool_result",
        text: readableContent(block.output ?? block.content),
        id: String(block.call_id ?? block.tool_use_id ?? ""),
        data: block.output ?? block.content,
      },
    ];
  if (["image", "image_url", "input_image", "input_audio", "audio", "document", "input_file", "file"].includes(type))
    return [
      {
        kind: "attachment",
        text: `${type} · ${String(block.filename ?? block.title ?? "附件；内联数据可能未保存")}`,
        data: block,
      },
    ];
  if (block.content != null) return contentBlocks(block.content);
  return value == null ? [] : [{ kind: "other", text: readableContent(value), data: value }];
}

function conversationMessage(value: unknown, fallback = "assistant"): ConversationMessage {
  const item = object(value);
  if (["function_call_output", "custom_tool_call_output"].includes(String(item.type)))
    return { role: "tool", blocks: contentBlocks(item) };
  const role = String(item.role ?? fallback);
  if (role === "tool" || role === "function")
    return {
      role: "tool",
      blocks: [
        {
          kind: "tool_result",
          text: readableContent(item.content),
          id: String(item.tool_call_id ?? item.name ?? ""),
          data: item.content,
        },
      ],
    };
  return {
    role,
    blocks: [
      ...contentBlocks(item.content ?? (item.type ? item : undefined)),
      ...contentBlocks(item.thinking_blocks),
      ...(item.reasoning_content ? [{ kind: "thinking" as const, text: String(item.reasoning_content) }] : []),
      ...array(item.tool_calls).map((call): ConversationBlock => {
        const tool = object(call);
        const fn = object(tool.function);
        return {
          kind: "tool_call",
          id: String(tool.id ?? ""),
          name: String(fn.name ?? "工具"),
          text: readableContent(fn.arguments),
          data: fn.arguments,
        };
      }),
    ],
  };
}

export function conversationInput(value: unknown): ConversationMessage[] {
  return protocolEvents(value).flatMap((event) => {
    const body = object(event.response ?? event);
    const instructions = body.instructions ?? body.system;
    const input = body.messages ?? body.input;
    return [
      ...(instructions ? [{ role: "system", blocks: contentBlocks(instructions) }] : []),
      ...(typeof input === "string"
        ? [{ role: "user", blocks: contentBlocks(input) }]
        : array(input).map((item) =>
            conversationMessage(
              item,
              ["reasoning", "function_call", "custom_tool_call"].includes(String(object(item).type))
                ? "assistant"
                : "user",
            ),
          )),
    ];
  });
}

function responseTurns(events: ObjectValue[]) {
  type Turn = { id?: unknown; events: ObjectValue[]; final?: { output: unknown[]; messages: ConversationMessage[] } };
  const turns: Turn[] = [];
  const byId = new Map<unknown, Turn>();
  let current: Turn | undefined;
  for (const event of events) {
    const type = String(event.type ?? "");
    const response = object(event.response ?? event);
    if (!type.startsWith("response.") && !Array.isArray(response.output)) continue;

    // 增量通常不带响应 ID，截断的日志有时要到终帧才知道当前轮的 ID。
    const id = event.response_id ?? response.id;
    if (type === "response.created" || (id && current?.id && current.id !== id)) current = undefined;
    current = byId.get(id) ?? current;
    if (!current) {
      current = { events: [] };
      turns.push(current);
    }
    if (id) {
      current.id = id;
      byId.set(id, current);
    }
    if (["response.created", "response.in_progress", "response.queued"].includes(type)) continue;
    if (
      !Array.isArray(response.output) &&
      !["response.completed", "response.incomplete", "response.failed", "response.cancelled"].includes(type)
    ) {
      current.events.push(event);
      continue;
    }
    const output = array(response.output);
    const messages = output
      .map((item) => conversationMessage(item))
      .filter((message) => message.blocks.some((block) => block.kind !== "text" || block.text));
    if (messages.length) current.final = { output, messages };
    current = undefined;
  }
  return turns;
}

export function conversationOutput(value: unknown): ConversationMessage[] {
  const events = protocolEvents(value);
  const turns = responseTurns(events);
  if (turns.length) return turns.flatMap((turn) => turn.final?.messages ?? streamMessages(turn.events));
  const chat = events
    .flatMap((event) => array(event.choices))
    .map((choice) => object(choice).message)
    .filter(Boolean);
  if (chat.length) return chat.map((item) => conversationMessage(item));
  const native = events.filter((event) => event.type === "message" && Array.isArray(event.content));
  if (native.length) return native.map((event) => conversationMessage(event));
  return streamMessages(events);
}

function streamMessages(events: ObjectValue[]): ConversationMessage[] {
  const blocks = new Map<string, ConversationBlock>();
  const append = (key: string, block: ConversationBlock) => {
    const previous = blocks.get(key);
    blocks.set(
      key,
      previous
        ? {
            ...previous,
            ...block,
            text: previous.text + block.text,
            name: block.name || previous.name,
            id: block.id || previous.id,
          }
        : block,
    );
  };
  for (const event of events) {
    const delta = object(event.delta);
    const index = String(event.output_index ?? event.index ?? 0);
    if (event.type === "response.output_item.done") {
      const item = object(event.item);
      const parsed = conversationMessage(item);
      for (const [blockIndex, block] of parsed.blocks.entries()) blocks.set(`responses:${index}:${blockIndex}`, block);
    } else if (event.type === "response.output_text.delta" && typeof event.delta === "string" && event.delta) {
      append(`responses:${index}:${String(event.content_index ?? 0)}`, {
        kind: "text",
        text: event.delta,
      });
    } else if (event.type === "response.function_call_arguments.delta") {
      append(`responses:${index}:0`, { kind: "tool_call", text: String(event.delta ?? "") });
    } else if (event.type === "response.output_item.added") {
      const item = object(event.item);
      if (["function_call", "custom_tool_call"].includes(String(item.type)))
        blocks.set(`responses:${index}:0`, contentBlocks(item)[0]);
    } else if (event.type === "response.reasoning_summary_text.delta") {
      append(`responses:${index}:${String(event.summary_index ?? 0)}`, {
        kind: "thinking",
        text: String(event.delta ?? ""),
      });
    } else if (event.type === "content_block_start") {
      const block = contentBlocks(event.content_block)[0];
      if (block)
        blocks.set(`anthropic:${index}`, {
          ...block,
          text: block.kind === "tool_call" && block.text === "{}" ? "" : block.text,
        });
    } else if (event.type === "content_block_delta") {
      if (delta.type === "text_delta") append(`anthropic:${index}`, { kind: "text", text: String(delta.text ?? "") });
      if (delta.type === "thinking_delta")
        append(`anthropic:${index}`, { kind: "thinking", text: String(delta.thinking ?? "") });
      if (delta.type === "input_json_delta")
        append(`anthropic:${index}`, { kind: "tool_call", text: String(delta.partial_json ?? "") });
    }
    for (const choice of array(event.choices)) {
      const entry = object(choice);
      const change = object(entry.delta);
      const key = `chat:${String(entry.index ?? 0)}`;
      if (change.content) append(key, { kind: "text", text: readableContent(change.content) });
      if (change.reasoning_content)
        append(`${key}:thinking`, { kind: "thinking", text: String(change.reasoning_content) });
      for (const raw of array(change.tool_calls)) {
        const call = object(raw);
        const fn = object(call.function);
        append(`${key}:tool:${String(call.index ?? 0)}`, {
          kind: "tool_call",
          text: String(fn.arguments ?? ""),
          name: typeof fn.name === "string" ? fn.name : undefined,
          id: typeof call.id === "string" ? call.id : undefined,
        });
      }
    }
  }
  const parsed = [...blocks.values()].map((block) => {
    if (block.kind !== "tool_call") return block;
    try {
      return { ...block, data: JSON.parse(block.text) as unknown };
    } catch {
      return { ...block, data: block.text };
    }
  });
  return parsed.length ? [{ role: "assistant", blocks: parsed }] : [];
}

export function currentConversationInput(messages: ConversationMessage[]): ConversationMessage[] {
  const lastUser = messages.findLastIndex(
    (message) => message.role === "user" && message.blocks.some((block) => block.kind !== "tool_result"),
  );
  return lastUser < 0
    ? messages.filter((message) => !["system", "developer"].includes(message.role))
    : messages.slice(lastUser);
}

export function requestMessages(value: unknown): { role: string; content: string }[] {
  if (Array.isArray(value)) return value.flatMap((event) => requestMessages(object(event).response ?? event));
  const body = object(value);
  const messages = array(body.messages ?? body.input);
  const lastUser = messages.map((item) => object(item).role).lastIndexOf("user");
  const current = lastUser >= 0 ? messages.slice(lastUser) : messages;
  if (current.length)
    return current.map((item) => ({
      role: String(object(item).role ?? "工具"),
      content: readableContent(object(item).content ?? item),
    }));
  if (typeof body.input === "string") return [{ role: "user", content: body.input }];
  if (typeof value === "string")
    return protocolEvents(value).flatMap((event) => requestMessages(event.response ?? event));
  return [];
}

export function requestInstructions(value: unknown): string {
  return protocolEvents(value)
    .flatMap((event) => {
      const body = object(event.response ?? event);
      return [
        body.instructions,
        body.system,
        ...array(body.messages ?? body.input)
          .filter((item) => ["system", "developer"].includes(String(object(item).role)))
          .map((item) => object(item).content),
      ];
    })
    .map(readableContent)
    .filter(Boolean)
    .join("\n\n");
}

export function responseText(value: unknown): string {
  const events = protocolEvents(value);
  const answers = responseTurns(events)
    .map((turn) => {
      if (turn.final) return readableContent(turn.final.output);
      return streamMessages(turn.events)
        .flatMap((message) => message.blocks)
        .filter((block) => block.kind === "text")
        .map((block) => block.text)
        .join("");
    })
    .filter(Boolean);
  if (answers.length) return answers.join("\n\n");
  const complete = events
    .flatMap((event) => array(event.choices))
    .map((choice) => object(choice).message)
    .filter(Boolean);
  if (complete.length) return complete.map((message) => readableContent(object(message).content ?? message)).join("\n");
  const chunks = events
    .flatMap((event) => {
      if (event.type === "content_block_delta") return [String(object(event.delta).text ?? "")];
      return array(event.choices).map((choice) => String(object(object(choice).delta).content ?? ""));
    })
    .join("");
  return chunks || readableContent(object(value).content) || "本次无文本回复；可在原始记录中查看工具调用或错误";
}

function normalizePromptText(value: string): string {
  return value.trim().replace(/\s+/g, " ");
}

/** 提取本轮最后一条非工具结果用户消息的归一化指纹，用于跨请求去重。 */
export function userPromptSignature(messages: readonly ConversationMessage[]): string | null {
  const current = currentConversationInput([...messages]);
  const userMessage = current.find(
    (message) => message.role === "user" && message.blocks.some((block) => block.kind !== "tool_result"),
  );
  if (!userMessage) return null;
  const text = userMessage.blocks
    .filter((block) => block.kind === "text" || block.kind === "attachment")
    .map((block) => (block.kind === "attachment" ? `[attachment:${block.name ?? ""}:${block.text}]` : block.text))
    .filter(Boolean)
    .join(" ");
  const normalized = normalizePromptText(text);
  return normalized || null;
}

/** 判断当前请求是否为上一轮工具调用后的续跑，仅此时去重重复的用户提问。 */
export function isToolContinuationTurn(previousResponse: unknown, currentRequest: unknown): boolean {
  const currentInputs = currentConversationInput(conversationInput(currentRequest));
  if (
    currentInputs.some(
      (message) => message.role === "tool" || message.blocks.some((block) => block.kind === "tool_result"),
    )
  ) {
    return true;
  }
  const previousOutputs = conversationOutput(previousResponse);
  return previousOutputs.some((message) => message.blocks.some((block) => block.kind === "tool_call"));
}

/** 过滤工具调用、工具返回及不可读推理块，仅保留面向阅读的文本/附件（及可选思考）。 */
export function filterCleanBlocks(
  blocks: readonly ConversationBlock[],
  showThinking: boolean,
): ConversationBlock[] {
  return blocks.filter((block) => {
    if (block.kind === "text") return Boolean(block.text);
    if (block.kind === "attachment") return true;
    if (block.kind === "thinking") return showThinking && Boolean(block.text);
    return false;
  });
}

/** 统计被隐藏的工具调用次数与去重工具名称。 */
export function summarizeHiddenTools(messages: readonly ConversationMessage[]): {
  count: number;
  names: string[];
} {
  let count = 0;
  const seenNames = new Set<string>();
  for (const message of messages) {
    for (const block of message.blocks) {
      if (block.kind === "tool_call") {
        count += 1;
        if (block.name) seenNames.add(block.name);
      }
    }
  }
  return { count, names: [...seenNames] };
}

/** 按时间顺序归并已加载记录，生成去除重复用户提问与工具调用的纯净 Markdown。 */
export function formatCleanSessionMarkdown(
  records: readonly FullLogRecord[],
  showThinking: boolean,
): string {
  const ordered = [...records].sort(
    (left, right) => Date.parse(left.started_at) - Date.parse(right.started_at),
  );
  const sections: string[] = [];
  let lastUserSignature: string | null = null;
  let previousRecord: FullLogRecord | null = null;
  for (const record of ordered) {
    const inputs = conversationInput(record.request);
    const currentInputs = currentConversationInput(inputs);
    const outputs = conversationOutput(record.response);
    const signature = userPromptSignature(inputs);
    const isDuplicateToolPrompt =
      signature !== null &&
      signature === lastUserSignature &&
      previousRecord !== null &&
      isToolContinuationTurn(previousRecord.response, record.request);
    const shouldEmitUser = signature !== null && !isDuplicateToolPrompt;
    if (signature !== null) lastUserSignature = signature;
    previousRecord = record;

    if (shouldEmitUser) {
      const userBody = currentInputs
        .filter((message) => message.role === "user")
        .flatMap((message) => filterCleanBlocks(message.blocks, false))
        .map((block) => block.text)
        .filter(Boolean)
        .join("\n\n");
      if (userBody) sections.push(`### 用户\n\n${userBody}`);
    }

    const assistantParts = outputs
      .filter((message) => message.role === "assistant")
      .flatMap((message) => filterCleanBlocks(message.blocks, showThinking))
      .map((block) => (block.kind === "thinking" ? `> **思考**\n>\n> ${block.text.replace(/\n/g, "\n> ")}` : block.text))
      .filter(Boolean);
    if (assistantParts.length > 0) {
      sections.push(`### 模型（${record.model}）\n\n${assistantParts.join("\n\n")}`);
    }
  }
  return sections.join("\n\n---\n\n");
}
