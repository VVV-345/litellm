/** 验证榜单使用卡片 ID 而不是卡名归集数据，且无权限时不请求数据。 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import i18n from "@/i18n";
import Ranking from "./page";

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
const card = (id: string, provider_family: string, quota: number | null) => ({
  id,
  name: id,
  supplier: "openai_compatible",
  provider_family,
  status: "ready",
  enabled_models: ["sample-model"],
  quota: {
    windows:
      quota == null
        ? []
        : [
            { name: "5 hour", window_minutes: 300, remaining_percent: quota },
            { name: "Weekly", window_minutes: 10080, remaining_percent: 0 },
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
    await user.selectOptions(screen.getByRole("combobox", { name: "Provider" }), "glm");
    expect(names()).toEqual(["Second", "First"]);
    await user.selectOptions(screen.getByRole("combobox", { name: "Statistics period" }), "30");
    await waitFor(() => expect(stats).toHaveBeenCalledWith("token", 30, expect.anything()));
    await user.hover(screen.getByRole("button", { name: "First" }));
    expect(await screen.findByText(/Enabled models: sample-model/)).toBeVisible();
  });
  it("does not turn a failed statistics request into zero activity", async () => {
    stats.mockRejectedValue(new Error("unavailable"));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("Request statistics are unavailable");
    expect(within(screen.getByRole("row", { name: /First/ })).getAllByText("—")).toHaveLength(2);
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
  it("does not query for view-only users", async () => {
    auth.mockReturnValue({ accessToken: "token", userRole: "Admin", isViewOnly: true });
    renderPage();
    expect(await screen.findByText(/only available to admin/)).toBeVisible();
    expect(environments).not.toHaveBeenCalled();
    expect(stats).not.toHaveBeenCalled();
  });
});
