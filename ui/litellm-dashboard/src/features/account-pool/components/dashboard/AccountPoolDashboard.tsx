/** 本文件渲染号池仪表盘的汇总指标和供应商分组，卡片操作由页面注入以保持权限边界。 */

import { useDeferredValue, useMemo, useRef, useState, type ReactNode } from "react";
import { ArrowLeftRight, CheckCircle2, CircleAlert, Coins, Gauge, Layers3, RefreshCw, Search, X } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Skeleton } from "@/components/ui/skeleton";

import { Button } from "@/components/ui/button";
import { InputGroup, InputGroupAddon, InputGroupButton, InputGroupInput } from "@/components/ui/input-group";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";

import { formatCount, formatDateTime } from "../../utils/AccountPoolFormatters";
import type { AccountPoolQuotaRefreshStatus, ErrorStats, PolicyView } from "../../api/AccountPoolManagementApi";
import type { AccountPoolStorageUsage } from "../../api/AccountPoolStorageApi";
import { AccountPoolStorageCard } from "./AccountPoolStorageCard";
import type { AccountPoolEnvironment, AccountPoolFamilyKind } from "../../utils/AccountPoolTypes";
import { AccountPoolSortableCards } from "../cards/AccountPoolSortableCards";
import dynamic from "next/dynamic";
import { loadAccountPoolQuotaPanel } from "../../preloadModules";
import { AccountPoolWorkspace } from "../shared/AccountPoolWorkspace";
import { AccountPoolRefreshIntervalSelect } from "../shared/AccountPoolRefreshIntervalSelect";
import { useAccountPoolQuotaInterval } from "../../hooks/useAccountPoolQuotaInterval";
import {
  filterAccountPoolDashboardEnvironments,
  groupAccountPoolEnvironments,
  summarizeAccountPoolDashboard,
  type AccountPoolDashboardFilters,
} from "../../utils/accountPoolDashboardSelectors";

const AccountPoolQuotaPanel = dynamic(loadAccountPoolQuotaPanel);

interface AccountPoolDashboardProps {
  accessToken?: string | null;
  statsDays?: number;
  onStatsDaysChange?: (days: number) => void;
  compactNumbers?: boolean;
  onCompactNumbersChange?: (compact: boolean) => void;
  environments: readonly AccountPoolEnvironment[];
  policiesByCard?: ReadonlyMap<string, PolicyView>;
  statsByCard: ReadonlyMap<string, ErrorStats>;
  statsLoading: boolean;
  standardSummary?: ErrorStats;
  gatewayLatency?: { p95_ms: number | null; p99_ms: number | null; sample_count: number };
  statsError?: boolean;
  renderCard: (environment: AccountPoolEnvironment, stats: ErrorStats | undefined) => ReactNode;
  quotaRefreshStatus: AccountPoolQuotaRefreshStatus | null;
  onRefreshQuotas: () => void;
  refreshingQuotas: boolean;
  storageUsage?: AccountPoolStorageUsage | null;
  storageLoading?: boolean;
  storageRefreshing?: boolean;
  storageError?: boolean;
  onRefreshStorage?: () => void;
}

const formatInteger = (value: number, locale: string): string => new Intl.NumberFormat(locale).format(value);
const proxyFilterDisplay = (
  proxy: AccountPoolDashboardFilters["proxy"],
  labels: { defaultGateway: string; profile: string; all: string },
): string => {
  if (proxy === "default_gateway") return labels.defaultGateway;
  if (proxy === "profile") return labels.profile;
  return labels.all;
};
const PAGE_SIZES = [4, 8, 12, 24, 50] as const;
const STATUS_FILTERS: readonly AccountPoolDashboardFilters["status"][] = [
  "all",
  "ready",
  "cooling_down",
  "awaiting_authorization",
  "error",
  "disabled",
  "provisioning",
  "validating",
  "deleting",
];
const ENABLED_FILTER_LABELS = {
  all: "accountPool.dashboard.allEnabledStates",
  enabled: "accountPool.dashboard.onlyEnabled",
  disabled: "accountPool.dashboard.onlyDisabled",
} as const;
const DEFAULT_FILTERS: AccountPoolDashboardFilters = { search: "", enabled: "all", status: "all", proxy: "all" };

export const AccountPoolDashboard = ({
  accessToken,
  statsDays = 30,
  onStatsDaysChange,
  compactNumbers = true,
  onCompactNumbersChange,
  environments,
  policiesByCard,
  statsByCard,
  statsLoading,
  standardSummary,
  gatewayLatency,
  statsError = false,
  renderCard,
  quotaRefreshStatus,
  onRefreshQuotas,
  refreshingQuotas,
  storageUsage,
  storageLoading = false,
  storageRefreshing = false,
  storageError = false,
  onRefreshStorage,
}: AccountPoolDashboardProps) => {
  const { t, i18n } = useTranslation();
  const interval = useAccountPoolQuotaInterval(accessToken);
  const [filters, setFilters] = useState(DEFAULT_FILTERS);
  const searchInput = useRef<HTMLInputElement>(null);
  const [pageSize, setPageSize] = useState<number>(4);
  const [pages, setPages] = useState<Partial<Record<AccountPoolFamilyKind, number>>>({});
  const [quotaDetailsOpen, setQuotaDetailsOpen] = useState(false);
  const deferredSearch = useDeferredValue(filters.search);
  const deferredFilters = useMemo(
    () => ({ ...filters, search: deferredSearch }),
    [filters, deferredSearch],
  );
  const filtered = useMemo(
    () => filterAccountPoolDashboardEnvironments(environments, deferredFilters, policiesByCard),
    [environments, deferredFilters, policiesByCard],
  );
  const visibleGroups = useMemo(() => groupAccountPoolEnvironments(filtered), [filtered]);
  const updateFilter = <K extends keyof AccountPoolDashboardFilters>(
    field: K,
    value: AccountPoolDashboardFilters[K],
  ) => {
    setFilters((current) => ({ ...current, [field]: value }));
    setPages({});
  };
  const clearFilters = () => {
    setFilters(DEFAULT_FILTERS);
    setPages({});
  };
  const clearSearch = () => {
    updateFilter("search", "");
    searchInput.current?.focus();
  };
  const summary = useMemo(
    () => summarizeAccountPoolDashboard(environments, statsByCard, standardSummary),
    [environments, statsByCard, standardSummary],
  );
  const successRate =
    statsError || summary.successRate === null
      ? t("accountPool.dashboard.unknown")
      : `${summary.successRate.toFixed(1)}%`;
  const metric = (value: number) =>
    statsError ? t("accountPool.dashboard.unknown") : formatCount(value, compactNumbers);
  const latencyMetric = (value: number | null | undefined) =>
    statsError || value == null ? t("accountPool.dashboard.unknown") : `${Math.round(value)} ms`;

  return (
    <div className="@container/dashboard grid min-w-0 grid-cols-1 gap-4" data-testid="account-pool-dashboard">
      <div className="flex flex-wrap items-center gap-3">
        <span className="text-xs font-medium text-muted-foreground">{t("accountPool.dashboardUi.callStats")}</span>
        <Select
          value={String(statsDays)}
          onValueChange={(value) => {
            if (value) onStatsDaysChange?.(Number(value));
          }}
        >
          <SelectTrigger aria-label={t("accountPool.dashboardUi.statsDaysLabel")} className="w-32">
            <SelectValue>{t("accountPool.dashboardUi.lastDays", { days: statsDays })}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            {[1, 7, 14, 30, 90].map((days) => (
              <SelectItem key={days} value={String(days)}>
                {t("accountPool.dashboardUi.lastDays", { days })}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Button
          size="sm"
          variant="outline"
          aria-pressed={compactNumbers}
          onClick={() => onCompactNumbersChange?.(!compactNumbers)}
        >
          {t(compactNumbers ? "accountPool.dashboardUi.numbersCompact" : "accountPool.dashboardUi.numbersFull")}
        </Button>
      </div>
      {statsError && (
        <p role="alert" className="text-sm text-destructive">
          {t("accountPool.dashboardUi.statsLoadFailed")}
        </p>
      )}
      <div className="grid grid-cols-2 gap-px overflow-hidden rounded-xl border border-border/80 bg-border/80 shadow-xs @lg/dashboard:grid-cols-3 @4xl/dashboard:grid-cols-6">
        {[
          { label: t("accountPool.dashboard.successRate"), value: successRate, icon: CheckCircle2 },
          { label: t("accountPool.dashboard.requests"), value: metric(summary.totalRequests), icon: ArrowLeftRight },
          { label: t("accountPool.dashboard.failures"), value: metric(summary.failedRequests), icon: CircleAlert },
          { label: t("accountPool.dashboard.traffic"), value: metric(summary.totalTokens), icon: Coins },
          {
            label: t("accountPool.dashboard.gatewayP95"),
            value: latencyMetric(gatewayLatency?.p95_ms),
            icon: Gauge,
            period: t("accountPool.dashboardUi.lastDays", { days: 7 }),
          },
          {
            label: t("accountPool.dashboard.cards"),
            value: `${formatInteger(summary.enabledCards, i18n.language)} / ${formatInteger(summary.totalCards, i18n.language)}`,
            icon: Layers3,
          },
        ].map(({ label, value, icon: Icon, period }) => (
          <div key={label} className="min-w-0 bg-card p-3 @4xl/dashboard:px-4">
            <div className="flex items-center justify-between gap-2 text-muted-foreground">
              <p className="text-xs font-medium">{label}</p>
              <span className="flex size-6 shrink-0 items-center justify-center rounded-md bg-blue-500/10 text-blue-600 dark:text-blue-400">
                <Icon className="size-3.5" aria-hidden="true" />
              </span>
            </div>
            <div className="mt-1 flex flex-wrap items-baseline gap-x-2 text-lg font-semibold tracking-tight tabular-nums [overflow-wrap:anywhere] @lg/dashboard:text-xl">
              {statsLoading ? <Skeleton className="h-7 w-16" /> : value}
              {period && <span className="text-xs font-normal text-muted-foreground">{period}</span>}
            </div>
          </div>
        ))}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border/80 bg-muted/20 px-3.5 py-2.5">
        <div className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
          <span className="font-medium text-foreground">{t("accountPool.dashboard.quotaRefresh")}</span>
          <span>
            {t("accountPool.dashboard.lastQuotaRefresh")}：
            {formatDateTime(quotaRefreshStatus?.last_completed_at, i18n.language)}
          </span>
          <span>
            {t("accountPool.dashboard.nextQuotaRefresh")}：
            {formatDateTime(quotaRefreshStatus?.next_refresh_at, i18n.language)}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <AccountPoolRefreshIntervalSelect
            value={quotaRefreshStatus?.interval_minutes ?? 5}
            onChange={(value) => interval.mutate(value)}
            disabled={interval.isPending || !accessToken || !quotaRefreshStatus}
            label={t("accountPool.quotas.refreshInterval")}
            formatOption={(minutes) => t("accountPool.quotas.everyMinutes", { minutes })}
          />
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={onRefreshQuotas}
            disabled={refreshingQuotas || quotaRefreshStatus?.running}
          >
            <RefreshCw className={refreshingQuotas || quotaRefreshStatus?.running ? "animate-spin" : undefined} />
            {t("accountPool.dashboard.refreshQuotas")}
          </Button>
        </div>
        <details className="basis-full text-xs text-muted-foreground">
          <summary className="cursor-pointer">{t("accountPool.dashboardUi.moreStats")}</summary>
          <p className="pt-2">{t("accountPool.dashboardUi.moreStatsHint", { days: statsDays })}</p>
          <p className="pt-2">
            {t("accountPool.dashboard.gatewayP99")}：{latencyMetric(gatewayLatency?.p99_ms)} ·{" "}
            {t("accountPool.dashboard.successes")}：{metric(summary.successfulRequests)} ·{" "}
            {t("accountPool.dashboard.gatewayLatencySamples", { count: gatewayLatency?.sample_count ?? 0 })}
          </p>
        </details>
      </div>

      {(storageUsage !== undefined || storageLoading || storageError) && (
        <AccountPoolStorageCard
          usage={storageUsage ?? null}
          loading={storageLoading}
          refreshing={storageRefreshing}
          error={storageError}
          onRefresh={onRefreshStorage}
        />
      )}

      {environments.length > 0 && (
        <details
          className="rounded-lg border px-3 py-2 text-sm"
          onToggle={(event) => setQuotaDetailsOpen(event.currentTarget.open)}
        >
          <summary className="cursor-pointer text-xs font-medium text-muted-foreground">
            {t("accountPool.dashboardUi.providerQuotaDetails")}
          </summary>
          {quotaDetailsOpen && (
            <div className="mt-3">
              <AccountPoolQuotaPanel environments={environments} />
            </div>
          )}
        </details>
      )}

      {environments.length > 0 && (
        <div className="grid grid-cols-1 gap-2.5 rounded-xl border border-border/80 bg-muted/15 p-3">
          <div className="grid grid-cols-1 items-end gap-3 @[18rem]/dashboard:grid-cols-2 @lg/dashboard:grid-cols-3 @4xl/dashboard:grid-cols-[minmax(0,1fr)_10rem_10rem_10rem_8rem] [&>div]:grid-cols-1">
            <div className="grid gap-1.5 @[18rem]/dashboard:col-span-2 @4xl/dashboard:col-span-1">
              <Label htmlFor="dashboard-card-search">{t("accountPool.dashboard.cardSearch")}</Label>
              <InputGroup>
                <InputGroupAddon>
                  <Search aria-hidden="true" />
                </InputGroupAddon>
                <InputGroupInput
                  ref={searchInput}
                  id="dashboard-card-search"
                  value={filters.search}
                  placeholder={t("accountPool.dashboard.cardSearch")}
                  onChange={(event) => updateFilter("search", event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Escape" && !event.nativeEvent.isComposing && filters.search) clearSearch();
                  }}
                />
                {filters.search && (
                  <InputGroupAddon align="inline-end">
                    <InputGroupButton size="icon-sm" aria-label={t("ui.Clear search")} onClick={clearSearch}>
                      <X aria-hidden="true" />
                    </InputGroupButton>
                  </InputGroupAddon>
                )}
              </InputGroup>
            </div>
            <div className="grid gap-1.5">
              <Label htmlFor="dashboard-enabled-filter">{t("accountPool.dashboard.enabledFilter")}</Label>
              <Select
                value={filters.enabled}
                onValueChange={(value) => {
                  if (value === "all" || value === "enabled" || value === "disabled") updateFilter("enabled", value);
                }}
              >
                <SelectTrigger
                  id="dashboard-enabled-filter"
                  aria-label={t("accountPool.dashboard.enabledFilter")}
                  className="w-full"
                >
                  <SelectValue>{t(ENABLED_FILTER_LABELS[filters.enabled])}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">{t("accountPool.dashboard.allEnabledStates")}</SelectItem>
                  <SelectItem value="enabled">{t("accountPool.dashboard.onlyEnabled")}</SelectItem>
                  <SelectItem value="disabled">{t("accountPool.dashboard.onlyDisabled")}</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="grid gap-1.5">
              <Label htmlFor="dashboard-status-filter">{t("accountPool.dashboard.runtimeStatusFilter")}</Label>
              <Select
                value={filters.status}
                onValueChange={(value) => {
                  const status = STATUS_FILTERS.find((item) => item === value);
                  if (status) updateFilter("status", status);
                }}
              >
                <SelectTrigger
                  id="dashboard-status-filter"
                  aria-label={t("accountPool.dashboard.runtimeStatusFilter")}
                  className="w-full"
                >
                  <SelectValue>{t(`accountPool.status.${filters.status}`)}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {STATUS_FILTERS.map((status) => (
                    <SelectItem key={status} value={status}>
                      {t(`accountPool.status.${status}`)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="grid gap-1.5">
              <Label htmlFor="dashboard-proxy-filter">{t("accountPool.config.outboundProxy")}</Label>
              <Select
                value={filters.proxy ?? "all"}
                onValueChange={(value) => {
                  if (value === "all" || value === "default_gateway" || value === "profile") updateFilter("proxy", value);
                }}
              >
                <SelectTrigger
                  id="dashboard-proxy-filter"
                  aria-label={t("accountPool.config.outboundProxy")}
                  className="w-full"
                >
                  <SelectValue>
                    {proxyFilterDisplay(filters.proxy, {
                      defaultGateway: t("accountPool.config.defaultGateway"),
                      profile: t("accountPool.dashboardUi.proxyProfile"),
                      all: t("accountPool.dashboardUi.proxyAll"),
                    })}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">{t("accountPool.dashboardUi.proxyAll")}</SelectItem>
                  <SelectItem value="default_gateway">{t("accountPool.config.defaultGateway")}</SelectItem>
                  <SelectItem value="profile">{t("accountPool.dashboardUi.proxyProfile")}</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="grid gap-1.5">
              <Label htmlFor="dashboard-page-size">{t("accountPool.dashboard.cardsPerPage")}</Label>
              <Select
                value={String(pageSize)}
                onValueChange={(value) => {
                  const size = PAGE_SIZES.find((item) => String(item) === value);
                  if (size) {
                    setPageSize(size);
                    setPages({});
                  }
                }}
              >
                <SelectTrigger
                  id="dashboard-page-size"
                  aria-label={t("accountPool.dashboard.cardsPerPage")}
                  className="w-full"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {PAGE_SIZES.map((size) => (
                    <SelectItem key={size} value={String(size)}>
                      {size}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
          <div className="flex items-center justify-between gap-3">
            <p role="status" className="text-xs text-muted-foreground tabular-nums">
              {t("accountPool.dashboard.filteredCards", { matched: filtered.length, total: environments.length })}
            </p>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={clearFilters}
              disabled={!filters.search && filters.enabled === "all" && filters.status === "all" && (filters.proxy ?? "all") === "all"}
            >
              {t("accountPool.dashboard.clearFilters")}
            </Button>
          </div>
        </div>
      )}

      {visibleGroups.length === 0 ? (
        <div className="rounded-md border border-dashed p-10 text-center text-sm text-muted-foreground">
          {t(environments.length === 0 ? "accountPool.dashboard.empty" : "accountPool.noMatchingEnvironments")}
        </div>
      ) : (
        <AccountPoolWorkspace
          title={t("accountPool.dashboardUi.cardsSectionTitle")}
          defaultValue={
            visibleGroups.some((group) => group.family === "openai_codex") ? "openai_codex" : visibleGroups[0]?.family
          }
          defaultOpen
          items={visibleGroups.map((group) => ({
            value: group.family,
            label: t(`accountPool.supplier.${group.family}`),
            summary: `${group.environments.length}`,
            content: (
              <AccountPoolSortableCards
                supplier={group.family}
                cards={group.environments}
                pagination={{
                  page: pages[group.family] ?? 1,
                  pageSize,
                  onPageChange: (page) => setPages((current) => ({ ...current, [group.family]: page })),
                }}
              >
                {(environment) => renderCard(environment, statsByCard.get(environment.id))}
              </AccountPoolSortableCards>
            ),
          }))}
        />
      )}
    </div>
  );
};
