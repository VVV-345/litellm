import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import AccountPoolPage from "./page";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import i18n from "@/i18n";
import { ApiError } from "@/lib/http/client";
import { preloadAccountPoolModules } from "@/features/account-pool/preloadModules";
import { accountPoolQueryKeys } from "@/features/account-pool/hooks/accountPoolQueryKeys";

const push = vi.fn();
const listAccounts = vi.fn();
const updateAccount = vi.fn();
const authorizeAccount = vi.fn();
const submitCallback = vi.fn();
const reauthorizeAutomation = vi.fn();
const automationJobs = vi.fn();
const searchState = { value: "" };
const loadStats = vi.fn();
const measureDelays = vi.fn();
vi.mock("@/features/account-pool/api/AccountPoolAutomationApi", async (original) => ({
  ...(await original<typeof import("@/features/account-pool/api/AccountPoolAutomationApi")>()),
  reauthorizeAutomation: (...args: unknown[]) => reauthorizeAutomation(...args),
  getAutomation: async () => ({
    version: 1,
    settings: { enabled: false },
    profiles: [],
    jobs: automationJobs(),
    image_checked: false,
  }),
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push }),
  useSearchParams: () => new URLSearchParams(searchState.value),
}));
vi.mock("@/app/(dashboard)/hooks/useAuthorized", () => ({
  default: () => ({ accessToken: "token", userRole: "Admin", isViewOnly: false }),
}));
vi.mock("@/features/account-pool/api/AccountPoolApi", async (original) => ({
  ...(await original<typeof import("@/features/account-pool/api/AccountPoolApi")>()),
  listAccountPoolEnvironments: (...args: unknown[]) => listAccounts(...args),
  updateAccountPoolEnvironment: (...args: unknown[]) => updateAccount(...args),
  authorizeAccountPoolEnvironment: (...args: unknown[]) => authorizeAccount(...args),
  submitAccountPoolOAuthCallback: (...args: unknown[]) => submitCallback(...args),
  listAccountPoolProxyGateways: async () => [],
  listAccountPoolProxyProfiles: async () => [],
  measureAccountPoolProxyGatewayDelays: (...args: unknown[]) => measureDelays(...args),
}));
vi.mock("@/features/account-pool/api/AccountPoolManagementApi", async (original) => ({
  ...(await original<typeof import("@/features/account-pool/api/AccountPoolManagementApi")>()),
  listAccountPolicies: async () => [],
  getAccountPoolSettings: async () => ({ version: 1, requires_reload: false, values: {} }),
  getAccountPoolQuotaRefreshStatus: async () => ({ running: false }),
  getAccountPoolDashboardStats: (...args: unknown[]) => loadStats(...args),
  getAccountPolicy: async () => ({ card_id: environment.id, version: 3, policy: {}, capabilities: [] }),
  listCardAccountPoolPlugins: async () => ({ plugins_enabled: false, plugins: [] }),
  listCardAccountPoolPluginStore: async () => ({ plugins_enabled: false, plugins: [], sources: [] }),
}));
vi.mock("@/features/account-pool/hooks/useAccountPoolReferencePrices", async () => {
  const { basellmPrices } = await import("../models-and-endpoints/utils/basellmPrices");
  return {
    useAccountPoolReferencePrices: () => ({ basellmRows: basellmPrices, fetchedAt: null, isRefreshing: false, refresh: vi.fn() }),
  };
});

const environment = {
  id: "00000000-0000-4000-8000-000000000001",
  version: 1,
  name: "Codex 主账号",
  provider: "openai",
  channel: "cliproxyapi",
  supplier: "openai_codex",
  authorization_flow: "browser_oauth",
  status: "ready",
  configuration_pending: false,
  desired_configuration_version: 1,
  observed_configuration_version: 1,
  enabled: true,
  manual_cooldown: false,
  concurrency_limit: 2,
  proxy_mode: "default_gateway",
  proxy_profile_id: null,
  available_models: ["gpt-5"],
  enabled_models: ["gpt-5"],
  quota: {
    observed_at: "2026-09-15T13:00:00Z",
    refresh_attempted_at: "2026-09-15T13:05:00Z",
    source: "cliproxyapi_cache",
    plan_type: "plus",
    refresh_status: "failed",
    refresh_error: "provider quota endpoint rejected the request",
    windows: [
      {
        name: "5 hour",
        used_percent: 69,
        remaining_percent: 31,
        window_minutes: 300,
        resets_at: "2090-09-15T18:00:00Z",
      },
    ],
    balances: [],
  },
  model_quotas: [],
  cooldown_until: null,
  automatic_cooldown: false,
  last_error: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as AccountPoolEnvironment;

const renderPage = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })}>
      <AccountPoolPage />
    </QueryClientProvider>,
  );

describe("account card local configuration", () => {
  beforeAll(async () => {
    await preloadAccountPoolModules();
  });

  beforeEach(async () => {
    await i18n.changeLanguage("zh-CN");
    vi.clearAllMocks();
    reauthorizeAutomation.mockResolvedValue(null);
    automationJobs.mockReturnValue([]);
    searchState.value = "";
    listAccounts.mockResolvedValue([environment]);
    loadStats.mockResolvedValue({ cards: [], summary: {} });
    measureDelays.mockResolvedValue([]);
    updateAccount.mockImplementation(async (_token, _id, payload) => ({ ...environment, ...payload }));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("keeps feedback outside the account pool and ignores its former tab URL", async () => {
    searchState.value = "tab=feedback";
    renderPage();

    expect(screen.queryByRole("tab", { name: "反馈中心" })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "仪表盘" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByTestId(`account-pool-card-${environment.id}`)).toBeInTheDocument();
  });

  it("opens the card's operation logs with its filter applied", async () => {
    renderPage();
    const card = await screen.findByTestId(`account-pool-card-${environment.id}`);
    fireEvent.click(within(card).getByRole("button", { name: "查看卡片日志" }));
    const url = new URL(push.mock.calls[0][0], "http://localhost");
    expect(url.searchParams.get("log_view")).toBe("operations");
    expect(url.searchParams.get("account_id")).toBe(environment.id);
  });

  it("prices usage on an existing GLM card without requiring a new call or a nonzero logged spend", async () => {
    listAccounts.mockResolvedValue([{
      ...environment, supplier: "openai_compatible", provider_family: "glm", catalog_providers: ["bigmodel.cn"], enabled_models: ["openai/glm-5.3"],
    }]);
    const card = {
      card_id: environment.id, total_requests: 3, succeeded_requests: 3, failed_requests: 0, input_tokens: 200,
      output_tokens: 40, total_cost_usd: 0, known_cost_requests: 1,
    };
    loadStats.mockResolvedValue({
      cards: [card], summary: card, reference_usage: [{
        card_id: environment.id, model: "bigmodel.cn/glm-5.3", requests: 2,
        input_tokens: 200, cache_read_input_tokens: 60, output_tokens: 40,
      }],
    });
    renderPage();

    const existing = await screen.findByTestId(`account-pool-card-${environment.id}`);
    expect(await within(existing).findByText("API 参考估算：¥0.0024 · 1 笔未估价")).toBeVisible();
    expect(within(existing).queryByText("日志费用：$0.00")).not.toBeInTheDocument();
  });

  it("displays OpenCode published USD prices and reference spend on the card", async () => {
    listAccounts.mockResolvedValue([
      {
        ...environment,
        supplier: "openai_compatible",
        catalog_providers: ["opencode"],
        enabled_models: ["glm-5.3"],
        published_prices: [{ model: "glm-5.3", input: 0.56, output: 1.76, cache_read: 0.104, cache_write: null }],
      },
    ]);
    const stats = {
      card_id: environment.id,
      total_requests: 1,
      succeeded_requests: 1,
      failed_requests: 0,
      input_tokens: 1_000_000,
      output_tokens: 1_000_000,
      total_cost_usd: 0,
      known_cost_requests: 0,
    };
    loadStats.mockResolvedValue({
      cards: [stats],
      summary: stats,
      reference_usage: [
        {
          card_id: environment.id,
          model: "opencode/glm-5.3",
          requests: 1,
          input_tokens: 1_000_000,
          cache_read_input_tokens: 0,
          output_tokens: 1_000_000,
        },
      ],
    });
    renderPage();

    const card = await screen.findByTestId(`account-pool-card-${environment.id}`);
    expect(await within(card).findByText("API 参考估算：$2.32")).toBeVisible();
    expect(within(card).getByText("已启用模型价格")).toBeVisible();
    expect(within(card).getByText(/USD \/ 1M · 输入 0\.56 · 缓存命中 0\.104 · 输出 1\.76/)).toBeInTheDocument();
  });

  it("renders cached cards immediately on return and keeps them after a failed background refresh", async () => {
    const pending = Promise.withResolvers<AccountPoolEnvironment[]>();
    listAccounts.mockReturnValue(pending.promise);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    client.setQueryData(accountPoolQueryKeys.environments("token"), [environment], { updatedAt: 1 });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <AccountPoolPage />
      </QueryClientProvider>,
    );
    const card = `account-pool-card-${environment.id}`;
    expect(screen.getByTestId(card)).toBeVisible();
    await waitFor(() => expect(listAccounts).toHaveBeenCalledOnce());
    await act(async () => pending.reject(new Error("slow request failed")));
    await waitFor(() => expect(client.getQueryState(accountPoolQueryKeys.environments("token"))?.status).toBe("error"));
    expect(screen.getByTestId(card)).toBeVisible();
    expect(screen.getByText("卡片刷新失败，仍显示上次数据。")).toBeVisible();
    unmount();
    client.clear();
  });

  it.each([401, 403])("hides cached cards and open actions when refresh returns HTTP %s", async (status) => {
    const user = userEvent.setup();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <AccountPoolPage />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole("button", { name: `测试 ${environment.name} 的模型连接` }));
    expect(await screen.findByRole("dialog")).toBeVisible();
    listAccounts.mockRejectedValue(new ApiError("permission denied", status, undefined));
    await act(() => client.refetchQueries({ queryKey: accountPoolQueryKeys.environments("token") }));
    expect(await screen.findByText("号池 is only available to admin users.")).toBeVisible();
    expect(screen.queryByTestId(`account-pool-card-${environment.id}`)).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: `测试 ${environment.name} 的模型连接` })).not.toBeInTheDocument();
    unmount();
    client.clear();
  });

  it("opens the single automation workspace from OAuth with the selected blank card", async () => {
    const user = userEvent.setup();
    searchState.value = "tab=oauth";
    listAccounts.mockResolvedValue([
      { ...environment, status: "awaiting_authorization", proxy_profile_id: "proxy-test" },
    ]);
    renderPage();
    await user.click(await screen.findByRole("button", { name: `自动化授权 ${environment.name}` }));
    expect(screen.getByRole("tab", { name: "自动化上号", selected: true })).toBeVisible();
    expect(screen.getByRole("tab", { name: "2FA / OAuth 授权", selected: true })).toBeVisible();
    await screen.findByRole("option", { name: environment.name });
    expect(screen.getByRole("combobox", { name: "空白 Codex 卡片" })).toHaveValue(environment.id);
    expect(screen.getByRole("textbox", { name: "单账号资料" })).toHaveValue("");
  });

  it("keeps the blank-card shortcut off a bound card awaiting reauthorization", async () => {
    searchState.value = "tab=oauth";
    listAccounts.mockResolvedValue([
      { ...environment, status: "awaiting_authorization", proxy_profile_id: "proxy-test", auth_file_bound: true },
    ]);
    renderPage();
    expect(await screen.findByRole("button", { name: "手动重新授权" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: `自动化授权 ${environment.name}` })).not.toBeInTheDocument();
  });

  it("offers manual reauthorization on the original bound card when no login details are saved", async () => {
    const user = userEvent.setup();
    const boundCard = { ...environment, auth_file_bound: true, proxy_profile_id: "proxy-test" };
    listAccounts.mockResolvedValue([
      {
        ...boundCard,
        status: "cooling_down",
        automatic_cooldown: true,
        access_token_fallback: {
          enabled: true,
          active: false,
          failure_source: "refresh",
          reason: "access_rejected",
          expires_at: "2090-01-01T00:00:00Z",
          verified_models: [],
        },
      },
    ]);
    const authorizationUrl =
      "https://example.test/authorize?state=reauth-test&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback";
    const authorization = {
      environment: { ...boundCard, status: "awaiting_authorization", version: 2 },
      flow: "browser_oauth",
      authorization_url: authorizationUrl,
      expires_at: "2090-01-01T00:00:00Z",
      ssh_command: null,
      user_code: null,
    };
    authorizeAccount.mockResolvedValue(authorization);
    renderPage();
    const dashboardTab = screen.getByRole("tab", { name: "仪表盘", selected: true });

    await user.click(within(await screen.findByRole("group", { name: "操作" })).getByRole("button", { name: "重新授权" }));

    const dialog = await screen.findByRole("dialog", { name: "完成账号授权" });
    expect(within(dialog).queryByRole("button", { name: "浏览器自动化授权" })).not.toBeInTheDocument();
    expect(dialog).toHaveTextContent(`请使用原账号为「${environment.name}」重新授权，无需新建卡片。`);
    expect(within(dialog).getByRole("textbox", { name: "授权链接" })).toHaveValue(authorizationUrl);
    expect(within(dialog).getByRole("textbox", { name: "回调地址" })).toBeEnabled();
    expect(reauthorizeAutomation).toHaveBeenCalledExactlyOnceWith("token", environment.id);
    expect(authorizeAccount).toHaveBeenCalledExactlyOnceWith("token", environment.id);
    expect(dashboardTab).toHaveAttribute("aria-selected", "true");

    const restoredCard = { ...boundCard, version: 3 };
    submitCallback.mockImplementationOnce(async () => {
      listAccounts.mockResolvedValue([restoredCard]);
      return restoredCard;
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "回调地址" }), {
      target: { value: "http://localhost:1455/auth/callback?state=reauth-test&code=fixture-code" },
    });
    await user.click(within(dialog).getByRole("button", { name: "提交回调" }));
    expect(submitCallback).toHaveBeenCalledExactlyOnceWith("token", environment.id, {
      state: "reauth-test",
      code: "fixture-code",
    });
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(screen.getByTestId(`account-pool-card-${environment.id}`)).toBeVisible();
  });

  it("keeps one-click reauthorization on the card page without asking for login details", async () => {
    const user = userEvent.setup();
    listAccounts.mockResolvedValue([{ ...environment, status: "error" }]);
    const job = {
      id: "reauth-job",
      environment_id: environment.id,
      profile_id: "same-profile",
      stage: "queued",
      message: "等待建立新的 OAuth 会话",
      created_at: "2026-11-17T00:00:00Z",
      updated_at: "2026-11-17T00:00:00Z",
    };
    reauthorizeAutomation.mockResolvedValue(job);
    automationJobs.mockReturnValue([job]);
    renderPage();
    const dashboardTab = screen.getByRole("tab", { name: "仪表盘", selected: true });

    await user.click(within(await screen.findByRole("group", { name: "操作" })).getByRole("button", { name: "重新授权" }));

    const dialog = await screen.findByRole("dialog", { name: "自动重新授权" });
    expect(await within(dialog).findByText("等待建立新的 OAuth 会话")).toBeVisible();
    expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
    expect(reauthorizeAutomation).toHaveBeenCalledExactlyOnceWith("token", environment.id);
    expect(authorizeAccount).not.toHaveBeenCalled();
    expect(dashboardTab).toHaveAttribute("aria-selected", "true");
  });

  it("never starts manual OAuth if the automatic request is blocked", async () => {
    const user = userEvent.setup();
    listAccounts.mockResolvedValue([{ ...environment, status: "error" }]);
    reauthorizeAutomation.mockRejectedValue(new ApiError("卡片仍有可用凭据", 409, null));
    renderPage();

    const reauthButton = within(await screen.findByRole("group", { name: "操作" })).getByRole("button", { name: "重新授权" });
    await user.click(reauthButton);

    await waitFor(() => expect(reauthorizeAutomation).toHaveBeenCalledExactlyOnceWith("token", environment.id));
    await waitFor(() => expect(reauthButton).toBeEnabled());
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(authorizeAccount).not.toHaveBeenCalled();
  });

  it("confirms before launching automatic reauthorization on a healthy Codex card", async () => {
    const user = userEvent.setup();
    listAccounts.mockResolvedValue([{ ...environment, status: "ready", enabled: true }]);
    const job = {
      id: "proactive-reauth-job",
      environment_id: environment.id,
      profile_id: "same-profile",
      stage: "queued",
      message: "等待建立新的 OAuth 会话",
      created_at: "2026-11-17T00:00:00Z",
      updated_at: "2026-11-17T00:00:00Z",
    };
    reauthorizeAutomation.mockResolvedValue(job);
    automationJobs.mockReturnValue([job]);
    renderPage();

    await user.click(within(await screen.findByRole("group", { name: "操作" })).getByRole("button", { name: "重新授权" }));
    expect(reauthorizeAutomation).not.toHaveBeenCalled();
    const confirmDialog = await screen.findByRole("alertdialog", { name: "确认重新授权" });
    await user.click(within(confirmDialog).getByRole("button", { name: "开始重新授权" }));

    const dialog = await screen.findByRole("dialog", { name: "自动重新授权" });
    expect(await within(dialog).findByText("等待建立新的 OAuth 会话")).toBeVisible();
    expect(reauthorizeAutomation).toHaveBeenCalledExactlyOnceWith("token", environment.id);
    expect(authorizeAccount).not.toHaveBeenCalled();
  });

  it("updates an open model test when query refresh removes access proof, and closes it after card deletion", async () => {
    const user = userEvent.setup();
    const fallbackCard: AccountPoolEnvironment = {
      ...environment,
      access_token_fallback: {
        enabled: true,
        active: true,
        failure_source: "refresh",
        reason: "temporary_access",
        expires_at: "2090-01-01T00:00:00Z",
        verified_models: environment.enabled_models,
      },
    };
    listAccounts.mockResolvedValue([fallbackCard]);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <AccountPoolPage />
      </QueryClientProvider>,
    );
    const modelTest = await screen.findByRole("button", { name: `测试 ${environment.name} 的模型连接` });
    expect(screen.queryByRole("button", { name: `重新授权 ${environment.name}` })).not.toBeInTheDocument();
    expect(within(screen.getByRole("group", { name: "操作" })).getByRole("button", { name: "重新授权" })).toBeVisible();
    expect(authorizeAccount).not.toHaveBeenCalled();
    await user.click(modelTest);
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("button", { name: "开始测试" })).toBeEnabled();
    listAccounts.mockResolvedValue([
      {
        ...fallbackCard,
        access_token_fallback: { ...fallbackCard.access_token_fallback, verified_models: [] },
      },
    ]);
    await act(() => client.refetchQueries({ queryKey: accountPoolQueryKeys.environments("token") }));
    expect(listAccounts).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "开始测试" })).toBeDisabled());
    listAccounts.mockResolvedValue([]);
    await act(() => client.refetchQueries({ queryKey: accountPoolQueryKeys.environments("token") }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    unmount();
    client.clear();
  });

  it("refreshes visible dashboard statistics without polling inactive tabs", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const page = () => (
      <QueryClientProvider client={client}>
        <AccountPoolPage />
      </QueryClientProvider>
    );
    const { rerender, unmount } = render(page());
    await screen.findByTestId(`account-pool-card-${environment.id}`);
    searchState.value = "tab=oauth";
    rerender(page());
    vi.useFakeTimers();
    searchState.value = "tab=dashboard";
    rerender(page());
    await act(() => vi.advanceTimersByTimeAsync(15000));
    expect(loadStats).toHaveBeenCalledTimes(2);
    searchState.value = "tab=oauth";
    rerender(page());
    await act(() => vi.advanceTimersByTimeAsync(30000));
    expect(loadStats).toHaveBeenCalledTimes(2);
    unmount();
    client.clear();
  });

  it("falls back to the dashboard without the retired upstream sync tab", async () => {
    searchState.value = "tab=upstream-sync";
    renderPage();

    expect(screen.queryByRole("tab", { name: "上游更新" })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "仪表盘", selected: true })).toBeVisible();
    expect(await screen.findByTestId(`account-pool-card-${environment.id}`)).toBeInTheDocument();
  });

  it("does not load card data on a tab that does not consume it, then loads it on return", async () => {
    searchState.value = "tab=onboarding";
    const { rerender } = renderPage();
    expect(screen.getByRole("tab", { name: "自动化上号", selected: true })).toBeVisible();
    expect(listAccounts).not.toHaveBeenCalled();
    searchState.value = "tab=dashboard";
    rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })}>
        <AccountPoolPage />
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId(`account-pool-card-${environment.id}`)).toBeInTheDocument();
    expect(listAccounts).toHaveBeenCalledTimes(1);
  });

  it.each(["oauth", "quotas"])(
    "keeps retired %s links usable without restoring duplicate navigation",
    async (legacy) => {
      searchState.value = `tab=${legacy}`;
      renderPage();
      expect(screen.queryByRole("tab", { name: "配额管理" })).not.toBeInTheDocument();
      expect(screen.queryByRole("tab", { name: "OAuth 授权" })).not.toBeInTheDocument();
      if (legacy === "oauth") {
        expect(screen.getByRole("tab", { name: /提供商与 OAuth/ })).toHaveAttribute("aria-selected", "true");
        expect(screen.getByRole("tab", { name: /OAuth 登录/ })).toHaveAttribute("aria-selected", "true");
        expect(await screen.findByText(environment.name)).toBeVisible();
        expect(screen.queryByTestId(`account-pool-card-${environment.id}`)).not.toBeInTheDocument();
      } else {
        expect(screen.getByRole("tab", { name: "仪表盘" })).toHaveAttribute("aria-selected", "true");
        expect(await screen.findByRole("combobox", { name: "自动刷新档位" })).toBeVisible();
      }
    },
  );

  it("opens the authorization subtab from the old URL without a duplicate top-level module", () => {
    searchState.value = "tab=oauth-automation";
    renderPage();
    expect(screen.getByRole("tab", { name: "自动化上号", selected: true })).toBeVisible();
    expect(screen.getByRole("tab", { name: "CPA 文件导入" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "Sub2API 文件导入" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "2FA / OAuth 授权", selected: true })).toBeVisible();
    expect(screen.queryByRole("tab", { name: "授权自动化" })).not.toBeInTheDocument();
  });

  it("opens runtime configuration from the card and saves without navigation", async () => {
    const user = userEvent.setup();
    renderPage();
    const tabs = screen.getAllByRole("tab");
    const onboardingIndex = tabs.findIndex((tab) => tab.textContent === "自动化上号");
    expect(onboardingIndex).toBe(3);
    expect(tabs[onboardingIndex - 1]).toHaveTextContent(/认证文件|Credentials/i);
    await user.click(await screen.findByRole("button", { name: `配置 ${environment.name}` }));
    fireEvent.change(await screen.findByDisplayValue(environment.name), { target: { value: "Updated card" } });
    await user.click(await screen.findByRole("button", { name: /保存配置|Save configuration/i }));
    await waitFor(() =>
      expect(updateAccount).toHaveBeenCalledWith(
        "token",
        environment.id,
        expect.objectContaining({
          name: "Updated card",
          enabled_models: environment.enabled_models,
          proxy_mode: "default_gateway",
        }),
      ),
    );
  });

  it("passes the selected statistics range to the request client", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("combobox", { name: "统计天数" }));
    await user.click(await screen.findByRole("option", { name: "近 7 天" }));
    await waitFor(() => expect(loadStats).toHaveBeenCalledWith("token", 7, expect.any(AbortSignal)));
  });

  it("defers proxy gateway delay probing until environments finish loading", async () => {
    const deferred = Promise.withResolvers<AccountPoolEnvironment[]>();
    listAccounts.mockReturnValueOnce(deferred.promise);
    renderPage();
    await act(async () => {
      await Promise.resolve();
    });
    expect(measureDelays).not.toHaveBeenCalled();
    deferred.resolve([environment]);
    expect(await screen.findByTestId(`account-pool-card-${environment.id}`)).toBeInTheDocument();
    await waitFor(() => expect(measureDelays).toHaveBeenCalledWith("token"));
  });

  it("removes the releases tab and falls back legacy ?tab=releases URLs to dashboard", async () => {
    searchState.value = "tab=releases";
    renderPage();

    expect(screen.queryByRole("tab", { name: "版本管理" })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "仪表盘" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByTestId(`account-pool-card-${environment.id}`)).toBeInTheDocument();
  });

  it("loads runtime plugins inside settings overview on demand when section=plugins is requested", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(async (input) => {
        const path = new URL(String(input), "http://localhost").pathname;
        const responses: Record<string, unknown> = {
          "/router/settings": { fields: [] },
          "/config/list": [],
        };
        const body = responses[path] ?? { values: {} };
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    searchState.value = "tab=settings-overview";
    const { rerender } = renderPage();

    expect(screen.getByRole("tab", { name: "全局设置总览" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("运行插件管理")).toBeVisible();
    expect(listAccounts).not.toHaveBeenCalled();

    searchState.value = "tab=settings-overview&section=plugins";
    rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })}>
        <AccountPoolPage />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("插件管理与商城")).toBeVisible();
    expect(listAccounts).toHaveBeenCalledTimes(1);
  });
});
