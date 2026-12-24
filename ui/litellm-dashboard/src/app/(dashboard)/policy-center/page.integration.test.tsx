import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { beforeEach, describe, expect, it, vi } from "vitest";

import PolicyCenterPage from "./page";

vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams() }));
const getSettings = vi.fn();
const getRoutingStatus = vi.fn();
const updateSettings = vi.fn();
const resetPolicy = vi.fn();
const listPolicies = vi.fn();
const setCallbacks = vi.fn();

const cardInheriting = {
  id: "00000000-0000-4000-8000-000000000001",
  name: "继承卡片",
  enabled_models: ["gpt-5"],
};

const cardIndependent = {
  id: "00000000-0000-4000-8000-000000000002",
  name: "独立卡片",
  enabled_models: ["gpt-5"],
};

const authorized = { accessToken: "token", userId: "user", userRole: "Admin", isViewOnly: false };

vi.mock("@/app/(dashboard)/hooks/useAuthorized", () => ({
  default: () => authorized,
}));

vi.mock("@/features/account-pool/hooks/useAccountPoolQuery", () => ({
  useAccountPoolQuery: () => ({ data: [cardInheriting, cardIndependent], isLoading: false }),
}));

vi.mock("@/features/account-pool/hooks/accountPoolOptions", () => ({
  accountPoolPolicyOptions: () => ({
    queryKey: ["account-pool", "policies", "token"],
    queryFn: () => listPolicies(),
  }),
}));

vi.mock("@/features/account-pool/api/AccountPoolManagementApi", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/features/account-pool/api/AccountPoolManagementApi")>();
  return {
    ...original,
    getAccountPoolRoutingStatus: (...args: unknown[]) => getRoutingStatus(...args),
    getAccountPoolSettings: (...args: unknown[]) => getSettings(...args),
    updateAccountPoolSettings: (...args: unknown[]) => updateSettings(...args),
    resetAccountPolicy: (...args: unknown[]) => resetPolicy(...args),
  };
});

vi.mock("@/components/networking", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/components/networking")>();
  return {
    ...original,
    getCallbacksCall: () => Promise.resolve({ router_settings: { account_pool_routing: { selection: "native" } } }),
    setCallbacksCall: (...args: unknown[]) => {
      setCallbacks(...args);
      return Promise.resolve({});
    },
  };
});

vi.mock("@/components/Settings/RuntimeSettings/RuntimePolicyDialog", () => ({
  RuntimePolicyDialog: ({ environment }: { environment: { name: string } }) => (
    <div data-testid="policy-dialog">{environment.name}</div>
  ),
}));

vi.mock("@/components/Settings/RuntimeSettings/RuntimeConfigDialog", () => ({
  default: ({ environment }: { environment: { name: string } }) => (
    <div data-testid="runtime-config-dialog">{environment.name}</div>
  ),
}));

vi.mock("@/components/Settings/RuntimeSettings/RuntimeSettings", () => ({
  default: ({ category }: { category: string }) => <div data-testid={`runtime-settings-${category}`} />,
}));

vi.mock("@/lib/toast", () => ({
  toast: { success: vi.fn(), error: vi.fn(), fromError: vi.fn() },
}));

const settingsView = {
  version: 4,
  values: {
    default_route: "auto",
    default_concurrency_limit: 1,
    max_attempts: 3,
    request_timeout_seconds: 120,
    quota_reserve_percent: 75,
    quota_reserve_5h_percent: null,
    quota_reserve_weekly_percent: null,
    quota_snapshot_max_age: 600,
  },
  requires_reload: false,
};

beforeEach(() => {
  authorized.userRole = "Admin";
  authorized.isViewOnly = false;
  getSettings.mockResolvedValue(settingsView);
  listPolicies.mockResolvedValue([
    { card_id: cardIndependent.id, version: 2, policy: { routing: { strategy: "plan" } } },
  ]);
  updateSettings.mockResolvedValue(settingsView);
  resetPolicy.mockResolvedValue({ card_id: cardIndependent.id, version: 0, policy: {} });
  vi.spyOn(window, "confirm").mockReturnValue(true);
});

const renderPage = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <PolicyCenterPage />
    </QueryClientProvider>,
  );
};

describe("policy center", () => {
  it("marks inheriting and independent cards and only offers reset for the exception", async () => {
    renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /卡片独立配置/ }));
    expect(await screen.findByText("继承全局")).toBeInTheDocument();
    expect(screen.getByText("独立配置 v2")).toBeInTheDocument();
    expect(screen.getByText(/当前 1 张卡片继承全局，1 张卡片独立配置/)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "回归全局" })).toHaveLength(1);
    expect(screen.queryByTestId("runtime-settings-common")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "新卡片默认值" }));
    expect(screen.getByTestId("runtime-settings-common")).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: "流式传输" }));
    expect(screen.getByTestId("runtime-settings-streaming")).toBeVisible();
  });

  it("saves quota thresholds through the policy runtime section", async () => {
    renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /额度阈值/ }));
    const reserve = await screen.findByLabelText("额度预留（%）");
    fireEvent.change(reserve, { target: { value: "80" } });
    fireEvent.click(screen.getByRole("button", { name: "保存卡内默认" }));

    await waitFor(() => expect(updateSettings).toHaveBeenCalled());
    expect(updateSettings).toHaveBeenCalledWith(
      "token",
      expect.objectContaining({
        version: 4,
        values: expect.objectContaining({ quota_reserve_percent: 80, quota_snapshot_max_age: 600 }),
      }),
      "policy",
    );
  });

  it("shows stale quota data as informational rather than an interception", async () => {
    const routingStatus = {
      eligible: true,
      resolved_model: "gpt-5",
      age_seconds: 1000,
      max_age_seconds: 300,
      stale_grace_seconds: 900,
      inherits_global: true,
      windows: [],
      gates: [{ gate: "freshness", passed: true, detail: "expired" }],
    };
    getRoutingStatus.mockResolvedValue(routingStatus);
    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /运行判定/ }));
    const trigger = await screen.findByText("选择卡片");
    fireEvent.click(trigger);
    fireEvent.click(await screen.findByRole("option", { name: "继承卡片" }));
    fireEvent.click(screen.getByRole("button", { name: "查看判定" }));
    expect(await screen.findByText("额度数据状态：已过期，仅供参考（不单独拦截）")).toBeInTheDocument();
    expect(screen.getByText("可用")).toBeInTheDocument();
  });

  it("hides the policy center from non-admin roles", () => {
    authorized.userRole = "viewer";

    renderPage();

    expect(screen.getByText(/only available to admin users/i)).toBeInTheDocument();
    expect(screen.queryByText("跨卡调度")).not.toBeInTheDocument();
  });

  it("opens the independent policy editor from the card list", async () => {
    renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /卡片独立配置/ }));
    fireEvent.click(await screen.findByRole("button", { name: "设为独立配置" }));

    expect(await screen.findByTestId("policy-dialog")).toHaveTextContent("继承卡片");
  });

  it("saves cross-card routing through the router settings payload", async () => {
    renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /跨卡调度/ }));
    fireEvent.click(await screen.findByRole("switch", { name: "同一会话优先使用同一卡片" }));
    const saveRouting = screen.getByRole("button", { name: "保存跨卡调度" });
    await waitFor(() => expect(saveRouting).toBeEnabled());
    fireEvent.click(saveRouting);

    await waitFor(() => expect(setCallbacks).toHaveBeenCalled());
    expect(setCallbacks).toHaveBeenCalledWith("token", {
      router_settings: expect.objectContaining({
        account_pool_routing: expect.objectContaining({ session_affinity: false }),
      }),
    });
  });

  it("resets an independent card after confirmation", async () => {
    renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /卡片独立配置/ }));
    const reset = await screen.findByRole("button", { name: "回归全局" });
    fireEvent.click(reset);
    fireEvent.click(await screen.findByRole("button", { name: "确认回归" }));

    await waitFor(() => expect(resetPolicy).toHaveBeenCalledWith("token", cardIndependent.id));
  });

  it("renders English copy when language is switched to en", async () => {
    await i18next.changeLanguage("en");
    renderPage();

    expect(screen.getByRole("heading", { name: "Policy Center" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Cross-Card Routing/ })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Per-Card Overrides/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: /Per-Card Overrides/ }));
    expect(await screen.findByText("Inherits global")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reset to Global" })).toBeInTheDocument();
  });
});
