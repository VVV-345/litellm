import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { AccountPoolStorageCard, formatStorageBytes } from "./AccountPoolStorageCard";

const sampleUsage = {
  project_bytes: 128 * 1024 * 1024,
  project_file_count: 1420,
  disk: {
    total_bytes: 50 * 1024 * 1024 * 1024,
    used_bytes: 20 * 1024 * 1024 * 1024,
    free_bytes: 30 * 1024 * 1024 * 1024,
    project_share_percent: 0.25,
  },
  items: [
    {
      key: "database:postgres",
      category: "database" as const,
      label: "postgres",
      bytes: 80 * 1024 * 1024,
      file_count: 0,
      share_percent: 62.5,
      truncated: false,
    },
    {
      key: "logs:full-logs",
      category: "logs" as const,
      label: "full-logs",
      bytes: 48 * 1024 * 1024,
      file_count: 30,
      share_percent: 37.5,
      truncated: false,
    },
  ],
  collected_at: "2026-12-18T08:00:00Z",
  cached: true,
  truncated: false,
  manager_included: true,
};

describe("AccountPoolStorageCard", () => {
  it("formats byte values clearly across units", () => {
    expect(formatStorageBytes(512)).toBe("512 B");
    expect(formatStorageBytes(1536)).toBe("1.50 KB");
    expect(formatStorageBytes(128 * 1024 * 1024)).toBe("128.0 MB");
    expect(formatStorageBytes(2.5 * 1024 * 1024 * 1024)).toBe("2.50 GB");
  });

  it("renders project storage usage, breakdown items, and triggers refresh", async () => {
    const onRefresh = vi.fn();
    render(<AccountPoolStorageCard usage={sampleUsage} onRefresh={onRefresh} />);

    expect(screen.getByTestId("account-pool-storage-card")).toBeInTheDocument();
    expect(screen.getByText("128.0 MB")).toBeInTheDocument();
    expect(screen.getByText(/0\.25%/)).toBeInTheDocument();
    expect(screen.getByText("postgres")).toBeInTheDocument();
    expect(screen.getByText("full-logs")).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /刷新存储统计|Refresh Storage/i }));
    expect(onRefresh).toHaveBeenCalledTimes(1);
  });

  it("renders a non-blocking status message on error", () => {
    render(<AccountPoolStorageCard usage={null} error />);
    expect(screen.getByRole("status")).toBeInTheDocument();
  });
});
