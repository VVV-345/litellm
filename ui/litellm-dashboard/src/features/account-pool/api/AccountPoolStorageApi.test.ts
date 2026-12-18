import { beforeEach, describe, expect, it, vi } from "vitest";

import { getAccountPoolStorageUsage } from "./AccountPoolStorageApi";

const getMock = vi.fn();

vi.mock("@/components/networking", () => ({
  apiClient: {
    get: (...args: unknown[]) => getMock(...args),
  },
}));

describe("AccountPoolStorageApi", () => {
  beforeEach(() => {
    getMock.mockReset();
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
});
