/** 本文件验证「版本与追踪」页面的展示、折叠区、失败提示与手动刷新节流反馈。 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { TrackedProjectsView } from "./TrackedProjectsPage";
import type { TrackedProjectsResponse } from "../api/TrackedProjectsApi";

const getTrackedMock = vi.fn();

vi.mock("../api/TrackedProjectsApi", () => ({
  getTrackedProjects: (...args: unknown[]) => getTrackedMock(...args),
}));

const sampleResponse: TrackedProjectsResponse = {
  product_series: "v2.2",
  product_tag: "v2.2.3-872a274ad7",
  cache_ttl_seconds: 86400,
  last_checked_at: "2026-12-21T03:00:00Z",
  next_auto_check_at: "2026-12-22T03:00:00Z",
  cached: false,
  refresh_throttled: false,
  projects: [
    {
      id: "litellm",
      name: "LiteLLM",
      group: "core",
      repository: "https://github.com/BerriAI/litellm",
      current_version: "v1.100.0",
      current_ref: "4ba8517134",
      license: "MIT / LGPL-3.0",
      latest_version: "v1.114.0",
      latest_url: "https://github.com/BerriAI/litellm/releases/tag/v1.114.0",
      observed_date: "2026-12-21",
      check_status: "ok",
      status: "behind",
      note_key: "litellm",
    },
    {
      id: "cliproxyapi",
      name: "CLIProxyAPI",
      group: "core",
      repository: "https://github.com/router-for-me/CLIProxyAPI",
      current_version: "v8.1.32",
      current_ref: "a628a52688",
      patch_sha256: "57765a0af5798873cc9dbe95c6e27dc464c6a43991bdb0e5418ae946ff2691db",
      license: "MIT",
      latest_version: "v8.1.32",
      observed_date: "2026-12-20",
      check_status: "error",
      check_error: "rate_limited",
      status: "up_to_date",
      note_key: "cliproxyapi",
    },
  ],
  components: [
    {
      id: "infra-postgres",
      name: "PostgreSQL",
      group: "infra",
      version: "postgres:16@sha256:c3107782...",
      source: "deploy/docker-compose.yml",
    },
    {
      id: "fw-next",
      name: "Next.js",
      group: "framework",
      version: "16.4.6",
      source: "ui/litellm-dashboard/package.json",
    },
  ],
};

const renderView = (accessToken: string | null = "token-1") => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <TrackedProjectsView accessToken={accessToken} />
    </QueryClientProvider>,
  );
};

describe("TrackedProjectsView", () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    await i18next.changeLanguage("zh-CN");
    getTrackedMock.mockResolvedValue(sampleResponse);
  });

  it("prompts unauthenticated visitors without calling the API", async () => {
    renderView(null);
    expect(await screen.findByText("请先登录后查看版本与追踪信息。")).toBeInTheDocument();
    expect(getTrackedMock).not.toHaveBeenCalled();
  });

  it("renders tracked projects, error notice, collapsible sections, and manual refresh", async () => {
    renderView("token-1");
    expect(await screen.findByText("LiteLLM")).toBeInTheDocument();
    expect(screen.getByText("v2.2.3-872a274ad7")).toBeInTheDocument();
    expect(screen.getByText("落后上游")).toBeInTheDocument();
    expect(screen.getByText("本次查询失败：触发限流")).toBeInTheDocument();
    expect(screen.getByText("基础镜像与运行底座（1 项）")).toBeInTheDocument();
    expect(screen.getByText("前端核心框架依赖（1 项）")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "立即检查" }));
    await waitFor(() =>
      expect(getTrackedMock).toHaveBeenCalledWith("token-1", { refresh: true }),
    );
  });
});
