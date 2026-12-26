/** 本文件验证完整日志按需加载、会话查看及独立清理交互。 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Activity } from "react";
import i18n from "@/i18n";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FullLogsPanel } from "./FullLogsPanel";
import { chooseSelectOption } from "@/../tests/test-utils";
import { clearFullLogs, fullLogStorage, getFullLog, listFullLogs, listFullLogSessions } from "./fullLogsApi";
const mockedFullLogsApi = vi.hoisted(() => ({
  clearFullLogs: vi.fn(),
  fullLogStorage: vi.fn(),
  getFullLog: vi.fn(),
  listFullLogs: vi.fn(),
  listFullLogSessions: vi.fn(),
}));
vi.mock("./fullLogsApi", () => ({
  ...mockedFullLogsApi,
  fullLogSessionsQueryOptions: (
    accessToken: string,
    filters: Record<string, unknown>,
    refreshInterval: number | false = false,
  ) => ({
    queryKey: ["logs", "full-sessions", accessToken, filters],
    queryFn: () => mockedFullLogsApi.listFullLogSessions(accessToken, filters),
    retry: false,
    refetchInterval: refreshInterval,
    refetchIntervalInBackground: false,
  }),
  fullLogsQueryOptions: (
    accessToken: string,
    filters: Record<string, unknown>,
    refreshInterval: number | false = false,
  ) => ({
    queryKey: ["logs", "full-logs", accessToken, filters],
    queryFn: () => mockedFullLogsApi.listFullLogs(accessToken, filters),
    retry: false,
    refetchInterval: refreshInterval,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: refreshInterval !== false,
  }),
}));

const log = {
  event_id: "event-one",
  request_id: "request-one",
  card_id: "card-one",
  account_id: "account-one",
  key_id: "key-one",
  session_id: "session-one",
  started_at: "2026-09-16T12:00:00Z",
  finished_at: "2026-09-16T12:00:01Z",
  model: "model-a",
  requested_model: "alias",
  attempt: 1,
  result: {
    lease_id: "event-one",
    http_status: 499,
    response_completed: false,
    model_cooldown_seconds: 0,
    retry_after_seconds: 0,
    cost_source: "unknown",
    full_log_state: "stored",
    method: "POST",
    retryable: false,
    switched_account: false,
    stage: "response",
    spend_sync_state: "unavailable",
    endpoint: "/v1/responses",
    message: "disconnected",
    input_tokens: 10,
    output_tokens: 4,
    cache_read_input_tokens: 8,
    cost_usd: null,
  },
  transport: "sse",
  incomplete: true,
  skip_failed: false,
  truncated: false,
  request: { input: "private question" },
  response: 'data: {"type":"response.output_text.delta","delta":"partial answer"}\n\n',
} as const;

describe("FullLogsPanel", () => {
  beforeEach(async () => {
    await i18n.changeLanguage("zh-CN");
    vi.resetAllMocks();
    vi.mocked(listFullLogs).mockResolvedValue({
      items: [log],
      has_more: false,
      totals: {
        requests: 1,
        attempts: 1,
        input_tokens: 10,
        output_tokens: 4,
        cache_read_input_tokens: 8,
        cache_creation_input_tokens: 0,
        cost_usd: null,
        unknown_cost_attempts: 1,
      },
    });
    const listFullLogSessionsResult1 = {
      items: [{ ...log, session_title: "测试会话", requests: 2, attempts: 2, last_activity: log.started_at }],
      total: 1,
      has_more: false,
      totals: {
        requests: 2,
        attempts: 2,
        input_tokens: 0,
        output_tokens: 0,
        cache_read_input_tokens: 0,
        cache_creation_input_tokens: 0,
        unknown_cost_attempts: 0,
      },
    };
    vi.mocked(listFullLogSessions).mockResolvedValue(listFullLogSessionsResult1);
    const fullLogStorageResult2 = {
      backend: "sqlite-gzip",
      location: "/full/conversations.sqlite3",
      row_count: 1,
      allocated_bytes: 4096,
    };
    vi.mocked(fullLogStorage).mockResolvedValue(fullLogStorageResult2);
    vi.mocked(getFullLog).mockResolvedValue(log);
    vi.mocked(clearFullLogs).mockResolvedValue({ deleted: 1 });
  });
  afterEach(() => vi.useRealTimers());

  it("polls summaries, pauses while hidden and preserves an unfinished filter on return", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const panel = (visible: boolean) => (
      <QueryClientProvider client={client}>
        <Activity mode={visible ? "visible" : "hidden"}>
          <FullLogsPanel accessToken="admin" environments={[]} />
        </Activity>
      </QueryClientProvider>
    );
    const { rerender, unmount } = render(panel(true));
    await screen.findByRole("button", { name: "测试会话" });
    fireEvent.change(screen.getByRole("textbox", { name: "会话 ID" }), { target: { value: "unfinished" } });
    vi.useFakeTimers();
    vi.mocked(listFullLogSessions).mockClear();
    rerender(panel(false));
    rerender(panel(true));
    await act(() => vi.advanceTimersByTimeAsync(0));
    vi.mocked(listFullLogSessions).mockClear();
    await act(() => vi.advanceTimersByTimeAsync(15000));
    expect(listFullLogSessions).toHaveBeenCalledOnce();
    expect(getFullLog).not.toHaveBeenCalled();
    rerender(panel(false));
    await act(() => vi.advanceTimersByTimeAsync(30000));
    expect(listFullLogSessions).toHaveBeenCalledOnce();
    rerender(panel(true));
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByRole("textbox", { name: "会话 ID" })).toHaveValue("unfinished");
    const count = vi.mocked(listFullLogSessions).mock.calls.length;
    fireEvent.click(screen.getByRole("switch", { name: "实时跟踪" }));
    await act(() => vi.advanceTimersByTimeAsync(30000));
    expect(listFullLogSessions).toHaveBeenCalledTimes(count);
    unmount();
    client.clear();
  });
  const mount = () =>
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <FullLogsPanel accessToken="admin" environments={[]} />
      </QueryClientProvider>,
    );
  it("loads bodies only on demand and marks interrupted output and unknown cost", async () => {
    const user = userEvent.setup();
    mount();
    await screen.findByText("/full/conversations.sqlite3");
    expect(screen.queryByRole("button", { name: "查看会话" })).not.toBeInTheDocument();
    expect(listFullLogs).not.toHaveBeenCalled();
    expect(getFullLog).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "测试会话" }));
    expect(await screen.findByText("private question")).toBeInTheDocument();
    expect(screen.getByText("partial answer")).toBeInTheDocument();
    expect(screen.getByText(/回复未完成/)).toBeInTheDocument();
    expect(screen.getByText("计价未知")).toBeInTheDocument();
  });
  it("filters the conversation and cleans only the selected complete-log range", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "测试会话" }));
    expect(listFullLogs).toHaveBeenLastCalledWith(
      "admin",
      expect.objectContaining({ session_id: "session-one", key_id: "key-one", offset: 0 }),
    );
    await chooseSelectOption(user, screen.getByRole("combobox", { name: "完整日志清理范围" }), "7 天以前");
    await user.click(screen.getByRole("button", { name: "清理" }));
    await user.click(await screen.findByRole("button", { name: "确认清理" }));
    expect(clearFullLogs).toHaveBeenCalledWith("admin", 7);
  });

  it("opens the session as a chronological thread without repeating prior turns", async () => {
    vi.mocked(listFullLogs).mockResolvedValue({
      items: [log, { ...log, event_id: "event-two", request_id: "request-two" }],
      has_more: false,
      totals: {
        requests: 2,
        attempts: 2,
        input_tokens: 0,
        output_tokens: 0,
        cache_read_input_tokens: 0,
        cache_creation_input_tokens: 0,
        unknown_cost_attempts: 0,
      },
    });
    vi.mocked(getFullLog).mockImplementation(async (_, id) => id === "event-one" ? log : {
      ...log, event_id: id, request_id: "request-two",
      request: {
        instructions: "system instructions",
        input: [
          { role: "user", content: "private question" },
          { role: "assistant", content: "partial answer" },
          { role: "user", content: "second question" },
        ],
      },
      response: { output: [{ role: "assistant", content: "second answer" }] },
    });
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "测试会话" }));
    expect(await screen.findByText("private question")).toBeInTheDocument();
    expect(await screen.findByText("second question")).toBeInTheDocument();
    expect(screen.getAllByText("private question")).toHaveLength(1);
    expect(screen.getByText("second answer")).toBeInTheDocument();
    expect(screen.queryByText("system instructions")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /模型输入.*4 条/ }));
    expect(screen.getByRole("region", { name: "模型输入" })).toHaveTextContent("system instructions");
    expect(screen.getAllByText("模型输出")).toHaveLength(2);
    await user.click(screen.getByRole("button", { name: "收起模型输入" }));
    expect(screen.queryByText("system instructions")).not.toBeInTheDocument();
    expect(listFullLogs).toHaveBeenCalledWith("admin", expect.objectContaining({ limit: 5, offset: 0 }));
    await user.click(screen.getByRole("button", { name: "返回列表" }));
    expect(await screen.findByRole("button", { name: "测试会话" })).toBeInTheDocument();
  });

  it("shows the last attempt once and loads earlier failures only when requested", async () => {
    vi.mocked(listFullLogs).mockResolvedValue({
      items: [log, { ...log, attempt: 2, event_id: "retry" }],
      has_more: false,
      totals: { requests: 1, attempts: 2, input_tokens: 0, output_tokens: 0,
        cache_read_input_tokens: 0, cache_creation_input_tokens: 0, unknown_cost_attempts: 0 },
    });
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "测试会话" }));
    await screen.findByText("private question");
    expect(getFullLog).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getFullLog).mock.calls[0][1]).toBe("retry");
    await user.click(screen.getByRole("button", { name: /此前尝试/ }));
    await waitFor(() => expect(getFullLog).toHaveBeenCalledTimes(2));
    expect(vi.mocked(getFullLog).mock.calls[1][1]).toBe("event-one");
  });

  it("counts turns rather than attempts when a retry falls on the page boundary", async () => {
    vi.mocked(listFullLogs).mockResolvedValue({
      items: [
        ...Array.from({ length: 4 }, (_, i) => ({ ...log, event_id: `event-${i}`, request_id: `request-${i}` })),
        log,
        { ...log, attempt: 2, event_id: "retry" },
      ],
      has_more: false,
      totals: { requests: 5, attempts: 6, input_tokens: 0, output_tokens: 0,
        cache_read_input_tokens: 0, cache_creation_input_tokens: 0, unknown_cost_attempts: 0 },
    });
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "测试会话" }));
    expect(await screen.findByRole("button", { name: /查看此前尝试/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "转到下一页" })).toBeDisabled();
    expect(screen.getByText("第 1 页，共 1 页")).toBeInTheDocument();
    expect(listFullLogs).toHaveBeenCalledWith(
      "admin",
      expect.objectContaining({ group_by_request: true, limit: 5, offset: 0 }),
    );
  });

  it("retries one failed message without reloading the other messages", async () => {
    vi.mocked(listFullLogs).mockResolvedValue({
      items: [log, { ...log, event_id: "event-two", request_id: "request-two" }],
      has_more: false,
    });
    vi.mocked(getFullLog).mockRejectedValueOnce(new Error("unavailable"));
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "测试会话" }));
    await screen.findByText("partial answer");
    await user.click(await screen.findByRole("button", { name: "重试本条" }));
    await waitFor(() => expect(screen.getAllByText("partial answer")).toHaveLength(2));
    expect(vi.mocked(getFullLog).mock.calls.map((call) => call[1])).toEqual(["event-one", "event-two", "event-one"]);
  });

  it("cancels pending body requests on return and keeps the list page size independent", async () => {
    vi.mocked(getFullLog).mockImplementation(() => new Promise(() => {}));
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "测试会话" }));
    await screen.findByText("正在读取对话内容…");
    const signal = vi.mocked(getFullLog).mock.calls[0][2];
    expect(signal?.aborted).toBe(false);
    await chooseSelectOption(user, screen.getByRole("combobox", { name: "每页行数" }), "10");
    expect(listFullLogs).toHaveBeenLastCalledWith("admin", expect.objectContaining({ limit: 10, offset: 0 }));
    await waitFor(() => expect(signal?.aborted).toBe(true));
    await waitFor(() => expect(getFullLog).toHaveBeenCalledTimes(2));
    const nextSignal = vi.mocked(getFullLog).mock.calls[1][2];
    await user.click(screen.getByRole("button", { name: "返回列表" }));
    expect(nextSignal?.aborted).toBe(true);
    expect(await screen.findByRole("combobox", { name: "每页行数" })).toHaveTextContent("50");
  });

  it("removes cached conversation bodies when the detail is closed", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <FullLogsPanel accessToken="admin" environments={[]} />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole("button", { name: "测试会话" }));
    await screen.findByText("private question");
    await user.click(screen.getByRole("button", { name: "返回列表" }));
    await waitFor(() => expect(client.getQueryData(["logs", "full-body", "admin", "event-one"])).toBeUndefined());
    client.clear();
  });

  it("jumps pages and changes page size in 完整 logs requests", async () => {
    const user = userEvent.setup();
    const listFullLogSessionsResult3 = {
      items: [{ ...log, requests: 1, attempts: 1, last_activity: log.started_at }],
      total: 205,
      has_more: true,
      totals: {
        attempts: 205,
        requests: 205,
        input_tokens: 0,
        output_tokens: 0,
        cache_read_input_tokens: 0,
        cache_creation_input_tokens: 0,
        unknown_cost_attempts: 205,
      },
    };
    vi.mocked(listFullLogSessions).mockResolvedValue(listFullLogSessionsResult3);
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <FullLogsPanel accessToken="admin" environments={[]} />
      </QueryClientProvider>,
    );
    const jump = await screen.findByRole("spinbutton", { name: "跳转页码" });
    await waitFor(() => expect(jump).toBeEnabled());
    fireEvent.change(jump, { target: { value: "3" } });
    await user.click(screen.getByRole("button", { name: "跳转" }));
    await waitFor(() =>
      expect(vi.mocked(listFullLogSessions)).toHaveBeenLastCalledWith(
        "admin",
        expect.objectContaining({ offset: 100 }),
      ),
    );
    expect(screen.getByText("查看历史记录或详情时暂停自动刷新")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "每页行数" })).toBeEnabled());
    await chooseSelectOption(user, screen.getByRole("combobox", { name: "每页行数" }), "100");
    await waitFor(() =>
      expect(vi.mocked(listFullLogSessions)).toHaveBeenLastCalledWith(
        "admin",
        expect.objectContaining({ offset: 0, limit: 100 }),
      ),
    );
  });

  it("scopes the session index by all cards or a selected card and renders human-readable Q&A", async () => {
    const user = userEvent.setup();
    const environments = [
      { id: "card-one", name: "plus02" },
    ] as unknown as Parameters<typeof FullLogsPanel>[0]["environments"];
    const { rerender } = render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <FullLogsPanel accessToken="admin" environments={environments} />
      </QueryClientProvider>,
    );
    expect(screen.getByText("全部卡片")).toBeInTheDocument();
    expect(await screen.findByText("session-one")).toBeInTheDocument();
    expect(screen.getByText("plus02")).toBeInTheDocument();
    expect(vi.mocked(listFullLogSessions)).toHaveBeenLastCalledWith(
      "admin",
      expect.objectContaining({ card_id: undefined }),
    );

    rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <FullLogsPanel key="card-one" accessToken="admin" environments={environments} initialCardId="card-one" />
      </QueryClientProvider>,
    );
    expect(screen.getByText("卡片：plus02")).toBeInTheDocument();
    const sessionButton = await screen.findByRole("button", { name: "测试会话" });
    expect(vi.mocked(listFullLogSessions)).toHaveBeenLastCalledWith(
      "admin",
      expect.objectContaining({ card_id: "card-one" }),
    );

    await user.click(sessionButton);
    expect(await screen.findByText("private question")).toBeInTheDocument();
    expect(screen.getByText("partial answer")).toBeInTheDocument();
    expect(screen.queryByText(/蒸馏|JSONL/)).not.toBeInTheDocument();
  });

  it("deduplicates repeated user prompts and hides tool-loop noise in clean mode until switched to full trace", async () => {
    const user = userEvent.setup();
    const baseTurn = {
      ...log,
      incomplete: false,
      result: { ...log.result, http_status: 200, cost_usd: 0.002 },
    };
    const r1 = {
      ...baseTurn,
      event_id: "t1",
      request_id: "t1",
      started_at: "2026-09-16T12:00:00Z",
      request: { messages: [{ role: "user", content: "修复鉴权问题" }] },
      response: {
        choices: [
          {
            message: {
              role: "assistant",
              content: "",
              tool_calls: [{ id: "c1", function: { name: "read_file", arguments: '{"path":"auth.ts"}' } }],
            },
          },
        ],
      },
    };
    const r2 = {
      ...baseTurn,
      event_id: "t2",
      request_id: "t2",
      started_at: "2026-09-16T12:00:05Z",
      request: {
        messages: [
          { role: "user", content: "修复鉴权问题" },
          { role: "tool", tool_call_id: "c1", content: "secret file content" },
        ],
      },
      response: {
        choices: [{ message: { role: "assistant", content: "已修复鉴权漏洞。" } }],
      },
    };
    vi.mocked(listFullLogs).mockResolvedValue({
      items: [r1, r2],
      has_more: false,
      totals: {
        requests: 2,
        attempts: 2,
        input_tokens: 120,
        output_tokens: 45,
        cache_read_input_tokens: 30,
        cache_creation_input_tokens: 10,
        cost_usd: 0.004,
        unknown_cost_attempts: 0,
      },
    });
    vi.mocked(getFullLog).mockImplementation(async (_, id) => (id === "t1" ? r1 : r2));

    mount();
    await user.click(await screen.findByRole("button", { name: "测试会话" }));
    expect(await screen.findByText("修复鉴权问题")).toBeInTheDocument();
    expect(await screen.findByText("已修复鉴权漏洞。")).toBeInTheDocument();
    expect(screen.getAllByText("修复鉴权问题")).toHaveLength(1);
    expect(screen.getByText(/已省略 1 次工具调用（read_file）/)).toBeInTheDocument();
    expect(screen.queryByText(/auth\.ts/)).not.toBeInTheDocument();
    expect(screen.getByText("总输入 120")).toBeInTheDocument();
    expect(screen.getByText("总费用 $0.004000")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "完整过程" }));
    expect(await screen.findAllByText("修复鉴权问题")).toHaveLength(2);
    expect(screen.getByText(/调用工具 · read_file/)).toBeInTheDocument();
  });

  it("keeps consecutive independent identical user prompts and exports all pages of a multi-page session", async () => {
    const user = userEvent.setup();
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const origClick = HTMLAnchorElement.prototype.click;
    let exportedBlob: Blob | null = null;
    URL.createObjectURL = vi.fn((blob: Blob) => {
      exportedBlob = blob;
      return "blob:export-test";
    });
    URL.revokeObjectURL = vi.fn();
    HTMLAnchorElement.prototype.click = vi.fn();

    const baseTurn = {
      ...log,
      incomplete: false,
      result: { ...log.result, http_status: 200, cost_usd: 0.001 },
    };
    const r1 = {
      ...baseTurn,
      event_id: "p1",
      request_id: "p1",
      started_at: "2026-09-16T12:00:00Z",
      request: { messages: [{ role: "user", content: "继续" }] },
      response: { choices: [{ message: { role: "assistant", content: "第一轮回复" } }] },
    };
    const r2 = {
      ...baseTurn,
      event_id: "p2",
      request_id: "p2",
      started_at: "2026-09-16T12:00:05Z",
      request: { messages: [{ role: "user", content: "继续" }] },
      response: { choices: [{ message: { role: "assistant", content: "第二轮回复" } }] },
    };
    const totals = {
      requests: 2,
      attempts: 2,
      input_tokens: 20,
      output_tokens: 10,
      cache_read_input_tokens: 0,
      cache_creation_input_tokens: 0,
      cost_usd: 0.002,
      unknown_cost_attempts: 0,
    };
    vi.mocked(listFullLogs).mockImplementation(async (_, query) =>
      query.offset === 0
        ? { items: [r1], has_more: true, totals }
        : { items: [r2], has_more: false, totals },
    );
    vi.mocked(getFullLog).mockImplementation(async (_, id) => (id === "p1" ? r1 : r2));

    try {
      mount();
      await user.click(await screen.findByRole("button", { name: "测试会话" }));
      expect(await screen.findByText("第一轮回复")).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "导出当前会话" }));
      await waitFor(() => expect(exportedBlob).not.toBeNull());
      const content = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result ?? ""));
        reader.onerror = () => reject(reader.error ?? new Error("read_failed"));
        reader.readAsText(exportedBlob!);
      });
      expect(content).toContain("第一轮回复");
      expect(content).toContain("第二轮回复");
      expect(content.match(/### 用户/g)).toHaveLength(2);
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
      HTMLAnchorElement.prototype.click = origClick;
    }
  });
});
