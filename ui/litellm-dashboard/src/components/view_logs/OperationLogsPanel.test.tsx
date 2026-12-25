/** 本文件验证号池日志页面展示可信成本覆盖率和显式路由原因。 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { chooseSelectOption } from "@/../tests/test-utils";
import i18n from "@/i18n";

import { OperationLogsPanel } from "./OperationLogsPanel";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";

vi.mock("@/features/account-pool/api/AccountPoolApi", () => ({
  getAccountPoolReferencePrices: async () => ({ snapshot: null }),
}));

const listLogs = vi.fn();
const getLog = vi.fn();
const getStats = vi.fn();
const exportLogs = vi.fn();

vi.mock("./operationLogsApi", () => ({
  listOperationLogs: (...args: unknown[]) => listLogs(...args),
  operationLogsQueryOptions: ({
    accessToken,
    filters,
    offset,
    pageSize,
    refreshInterval = false,
  }: {
    accessToken: string;
    filters: Record<string, unknown>;
    offset: number;
    pageSize: number;
    refreshInterval?: number | false;
  }) => ({
    queryKey: ["logs", "logs", accessToken, filters, offset, pageSize],
    queryFn: () => listLogs(accessToken, { ...filters, offset, limit: pageSize }),
    retry: false,
    refetchInterval: refreshInterval,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: refreshInterval !== false,
  }),
  getOperationLog: (...args: unknown[]) => getLog(...args),
  getOperationStats: (...args: unknown[]) => getStats(...args),
  exportOperationLogs: (...args: unknown[]) => exportLogs(...args),
  getOperationLogStorage: async () => ({ row_count: 0, allocated_bytes: 0 }),
}));

const log = {
  event_id: "00000000-0000-4000-8000-000000000001",
  occurred_at: "2026-09-10T00:00:00Z",
  finished_at: "2026-09-10T00:00:01Z",
  channel: "cliproxyapi",
  supplier: "openai_codex",
  card_id: "00000000-0000-4000-8000-000000000002",
  environment_id: "00000000-0000-4000-8000-000000000003",
  account_id: "00000000-0000-4000-8000-000000000003",
  request_id: "00000000-0000-4000-8000-000000000004",
  attempt: 1,
  operation: "model_request",
  stage: "response",
  model: "gpt-5",
  endpoint: "/v1/responses",
  method: "POST",
  severity: "info",
  http_status: 200,
  retryable: false,
  retry_count: 0,
  switched_account: false,
  message: "Request completed",
  duration_ms: 50,
  input_tokens: 10,
  output_tokens: 5,
  routing_reason: "preferred_account",
  cost_usd: 0.00042,
  final_status: "succeeded",
} as const;

const stats = {
  total_requests: 3,
  succeeded_requests: 3,
  failed_requests: 0,
  retried_requests: 0,
  input_tokens: 10,
  output_tokens: 5,
  known_cost_requests: 1,
  total_cost_usd: 0.00042,
  average_duration_ms: 50,
  recent_errors: [],
};

describe("OperationLogsPanel", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    listLogs.mockResolvedValue({ items: [log], has_more: false, total: 1 });
    getLog.mockResolvedValue({ event: log, attempts: [log], has_more: false });
    getStats.mockResolvedValue(stats);
  });

  it("shows per-request model, tokens and cache usage without treating missing usage as zero", async () => {
    listLogs.mockResolvedValue({
      items: [
        { ...log, cache_read_input_tokens: 8, cache_creation_input_tokens: 0, cache_rate: 0.8 },
        {
          ...log,
          event_id: "unknown",
          message: "No usage reported",
          model: null,
          input_tokens: null,
          output_tokens: null,
        },
      ],
      has_more: false,
      total: 2,
    });
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <OperationLogsPanel accessToken="token" environments={[]} />
      </QueryClientProvider>,
    );
    const row = await screen.findByRole("row", { name: /Request completed/ });
    expect(screen.queryByRole("combobox", { name: "入口卡片" })).not.toBeInTheDocument();
    const header = screen.getByRole("columnheader", { name: "使用模型" });
    const columnIndex = screen.getAllByRole("columnheader").indexOf(header);
    expect(within(row).getAllByRole("cell")[columnIndex]).toHaveTextContent(log.model);
    expect(within(row).getByLabelText("输入 Token")).toHaveTextContent("10");
    expect(within(row).getByLabelText("输出 Token")).toHaveTextContent("5");
    expect(within(row).getByLabelText("缓存读取")).toHaveTextContent("8");
    expect(within(row).getByRole("cell", { name: "$0.00042" })).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "缓存写入" })).not.toBeInTheDocument();
    expect(within(row).getByText(/80\.0%/)).toBeInTheDocument();
    expect(within(row).getByText("50 ms")).toBeInTheDocument();
    const unknown = screen.getByRole("row", { name: /No usage reported/ });
    expect(within(unknown).getAllByRole("cell")[columnIndex]).toHaveTextContent("暂无数据");
    expect(within(unknown).getAllByText("暂无数据")).toHaveLength(5);
  });

  it("shows per-request reference prices for the serving card in the list and detail without changing USD totals", async () => {
    await i18n.changeLanguage("zh-CN");
    const user = userEvent.setup();
    const glm = {
      ...log, model: "openai/glm-5.3", input_tokens: 1000, output_tokens: 200,
      cache_read_input_tokens: 250, cost_usd: null, message: "国内请求",
    };
    const zen = { ...glm, account_id: log.card_id, event_id: "zen", message: "OpenCode 请求" };
    const cards = [
      { id: glm.account_id, name: "智谱", catalog_providers: ["bigmodel.cn"] },
      {
        id: zen.account_id, name: "OpenCode", catalog_providers: ["opencode"],
        published_prices: [{ model: "glm-5.3", input: 1, cache_read: 0.1, output: 2, cache_write: null }],
      },
    ] as AccountPoolEnvironment[];
    listLogs.mockResolvedValue({
      items: [glm, zen, { ...glm, event_id: "free", cost_usd: 0, message: "已记录零费用" },
        { ...glm, event_id: "missing", input_tokens: null, message: "缺失测试" }],
      has_more: false, total: 4,
    });
    getLog.mockResolvedValue({ event: glm, attempts: [glm], has_more: false });
    render(
      <QueryClientProvider client={new QueryClient()}>
        <OperationLogsPanel accessToken="token" environments={cards} />
      </QueryClientProvider>,
    );

    const row = await screen.findByRole("row", { name: /国内请求/ });
    expect(row).toHaveTextContent("¥0.0121");
    expect(row).toHaveTextContent("参考估算");
    expect(screen.getByRole("row", { name: /OpenCode 请求/ })).toHaveTextContent("$0.001175");
    expect(screen.getByRole("row", { name: /已记录零费用/ })).toHaveTextContent("$0.00");
    expect(screen.getByRole("row", { name: /缺失测试/ })).toHaveTextContent("用量不完整");
    expect(screen.getByText("$0.00042")).toBeVisible();
    await user.click(within(row).getByRole("button", { name: /¥0.0121/ }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(await dialog.findByText("¥0.0121")).toBeVisible();
    expect(dialog.getByText(/bigmodel.cn\/glm-5.3/)).toBeVisible();
    expect(dialog.getByText(/不计入/)).toBeVisible();
    expect(dialog.getByText("750")).toBeVisible();
  });

  it("shows reported cost coverage and the selected route reason", async () => {
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <OperationLogsPanel accessToken="token" environments={[]} />
      </QueryClientProvider>,
    );

    expect(await screen.findAllByText("$0.00042")).toHaveLength(2);
    expect(screen.getByText(/1.*3/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Request completed" }));
    expect(await screen.findAllByText(/卡片优先账号|Preferred card account/i)).not.toHaveLength(0);
  });

  it.each([
    [{ reasoning_effort: "xhigh" }, "xhigh"],
    [{ reasoning_budget_tokens: 2048 }, "2,048 Token"],
    [{}, "未指定"],
  ])("shows explicit reasoning or an unset value in the log details (%s)", async (params, expected) => {
    await i18n.changeLanguage("zh-CN");
    const user = userEvent.setup();
    getLog.mockResolvedValue({ event: { ...log, ...params }, attempts: [log], has_more: false });
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <OperationLogsPanel accessToken="token" environments={[]} />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole("button", { name: "Request completed" }));
    const dialog = screen.getByRole("dialog");
    await user.click(await within(dialog).findByText("请求与关联信息"));
    const field = await within(dialog).findByText("思考强度");
    expect(field.nextElementSibling).toHaveTextContent(expected);
  });

  it.each([
    ["zh-CN", "与上游的 TLS 握手失败，未收到上游响应"],
    ["en", "TLS handshake with the upstream failed. No upstream response was received"],
  ])("localizes the upstream TLS handshake failure in %s without changing HTTP status", async (language, message) => {
    await i18n.changeLanguage(language);
    const user = userEvent.setup();
    const failed = { ...log, final_status: "failed", http_status: 500, message: "Upstream HTTP 500" };
    const handshake = { ...failed, upstream_code: "upstream_tls_handshake_failed" };
    listLogs.mockResolvedValue({
      items: [handshake, { ...failed, event_id: "other-failure" }],
      has_more: false,
      total: 2,
    });
    getLog.mockResolvedValue({ event: handshake, attempts: [handshake], has_more: false });
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <OperationLogsPanel accessToken="token" environments={[]} />
      </QueryClientProvider>,
    );

    const button = await screen.findByRole("button", { name: message });
    const row = screen.getByRole("row", { name: (name) => name.includes(message) });
    expect(within(row).getByText("500")).toBeVisible();
    expect(screen.getByRole("button", { name: "Upstream HTTP 500" })).toBeVisible();
    await user.click(button);
    expect(await within(screen.getByRole("dialog")).findAllByText(message)).toHaveLength(2);
  });

  it("applies the quick failure filter to the current results while preserving the card and unsaved draft", async () => {
    await i18n.changeLanguage("zh-CN");
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <OperationLogsPanel accessToken="token" environments={[]} initialCardId={log.card_id} />
      </QueryClientProvider>,
    );
    await screen.findByRole("row", { name: /Request completed/ });
    const advanced = screen.getByRole("button", { name: "高级筛选" });
    await user.click(advanced);
    fireEvent.change(screen.getByLabelText("HTTP 状态码"), { target: { value: "429" } });
    await user.click(advanced);
    expect(advanced).not.toHaveTextContent("1");
    await user.click(screen.getByRole("button", { name: "查询" }));
    expect(advanced).toHaveTextContent("1");
    const model = screen.getByLabelText("模型");
    fireEvent.change(model, { target: { value: "draft-model" } });
    const failures = screen.getByRole("button", { name: "只看失败", pressed: false });
    await user.click(failures);
    const expected = { card_id: log.card_id, http_status: 429, final_status: "failed" };
    expect(listLogs).toHaveBeenLastCalledWith("token", { ...expected, offset: 0, limit: 50 });
    expect(getStats).toHaveBeenLastCalledWith("token", expected);
    expect(model).toHaveValue("draft-model");
    expect(failures).toHaveAttribute("aria-pressed", "true");
    await user.click(failures);
    const allResults = { card_id: log.card_id, http_status: 429, offset: 0, limit: 50 };
    expect(listLogs).toHaveBeenLastCalledWith("token", allResults);
    await user.click(screen.getByRole("button", { name: "重置筛选" }));
    expect(advanced).not.toHaveTextContent("1");
  });

  it("refreshes both the list and its totals on manual refresh", async () => {
    await i18n.changeLanguage("zh-CN");
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <OperationLogsPanel accessToken="token" environments={[]} />
      </QueryClientProvider>,
    );
    await screen.findByRole("row", { name: /Request completed/ });
    getStats.mockResolvedValue({ ...stats, total_cost_usd: 1.23 });
    await user.click(screen.getByRole("button", { name: "刷新" }));
    expect(listLogs).toHaveBeenCalledTimes(2);
    expect(getStats).toHaveBeenCalledTimes(2);
    expect(await screen.findByText("$1.23")).toBeVisible();
  });

  it("keeps the page account filter across query, export and filter reset", async () => {
    const user = userEvent.setup();
    exportLogs.mockRejectedValue(new Error("test export"));
    const card = { id: log.card_id, name: "测试账号" } as AccountPoolEnvironment;
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <OperationLogsPanel accessToken="token" environments={[card]} initialCardId={card.id} />
      </QueryClientProvider>,
    );
    await screen.findByRole("row", { name: /Request completed/ });
    await user.click(screen.getByRole("button", { name: "高级筛选" }));
    await chooseSelectOption(user, screen.getByRole("combobox", { name: "请求结果" }), "失败");
    fireEvent.change(screen.getByLabelText("HTTP 状态码"), { target: { value: "429" } });
    fireEvent.change(screen.getByLabelText("会话 ID"), { target: { value: "pool-session" } });
    await user.click(screen.getByRole("button", { name: "查询" }));
    const expected = { card_id: card.id, final_status: "failed", http_status: 429, session_id: "pool-session" };
    await waitFor(() => expect(listLogs).toHaveBeenLastCalledWith("token", expect.objectContaining(expected)));
    expect(getStats).toHaveBeenLastCalledWith("token", expect.objectContaining(expected));
    expect(screen.queryByLabelText("入口卡片")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "导出当前页" }));
    expect(exportLogs).toHaveBeenLastCalledWith("token", expect.objectContaining({ ...expected, offset: 0, limit: 50 }));
    await user.click(screen.getByRole("button", { name: "导出筛选结果（前 200 条）" }));
    expect(exportLogs).toHaveBeenLastCalledWith("token", expect.objectContaining({ ...expected, offset: 0, limit: 200 }));
    await user.click(screen.getByRole("button", { name: "重置筛选" }));
    expect(screen.getByLabelText("HTTP 状态码")).toHaveValue(null);
    expect(screen.getByLabelText("会话 ID")).toHaveValue("");
    await waitFor(() =>
      expect(listLogs).toHaveBeenLastCalledWith("token", expect.objectContaining({ card_id: card.id, offset: 0 })),
    );
  });

  it("keeps advanced filter drafts when collapsed and only queries after applying", async () => {
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <OperationLogsPanel accessToken="token" environments={[]} />
      </QueryClientProvider>,
    );
    await screen.findByRole("row", { name: /Request completed/ });
    expect(screen.getByLabelText("会话 ID")).not.toBeVisible();
    await user.click(screen.getByRole("button", { name: "高级筛选" }));
    fireEvent.change(screen.getByLabelText("会话 ID"), { target: { value: "retained-session" } });
    expect(listLogs).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "高级筛选" }));
    expect(screen.getByLabelText("会话 ID")).not.toBeVisible();
    await user.click(screen.getByRole("button", { name: "查询" }));
    await waitFor(() => expect(listLogs).toHaveBeenLastCalledWith("token", expect.objectContaining({ session_id: "retained-session", offset: 0 })));
    await user.click(screen.getByRole("button", { name: /高级筛选\s*1/ }));
    expect(screen.getByLabelText("会话 ID")).toHaveValue("retained-session");
  });

  it("shows a readable event summary before opening identifiers and raw attempt details", async () => {
    const user = userEvent.setup();
    getLog.mockResolvedValueOnce({ event: log, attempts: [{ ...log, detail: "line one\nline two" }], has_more: false });
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <OperationLogsPanel accessToken="token" environments={[]} />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole("button", { name: "Request completed" }));
    const dialog = screen.getByRole("dialog");
    expect(await within(dialog).findByText(log.request_id)).not.toBeVisible();
    await user.click(within(dialog).getByText("请求与关联信息"));
    expect(within(dialog).getByText(log.request_id)).toBeVisible();
    expect(within(dialog).getByText("line one line two")).not.toBeVisible();
    await user.click(within(dialog).getByText("详细记录"));
    expect(within(dialog).getByText("line one line two")).toBeVisible();
  });

  it("jumps pages and changes page size in 运行 logs requests", async () => {
    const user = userEvent.setup();
    listLogs.mockResolvedValue({ items: [log], has_more: true, total: 205, totals: { attempts: 205 } });
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <OperationLogsPanel accessToken="token" environments={[]} />
      </QueryClientProvider>,
    );
    const jump = await screen.findByRole("spinbutton", { name: "跳转页码" });
    await waitFor(() => expect(jump).toBeEnabled());
    fireEvent.change(jump, { target: { value: "3" } });
    await user.click(screen.getByRole("button", { name: "跳转" }));
    await waitFor(() => expect(listLogs).toHaveBeenLastCalledWith("token", expect.objectContaining({ offset: 100 })));
    expect(screen.getByText("查看历史记录或详情时暂停自动刷新")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("combobox", { name: "每页行数" })).toBeEnabled());
    await chooseSelectOption(user, screen.getByRole("combobox", { name: "每页行数" }), "100");
    await waitFor(() =>
      expect(listLogs).toHaveBeenLastCalledWith("token", expect.objectContaining({ offset: 0, limit: 100 })),
    );
  });

  it("navigates adjacent events in the drawer, copies JSON, and jumps to the full-log session", async () => {
    await i18n.changeLanguage("zh-CN");
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const onOpenFullSession = vi.fn();
    const first = { ...log, event_id: "evt-1", message: "First event", session_id: "sess-jump" };
    const second = { ...log, event_id: "evt-2", message: "Second event", session_id: "sess-jump" };
    listLogs.mockResolvedValue({ items: [first, second], has_more: false, total: 2 });
    getLog.mockImplementation(async (_, id: string) => {
      const target = id === "evt-2" ? second : first;
      return { event: target, attempts: [target], has_more: false };
    });

    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <OperationLogsPanel
          accessToken="token"
          environments={[]}
          onOpenFullSession={onOpenFullSession}
        />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole("button", { name: "First event" }));
    const dialog = screen.getByRole("dialog");
    expect((await within(dialog).findAllByText("First event")).length).toBeGreaterThanOrEqual(1);

    await user.click(within(dialog).getByRole("button", { name: "复制 JSON" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(JSON.parse(writeText.mock.calls[0][0]).event.event_id).toBe("evt-1");

    await user.click(within(dialog).getByRole("button", { name: i18n.t("ui.Next") }));
    expect((await within(dialog).findAllByText("Second event")).length).toBeGreaterThanOrEqual(1);

    await user.click(within(dialog).getByRole("button", { name: "在完整日志中打开会话" }));
    expect(onOpenFullSession).toHaveBeenCalledWith("sess-jump");
  });
});
