/** 分页拉取完整会话的各轮最新正文，供纯净/完整 Markdown 导出复用。 */
import { getFullLog, listFullLogs, type FullLogFilters, type FullLogRecord, type FullLogSummary } from "./fullLogsApi";

const EXPORT_PAGE_LIMIT = 100;
const EXPORT_CONCURRENCY = 4;

export interface LoadAllSessionRecordsResult {
  records: FullLogRecord[];
  truncated: boolean;
}

export async function loadAllSessionRecords(
  accessToken: string,
  filters: FullLogFilters,
  cachedRecords: Readonly<Record<string, FullLogRecord>>,
  maxTurns = 2000,
): Promise<LoadAllSessionRecordsResult> {
  const latestByRequest = new Map<string, FullLogSummary>();
  let offset = 0;
  let truncated = false;

  while (latestByRequest.size < maxTurns) {
    const page = await listFullLogs(accessToken, {
      ...filters,
      group_by_request: true,
      offset,
      limit: EXPORT_PAGE_LIMIT,
    });
    for (const item of page.items) {
      const existing = latestByRequest.get(item.request_id);
      if (!existing || item.attempt >= existing.attempt) {
        if (latestByRequest.size >= maxTurns && !existing) {
          truncated = true;
          break;
        }
        latestByRequest.set(item.request_id, item);
      }
    }
    if (truncated || !page.has_more || page.items.length === 0) {
      if (latestByRequest.size >= maxTurns && page.has_more) truncated = true;
      break;
    }
    offset += page.items.length;
  }

  const orderedSummaries = [...latestByRequest.values()].sort(
    (left, right) => Date.parse(left.started_at) - Date.parse(right.started_at),
  );
  const results = new Array<FullLogRecord | null>(orderedSummaries.length).fill(null);
  let cursor = 0;

  const worker = async () => {
    while (cursor < orderedSummaries.length) {
      const index = cursor;
      cursor += 1;
      const summary = orderedSummaries[index];
      const cached = cachedRecords[summary.event_id];
      results[index] = cached ?? (await getFullLog(accessToken, summary.event_id));
    }
  };

  await Promise.all(
    Array.from({ length: Math.min(EXPORT_CONCURRENCY, orderedSummaries.length) }, () => worker()),
  );
  return { records: results.filter((record): record is FullLogRecord => record !== null), truncated };
}

export function turnDurationLabel(startedAt: string, finishedAt: string): string {
  const start = Date.parse(startedAt);
  const end = Date.parse(finishedAt);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return "-";
  return `${((end - start) / 1000).toFixed(2)}s`;
}

export function downloadCleanMarkdownFile(content: string): void {
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `session-${new Date().toISOString().replace(/[:.]/g, "-")}.md`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function groupAttempts(items: FullLogSummary[]): FullLogSummary[][] {
  const groups = new Map<string, FullLogSummary[]>();
  for (const item of items) {
    const group = groups.get(item.request_id);
    if (group) group.push(item);
    else groups.set(item.request_id, [item]);
  }
  return Array.from(groups.values(), (group) => group.sort((a, b) => a.attempt - b.attempt));
}
