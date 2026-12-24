/** 本文件验证「存储空间」设置页的权限保护、明细展示与确认清理联动。 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AccountPoolStorageSettings } from "./AccountPoolStorageSettings";
import type { AccountPoolStorageUsage } from "../../api/AccountPoolStorageApi";

const getUsageMock = vi.fn();
const cleanupMock = vi.fn();
const clearManagerLogsMock = vi.fn();
const fullLogStorageMock = vi.fn();
const clearFullLogsMock = vi.fn();
const opLogStorageMock = vi.fn();
const clearOpLogsMock = vi.fn();

vi.mock("../../api/AccountPoolStorageApi", () => ({
  getAccountPoolStorageUsage: (...args: unknown[]) => getUsageMock(...args),
  cleanupAccountPoolStorage: (...args: unknown[]) => cleanupMock(...args),
  clearAccountPoolManagerLogs: (...args: unknown[]) => clearManagerLogsMock(...args),
}));

vi.mock("@/components/view_logs/fullLogsApi", () => ({
  fullLogStorage: (...args: unknown[]) => fullLogStorageMock(...args),
  clearFullLogs: (...args: unknown[]) => clearFullLogsMock(...args),
}));

vi.mock("@/components/view_logs/operationLogsApi", () => ({
  getOperationLogStorage: (...args: unknown[]) => opLogStorageMock(...args),
  clearOperationLogs: (...args: unknown[]) => clearOpLogsMock(...args),
}));

const sampleUsage: AccountPoolStorageUsage = {
  project_bytes: 10 * 1024 * 1024,
  project_file_count: 120,
  disk: {
    total_bytes: 100 * 1024 * 1024,
    used_bytes: 40 * 1024 * 1024,
    free_bytes: 60 * 1024 * 1024,
    project_share_percent: 10,
  },
  categories: [
    { category: "logs", bytes: 4 * 1024 * 1024, file_count: 20, share_percent: 40 },
    { category: "cards", bytes: 3 * 1024 * 1024, file_count: 15, share_percent: 30 },
    { category: "database", bytes: 3 * 1024 * 1024, file_count: 0, share_percent: 30 },
  ],
  cards: [
    {
      card_id: "card-1",
      name: "主号 Codex",
      provider: "openai",
      status: "ready",
      bytes: 3 * 1024 * 1024,
      file_count: 15,
      share_percent: 30,
      truncated: false,
    },
  ],
  cleanable: [
    {
      key: "oauth_browser_temp",
      bytes: 512 * 1024,
      item_count: 2,
      min_age_hours: 2,
      truncated: false,
    },
    {
      key: "runtime_rollouts",
      bytes: 0,
      item_count: 0,
      min_age_hours: 24,
      truncated: false,
    },
  ],
  items: [
    {
      key: "logs:full-logs",
      category: "logs",
      label: "full-logs",
      bytes: 4 * 1024 * 1024,
      file_count: 20,
      share_percent: 40,
      truncated: false,
    },
  ],
  collected_at: "2026-12-20T12:00:00Z",
  cached: false,
  truncated: false,
  manager_included: true,
};

const renderPage = (role = "Admin", isViewOnly = false) => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <AccountPoolStorageSettings accessToken="token-1" userRole={role} isViewOnly={isViewOnly} />
    </QueryClientProvider>,
  );
};

describe("AccountPoolStorageSettings", () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    await i18next.changeLanguage("zh-CN");
    getUsageMock.mockResolvedValue(sampleUsage);
    fullLogStorageMock.mockResolvedValue({ location: "/var/lib/litellm/full-logs/conversations.sqlite3", row_count: 42, allocated_bytes: 2 * 1024 * 1024 });
    opLogStorageMock.mockResolvedValue({ row_count: 18, allocated_bytes: 1024 * 1024 });
    clearFullLogsMock.mockResolvedValue({ deleted: 12 });
    cleanupMock.mockResolvedValue({ target: "oauth_browser_temp", removed_count: 2, freed_bytes: 512 * 1024 });
  });

  it("blocks non-admin roles without calling storage APIs", async () => {
    renderPage("Internal User");
    expect(await screen.findByText("仅代理管理员可查看或清理项目存储空间。")).toBeInTheDocument();
    expect(getUsageMock).not.toHaveBeenCalled();
  });

  it("blocks view-only admins without calling storage APIs", async () => {
    renderPage("Admin", true);
    expect(await screen.findByText("仅代理管理员可查看或清理项目存储空间。")).toBeInTheDocument();
    expect(getUsageMock).not.toHaveBeenCalled();
  });

  it("displays usage breakdown and executes confirmed cleanup actions", async () => {
    renderPage("Admin");

    expect(await screen.findByText("主号 Codex")).toBeInTheDocument();
    expect(screen.getByText("10.00 MB")).toBeInTheDocument();
    expect(screen.getByText("full-logs")).toBeInTheDocument();

    const cleanButtons = screen.getAllByRole("button", { name: "清理" });
    fireEvent.click(cleanButtons[3]);

    const confirmBtn = await screen.findByRole("button", { name: "确认清理" });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(cleanupMock).toHaveBeenCalledWith("token-1", "oauth_browser_temp");
    });
    expect(await screen.findByText("过期 OAuth 浏览器临时目录：已移除 2 个目录，释放 512.0 KB。")).toBeInTheDocument();
    expect(getUsageMock).toHaveBeenCalledWith("token-1", { refresh: true });
  });
});
