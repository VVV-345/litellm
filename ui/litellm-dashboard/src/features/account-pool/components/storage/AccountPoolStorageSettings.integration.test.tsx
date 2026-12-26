/** 本文件验证「存储空间」设置页的权限保护、明细展示与确认清理联动。 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AccountPoolStorageSettings } from "./AccountPoolStorageSettings";
import type { AccountPoolStorageUsage } from "../../api/AccountPoolStorageApi";
import type { ReleaseImageView, ReleaseView } from "../../api/AccountPoolReleasesApi";

const getUsageMock = vi.fn();
const cleanupMock = vi.fn();
const clearManagerLogsMock = vi.fn();
const fullLogStorageMock = vi.fn();
const clearFullLogsMock = vi.fn();
const opLogStorageMock = vi.fn();
const clearOpLogsMock = vi.fn();
const listReleasesMock = vi.fn();
const scanReleaseImagesMock = vi.fn();
const prepareReleaseMock = vi.fn();
const executeReleaseMock = vi.fn();

vi.mock("../../api/AccountPoolStorageApi", () => ({
  getAccountPoolStorageUsage: (...args: unknown[]) => getUsageMock(...args),
  cleanupAccountPoolStorage: (...args: unknown[]) => cleanupMock(...args),
  clearAccountPoolManagerLogs: (...args: unknown[]) => clearManagerLogsMock(...args),
}));

vi.mock("../../api/AccountPoolReleasesApi", () => ({
  listReleases: (...args: unknown[]) => listReleasesMock(...args),
  scanReleaseImages: (...args: unknown[]) => scanReleaseImagesMock(...args),
  prepareRelease: (...args: unknown[]) => prepareReleaseMock(...args),
  executeRelease: (...args: unknown[]) => executeReleaseMock(...args),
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
  rollout_items: [
    {
      release_id: "rel-active",
      bytes: 2 * 1024 * 1024,
      file_count: 10,
      age_hours: 1.5,
      active: true,
      cleanable: false,
      truncated: false,
    },
    {
      release_id: "rel-recent",
      bytes: 1024 * 1024,
      file_count: 4,
      age_hours: 3.0,
      active: false,
      cleanable: false,
      truncated: false,
    },
  ],
  collected_at: "2026-12-20T12:00:00Z",
  cached: false,
  truncated: false,
  manager_included: true,
};

const currentPair: NonNullable<ReleaseView["current"]> = {
  id: "a".repeat(24),
  commit: "1".repeat(40),
  images: [
    { service: "litellm", image_id: `sha256:${"1".repeat(64)}`, repository: "r", revision: "1".repeat(40), size: 500 * 1024 * 1024, digests: [] },
    { service: "account-pool", image_id: `sha256:${"2".repeat(64)}`, repository: "r", revision: "1".repeat(40), size: 200 * 1024 * 1024, digests: [] },
  ],
};

const oldPair: NonNullable<ReleaseView["current"]> = {
  id: "b".repeat(24),
  commit: "2".repeat(40),
  images: [
    { service: "litellm", image_id: `sha256:${"3".repeat(64)}`, repository: "r", revision: "2".repeat(40), size: 400 * 1024 * 1024, digests: [] },
    { service: "account-pool", image_id: `sha256:${"4".repeat(64)}`, repository: "r", revision: "2".repeat(40), size: 100 * 1024 * 1024, digests: [] },
  ],
};

const sampleReleaseView: ReleaseView = {
  current: currentPair,
  versions: [
    {
      pair: currentPair,
      current: true,
      available: true,
      note: "当前版本",
      backup: {
        pair: currentPair,
        created_at: 1_798_000_000,
        archive_bytes: 50 * 1024 * 1024,
        archive_sha256: "a".repeat(64),
        compose_sha256: "b".repeat(64),
        schema_fingerprint: "fp",
        configuration_source: "running",
      },
    },
    {
      pair: oldPair,
      current: false,
      available: true,
      note: "旧版本",
      backup: {
        pair: oldPair,
        created_at: 1_797_900_000,
        archive_bytes: 40 * 1024 * 1024,
        archive_sha256: "c".repeat(64),
        compose_sha256: "d".repeat(64),
        schema_fingerprint: "fp",
        configuration_source: "running",
      },
    },
  ],
  guide: "",
  default_guide: "",
  revision: 7,
  location: "/var/lib/litellm-releases/backups",
  free_bytes: 20 * 1024 * 1024 * 1024,
  database_backups_enabled: false,
  problems: [],
  job: null,
};

const sampleImagesView: ReleaseImageView = {
  revision: 7,
  dangling_image_count: 2,
  dangling_image_bytes: 128 * 1024 * 1024,
  supports_unbacked_delete: true,
  supports_dangling_prune: true,
  versions: [
    { pair: currentPair, current: true, backed_up: true, image_users: ["litellm"], protected_reason: null },
    { pair: oldPair, current: false, backed_up: false, image_users: [], protected_reason: null },
  ],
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
    listReleasesMock.mockResolvedValue(sampleReleaseView);
    scanReleaseImagesMock.mockResolvedValue(sampleImagesView);
    prepareReleaseMock.mockImplementation(async (_token: string, action: unknown) => ({
      token: "f".repeat(64),
      action,
      delay_seconds: 0,
      expires_in_seconds: 300,
      current_commit: currentPair.commit,
    }));
    executeReleaseMock.mockResolvedValue({
      id: "job-1",
      action: { action: "prune_dangling_images", revision: 7 },
      status: "queued",
      phase: "排队中",
      message: "",
      created_at: 1_798_000_000,
      updated_at: 1_798_000_000,
    });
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

  it("inspects rollout items, locks active dirs, and deletes selected inactive dirs", async () => {
    cleanupMock.mockResolvedValue({ target: "runtime_rollouts", removed_count: 1, freed_bytes: 1024 * 1024 });
    renderPage("Admin");

    const toggleBtn = await screen.findByRole("button", { name: /逐条查看回滚目录/ });
    fireEvent.click(toggleBtn);

    const activeCheckbox = await screen.findByRole("checkbox", { name: "选择回滚目录 rel-active" });
    expect(activeCheckbox).toHaveAttribute("aria-disabled", "true");

    const recentCheckbox = screen.getByRole("checkbox", { name: "选择回滚目录 rel-recent" });
    fireEvent.click(recentCheckbox);

    fireEvent.click(screen.getByRole("button", { name: "删除所选目录 (1)" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认清理" }));

    await waitFor(() => {
      expect(cleanupMock).toHaveBeenCalledWith("token-1", "runtime_rollouts", ["rel-recent"]);
    });
  });

  it("manages release backups, unbacked local images, and dangling image prune", async () => {
    renderPage("Admin");

    expect(await screen.findByText(/部署版本备份占用（release-worker）：90.00 MB（2 个版本）/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("checkbox", { name: `选择备份版本 ${oldPair.commit.slice(0, 10)}` }));
    fireEvent.click(screen.getByRole("button", { name: "删除所选备份 (1)" }));
    await waitFor(() => {
      expect(prepareReleaseMock).toHaveBeenCalledWith("token-1", {
        action: "delete_backups",
        version_ids: [oldPair.id],
        revision: 7,
      });
    });
    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
    await waitFor(() => {
      expect(executeReleaseMock).toHaveBeenCalledWith("token-1", "f".repeat(64), "");
    });

    fireEvent.click(screen.getByRole("button", { name: "扫描本机镜像" }));
    expect(await screen.findByText("2 个 · 约 128.0 MB")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "清理悬空镜像" }));
    await waitFor(() => {
      expect(prepareReleaseMock).toHaveBeenLastCalledWith("token-1", {
        action: "prune_dangling_images",
        revision: 7,
      });
    });
    fireEvent.click(await screen.findByRole("button", { name: "确认执行" }));
    await waitFor(() => {
      expect(executeReleaseMock).toHaveBeenCalledTimes(2);
    });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    fireEvent.click(await screen.findByRole("checkbox", { name: `选择本机镜像 ${oldPair.commit.slice(0, 10)}` }));
    fireEvent.click(screen.getByRole("button", { name: "删除所选镜像 (1)" }));
    await waitFor(() => {
      expect(prepareReleaseMock).toHaveBeenLastCalledWith("token-1", {
        action: "delete_images",
        version_ids: [oldPair.id],
        allow_unbacked: true,
        revision: 7,
      });
    });
    expect(await screen.findByText(/包含 1 个未备份版本/)).toBeInTheDocument();
  });

  it("degrades gracefully when release-worker returns 503", async () => {
    listReleasesMock.mockRejectedValueOnce(new Error("503 Service Unavailable"));
    renderPage("Admin");

    expect(await screen.findByText("主号 Codex")).toBeInTheDocument();
    expect(await screen.findByText(/独立发布服务 release-worker 未启用或暂时不可用/)).toBeInTheDocument();
  });

  it("disables unbacked delete and dangling prune when release-worker lacks capabilities", async () => {
    scanReleaseImagesMock.mockResolvedValueOnce({
      revision: 7,
      dangling_image_count: 2,
      dangling_image_bytes: 128 * 1024 * 1024,
      versions: [
        { pair: currentPair, current: true, backed_up: true, image_users: ["litellm"], protected_reason: null },
        { pair: oldPair, current: false, backed_up: false, image_users: [], protected_reason: null },
      ],
    });
    renderPage("Admin");

    fireEvent.click(await screen.findByRole("button", { name: "扫描本机镜像" }));
    expect(await screen.findByText(/release-worker 版本较旧/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "清理悬空镜像" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: `选择本机镜像 ${oldPair.commit.slice(0, 10)}` })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });
});
