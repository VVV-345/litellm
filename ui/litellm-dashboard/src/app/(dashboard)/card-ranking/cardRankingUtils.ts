/** 卡片榜单行模型计算、多维筛选、排序、汇总及 CSV 安全导出纯函数。 */

import type { ErrorStats } from "@/features/account-pool/api/AccountPoolManagementApi";
import { quotaProxyLabel } from "@/features/account-pool/utils/AccountPoolFormatters";
import {
  accountPoolFamilyKind,
  type AccountPoolEnvironment,
  type AccountPoolFamilyKind,
  type AccountPoolQuotaWindow,
} from "@/features/account-pool/utils/AccountPoolTypes";
import type { TFunction } from "i18next";

export const RANKING_COLUMNS = [
  "name",
  "provider",
  "short",
  "weekly",
  "successRate",
  "duration",
  "requests",
  "tokens",
  "status",
] as const;

export type RankingColumn = (typeof RANKING_COLUMNS)[number];
export type QuotaFilter = "all" | "has_snapshot" | "short_low" | "weekly_low" | "healthy";
export type RankingPreset = "traffic" | "quota" | "fastest" | "reliable" | "attention";

export interface RankingSort {
  key: RankingColumn;
  desc: boolean;
}

export interface RankingFilters {
  search: string;
  family: string;
  status: string;
  model: string;
  quotaFilter: QuotaFilter;
  onlyActive: boolean;
  onlyEnabled: boolean;
  onlyAttention: boolean;
}

export interface CardRankingRow {
  card: AccountPoolEnvironment;
  counts: ErrorStats | undefined;
  quota: AccountPoolEnvironment["quota"];
  shortWindow: AccountPoolQuotaWindow | undefined;
  weeklyWindow: AccountPoolQuotaWindow | undefined;
  allWindows: readonly { group: string | null; window: AccountPoolQuotaWindow }[];
  kind: AccountPoolFamilyKind;
  name: string;
  provider: string;
  proxyLabel: string;
  status: string;
  short: number | null;
  weekly: number | null;
  successRate: number | null;
  succeeded: number | null;
  failed: number | null;
  retried: number | null;
  duration: number | null;
  requests: number | null;
  tokens: number | null;
  inputTokens: number | null;
  outputTokens: number | null;
  cacheRate: number | null;
  costUsd: number | null;
  needsAttention: boolean;
}

export interface RankingSummary {
  visibleCount: number;
  totalCount: number;
  readyCount: number;
  attentionCount: number;
  totalRequests: number | null;
  weightedDurationMs: number | null;
  overallSuccessRate: number | null;
  totalTokens: number | null;
}

export const PRESET_SORTS: Record<RankingPreset, RankingSort> = {
  traffic: { key: "requests", desc: true },
  quota: { key: "short", desc: true },
  fastest: { key: "duration", desc: false },
  reliable: { key: "successRate", desc: true },
  attention: { key: "short", desc: false },
};

export function lowestWindow(windows: readonly AccountPoolQuotaWindow[], minutes: number) {
  return windows.reduce<AccountPoolQuotaWindow | undefined>(
    (lowest, window) =>
      window.window_minutes === minutes && (!lowest || window.remaining_percent < lowest.remaining_percent)
        ? window
        : lowest,
    undefined,
  );
}

function collectWindows(
  card: AccountPoolEnvironment,
  quota: AccountPoolEnvironment["quota"],
): readonly { group: string | null; window: AccountPoolQuotaWindow }[] {
  const base = (quota.windows ?? []).map((window) => ({ group: null, window }));
  const perModel = (card.model_quotas ?? []).flatMap((entry) =>
    (entry.quota?.windows ?? []).map((window) => ({ group: entry.model, window })),
  );
  return [...base, ...perModel];
}

export function buildCardRankingRows(params: {
  cards: readonly AccountPoolEnvironment[];
  statsCards: readonly ErrorStats[] | undefined;
  statsReady: boolean;
  statsError: boolean;
  t: TFunction;
  statusText: (card: AccountPoolEnvironment) => string;
  quotaSelector: (card: AccountPoolEnvironment) => AccountPoolEnvironment["quota"];
}): CardRankingRow[] {
  const { cards, statsCards, statsReady, statsError, t, statusText, quotaSelector } = params;
  const usage = new Map((statsCards ?? []).map((item) => [item.card_id, item]));
  const statsAvailable = statsReady && !statsError;

  return cards.map((card) => {
    const counts = usage.get(card.id);
    const quota = quotaSelector(card);
    const shortWindow = lowestWindow(quota.windows ?? [], 300);
    const weeklyWindow = lowestWindow(quota.windows ?? [], 10080);
    const kind = accountPoolFamilyKind(card);
    const short = shortWindow?.remaining_percent ?? null;
    const weekly = weeklyWindow?.remaining_percent ?? null;

    const requests = statsAvailable ? (counts?.total_requests ?? 0) : null;
    const succeeded = statsAvailable ? (counts?.succeeded_requests ?? null) : null;
    const failed = statsAvailable ? (counts?.failed_requests ?? null) : null;
    const retried = statsAvailable ? (counts?.retried_requests ?? null) : null;
    const successRate =
      statsAvailable && counts && counts.total_requests > 0 && counts.succeeded_requests != null
        ? (counts.succeeded_requests / counts.total_requests) * 100
        : null;

    let tokens: number | null = null;
    if (statsAvailable) {
      if (counts == null) {
        tokens = 0;
      } else if (counts.input_tokens != null || counts.output_tokens != null) {
        tokens = (counts.input_tokens ?? 0) + (counts.output_tokens ?? 0);
      }
    }

    const duration = statsError ? null : (counts?.average_duration_ms ?? null);
    const inputTokens = statsAvailable ? (counts?.input_tokens ?? null) : null;
    const outputTokens = statsAvailable ? (counts?.output_tokens ?? null) : null;
    const cacheRate = statsError ? null : (counts?.cache_rate ?? null);
    const costUsd = statsError ? null : (counts?.total_cost_usd ?? null);
    const needsAttention =
      card.status === "error" ||
      (short != null && short <= 20) ||
      (weekly != null && weekly <= 20) ||
      (successRate != null && successRate < 90);

    return {
      card,
      counts,
      quota,
      shortWindow,
      weeklyWindow,
      allWindows: collectWindows(card, quota),
      kind,
      name: card.name,
      provider: t(`accountPool.supplier.${kind}`),
      proxyLabel: quotaProxyLabel(t, card),
      status: statusText(card),
      short,
      weekly,
      successRate,
      succeeded,
      failed,
      retried,
      duration,
      requests,
      tokens,
      inputTokens,
      outputTokens,
      cacheRate,
      costUsd,
      needsAttention,
    };
  });
}

function matchesQuotaFilter(row: CardRankingRow, quotaFilter: QuotaFilter): boolean {
  if (quotaFilter === "all") return true;
  if (quotaFilter === "has_snapshot") return row.short != null || row.weekly != null || row.allWindows.length > 0;
  if (quotaFilter === "short_low") return row.short != null && row.short <= 20;
  if (quotaFilter === "weekly_low") return row.weekly != null && row.weekly <= 20;
  const observed = [row.short, row.weekly].filter((val): val is number => val != null);
  return observed.length > 0 && observed.every((val) => val >= 50);
}

export function filterAndSortRankingRows(
  rows: readonly CardRankingRow[],
  options: {
    filters: RankingFilters;
    sort: RankingSort;
    grouped: boolean;
    locale: string;
  },
): CardRankingRow[] {
  const { filters, sort, grouped, locale } = options;
  const needle = filters.search.trim().toLowerCase();
  return rows
    .filter((row) => {
      if (filters.family && row.kind !== filters.family) return false;
      if (filters.status && row.card.status !== filters.status) return false;
      if (filters.model && !(row.card.enabled_models ?? []).includes(filters.model)) return false;
      if (!matchesQuotaFilter(row, filters.quotaFilter)) return false;
      if (filters.onlyActive && (row.requests == null || row.requests <= 0)) return false;
      if (filters.onlyEnabled && row.card.enabled === false) return false;
      if (filters.onlyAttention && !row.needsAttention) return false;
      if (!needle) return true;
      const haystack = [
        row.name,
        row.card.id,
        row.provider,
        row.proxyLabel,
        row.status,
        ...(row.card.enabled_models ?? []),
      ];
      return haystack.some((item) => item.toLowerCase().includes(needle));
    })
    .sort((a, b) => {
      const byGroup = grouped ? a.provider.localeCompare(b.provider, locale) : 0;
      if (byGroup) return byGroup;
      const x = a[sort.key];
      const y = b[sort.key];
      if (x == null && y != null) return 1;
      if (x != null && y == null) return -1;
      let cmp = 0;
      if (x != null && y != null) {
        cmp = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), locale);
      }
      return (sort.desc ? -cmp : cmp) || a.name.localeCompare(b.name, locale) || a.card.id.localeCompare(b.card.id);
    });
}

export function summarizeRankingRows(
  visible: readonly CardRankingRow[],
  allRows: readonly CardRankingRow[],
): RankingSummary {
  const readyCount = visible.filter((row) => row.card.status === "ready").length;
  const attentionCount = allRows.filter((row) => row.needsAttention).length;
  const reqRows = visible.filter((row) => row.requests != null);
  const totalRequests = reqRows.length > 0 ? reqRows.reduce((sum, row) => sum + (row.requests ?? 0), 0) : null;

  let weightedDurSum = 0;
  let weightedDurCount = 0;
  let plainDurSum = 0;
  let plainDurCount = 0;
  for (const row of visible) {
    if (row.duration == null) continue;
    const weight = row.requests != null && row.requests > 0 ? row.requests : 0;
    if (weight > 0) {
      weightedDurSum += row.duration * weight;
      weightedDurCount += weight;
    }
    plainDurSum += row.duration;
    plainDurCount += 1;
  }
  let weightedDurationMs: number | null = null;
  if (weightedDurCount > 0) {
    weightedDurationMs = weightedDurSum / weightedDurCount;
  } else if (plainDurCount > 0) {
    weightedDurationMs = plainDurSum / plainDurCount;
  }

  let succeededSum = 0;
  let outcomeRequests = 0;
  for (const row of visible) {
    if (row.succeeded != null && row.requests != null && row.requests > 0) {
      succeededSum += row.succeeded;
      outcomeRequests += row.requests;
    }
  }
  const overallSuccessRate = outcomeRequests > 0 ? (succeededSum / outcomeRequests) * 100 : null;

  const tokenRows = visible.filter((row) => row.tokens != null);
  const totalTokens = tokenRows.length > 0 ? tokenRows.reduce((sum, row) => sum + (row.tokens ?? 0), 0) : null;

  return {
    visibleCount: visible.length,
    totalCount: allRows.length,
    readyCount,
    attentionCount,
    totalRequests,
    weightedDurationMs,
    overallSuccessRate,
    totalTokens,
  };
}

function escapeCsvCell(value: string | number | null | undefined): string {
  const raw = value == null ? "" : String(value);
  const trimmed = raw.trimStart();
  const safe = trimmed.length > 0 && /^[=+\-@\t\r]/.test(trimmed) ? `'${raw}` : raw;
  return `"${safe.replaceAll('"', '""')}"`;
}

export function buildRankingCsv(
  rows: readonly CardRankingRow[],
  headers: readonly string[],
): string {
  const lines = [headers.map((header) => escapeCsvCell(header)).join(",")];
  for (const row of rows) {
    lines.push(
      [
        row.name,
        row.card.id,
        row.provider,
        row.proxyLabel,
        row.short == null ? "" : `${row.short}%`,
        row.weekly == null ? "" : `${row.weekly}%`,
        row.successRate == null ? "" : `${row.successRate.toFixed(1)}%`,
        row.duration == null ? "" : Math.round(row.duration),
        row.requests ?? "",
        row.succeeded ?? "",
        row.failed ?? "",
        row.tokens ?? "",
        row.status,
        (row.card.enabled_models ?? []).join(" | "),
      ]
        .map((cell) => escapeCsvCell(cell))
        .join(","),
    );
  }
  return `\uFEFF${lines.join("\r\n")}`;
}
