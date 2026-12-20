/** 号池只读榜单：按卡片 ID 关联额度快照与标准请求统计，支持多维筛选、预设视角、详情展开与 CSV 导出。 */
"use client";

import { Fragment, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { useQuery } from "@tanstack/react-query";
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Clock,
  Download,
  RefreshCw,
  RotateCcw,
  Search,
} from "lucide-react";
import useAuthorized from "@/app/(dashboard)/hooks/useAuthorized";
import { AdminOnlyNotice } from "@/components/shared/AdminOnlyNotice";
import { CellTooltip } from "@/components/shared/table_cells";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SearchSelect } from "@/components/shared/SearchSelect";
import { ApiError } from "@/lib/http/client";
import { useAccountPoolQuery } from "@/features/account-pool/hooks/useAccountPoolQuery";
import { useAccountPoolClock } from "@/features/account-pool/hooks/useAccountPoolClock";
import { accountPoolDashboardStatsOptions } from "@/features/account-pool/hooks/accountPoolOptions";
import { canManageAccountPool } from "@/features/account-pool/utils/AccountPoolPermissions";
import {
  displayedQuota,
  formatCount,
  quotaSnapshotIsStale,
  statusLabel,
  statusVariant,
} from "@/features/account-pool/utils/AccountPoolFormatters";
import { CardRankingDetailRow } from "./CardRankingDetails";
import {
  buildCardRankingRows,
  buildRankingCsv,
  filterAndSortRankingRows,
  PRESET_SORTS,
  RANKING_COLUMNS,
  summarizeRankingRows,
  type QuotaFilter,
  type RankingColumn,
  type RankingPreset,
  type RankingSort,
} from "./cardRankingUtils";

const dash = "—";
const descDefaultColumns = new Set<RankingColumn>(["requests", "short", "weekly", "successRate", "tokens"]);

function quotaMeterTone(value: number): string {
  if (value <= 20) return "bg-rose-500";
  if (value < 50) return "bg-amber-500";
  return "bg-emerald-500";
}

function successTone(rate: number): string {
  if (rate < 90) return "text-rose-600 dark:text-rose-400";
  if (rate < 98) return "text-amber-600 dark:text-amber-400";
  return "text-emerald-600 dark:text-emerald-400";
}

function rankBadgeClass(rank: number): string {
  if (rank === 1) return "bg-amber-500/15 text-amber-700 border-amber-500/30 dark:text-amber-300";
  if (rank === 2) return "bg-slate-400/20 text-slate-700 border-slate-400/35 dark:text-slate-200";
  if (rank === 3) return "bg-orange-500/15 text-orange-700 border-orange-500/30 dark:text-orange-300";
  return "border-transparent text-muted-foreground";
}

export default function CardRankingPage() {
  const { t, i18n } = useTranslation();
  const { accessToken, userRole, isViewOnly } = useAuthorized();
  const allowed = canManageAccountPool(userRole, isViewOnly);
  const now = useAccountPoolClock();

  const [days, setDays] = useState(7);
  const [search, setSearch] = useState("");
  const [family, setFamily] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [modelFilter, setModelFilter] = useState("");
  const [quotaFilter, setQuotaFilter] = useState<QuotaFilter>("all");
  const [onlyActive, setOnlyActive] = useState(false);
  const [onlyEnabled, setOnlyEnabled] = useState(false);
  const [onlyAttention, setOnlyAttention] = useState(false);
  const [grouped, setGrouped] = useState(false);
  const [preset, setPreset] = useState<RankingPreset | null>("traffic");
  const [sort, setSort] = useState<RankingSort>(PRESET_SORTS.traffic);
  const [expandedIds, setExpandedIds] = useState<ReadonlySet<string>>(() => new Set());

  const cards = useAccountPoolQuery(accessToken, allowed);
  const stats = useQuery({
    ...accountPoolDashboardStatsOptions(accessToken, days),
    enabled: allowed && !!accessToken,
    refetchInterval: 15000,
  });

  const rows = useMemo(
    () =>
      buildCardRankingRows({
        cards: cards.data ?? [],
        statsCards: stats.data?.cards,
        statsReady: Boolean(stats.data),
        statsError: stats.isError,
        t,
        statusText: (card) => statusLabel(t, card.status),
        quotaSelector: displayedQuota,
      }),
    [cards.data, stats.data, stats.isError, t],
  );

  const providers = useMemo(
    () =>
      [...new Map(rows.map((row) => [row.kind, row.provider])).entries()].sort((a, b) =>
        a[1].localeCompare(b[1], i18n.language),
      ),
    [i18n.language, rows],
  );

  const statuses = useMemo(
    () =>
      [...new Map(rows.map((row) => [row.card.status, row.status])).entries()].sort((a, b) =>
        a[1].localeCompare(b[1], i18n.language),
      ),
    [i18n.language, rows],
  );

  const models = useMemo(() => {
    const unique = new Set<string>();
    for (const row of rows) {
      for (const model of row.card.enabled_models ?? []) unique.add(model);
    }
    return [...unique].sort((a, b) => a.localeCompare(b, i18n.language));
  }, [i18n.language, rows]);

  const visible = useMemo(
    () =>
      filterAndSortRankingRows(rows, {
        filters: { search, family, status: statusFilter, model: modelFilter, quotaFilter, onlyActive, onlyEnabled, onlyAttention },
        sort,
        grouped,
        locale: i18n.language,
      }),
    [rows, search, family, statusFilter, modelFilter, quotaFilter, onlyActive, onlyEnabled, onlyAttention, sort, grouped, i18n.language],
  );

  const summary = useMemo(() => summarizeRankingRows(visible, rows), [visible, rows]);

  const maxVisibleRequests = useMemo(
    () => visible.reduce((max, row) => (row.requests != null && row.requests > max ? row.requests : max), 0),
    [visible],
  );

  const hasFilters = Boolean(
    search.trim() ||
      family ||
      statusFilter ||
      modelFilter ||
      quotaFilter !== "all" ||
      onlyActive ||
      onlyEnabled ||
      onlyAttention,
  );

  function applyPreset(nextPreset: RankingPreset) {
    setPreset(nextPreset);
    setSort(PRESET_SORTS[nextPreset]);
    setOnlyAttention(nextPreset === "attention");
  }

  function resetAllFilters() {
    setSearch("");
    setFamily("");
    setStatusFilter("");
    setModelFilter("");
    setQuotaFilter("all");
    setOnlyActive(false);
    setOnlyEnabled(false);
    setOnlyAttention(false);
    setPreset("traffic");
    setSort(PRESET_SORTS.traffic);
  }

  function toggleSort(key: RankingColumn) {
    setPreset(null);
    setSort((prev) => ({
      key,
      desc: prev.key === key ? !prev.desc : descDefaultColumns.has(key),
    }));
  }

  function toggleExpanded(cardId: string) {
    setExpandedIds((prev) => {
      const next = new Set(prev);
      if (next.has(cardId)) next.delete(cardId);
      else next.add(cardId);
      return next;
    });
  }

  function handleExportCsv() {
    if (!visible.length) return;
    const csv = buildRankingCsv(visible, [
      t("cardRanking.name"),
      t("cardRanking.cardId"),
      t("cardRanking.provider"),
      t("cardRanking.proxy"),
      t("cardRanking.short"),
      t("cardRanking.weekly"),
      t("cardRanking.successRate"),
      t("cardRanking.duration"),
      t("cardRanking.requests"),
      t("accountPool.logs.results.succeeded"),
      t("accountPool.logs.results.failed"),
      t("cardRanking.tokens"),
      t("cardRanking.status"),
      t("cardRanking.models"),
    ]);
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `card-ranking-${days}d.csv`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  }

  const formatDate = (value: string | null | undefined) => (value ? new Date(value).toLocaleString(i18n.language) : dash);
  const title = t("nav.card-ranking");

  if (!allowed || [cards.error, stats.error].some((e) => e instanceof ApiError && [401, 403].includes(e.status))) {
    return <AdminOnlyNotice pageTitle={title} />;
  }

  const cell = "min-w-0 px-3 py-2.5 align-middle";
  const metric = `${cell} @max-5xl:col-span-2 @max-5xl:py-1.5 @max-5xl:before:block @max-5xl:before:text-xs @max-5xl:before:text-muted-foreground @max-5xl:before:content-[attr(data-label)]`;
  const direction = sort.desc ? "descending" : "ascending";
  const arrow = sort.desc ? "↓" : "↑";
  const totalCols = RANKING_COLUMNS.length + 1;
  const presets: readonly { id: RankingPreset; label: string }[] = [
    { id: "traffic", label: t("cardRanking.presetTraffic") },
    { id: "quota", label: t("cardRanking.presetQuota") },
    { id: "fastest", label: t("cardRanking.presetFastest") },
    { id: "reliable", label: t("cardRanking.presetReliable") },
    { id: "attention", label: t("cardRanking.presetAttention") },
  ];

  const refreshing = cards.isFetching || stats.isFetching;

  return (
    <main className="min-w-0 space-y-4 p-3 sm:p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1">
          <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
          <p className="text-sm text-muted-foreground">{t("cardRanking.intro")}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={refreshing}
            onClick={() => {
              void cards.refetch();
              void stats.refetch();
            }}
          >
            <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`} aria-hidden />
            {t("cardRanking.refresh")}
          </Button>
          <Button type="button" variant="outline" size="sm" disabled={!visible.length} onClick={handleExportCsv}>
            <Download className="mr-1.5 h-3.5 w-3.5" aria-hidden />
            {t("cardRanking.exportCsv")}
          </Button>
        </div>
      </div>

      {cards.isSuccess && (
        <section
          aria-label={title}
          className="grid grid-cols-2 divide-y rounded-lg border bg-card text-sm sm:grid-cols-5 sm:divide-x sm:divide-y-0"
        >
          <div className="px-4 py-3">
            <div className="text-xs text-muted-foreground">{t("cardRanking.summaryCards")}</div>
            <div className="mt-1 text-lg font-semibold tabular-nums">
              {summary.visibleCount}
              <span className="ml-1 text-xs font-normal text-muted-foreground">/ {summary.totalCount}</span>
            </div>
            <div className="mt-0.5 text-xs text-muted-foreground">
              {t("cardRanking.summaryReady", { count: summary.readyCount })}
            </div>
          </div>

          <div className="px-4 py-3">
            <div className="text-xs text-muted-foreground">{t("cardRanking.summaryRequests")}</div>
            <div className="mt-1 text-lg font-semibold tabular-nums">
              {summary.totalRequests == null ? dash : summary.totalRequests.toLocaleString(i18n.language)}
            </div>
            <div className="mt-0.5 text-xs text-muted-foreground">
              {summary.overallSuccessRate == null
                ? dash
                : t("cardRanking.summarySuccessRate", { rate: `${summary.overallSuccessRate.toFixed(1)}%` })}
            </div>
          </div>

          <div className="px-4 py-3">
            <div className="text-xs text-muted-foreground">{t("cardRanking.summaryAvgDuration")}</div>
            <div className="mt-1 text-lg font-semibold tabular-nums">
              {summary.weightedDurationMs == null
                ? dash
                : `${Math.round(summary.weightedDurationMs).toLocaleString(i18n.language)} ms`}
            </div>
            <div className="mt-0.5 text-xs text-muted-foreground">{t("cardRanking.days", { count: days })}</div>
          </div>

          <div className="px-4 py-3">
            <div className="text-xs text-muted-foreground">{t("cardRanking.summaryTokens")}</div>
            <div className="mt-1 text-lg font-semibold tabular-nums">
              {summary.totalTokens == null ? dash : formatCount(summary.totalTokens)}
            </div>
            <div className="mt-0.5 text-xs text-muted-foreground">{t("cardRanking.days", { count: days })}</div>
          </div>

          <button
            type="button"
            aria-pressed={onlyAttention}
            onClick={() => {
              if (onlyAttention) {
                applyPreset("traffic");
              } else {
                applyPreset("attention");
              }
            }}
            className={`col-span-full px-4 py-3 text-left transition-colors hover:bg-muted/40 sm:col-auto ${
              onlyAttention ? "bg-rose-500/10" : ""
            }`}
          >
            <div className="flex items-center gap-1 text-xs text-muted-foreground">
              {summary.attentionCount > 0 && <AlertTriangle className="h-3.5 w-3.5 text-rose-500" aria-hidden />}
              <span>{t("cardRanking.summaryAttention")}</span>
            </div>
            <div className="mt-1 text-lg font-semibold tabular-nums">{summary.attentionCount}</div>
            <div className="mt-0.5 text-xs text-muted-foreground" title={t("cardRanking.summaryAttentionHint")}>
              {t("cardRanking.summaryAttentionHint")}
            </div>
          </button>
        </section>
      )}

      <div className="space-y-3 rounded-lg border bg-card p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            {presets.map((item) => (
              <Button
                key={item.id}
                type="button"
                size="sm"
                variant={preset === item.id ? "default" : "outline"}
                aria-pressed={preset === item.id}
                onClick={() => applyPreset(item.id)}
              >
                {item.label}
              </Button>
            ))}
          </div>
          {cards.isSuccess && (
            <div className="flex items-center gap-2 text-xs text-muted-foreground">
              <span>{t("cardRanking.showingCount", { visible: summary.visibleCount, total: summary.totalCount })}</span>
              {hasFilters && (
                <Button type="button" variant="ghost" size="sm" onClick={resetAllFilters}>
                  <RotateCcw className="mr-1 h-3.5 w-3.5" aria-hidden />
                  {t("cardRanking.resetFilters")}
                </Button>
              )}
            </div>
          )}
        </div>

        <div className="grid grid-cols-2 items-center gap-3 text-sm max-sm:[&>label]:grid max-sm:[&>label]:grid-cols-1 max-sm:[&_select]:w-full sm:flex sm:flex-wrap">
          <div className="relative col-span-full min-w-0 flex-1 sm:min-w-52 sm:max-w-xs">
            <Search
              className="pointer-events-none absolute top-1/2 left-2.5 h-4 w-4 -translate-y-1/2 text-muted-foreground"
              aria-hidden
            />
            <Input
              aria-label={t("cardRanking.searchLabel")}
              placeholder={t("cardRanking.searchPlaceholder")}
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              className="h-8 pl-8 text-sm"
            />
          </div>

          <div className="flex items-center gap-1.5">
            <span className="text-muted-foreground">{t("cardRanking.provider")}</span>
            <SearchSelect
              aria-label={t("cardRanking.provider")}
              placeholder={t("cardRanking.all")}
              options={providers.map(([k, v]) => ({ value: k, label: v }))}
              value={family}
              onValueChange={setFamily}
              className="w-36 rounded-md"
            />
          </div>

          <div className="flex items-center gap-1.5">
            <span className="text-muted-foreground">{t("cardRanking.status")}</span>
            <SearchSelect
              aria-label={t("cardRanking.status")}
              placeholder={t("cardRanking.allStatuses")}
              options={statuses.map(([k, v]) => ({ value: k, label: v }))}
              value={statusFilter}
              onValueChange={setStatusFilter}
              className="w-36 rounded-md"
            />
          </div>

          <div className="flex items-center gap-1.5">
            <span className="text-muted-foreground">{t("cardRanking.modelFilter")}</span>
            <SearchSelect
              aria-label={t("cardRanking.modelFilter")}
              placeholder={t("cardRanking.allModels")}
              options={models.map((m) => ({ value: m, label: m }))}
              value={modelFilter}
              onValueChange={setModelFilter}
              className="w-44 rounded-md"
            />
          </div>

          <div className="col-span-full row-start-4 flex items-center gap-1.5">
            <span className="text-muted-foreground">{t("cardRanking.quotaFilter")}</span>
            <Select
              value={quotaFilter}
              items={[
                { value: "all", label: t("cardRanking.quotaAll") },
                { value: "has_snapshot", label: t("cardRanking.quotaHasSnapshot") },
                { value: "short_low", label: t("cardRanking.quotaShortLow") },
                { value: "weekly_low", label: t("cardRanking.quotaWeeklyLow") },
                { value: "healthy", label: t("cardRanking.quotaHealthy") },
              ]}
              onValueChange={(value) => {
                if (value) setQuotaFilter(value as QuotaFilter);
              }}
            >
              <SelectTrigger size="sm" aria-label={t("cardRanking.quotaFilter")} className="min-w-32 bg-background">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t("cardRanking.quotaAll")}</SelectItem>
                <SelectItem value="has_snapshot">{t("cardRanking.quotaHasSnapshot")}</SelectItem>
                <SelectItem value="short_low">{t("cardRanking.quotaShortLow")}</SelectItem>
                <SelectItem value="weekly_low">{t("cardRanking.quotaWeeklyLow")}</SelectItem>
                <SelectItem value="healthy">{t("cardRanking.quotaHealthy")}</SelectItem>
              </SelectContent>
            </Select>
          </div>

          <div className="flex items-center gap-1.5">
            <span className="text-muted-foreground">{t("cardRanking.range")}</span>
            <Select
              value={String(days)}
              items={[1, 7, 30].map((n) => ({ value: String(n), label: t("cardRanking.days", { count: n }) }))}
              onValueChange={(value) => {
                if (value) setDays(Number(value));
              }}
            >
              <SelectTrigger size="sm" aria-label={t("cardRanking.range")} className="min-w-24 bg-background">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {[1, 7, 30].map((n) => (
                  <SelectItem key={n} value={String(n)}>
                    {t("cardRanking.days", { count: n })}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <div className="col-span-full flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-1.5">
              <input type="checkbox" checked={grouped} onChange={(e) => setGrouped(e.target.checked)} />
              <span>{t("cardRanking.group")}</span>
            </label>
            <label className="flex items-center gap-1.5">
              <input type="checkbox" checked={onlyActive} onChange={(e) => setOnlyActive(e.target.checked)} />
              <span>{t("cardRanking.onlyActive")}</span>
            </label>
            <label className="flex items-center gap-1.5">
              <input type="checkbox" checked={onlyEnabled} onChange={(e) => setOnlyEnabled(e.target.checked)} />
              <span>{t("cardRanking.onlyEnabled")}</span>
            </label>
          </div>
        </div>
      </div>

      {stats.isError && (
        <p role="alert" className="flex items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm">
          <span>{t("cardRanking.statsFailed")}</span>
          <Button variant="outline" size="sm" onClick={() => void stats.refetch()}>
            {t("accountPool.retry")}
          </Button>
        </p>
      )}
      {cards.isError && (
        <p role="alert" className="flex items-center gap-2 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm">
          <span>{t("cardRanking.failed")}</span>
          <Button variant="outline" size="sm" onClick={() => void cards.refetch()}>
            {t("accountPool.retry")}
          </Button>
        </p>
      )}
      {cards.isPending && <p role="status" className="text-sm text-muted-foreground">{t("cardRanking.loading")}</p>}

      {cards.isSuccess && (
        <div className="@container scroll-fade-e max-h-[72dvh] overflow-auto rounded-lg border bg-card">
          <table aria-label={title} className="w-full text-left text-sm tabular-nums @max-5xl:block">
            <thead className="sticky top-0 z-chrome bg-muted/95 text-xs text-muted-foreground backdrop-blur-xs @max-5xl:block">
              <tr className="@max-5xl:grid @max-5xl:grid-cols-3 @max-5xl:gap-1 @max-5xl:p-2">
                <th scope="col" className="w-16 px-3 py-2.5 whitespace-nowrap @max-5xl:sr-only">
                  {t("cardRanking.rank")}
                </th>
                {RANKING_COLUMNS.map((key) => (
                  <th
                    key={key}
                    scope="col"
                    className={`${cell} @max-5xl:p-0 @5xl:whitespace-nowrap`}
                    aria-sort={sort.key === key ? direction : undefined}
                  >
                    <button
                      type="button"
                      className="inline-flex items-center gap-1 font-medium text-foreground hover:text-primary @max-5xl:size-full @max-5xl:min-h-9 @max-5xl:justify-center @max-5xl:rounded-md @max-5xl:hover:bg-muted"
                      onClick={() => toggleSort(key)}
                    >
                      <span className={sort.key === key ? "font-semibold text-primary" : undefined}>{t(`cardRanking.${key}`)}</span>
                      <span aria-hidden className="text-xs">
                        {sort.key === key ? arrow : "↕"}
                      </span>
                    </button>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="@max-5xl:block">
              {visible.map((row, index) => {
                const isExpanded = expandedIds.has(row.card.id);
                const prev = index > 0 ? visible[index - 1] : null;
                const showGroupHeader = grouped && (!prev || prev.kind !== row.kind);
                const groupRows = showGroupHeader ? visible.filter((item) => item.kind === row.kind) : [];
                const groupRequests = groupRows.reduce((sum, item) => sum + (item.requests ?? 0), 0);
                const rank = index + 1;
                const requestShare =
                  row.requests != null && maxVisibleRequests > 0 ? Math.round((row.requests / maxVisibleRequests) * 100) : 0;

                return (
                  <Fragment key={row.card.id}>
                    {showGroupHeader && (
                      <tr className="border-t bg-muted/40 @max-5xl:block">
                        <td colSpan={totalCols} className="px-3 py-1.5 text-xs font-medium text-muted-foreground @max-5xl:block">
                          <div className="flex items-center justify-between">
                            <span>{row.provider}</span>
                            <span>
                              {t("cardRanking.groupCount", {
                                count: groupRows.length,
                                requests: groupRequests.toLocaleString(i18n.language),
                              })}
                            </span>
                          </div>
                        </td>
                      </tr>
                    )}
                    <tr
                      className={`border-t transition-colors hover:bg-muted/30 @max-5xl:grid @max-5xl:grid-cols-4 @max-5xl:pb-2 ${
                        row.needsAttention ? "bg-rose-500/[0.02]" : ""
                      }`}
                    >
                      <td className="w-16 px-3 py-2.5 whitespace-nowrap align-middle @max-5xl:self-center @max-5xl:p-1">
                        <div className="flex items-center gap-1">
                          <button
                            type="button"
                            aria-expanded={isExpanded}
                            aria-label={t(isExpanded ? "cardRanking.collapse" : "cardRanking.expand", {
                              name: row.name,
                            })}
                            onClick={() => toggleExpanded(row.card.id)}
                            className="inline-flex size-6 shrink-0 items-center justify-center rounded hover:bg-muted @max-5xl:size-9"
                          >
                            {isExpanded ? (
                              <ChevronDown className="h-3.5 w-3.5" aria-hidden />
                            ) : (
                              <ChevronRight className="h-3.5 w-3.5" aria-hidden />
                            )}
                          </button>
                          <span
                            className={`inline-flex h-5 min-w-6 items-center justify-center rounded border px-1 text-xs font-semibold ${rankBadgeClass(rank)}`}
                          >
                            {rank}
                          </span>
                        </div>
                      </td>

                      <th scope="row" className={`${cell} @max-5xl:col-span-3 @max-5xl:py-1`}>
                        <CellTooltip
                          trigger={
                            <button
                              type="button"
                              aria-expanded={isExpanded}
                              onClick={() => toggleExpanded(row.card.id)}
                              className="max-w-56 text-left font-medium wrap-anywhere underline decoration-dotted underline-offset-4 hover:text-primary @max-5xl:min-h-9 @max-5xl:w-full @max-5xl:max-w-none"
                            >
                              {row.name}
                            </button>
                          }
                          content={
                            <div className="max-w-sm space-y-1 wrap-anywhere">
                              <div>
                                {t("cardRanking.models")}: {row.card.enabled_models.join(", ") || t("cardRanking.none")}
                              </div>
                              <div>
                                {t("cardRanking.updated")}: {formatDate(row.quota.observed_at)}
                              </div>
                              {(
                                [
                                  ["short", row.shortWindow],
                                  ["weekly", row.weeklyWindow],
                                ] as const
                              ).map(
                                ([key, window]) =>
                                  window && (
                                    <div key={key}>
                                      {window.name} · {t("cardRanking.reset")}: {formatDate(window.resets_at)}
                                    </div>
                                  ),
                              )}
                              <div>
                                {t("cardRanking.outcomes")}:{" "}
                                {row.requests == null
                                  ? dash
                                  : `${row.counts?.succeeded_requests ?? 0} / ${row.counts?.failed_requests ?? 0}`}
                              </div>
                            </div>
                          }
                        />
                      </th>

                      <td className={metric} data-label={t("cardRanking.provider")}>
                        <div className="flex flex-col wrap-anywhere">
                          <span>{row.provider}</span>
                          {row.proxyLabel && (
                            <span className="text-[11px] text-muted-foreground">{row.proxyLabel}</span>
                          )}
                        </div>
                      </td>

                      {(["short", "weekly"] as const).map((k) => {
                        const value = row[k];
                        const isStale = value != null && quotaSnapshotIsStale(row.quota, now);
                        return (
                          <td key={k} className={metric} data-label={t(`cardRanking.${k}`)}>
                            {value == null ? (
                              dash
                            ) : (
                              <div className="min-w-20 space-y-1">
                                <div className="flex items-center gap-1">
                                  <span>{`${value}%`}</span>
                                  {isStale && (
                                    <span title={t("cardRanking.stale")} aria-label={t("cardRanking.stale")}>
                                      <Clock className="inline h-3.5 w-3.5 text-amber-500" />
                                    </span>
                                  )}
                                </div>
                                <div className="h-1.5 w-20 overflow-hidden rounded-full bg-muted">
                                  <div
                                    className={`h-full rounded-full ${quotaMeterTone(value)}`}
                                    style={{ width: `${Math.max(0, Math.min(100, value))}%` }}
                                  />
                                </div>
                              </div>
                            )}
                          </td>
                        );
                      })}

                      <td className={metric} data-label={t("cardRanking.successRate")}>
                        {row.successRate == null ? (
                          dash
                        ) : (
                          <div className="space-y-0.5">
                            <span className={`font-medium ${successTone(row.successRate)}`}>
                              {row.successRate === 100 ? "100%" : `${row.successRate.toFixed(1)}%`}
                            </span>
                            {row.succeeded != null && row.failed != null && (
                              <div className="text-[11px] text-muted-foreground">
                                {`${row.succeeded}/${row.failed}`}
                              </div>
                            )}
                          </div>
                        )}
                      </td>

                      <td className={metric} data-label={t("cardRanking.duration")}>
                        {row.duration == null ? dash : `${Math.round(row.duration).toLocaleString(i18n.language)} ms`}
                      </td>

                      <td className={metric} data-label={t("cardRanking.requests")}>
                        {row.requests == null ? (
                          dash
                        ) : (
                          <div className="min-w-16 space-y-1">
                            <div>{row.requests.toLocaleString(i18n.language)}</div>
                            {maxVisibleRequests > 0 && (
                              <div className="h-1 w-16 overflow-hidden rounded-full bg-muted">
                                <div className="h-full rounded-full bg-primary/70" style={{ width: `${requestShare}%` }} />
                              </div>
                            )}
                          </div>
                        )}
                      </td>

                      <td className={metric} data-label={t("cardRanking.tokens")}>
                        {row.tokens == null ? dash : formatCount(row.tokens)}
                      </td>

                      <td className={`${metric} @max-5xl:col-start-3 @max-5xl:row-start-2`} data-label={t("cardRanking.status")}>
                        <Badge variant={statusVariant(row.card.status)}>{row.status}</Badge>
                      </td>
                    </tr>

                    {isExpanded && (
                      <CardRankingDetailRow
                        row={row}
                        colSpan={totalCols}
                        modelFilter={modelFilter}
                        onToggleModel={setModelFilter}
                        formatDate={formatDate}
                      />
                    )}
                  </Fragment>
                );
              })}

              {!visible.length && (
                <tr className="@max-5xl:block">
                  <td colSpan={totalCols} className="p-6 text-center text-muted-foreground @max-5xl:block">
                    <div className="space-y-2">
                      <p>{t("cardRanking.empty")}</p>
                      {hasFilters && (
                        <Button type="button" variant="outline" size="sm" onClick={resetAllFilters}>
                          <RotateCcw className="mr-1.5 h-3.5 w-3.5" aria-hidden />
                          {t("cardRanking.resetFilters")}
                        </Button>
                      )}
                    </div>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
    </main>
  );
}
