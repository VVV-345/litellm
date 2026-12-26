/** 本文件验证完整会话阅读时的历史去重和不同流式协议的回复提取。 */
import { describe, expect, it } from "vitest";
import {
  currentConversationInput,
  conversationInput,
  conversationOutput,
  filterCleanBlocks,
  formatCleanSessionMarkdown,
  requestInstructions,
  requestMessages,
  responseText,
  summarizeHiddenTools,
  userPromptSignature,
} from "./logConversation";
import type { FullLogRecord } from "./fullLogsApi";

describe("account pool conversations", () => {
  it("keeps every WebSocket response without duplicate terminal frames and reads developer prompts", () => {
    expect(
      responseText([
        { response: { id: "one", output: [{ content: "first answer" }] } },
        { response: { id: "two", output: [{ content: "second answer" }] } },
        { response: { id: "two", output: [{ content: "second answer" }] } },
      ]),
    ).toBe("first answer\n\nsecond answer");
    expect(
      requestInstructions({
        messages: [
          { role: "system", content: "system prompt" },
          { role: "developer", content: "developer prompt" },
          { role: "user", content: "question" },
        ],
      }),
    ).toBe("system prompt\n\ndeveloper prompt");
  });
  it("shows only the current turn while keeping tool results", () => {
    expect(
      requestMessages({
        messages: [
          { role: "system", content: "system instruction" },
          { role: "user", content: "old question" },
          { role: "assistant", content: "old answer" },
          { role: "user", content: "new question" },
          { role: "tool", content: "tool output" },
        ],
      }),
    ).toEqual([
      { role: "user", content: "new question" },
      { role: "tool", content: "tool output" },
    ]);
  });
  it("joins partial chat output and prefers final Responses output without duplication", () => {
    expect(
      responseText(
        'data: {"choices":[{"delta":{"content":"你好"}}]}\n\ndata: {"choices":[{"delta":{"content":"世界"}}]}\n\n',
      ),
    ).toBe("你好世界");
    expect(
      responseText(
        'data: {"type":"response.output_text.delta","delta":"你好"}\n\ndata: {"type":"response.completed","response":{"output":[{"type":"message","content":[{"type":"output_text","text":"你好世界"}]}]}}\n\n',
      ),
    ).toBe("你好世界");
  });
  it("reads native message deltas and plain response input", () => {
    expect(responseText('data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"回复"}}\n\n')).toBe(
      "回复",
    );
    expect(requestMessages({ input: "输入" })).toEqual([{ role: "user", content: "输入" }]);
  });
});

describe("Responses stream recovery", () => {
  const created = (id: string) => ({ type: "response.created", response: { id, output: [] } });
  const delta = (text: string) => ({ type: "response.output_text.delta", delta: text });

  it.each(["disconnect", "response.incomplete", "response.failed", "response.completed"])(
    "keeps partial text through %s without treating empty output as final",
    (end) => {
      const events = [created("first"), delta("已收到"), delta("部分回答")];
      const frames = end === "disconnect" ? events : [...events, { type: end, response: { id: "first", output: [] } }];
      const sse = frames.map((frame) => `data: ${JSON.stringify(frame)}\n\n`).join("");

      expect(responseText(sse)).toBe("已收到部分回答");
      expect(conversationOutput(sse)).toEqual([
        { role: "assistant", blocks: [{ kind: "text", text: "已收到部分回答" }] },
      ]);
    },
  );

  it("does not erase a partial answer with an empty message placeholder", () => {
    const events = [
      created("first"),
      delta("partial"),
      { type: "response.incomplete", response: { id: "first", output: [{ type: "message", content: [] }] } },
    ];

    expect(conversationOutput(events)).toEqual([{ role: "assistant", blocks: [{ kind: "text", text: "partial" }] }]);
    expect(responseText(events)).toBe("partial");
  });

  it("keeps interrupted turns separate and prefers only the last usable final for the same ID", () => {
    const events = [
      created("replaced"),
      delta(""),
      created("one"),
      delta("partial"),
      created("two"),
      delta("draft"),
      { type: "response.completed", response: { id: "two", output: [{ content: "old" }] } },
      { type: "response.completed", response: { id: "two", output: [{ content: "final" }] } },
      { type: "response.incomplete", response: { id: "two", output: [] } },
      { ...delta("third"), response_id: "three" },
      { ...delta("fourth"), response_id: "four" },
    ];

    expect(conversationOutput(events)).toEqual(
      ["partial", "final", "third", "fourth"].map((text) => ({ role: "assistant", blocks: [{ kind: "text", text }] })),
    );
    expect(responseText(events)).toBe("partial\n\nfinal\n\nthird\n\nfourth");
  });

  it("preserves a tool-only stream even with an empty terminal frame", () => {
    const events = [
      created("tool"),
      { type: "response.output_item.added", item: { type: "function_call", call_id: "call", name: "search" } },
      { type: "response.function_call_arguments.delta", delta: '{"q":1}' },
      { type: "response.incomplete", response: { id: "tool", output: [] } },
    ];

    expect(conversationOutput(events)).toMatchObject([
      { role: "assistant", blocks: [{ kind: "tool_call", id: "call", name: "search", data: { q: 1 } }] },
    ]);
    expect(responseText(events)).toContain("本次无文本回复");
  });
});

it("preserves native tool arguments across stream chunks without stale empty input", () => {
  const messages = conversationOutput([
    { type: "content_block_start", index: 0, content_block: { type: "thinking", thinking: "" } },
    { type: "content_block_delta", index: 0, delta: { type: "thinking_delta", thinking: "reason" } },
    {
      type: "content_block_start",
      index: 1,
      content_block: { type: "tool_use", name: "lookup", id: "call-1", input: {} },
    },
    { type: "content_block_delta", index: 1, delta: { type: "input_json_delta", partial_json: '{"q":' } },
    { type: "content_block_delta", index: 1, delta: { type: "input_json_delta", partial_json: '"value"}' } },
  ]);
  expect(messages).toEqual([
    {
      role: "assistant",
      blocks: [
        { kind: "thinking", text: "reason", name: undefined, id: undefined },
        { kind: "tool_call", text: '{"q":"value"}', name: "lookup", id: "call-1", data: { q: "value" } },
      ],
    },
  ]);
});

it("preserves chat tool identities and Responses terminal output without duplication", () => {
  expect(
    conversationOutput([
      {
        choices: [
          { delta: { tool_calls: [{ index: 0, id: "call", function: { name: "search", arguments: '{"x":' } }] } },
        ],
      },
      { choices: [{ delta: { tool_calls: [{ index: 0, function: { arguments: "1}" } }] } }] },
    ])[0].blocks[0],
  ).toMatchObject({ kind: "tool_call", id: "call", name: "search", data: { x: 1 } });
  const terminal = {
    type: "response.completed",
    response: {
      id: "resp",
      output: [
        { type: "function_call", name: "search", call_id: "call", arguments: '{"x":1}' },
        { type: "message", role: "assistant", content: [{ type: "output_text", text: "done" }] },
      ],
    },
  };
  const output = conversationOutput([{ type: "response.output_text.delta", delta: "done" }, terminal, terminal]);
  expect(output).toHaveLength(2);
  expect(output[0].blocks[0]).toMatchObject({ kind: "tool_call", id: "call", name: "search" });
  expect(output[1].blocks).toEqual([{ kind: "text", text: "done" }]);
});

it("keeps system history and tool results, labels encrypted reasoning without inventing text", () => {
  const messages = conversationInput({
    instructions: "system",
    input: [
      { role: "user", content: "question" },
      { type: "reasoning", encrypted_content: "secret", summary: [] },
      { type: "function_call_output", call_id: "call", output: "result" },
    ],
  });
  expect(messages.map((message) => message.role)).toEqual(["system", "user", "assistant", "tool"]);
  expect(messages[2].blocks[0].kind).toBe("other");
  expect(JSON.stringify(messages)).not.toContain("secret");
  expect(messages[3].blocks[0]).toMatchObject({ kind: "tool_result", id: "call", text: "result" });
});

it("keeps the user question and tool call in the current turn after native tool results", () => {
  const input = conversationInput({
    messages: [
      { role: "user", content: "question" },
      { role: "assistant", content: [{ type: "tool_use", name: "search", id: "call", input: {} }] },
      { role: "user", content: [{ type: "tool_result", tool_use_id: "call", content: "result" }] },
    ],
  });
  expect(currentConversationInput(input)).toHaveLength(3);
  expect(currentConversationInput(input)[0].blocks[0].text).toBe("question");
});

describe("logConversation clean helpers", () => {
  const makeRecord = (id: string, startedAt: string, request: unknown, response: unknown): FullLogRecord =>
    ({
      event_id: id,
      request_id: id,
      card_id: "card-1",
      account_id: "acc-1",
      key_id: "key-1",
      session_id: "sess-1",
      started_at: startedAt,
      finished_at: startedAt,
      model: "gpt-6.3-astra",
      requested_model: "gpt-6.3-astra",
      attempt: 1,
      transport: "sse",
      incomplete: false,
      truncated: false,
      skip_failed: false,
      result: {
        lease_id: id,
        http_status: 200,
        response_completed: true,
        model_cooldown_seconds: 0,
        retry_after_seconds: 0,
        cost_source: "unknown",
        full_log_state: "stored",
        method: "POST",
        retryable: false,
        switched_account: false,
        stage: "response",
        spend_sync_state: "synced",
        endpoint: "/v1/chat/completions",
        message: "ok",
        input_tokens: 10,
        output_tokens: 5,
        cost_usd: 0.001,
      },
      request,
      response,
    }) as FullLogRecord;

  const turn1 = makeRecord(
    "r1",
    "2026-12-25T10:00:00Z",
    { messages: [{ role: "user", content: "修复登录问题" }] },
    {
      choices: [
        {
          message: {
            role: "assistant",
            content: "",
            tool_calls: [{ id: "c1", function: { name: "read_file", arguments: '{"path":"a.ts"}' } }],
          },
        },
      ],
    },
  );
  const turn2 = makeRecord(
    "r2",
    "2026-12-25T10:00:05Z",
    {
      messages: [
        { role: "system", content: "You are a helper" },
        { role: "user", content: "修复登录问题" },
        { role: "tool", tool_call_id: "c1", content: "file content" },
      ],
    },
    {
      choices: [
        {
          message: {
            role: "assistant",
            content: "",
            tool_calls: [{ id: "c2", function: { name: "edit_file", arguments: '{"path":"a.ts"}' } }],
          },
        },
      ],
    },
  );
  const turn3 = makeRecord(
    "r3",
    "2026-12-25T10:00:10Z",
    {
      messages: [
        { role: "user", content: "  修复登录问题  " },
        { role: "tool", tool_call_id: "c2", content: "ok" },
      ],
    },
    {
      choices: [
        {
          message: {
            role: "assistant",
            reasoning_content: "internal reasoning",
            content: "已修复登录问题。",
          },
        },
      ],
    },
  );

  it("matches repeated user prompt signatures across tool-loop requests", () => {
    const sig1 = userPromptSignature(conversationInput(turn1.request));
    const sig2 = userPromptSignature(conversationInput(turn2.request));
    const sig3 = userPromptSignature(conversationInput(turn3.request));
    expect(sig1).toBe("修复登录问题");
    expect(sig2).toBe(sig1);
    expect(sig3).toBe(sig1);
  });

  it("counts hidden tool calls and filters out tool/thinking blocks in clean mode", () => {
    expect(summarizeHiddenTools(conversationOutput(turn1.response))).toEqual({ count: 1, names: ["read_file"] });
    expect(summarizeHiddenTools(conversationOutput(turn2.response))).toEqual({ count: 1, names: ["edit_file"] });
    const turn3Out = conversationOutput(turn3.response);
    expect(filterCleanBlocks(turn3Out[0].blocks, false).map((b) => b.kind)).toEqual(["text"]);
    expect(filterCleanBlocks(turn3Out[0].blocks, true).map((b) => b.kind)).toEqual(["text", "thinking"]);
  });

  it("exports clean session markdown without repeated prompts, system instructions, or tool payloads", () => {
    const md = formatCleanSessionMarkdown([turn3, turn1, turn2], false);
    expect(md.match(/### 用户/g)).toHaveLength(1);
    expect(md).toContain("修复登录问题");
    expect(md).toContain("已修复登录问题。");
    expect(md).not.toContain("You are a helper");
    expect(md).not.toContain("read_file");
    expect(md).not.toContain("edit_file");
    expect(md).not.toContain("internal reasoning");
  });

  it("keeps consecutive identical independent user prompts and separates distinct attachments", () => {
    const first = makeRecord(
      "u1",
      "2026-09-16T12:00:00Z",
      { messages: [{ role: "user", content: "继续" }] },
      { choices: [{ message: { role: "assistant", content: "第一段输出" } }] },
    );
    const second = makeRecord(
      "u2",
      "2026-09-16T12:00:05Z",
      { messages: [{ role: "user", content: "继续" }] },
      { choices: [{ message: { role: "assistant", content: "第二段输出" } }] },
    );
    const md = formatCleanSessionMarkdown([first, second], false);
    expect(md.match(/### 用户/g)).toHaveLength(2);
    expect(md).toContain("第一段输出");
    expect(md).toContain("第二段输出");

    const imageA = userPromptSignature([
      {
        role: "user",
        blocks: [
          { kind: "text", text: "看图" },
          { kind: "attachment", name: "a.png", text: "image-a" },
        ],
      },
    ]);
    const imageB = userPromptSignature([
      {
        role: "user",
        blocks: [
          { kind: "text", text: "看图" },
          { kind: "attachment", name: "b.png", text: "image-b" },
        ],
      },
    ]);
    expect(imageA).not.toBe(imageB);
  });

  it("keeps identical independent user turn after a previous tool_call when no tool_result exists", () => {
    const withToolCall = makeRecord(
      "tc1",
      "2026-09-16T12:10:00Z",
      { messages: [{ role: "user", content: "继续" }] },
      {
        choices: [
          {
            message: {
              role: "assistant",
              content: "",
              tool_calls: [{ id: "call-1", function: { name: "read_file", arguments: "{}" } }],
            },
          },
        ],
      },
    );
    const independentFollowup = makeRecord(
      "tc2",
      "2026-09-16T12:10:05Z",
      { messages: [{ role: "user", content: "继续" }] },
      { choices: [{ message: { role: "assistant", content: "新的独立回复" } }] },
    );
    const md = formatCleanSessionMarkdown([withToolCall, independentFollowup], false);
    expect(md.match(/### 用户/g)).toHaveLength(2);
    expect(md).toContain("新的独立回复");
  });
});
