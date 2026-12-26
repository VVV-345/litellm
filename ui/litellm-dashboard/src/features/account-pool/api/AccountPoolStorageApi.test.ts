import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  cleanupAccountPoolStorage,
  clearAccountPoolManagerLogs,
  getAccountPoolStorageUsage,
} from "./AccountPoolStorageApi";

const getMock = vi.fn();
const postMock = vi.fn();
const deleteMock = vi.fn();

vi.mock("@/components/networking", () => ({
  apiClient: {
    get: (...args: unknown[]) => getMock(...args),
    post: (...args: unknown[]) => postMock(...args),
    delete: (...args: unknown[]) => deleteMock(...args),
  },
}));

describe("AccountPoolStorageApi", () => {
  beforeEach(() => {
    getMock.mockReset();
    postMock.mockReset();
    deleteMock.mockReset();
  });

  it("requests cached and refreshed storage usage from the admin endpoint", async () => {
    getMock.mockResolvedValue({ project_bytes: 1024 });
    await getAccountPoolStorageUsage("token-abc");
    expect(getMock).toHaveBeenCalledWith("/account_pool/storage-usage", {
      accessToken: "token-abc",
      signal: undefined,
    });

    await getAccountPoolStorageUsage("token-abc", { refresh: true });
    expect(getMock).toHaveBeenLastCalledWith("/account_pool/storage-usage?refresh=true", {
      accessToken: "token-abc",
      signal: undefined,
    });
  });

  it("calls cleanup and manager-log deletion endpoints with explicit targets", async () => {
    postMock.mockResolvedValue({ target: "oauth_browser_temp", removed_count: 2, freed_bytes: 512 });
    await cleanupAccountPoolStorage("token-abc", "oauth_browser_temp");
    expect(postMock).toHaveBeenCalledWith("/account_pool/storage-cleanup", {
      accessToken: "token-abc",
      body: { target: "oauth_browser_temp" },
    });

    await cleanupAccountPoolStorage("token-abc", "runtime_rollouts", ["rel-a"]);
    expect(postMock).toHaveBeenLastCalledWith("/account_pool/storage-cleanup", {
      accessToken: "token-abc",
      body: { target: "runtime_rollouts", entry_names: ["rel-a"] },
    });

    deleteMock.mockResolvedValue({ deleted: 5 });
    await clearAccountPoolManagerLogs("token-abc", 14);
    expect(deleteMock).toHaveBeenCalledWith("/account_pool/manager-logs", {
      accessToken: "token-abc",
      query: { older_than_days: 14 },
    });
  });
});
