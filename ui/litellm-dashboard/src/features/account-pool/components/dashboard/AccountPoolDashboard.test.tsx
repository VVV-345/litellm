import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import userEvent from "@testing-library/user-event";
import { fireEvent, render as testingRender, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { AccountPoolDashboard } from "./AccountPoolDashboard";
import type { AccountPoolQuotaRefreshStatus } from "../../api/AccountPoolManagementApi";
import type { AccountPoolEnvironment } from "../../utils/AccountPoolTypes";

const render = (ui: ReactNode) =>
  testingRender(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      {ui}
    </QueryClientProvider>,
  );

const refreshStatus: AccountPoolQuotaRefreshStatus = {
  interval_minutes: 15,
  running: false,
  last_started_at: "2026-09-16T00:00:00Z",
  last_completed_at: "2026-09-16T00:05:00Z",
  next_refresh_at: "2026-09-16T00:20:00Z",
  last_failed_count: 0,
};

const fixtureEnvironment = (
  id: string,
  name: string,
  status: AccountPoolEnvironment["status"],
  enabled = true,
): AccountPoolEnvironment =>
  ({
    id,
    name,
    supplier: "openai_codex",
    provider_family: null,
    status,
    enabled,
    manual_cooldown: status === "cooling_down",
    configuration_pending: false,
    proxy_mode: "default_gateway",
    proxy_profile_id: null,
    enabled_models: ["gpt-5"],
  }) as unknown as AccountPoolEnvironment;

describe("AccountPoolDashboard", () => {
  it("filters a mixed set of ready, cooling, error, and awaiting cards", async () => {
    const user = userEvent.setup();
    const environments = [
      fixtureEnvironment("ready", "正常卡片", "ready"),
      fixtureEnvironment("cooling", "冷却卡片", "cooling_down"),
      fixtureEnvironment("error", "异常卡片", "error"),
      fixtureEnvironment("awaiting", "待授权卡片", "awaiting_authorization", false),
    ];

    render(
      <AccountPoolDashboard
        environments={environments}
        statsByCard={new Map()}
        statsLoading={false}
        renderCard={(environment) => <span>{environment.name}</span>}
        quotaRefreshStatus={refreshStatus}
        onRefreshQuotas={vi.fn()}
        refreshingQuotas={false}
      />,
    );

    expect(screen.getByText("正常卡片")).toBeInTheDocument();
    await user.click(screen.getByRole("combobox", { name: /运行状态/ }));
    await user.click(await screen.findByRole("option", { name: /冷却中/ }));

    expect(screen.getByText("冷却卡片")).toBeInTheDocument();
    expect(screen.queryByText("正常卡片")).not.toBeInTheDocument();
    expect(screen.queryByText("异常卡片")).not.toBeInTheDocument();
    expect(screen.queryByText("待授权卡片")).not.toBeInTheDocument();
  });

  it("reports failed statistics reads without hiding quota controls", () => {
    render(
      <AccountPoolDashboard
        environments={[]}
        statsByCard={new Map()}
        statsLoading={false}
        statsError
        renderCard={vi.fn()}
        quotaRefreshStatus={refreshStatus}
        onRefreshQuotas={vi.fn()}
        refreshingQuotas={false}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("调用统计读取失败");
    expect(screen.getAllByText(/暂无数据|Unknown/i).length).toBeGreaterThanOrEqual(5);
    expect(screen.getByRole("button", { name: /刷新额度|Refresh quotas/i })).toBeEnabled();
  });

  it("shows quota refresh timing and invokes the immediate refresh action", () => {
    const onRefreshQuotas = vi.fn();

    render(
      <AccountPoolDashboard
        environments={[]}
        statsByCard={new Map()}
        statsLoading={false}
        renderCard={vi.fn()}
        quotaRefreshStatus={refreshStatus}
        onRefreshQuotas={onRefreshQuotas}
        refreshingQuotas={false}
      />,
    );

    expect(screen.getByText(/最近额度刷新|Last quota refresh/i)).toBeInTheDocument();
    expect(screen.getByText(/下次额度刷新|Next quota refresh/i)).toBeInTheDocument();
    expect(screen.getByText(/09\/16 08:05/)).toBeInTheDocument();
    expect(screen.getByText(/09\/16 08:20/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /刷新额度|Refresh quotas/i }));

    expect(onRefreshQuotas).toHaveBeenCalledOnce();
  });

  it("shows gateway response-header p95 and p99 with the sample count", () => {
    render(
      <AccountPoolDashboard
        environments={[]}
        statsByCard={new Map()}
        statsLoading={false}
        gatewayLatency={{ p95_ms: 125.4, p99_ms: 240.8, sample_count: 100 }}
        renderCard={vi.fn()}
        quotaRefreshStatus={refreshStatus}
        onRefreshQuotas={vi.fn()}
        refreshingQuotas={false}
      />,
    );

    expect(screen.getByText("代理网关 P95")).toBeInTheDocument();
    fireEvent.click(screen.getByText("更多统计"));
    expect(screen.getByText(/代理网关 P99/)).toBeInTheDocument();
    expect(screen.getByText("125 ms")).toBeInTheDocument();
    expect(screen.getByText(/241 ms/)).toBeInTheDocument();
    expect(screen.getByText(/近 7 天 100 个样本/)).toBeInTheDocument();
  });
});

it("offers day selection and switches the number display without changing statistics", async () => {
  const onDays = vi.fn();
  const onCompact = vi.fn();
  render(
    <AccountPoolDashboard
      environments={[]}
      statsByCard={new Map()}
      statsLoading={false}
      statsDays={7}
      onStatsDaysChange={onDays}
      compactNumbers={true}
      onCompactNumbersChange={onCompact}
      renderCard={vi.fn()}
      quotaRefreshStatus={null}
      onRefreshQuotas={vi.fn()}
      refreshingQuotas={false}
    />,
  );
  fireEvent.click(screen.getByText("更多统计"));
  expect(screen.getByText(/标准调用日志，近 7 天/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "数字：K/M/B" }));
  expect(onCompact).toHaveBeenCalledWith(false);
  const user = userEvent.setup();
  await user.click(screen.getByRole("combobox", { name: "统计天数" }));
  await user.click(await screen.findByRole("option", { name: "近 90 天" }));
  expect(onDays).toHaveBeenCalledWith(90);
});
