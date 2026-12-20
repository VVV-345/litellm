/** 验证榜单使用卡片 ID 而不是卡名归集数据，且无权限时不请求数据。 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import i18n from "@/i18n";
import Ranking from "./page";
import { buildRankingCsv } from "./cardRankingUtils";
import { chooseSelectOption } from "@/../tests/test-utils";

const { auth, environments, stats } = vi.hoisted(() => ({ auth: vi.fn(), environments: vi.fn(), stats: vi.fn() }));
vi.mock("@/app/(dashboard)/hooks/useAuthorized", () => ({ default: auth }));
vi.mock("@/features/account-pool/api/AccountPoolApi", () => ({ listAccountPoolEnvironments: environments }));
vi.mock("@/features/account-pool/api/AccountPoolManagementApi", () => ({ getAccountPoolDashboardStats: stats }));

const renderPage = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Ranking />
    </QueryClientProvider>,
  );
const card = (
  id: string,
  provider_family: string,
  quota: number | null,
  extra: Partial<{
    status: string;
    enabled: boolean;
    enabled_models: string[];
    proxy_mode: string;
    proxy_profile_id: string | null;
    last_error: string | null;
    weekly: number;
  }> = {},
) => ({
  id,
  name: id,
  supplier: "openai_compatible",
  provider_family,
  status: extra.status ?? "ready",
  enabled: extra.enabled ?? true,
  proxy_mode: extra.proxy_mode ?? "default_gateway",
  proxy_profile_id: extra.proxy_profile_id ?? null,
  last_error: extra.last_error ?? null,
  enabled_models: extra.enabled_models ?? ["sample-model"],
  quota: {
    windows:
      quota == null
        ? []
        : [
            { name: "5 hour", window_minutes: 300, remaining_percent: quota },
            { name: "Weekly", window_minutes: 10080, remaining_percent: extra.weekly ?? 0 },
          ],
    observed_at: new Date().toISOString(),
  },
});
const names = () => screen.getAllByRole("rowheader").map((el) => el.textContent);
beforeEach(async () => {
  vi.resetAllMocks();
  await i18n.changeLanguage("en");
  auth.mockReturnValue({ accessToken: "token", userRole: "Admin", isViewOnly: false });
  environments.mockResolvedValue([
    card("First", "glm", 10),
    card("Second", "glm", 90),
    card("Third", "kimi_code", null),
  ]);
  stats.mockResolvedValue({
    cards: [
      { card_id: "Second", total_requests: 2, succeeded_requests: 1, failed_requests: 1, average_duration_ms: 140 },
      { card_id: "First", total_requests: 12, succeeded_requests: 12, failed_requests: 0, average_duration_ms: 300 },
    ],
  });
});

describe("card ranking", () => {
  it("opens a card by its name and keeps the keyboard and disclosure button in sync", async () => {
    await i18n.changeLanguage("zh-CN");
    const user = userEvent.setup();
    renderPage();
    const name = await screen.findByRole("button", { name: "First" });
    await user.click(name);
    expect(name).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("button", { name: "收起 First 详情" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("button", { name: "按模型 sample-model 筛选" })).toBeVisible();
    await user.keyboard("{Enter}");
    expect(name).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("button", { name: "按模型 sample-model 筛选" })).not.toBeInTheDocument();
  });

  it("sorts numeric metrics with missing values last, filters by provider, and changes the statistics period", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("140 ms");
    expect(names()).toEqual(["First", "Second", "Third"]);
    const first = screen.getByRole("row", { name: /First/ });
    expect(within(first).getByText("0%")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "5-hour remaining" }));
    expect(names()).toEqual(["Second", "First", "Third"]);
    await user.click(screen.getByRole("button", { name: "5-hour remaining" }));
    expect(names()).toEqual(["First", "Second", "Third"]);
    await user.click(screen.getByRole("button", { name: "Avg. request duration" }));
    expect(names()).toEqual(["Second", "First", "Third"]);
    await chooseSelectOption(user, screen.getByRole("combobox", { name: "Provider" }), "GLM (Zhipu / Z.AI)");
    expect(names()).toEqual(["Second", "First"]);
    await chooseSelectOption(user, screen.getByRole("combobox", { name: "Statistics period" }), "Last 30 days");
    await waitFor(() => expect(stats).toHaveBeenCalledWith("token", 30, expect.anything()));
    await user.hover(screen.getByRole("button", { name: "First" }));
    expect(await screen.findByText(/Enabled models: sample-model/)).toBeVisible();
  });
  it("does not turn a failed statistics request into zero activity", async () => {
    stats.mockRejectedValue(new Error("unavailable"));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("Request statistics are unavailable");
    expect(within(screen.getByRole("row", { name: /First/ })).getAllByText("—")).toHaveLength(4);
  });

  it("keeps providers together without losing the request order within each provider", async () => {
    const user = userEvent.setup();
    stats.mockResolvedValue({ cards: [
      { card_id: "Third", total_requests: 3 },
      { card_id: "First", total_requests: 10 },
      { card_id: "Second", total_requests: 1 },
    ] });
    renderPage();
    await waitFor(() => expect(names()).toEqual(["First", "Third", "Second"]));
    await user.click(screen.getByRole("checkbox", { name: "Group by provider" }));
    expect(names()).toEqual(["First", "Second", "Third"]);
  });

  it("supports search, model, status, quota filters, presets, expandable details, and CSV formula safety", async () => {
    const user = userEvent.setup();
    environments.mockResolvedValue([
      card("Alpha-GLM", "glm", 15, { enabled_models: ["glm-5.4", "glm-5.3"], status: "error", last_error: "502 upstream", weekly: 10 }),
      card("Beta-GLM", "glm", 85, { enabled_models: ["glm-5.4"], proxy_mode: "profile", proxy_profile_id: "clash-gateway-7891", weekly: 90 }),
      card("Gamma-Kimi", "kimi_code", 65, { enabled_models: ["kimi-k2"], enabled: false, weekly: 90 }),
    ]);
    stats.mockResolvedValue({
      cards: [
        {
          card_id: "Alpha-GLM",
          total_requests: 10,
          succeeded_requests: 6,
          failed_requests: 4,
          retried_requests: 1,
          average_duration_ms: 420,
          input_tokens: 1200,
          output_tokens: 300,
          cache_rate: 0.25,
          total_cost_usd: 0.0125,
        },
        {
          card_id: "Beta-GLM",
          total_requests: 20,
          succeeded_requests: 20,
          failed_requests: 0,
          average_duration_ms: 150,
          input_tokens: 4000,
          output_tokens: 1000,
        },
      ],
    });

    renderPage();
    await screen.findByText("150 ms");
    expect(names()).toEqual(["Beta-GLM", "Alpha-GLM", "Gamma-Kimi"]);

    // Search filter matches model or name
    await user.type(screen.getByRole("textbox", { name: "Search cards" }), "kimi-k2");
    expect(names()).toEqual(["Gamma-Kimi"]);
    await user.click(screen.getByRole("button", { name: "Reset filters" }));
    expect(names()).toEqual(["Beta-GLM", "Alpha-GLM", "Gamma-Kimi"]);

    // Active only + status + quota filters
    await user.click(screen.getByRole("checkbox", { name: "Active only" }));
    expect(names()).toEqual(["Beta-GLM", "Alpha-GLM"]);
    await chooseSelectOption(user, screen.getByRole("combobox", { name: "Status" }), "Error");
    expect(names()).toEqual(["Alpha-GLM"]);
    await user.click(screen.getAllByRole("button", { name: "Clear" })[0]);
    await chooseSelectOption(user, screen.getByRole("combobox", { name: "Quota" }), "5h remaining <= 20%");
    expect(names()).toEqual(["Alpha-GLM"]);
    await user.click(screen.getByRole("button", { name: "Reset filters" }));

    // Preset switching & expanding detail row + filtering by model chip
    await user.click(screen.getByRole("button", { name: "Attention needed" }));
    expect(names()).toEqual(["Alpha-GLM"]);
    await user.click(screen.getByRole("button", { name: "Reset filters" }));

    await user.click(screen.getByRole("button", { name: "Expand details for Alpha-GLM" }));
    expect(await screen.findByText(/502 upstream/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Filter by model glm-5.3" }));
    expect(names()).toEqual(["Alpha-GLM"]);

    // CSV formula-injection escaping check
    const csv = buildRankingCsv(
      [
        {
          card: card("=cmd|' /C calc'!A0", "glm", 50) as never,
          counts: undefined,
          quota: { observed_at: null, plan_type: null, windows: [], balances: [] } as never,
          shortWindow: undefined,
          weeklyWindow: undefined,
          allWindows: [],
          kind: "glm",
          name: "=SUM(A1)",
          provider: "GLM",
          proxyLabel: "Default",
          status: "Ready",
          short: 50,
          weekly: 80,
          successRate: 100,
          succeeded: 5,
          failed: 0,
          retried: 0,
          duration: 120,
          requests: 5,
          tokens: 500,
          inputTokens: 400,
          outputTokens: 100,
          cacheRate: null,
          costUsd: null,
          needsAttention: false,
        },
      ],
      ["Name", "ID", "Provider", "Proxy", "5h", "Weekly", "Success", "Duration", "Requests", "Succeeded", "Failed", "Tokens", "Status", "Models"],
    );
    expect(csv.startsWith("\uFEFF")).toBe(true);
    expect(csv).toContain("\"'=SUM(A1)\"");
  });

  it("does not query for view-only users", async () => {
    auth.mockReturnValue({ accessToken: "token", userRole: "Admin", isViewOnly: true });
    renderPage();
    expect(await screen.findByText(/only available to admin/)).toBeVisible();
    expect(environments).not.toHaveBeenCalled();
    expect(stats).not.toHaveBeenCalled();
  });
});
