import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AccountPoolSettingsOverview } from "./AccountPoolSettingsOverview";

const getSettings = vi.fn();
vi.mock("../../api/AccountPoolManagementApi", () => ({
  getAccountPoolSettings: (...args: unknown[]) => getSettings(...args),
}));
vi.mock("@/components/networking", () => ({
  serverRootPath: "",
  apiClient: {
    get: async (path: string) =>
      path.startsWith("/router/")
        ? {
            fields: [
              { field_name: "routing_strategy", field_value: "simple-shuffle" },
              { field_name: "num_retries", field_value: 0 },
            ],
          }
        : [{ field_name: "max_parallel_requests", field_value: 6 }],
  },
}));
const renderOverview = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AccountPoolSettingsOverview accessToken="token" />
    </QueryClientProvider>,
  );

describe("global settings overview", () => {
  beforeEach(() => {
    getSettings.mockReset();
    getSettings.mockResolvedValue({
      version: 17,
      requires_reload: true,
      values: {
        default_concurrency_limit: 7,
        default_route: "quota",
        request_retry: 1,
        max_retry_credentials: 3,
        max_retry_interval: 15,
        streaming_enabled: false,
        full_logging_enabled: true,
        streaming_profiles: [
          {
            id: "stream-profile",
            name: "Card streaming",
            card_ids: ["card-a"],
            inherit_global: false,
            values: { enabled: true },
          },
        ],
      },
    });
  });
  it("shows server values, card overrides and direct destinations without editors", async () => {
    renderOverview();
    expect(await screen.findByText(/配置版本 17/)).toBeInTheDocument();
    expect(screen.getByText(/需重新加载/)).toBeInTheDocument();
    const user = userEvent.setup();
    expect(screen.queryByText("7")).not.toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: /新账号默认值/ }));
    expect(screen.getByText("7")).toBeVisible();
    await user.click(screen.getByRole("tab", { name: /流式传输/ }));
    expect(screen.getByText("关闭")).toBeVisible();
    expect(screen.getByText(/Card streaming/)).toHaveTextContent("card-a");
    expect(screen.getByRole("link", { name: "流式传输" })).toHaveAttribute(
      "href",
      expect.stringMatching(/^\/ui\/policy-center\/?\?section=streaming$/),
    );
    await user.click(screen.getByRole("tab", { name: /LiteLLM 路由、重试与回退/ }));
    expect(await screen.findByText("simple-shuffle")).toBeVisible();
    await user.click(screen.getByRole("tab", { name: /供应商模型与访问/ }));
    expect(screen.getByRole("link", { name: "供应商模型与访问" })).toHaveAttribute(
      "href",
      expect.stringMatching(/^\/ui\/policy-center\/?\?section=access$/),
    );
    await user.click(screen.getByRole("tab", { name: /日常日志与完整日志/ }));
    expect(screen.getByRole("link", { name: "日常日志与完整日志" })).toHaveAttribute(
      "href",
      expect.stringMatching(/^\/ui\/logs\/?\?log_view=settings$/),
    );
    await user.click(screen.getByRole("tab", { name: /运行插件/ }));
    expect(screen.getByRole("link", { name: "运行插件" })).toHaveAttribute(
      "href",
      expect.stringMatching(/^\/ui\/account-pool\/?\?tab=settings-overview&section=plugins$/),
    );
    expect(screen.queryByRole("tab", { name: /自动更新/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "保留的旧路由值" })).not.toBeInTheDocument();
  });
  it("uses distinct semantic icons without changing link labels", async () => {
    renderOverview();
    await screen.findByText(/配置版本 17/);
    for (const [name, icon] of [
      ["新账号默认值", "user-plus"],
      ["出站网络", "network"],
      ["认证刷新", "key-round"],
      ["运行插件", "puzzle"],
      ["日常日志与完整日志", "scroll-text"],
    ]) {
      await userEvent.setup().click(screen.getByRole("tab", { name: new RegExp(name) }));
      expect(screen.getByRole("link", { name }).querySelector(`.lucide-${icon}`)).toHaveAttribute(
        "aria-hidden",
        "true",
      );
    }
  });
  it("reports unavailable settings rather than displaying defaults", async () => {
    getSettings.mockRejectedValue(new Error("unavailable"));
    renderOverview();
    expect(await screen.findByRole("alert")).toHaveTextContent("运行配置读取失败");
    expect(screen.queryByText(/配置版本/)).not.toBeInTheDocument();
  });
});
