/** 验证完整会话导出分页拉取在触达上限时显式标记 truncated 而非静默丢轮次。 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { loadAllSessionRecords } from "./fullLogSessionExport";
import { getFullLog, listFullLogs, type FullLogRecord, type FullLogSummary } from "./fullLogsApi";

vi.mock("./fullLogsApi", () => ({
  listFullLogs: vi.fn(),
  getFullLog: vi.fn(),
}));

const makeSummary = (idx: number): FullLogSummary =>
  ({
    event_id: `ev-${idx}`,
    request_id: `req-${idx}`,
    attempt: 1,
    started_at: new Date(1_798_000_000_000 + idx * 1000).toISOString(),
  }) as unknown as FullLogSummary;

const makeRecord = (idx: number): FullLogRecord =>
  ({
    event_id: `ev-${idx}`,
    request_id: `req-${idx}`,
    attempt: 1,
    started_at: new Date(1_798_000_000_000 + idx * 1000).toISOString(),
  }) as unknown as FullLogRecord;

describe("loadAllSessionRecords", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getFullLog).mockImplementation(async (_token, id) => makeRecord(Number(id.slice(3))));
  });

  it("reports truncated=true when maxTurns stops pagination before session ends", async () => {
    vi.mocked(listFullLogs).mockResolvedValueOnce({
      items: [makeSummary(1), makeSummary(2), makeSummary(3)],
      has_more: true,
      totals: {
        requests: 5,
        attempts: 5,
        input_tokens: 0,
        output_tokens: 0,
        cache_read_input_tokens: 0,
        cache_creation_input_tokens: 0,
        unknown_cost_attempts: 0,
      },
    });
    const result = await loadAllSessionRecords("token", { session_id: "s1" }, {}, 2);
    expect(result.truncated).toBe(true);
    expect(result.records.map((r) => r.event_id)).toEqual(["ev-1", "ev-2"]);
  });

  it("reports truncated=false when all pages are consumed", async () => {
    vi.mocked(listFullLogs).mockResolvedValueOnce({
      items: [makeSummary(1), makeSummary(2)],
      has_more: false,
      totals: {
        requests: 2,
        attempts: 2,
        input_tokens: 0,
        output_tokens: 0,
        cache_read_input_tokens: 0,
        cache_creation_input_tokens: 0,
        unknown_cost_attempts: 0,
      },
    });
    const result = await loadAllSessionRecords("token", { session_id: "s1" }, {}, 10);
    expect(result.truncated).toBe(false);
    expect(result.records.map((r) => r.event_id)).toEqual(["ev-1", "ev-2"]);
  });
});
