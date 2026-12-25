/** 本文件展示日常日志和完整日志入口，日常列表只读取摘要。 */

import { FullLogDialog } from "./FullLogsPanel";
import { DataTablePagination } from "@/components/shared/DataTable/DataTablePagination";
import { ChevronDown, Database, Download, ListFilter, Trash2 } from "lucide-react";
import { useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmActionDialog } from "@/components/shared/ConfirmActionDialog";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { formatDateTime } from "@/features/account-pool/utils/AccountPoolFormatters";
import {
  clearOperationLogs,
  exportOperationLogs,
  getOperationLog,
  getOperationLogStorage,
  getOperationStats,
  operationLogsQueryOptions,
  type LogDetail,
  type LogFilters,
} from "./operationLogsApi";
import { toast } from "@/lib/toast";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import { getLiveTailRefetchInterval } from "./log_filter_logic";
import { LogAutoRefresh } from "./LogAutoRefresh";
import { LogModelName } from "./LogModelName";
import { formatCost, OperationLogCost, useOperationPrices } from "./OperationLogCost";

const SUMMARY_COLUMN_LABELS: Readonly<Record<string, string | undefined>> = {
  input_tokens: "用量",
};

const formatBytes = (value: number) => {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`;
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MiB`;
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GiB`;
};

type LogEvent = LogDetail["event"];
type DetailField =
  | "card_id"
  | "environment_id"
  | "account_id"
  | "card_key_id"
  | "request_id"
  | "upstream_request_id"
  | "trace_id"
  | "model"
  | "reasoning_effort"
  | "endpoint"
  | "method"
  | "http_status"
  | "upstream_code"
  | "duration_ms"
  | "input_tokens"
  | "output_tokens"
  | "cache_read_input_tokens"
  | "cache_creation_input_tokens"
  | "routing_reason";

const detailFieldValue = (
  event: LogEvent,
  field: DetailField,
  labels: {
    unavailable: string;
    routeReason: (reason: NonNullable<LogEvent["routing_reason"]>) => string;
    reasoning: (event: LogEvent) => string;
  },
) => {
  if (field === "reasoning_effort") return labels.reasoning(event);
  if (field === "routing_reason") return event.routing_reason ? labels.routeReason(event.routing_reason) : labels.unavailable;
  return event[field] ?? labels.unavailable;
};

export function OperationLogsPanel({
  accessToken,
  environments,
  initialCardId,
}: {
  accessToken: string;
  environments: AccountPoolEnvironment[];
  initialCardId?: string;
}) {
  const { t, i18n } = useTranslation();
  const [clearConfirmOpen, setClearConfirmOpen] = useState(false);
  const pricing = useOperationPrices(accessToken, environments);
  const eventMessage = (event: LogEvent) =>
    event.upstream_code === "upstream_tls_handshake_failed"
      ? t("accountPool.logs.upstreamTlsHandshakeFailed")
      : event.message;
  const reasoningLabel = (event: LogEvent) => {
    const budget = event.reasoning_budget_tokens;
    const parts = [event.reasoning_effort, budget == null ? null : t("accountPool.logs.reasoningTokenBudget", {
      budget: new Intl.NumberFormat(i18n.language).format(budget),
    })];
    return parts.filter(Boolean).join(" · ") || t("accountPool.logs.reasoningUnspecified");
  };
  const [draft, setDraft] = useState<LogFilters>({ card_id: initialCardId });
  const [filters, setFilters] = useState<LogFilters>({ card_id: initialCardId });
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [offset, setOffset] = useState(0);
  const [pageSize, setPageSize] = useState(50);
  const [eventId, setEventId] = useState<string | null>(null);
  const [fullEventId, setFullEventId] = useState<string | null>(null);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const refreshPaused = offset > 0 || eventId !== null || fullEventId !== null || Boolean(filters.occurred_to);
  const refreshInterval = getLiveTailRefetchInterval(autoRefresh && !refreshPaused, 0);
  const [validationError, setValidationError] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [retentionDays, setRetentionDays] = useState<"all" | "7" | "14" | "30" | "45">("30");
  const resetFilters = () => {
    setDraft({ card_id: initialCardId });
    setFilters({ card_id: initialCardId });
    setFrom("");
    setTo("");
    setOffset(0);
    setValidationError(false);
  };
  const failuresOnly = filters.final_status === "failed";
  const toggleFailures = () => {
    const final_status = failuresOnly ? undefined : "failed";
    setFilters((current) => ({ ...current, final_status }));
    setDraft((current) => ({ ...current, final_status }));
    setOffset(0);
  };
  const appliedAdvanced = Object.entries(filters).filter(
    ([key, value]) => value != null && !["card_id", "final_status", "model"].includes(key),
  ).length;
  const pageQuery = { ...filters, offset, limit: pageSize };
  const query = useQuery(operationLogsQueryOptions({ accessToken, filters, offset, pageSize, refreshInterval }));
  const detailQuery = {
    queryKey: ["logs", "log-detail", accessToken, eventId],
    queryFn: () => getOperationLog(accessToken, eventId!),
    enabled: eventId !== null,
    retry: false,
  };
  const detail = useQuery(detailQuery);
  const stats = useQuery({
    queryKey: ["logs", "stats", accessToken, filters],
    queryFn: () => getOperationStats(accessToken, filters),
    retry: false,
    refetchInterval: refreshInterval === false ? false : 30_000,
    refetchIntervalInBackground: false,
  });
  const storage = useQuery({
    queryKey: ["logs", "log-storage", accessToken],
    queryFn: () => getOperationLogStorage(accessToken),
    retry: false,
    refetchInterval: refreshInterval === false ? false : 60_000,
    refetchIntervalInBackground: false,
  });
  const submitFilters = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const invalidFrom = Boolean(from) && !Number.isFinite(Date.parse(from));
    const invalidTo = Boolean(to) && !Number.isFinite(Date.parse(to));
    const reversed = Boolean(from && to) && Date.parse(from) > Date.parse(to);
    const invalidRange = invalidFrom || invalidTo || reversed;
    if (invalidRange) {
      setValidationError(true);
      return;
    }
    setValidationError(false);
    setFilters({
      ...draft,
      occurred_from: from ? new Date(from).toISOString() : undefined,
      occurred_to: to ? new Date(to).toISOString() : undefined,
    });
    setOffset(0);
  };
  const downloadLogs = async (scope: "page" | "filtered") => {
    try {
      const blob = await exportOperationLogs(
        accessToken,
        scope === "page" ? pageQuery : { ...filters, offset: 0, limit: 200 },
      );
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = "operation-logs.ndjson";
      anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      toast.fromError(error);
    }
  };
  const clearLogs = async () => {
    try {
      const result = await clearOperationLogs(
        accessToken,
        retentionDays === "all" ? undefined : (Number(retentionDays) as 7 | 14 | 30 | 45),
      );
      toast.success(t("accountPool.logs.cleared", { count: result.deleted }));
      setOffset(0);
      await Promise.all([query.refetch(), stats.refetch(), storage.refetch()]);
    } catch (error) {
      toast.fromError(error);
    }
  };
  const choice = (
    field: "channel" | "supplier" | "account_id" | "stage" | "error_category" | "final_status" | "endpoint",
    options: { value: string; label: string }[],
    label = t(`accountPool.logs.${field}`),
  ) => (
    <div className="grid gap-1" key={field}>
      <Label>{label}</Label>
      <Select
        items={[{ value: "all", label: t("accountPool.management.all") }, ...options]}
        value={draft[field] || "all"}
        onValueChange={(value) => setDraft((current) => ({ ...current, [field]: value === "all" ? undefined : value }))}
      >
        <SelectTrigger className="w-full" aria-label={label}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="all">{t("accountPool.management.all")}</SelectItem>
          {options.map((item) => (
            <SelectItem value={item.value} key={item.value}>
              {item.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
  return (
    <div className="@container grid min-w-0 grid-cols-1 gap-2">
      <form className="grid gap-2 rounded-lg border bg-card p-2 @5xl:grid-cols-[minmax(0,1fr)_auto]" onSubmit={submitFilters}>
        <div className="grid grid-cols-2 items-end gap-2 @lg:grid-cols-[1fr_1fr_auto] [&>*]:min-w-0">
          {choice(
            "final_status",
            [
              { value: "succeeded", label: "成功" },
              { value: "failed", label: "失败" },
              { value: "retrying", label: "重试中" },
            ],
            "请求结果",
          )}
          <div className="grid gap-1">
            <Label htmlFor="log-filter-model">{t("accountPool.logs.model")}</Label>
            <Input
              id="log-filter-model"
              value={draft.model ?? ""}
              onChange={(event) => setDraft((current) => ({ ...current, model: event.target.value || undefined }))}
            />
          </div>
          <div className="flex items-end @max-lg:col-span-2">
            <Button
              type="button"
              variant="outline"
              className="min-h-9 h-auto w-full whitespace-normal"
              aria-expanded={advancedOpen}
              aria-controls="operation-log-advanced"
              onClick={() => setAdvancedOpen((open) => !open)}
            >
              <ListFilter aria-hidden="true" />
              {t("accountPool.logs.advancedFilters")}
              {appliedAdvanced > 0 && <Badge variant="secondary">{appliedAdvanced}</Badge>}
              <ChevronDown className={advancedOpen ? "rotate-180" : undefined} aria-hidden="true" />
            </Button>
          </div>
        </div>
        <div id="operation-log-advanced" className="order-last @5xl:col-span-2" hidden={!advancedOpen}>
          <div className="grid grid-cols-1 gap-3 border-t bg-muted/10 p-3 @lg:grid-cols-2 @4xl:grid-cols-4 [&>*]:min-w-0">
            {choice(
              "channel",
              ["cliproxyapi", "openai_compatible"].map((value) => ({ value, label: t(`accountPool.channel.${value}`) })),
            )}
            {choice(
              "supplier",
              [
                "openai_codex",
                "anthropic_claude",
                "google_antigravity",
                "kimi",
                "xai",
                "gemini",
                "gemini_interactions",
                "vertex",
                "openai_compatible",
              ].map((value) => ({
                value,
                label: t(`accountPool.supplier.${value}`),
              })),
            )}
            {choice(
              "stage",
              [
                "provisioning",
                "authorization",
                "validation",
                "configuration",
                "quota",
                "cleanup",
                "authentication",
                "routing",
                "connection",
                "upstream",
                "response",
                "card_key",
              ].map((value) => ({ value, label: t(`accountPool.logs.stages.${value}`) })),
            )}
            {choice(
              "error_category",
              [
                "authentication",
                "authorization",
                "rate_limit",
                "timeout",
                "connection",
                "invalid_request",
                "upstream",
                "configuration",
                "unknown",
              ].map((value) => ({ value, label: t(`accountPool.logs.categories.${value}`) })),
            )}
            {choice(
              "account_id",
              environments.map((card) => ({ value: card.id, label: card.name })),
              "实际使用卡片",
            )}
            {choice(
              "endpoint",
              [
                "/v1/chat/completions",
                "/v1/responses",
                "/v1/responses/compact",
                "/v1/images/generations",
                "/v1/realtime",
              ].map((value) => ({ value, label: value })),
              "请求端点",
            )}
            <div className="grid gap-1">
              <Label htmlFor="log-http-status">HTTP 状态码</Label>
              <Input
                id="log-http-status"
                type="number"
                min={100}
                max={599}
                value={draft.http_status ?? ""}
                onChange={(event) =>
                  setDraft((current) => ({
                    ...current,
                    http_status: event.target.value ? Number(event.target.value) : undefined,
                  }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="log-session-id">会话 ID</Label>
              <Input
                id="log-session-id"
                value={draft.session_id ?? ""}
                onChange={(event) =>
                  setDraft((current) => ({ ...current, session_id: event.target.value || undefined }))
                }
              />
            </div>
            {(["card_key_id", "request_id"] as const).map((field) => (
              <div className="grid gap-1" key={field}>
                <Label htmlFor={`log-filter-${field}`}>{t(`accountPool.logs.${field}`)}</Label>
                <Input
                  id={`log-filter-${field}`}
                  value={draft[field] ?? ""}
                  onChange={(event) =>
                    setDraft((current) => ({ ...current, [field]: event.target.value || undefined }))
                  }
                />
              </div>
            ))}
            {(["retryable", "switched_account"] as const).map((field) => (
              <div className="grid gap-1" key={field}>
                <Label>{t(`accountPool.logs.${field}`)}</Label>
                <Select
                  items={["all", "true", "false"].map((value) => ({
                    value,
                    label: t(`accountPool.management.${value}`),
                  }))}
                  value={draft[field] === undefined ? "all" : String(draft[field])}
                  onValueChange={(value) =>
                    setDraft((current) => ({ ...current, [field]: value === "all" ? undefined : value === "true" }))
                  }
                >
                  <SelectTrigger className="w-full" aria-label={t(`accountPool.logs.${field}`)}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {["all", "true", "false"].map((value) => (
                      <SelectItem key={value} value={value}>
                        {t(`accountPool.management.${value}`)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            ))}
            <div className="grid gap-1">
              <Label htmlFor="log-from">{t("accountPool.logs.from")}</Label>
              <Input id="log-from" type="datetime-local" value={from} onChange={(e) => setFrom(e.target.value)} />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="log-to">{t("accountPool.logs.to")}</Label>
              <Input id="log-to" type="datetime-local" value={to} onChange={(e) => setTo(e.target.value)} />
            </div>
          </div>
          <Button type="button" variant="outline" size="sm" onClick={() => void downloadLogs("filtered")}>
            <Download />
            {t("accountPool.logs.exportFiltered")}
          </Button>
        </div>
        <div className="flex flex-wrap items-end gap-1.5 @max-xl:[&>button]:flex-auto">
          <Button type="submit">{t("accountPool.logs.apply")}</Button>
          <Button type="button" variant="ghost" onClick={resetFilters}>
            重置筛选
          </Button>
          <Button type="button" variant={failuresOnly ? "default" : "outline"} aria-pressed={failuresOnly} onClick={toggleFailures}>
            {t("accountPool.logs.failuresOnly")}
          </Button>
          <div className="ml-auto flex gap-1.5 @max-xl:w-full @max-xl:[&>button]:flex-1">
            <Button type="button" variant="outline" onClick={() => void Promise.all([query.refetch(), stats.refetch()])}>
              {t("ui.Refresh")}
            </Button>
            <Button type="button" variant="outline" onClick={() => void downloadLogs("page")}>
              <Download />
              {t("accountPool.logs.export")}
            </Button>
          </div>
        </div>
      </form>
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <details className="min-w-0 text-muted-foreground">
          <summary className="cursor-pointer">{t("accountPool.logs.instructions")}</summary>
          <p className="mt-1">{t("accountPool.logs.description")}</p>
          <p>{t("accountPool.logs.usageHint")}</p>
        </details>
        <LogAutoRefresh enabled={autoRefresh} paused={refreshPaused} onChange={setAutoRefresh} />
      </div>
      {validationError && <p role="alert">{t("accountPool.logs.invalidTime")}</p>}
      {stats.data && (
        <div className="grid grid-cols-2 gap-px overflow-hidden rounded-xl border bg-border tabular-nums [overflow-wrap:anywhere] @lg:grid-cols-3 @5xl:grid-cols-6 [&>div]:bg-card [&>div]:px-2 [&>div]:py-1.5">
          <div>
            <p className="text-xs text-muted-foreground">{t("accountPool.stats.requests")}</p>
            <p className="text-sm font-semibold">{stats.data.total_requests.toLocaleString(i18n.language)}</p>
          </div>
          <div>
            <p className="text-xs text-muted-foreground">{t("accountPool.stats.failures")}</p>
            <p className={`text-sm font-semibold ${stats.data.failed_requests > 0 ? "text-destructive" : ""}`}>
              {stats.data.failed_requests.toLocaleString(i18n.language)}
            </p>
          </div>
          <div>
            <p className="text-xs text-muted-foreground">{t("accountPool.stats.tokens")}</p>
            <p className="text-sm font-semibold">{(stats.data.input_tokens + stats.data.output_tokens).toLocaleString(i18n.language)}</p>
          </div>
          <div>
            <p className="text-xs text-muted-foreground">{t("accountPool.stats.cacheRate")}</p>
            <p className="text-sm font-semibold">
              {stats.data.cache_rate == null ? "-" : `${(stats.data.cache_rate * 100).toFixed(1)}%`}
            </p>
            <p className="text-xs text-muted-foreground">
              {t("accountPool.stats.cacheTokens", { count: stats.data.cache_read_input_tokens })}
            </p>
          </div>
          <div>
            <p className="text-xs text-muted-foreground">{t("accountPool.stats.averageDuration")}</p>
            <p className="text-sm font-semibold">
              {stats.data.average_duration_ms == null ? "-" : `${Math.round(stats.data.average_duration_ms)} ms`}
            </p>
          </div>
          <div>
            <p className="text-xs text-muted-foreground">{t("accountPool.stats.cost")}</p>
            <p className="text-sm font-semibold">
              {formatCost(stats.data.total_cost_usd) ?? t("accountPool.stats.costUnavailable")}
            </p>
            <p className="text-xs text-muted-foreground">
              {t("accountPool.stats.costCoverage", {
                known: stats.data.known_cost_requests,
                total: stats.data.total_requests,
              })}
            </p>
          </div>
        </div>
      )}
      {query.isPending && <p role="status">{t("accountPool.management.loading")}</p>}
      {query.isError && <p role="alert">{t("accountPool.logs.loadFailed")}</p>}
      {query.data && (
        <div className="overflow-x-auto rounded-xl border bg-card">
          <table className="w-full text-left text-xs @max-xl:block">
            <caption className="sr-only">
              {t("accountPool.logs.usageHint")}
            </caption>
            <thead className="bg-muted/60 text-muted-foreground @max-xl:sr-only">
              <tr>
                {["time", "model", "card_id", "input_tokens", "requestCost", "duration_ms", "result", "message"].map((field) => (
                  <th
                    key={field}
                    className={`whitespace-nowrap px-2 py-1.5 font-medium ${field === "duration_ms" || field === "requestCost" ? "text-right" : ""}`}
                    scope="col"
                  >
                    {field === "model" ? t("ui.Model used") : (SUMMARY_COLUMN_LABELS[field] ?? t(`accountPool.logs.${field}`))}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="@max-xl:grid">
              {query.data.items.map((event) => (
                <tr
                  key={event.event_id}
                  className={`border-t align-top transition-colors hover:bg-muted/40 @max-xl:grid @max-xl:grid-cols-[minmax(0,1fr)_auto]
                    @max-xl:items-center @max-xl:gap-2 @max-xl:p-3
                    @max-xl:[&>td]:min-w-0 @max-xl:[&>td]:max-w-none @max-xl:[&>td]:p-0 ${event.final_status === "failed" ? "bg-destructive/5" : ""}`}
                >
                  <td className="px-2 py-1.5 tabular-nums text-muted-foreground @xl:whitespace-nowrap">
                    {formatDateTime(event.occurred_at, i18n.language)}
                  </td>
                  <td className="min-w-28 max-w-44 px-2 py-1.5 @max-xl:row-start-2">
                    <LogModelName model={event.model} missingLabel={t("accountPool.dashboard.unknown")} />
                  </td>
                  <td className="min-w-28 max-w-44 px-2 py-1.5 [overflow-wrap:anywhere] @max-xl:row-start-3">
                    <p className="break-words font-medium">
                      {pricing.cards.get(event.card_id)?.name ?? event.card_id}
                    </p>
                    <p className="text-[11px] text-muted-foreground">
                      {t(`accountPool.supplier.${event.supplier}`)}
                    </p>
                  </td>
                  <td className="min-w-32 px-2 py-1.5 @max-xl:col-span-2 @max-xl:row-start-4 @max-xl:rounded-lg @max-xl:bg-muted/40">
                    <div className="flex flex-wrap gap-x-2 font-mono tabular-nums @max-xl:px-2 @max-xl:pt-1">
                      {(["input_tokens", "output_tokens", "cache_read_input_tokens"] as const).map((field, index) => (
                        <span key={field} className="whitespace-nowrap" title={t(`accountPool.logs.${field}`)}>
                          <span aria-hidden="true" className="text-muted-foreground">{["↑", "↓", "↺"][index]} </span>
                          <span aria-label={t(`accountPool.logs.${field}`)}>
                            {event[field] == null ? t("accountPool.dashboard.unknown") : event[field].toLocaleString(i18n.language)}
                          </span>
                        </span>
                      ))}
                    </div>
                    <p className="text-[11px] text-muted-foreground @max-xl:px-2 @max-xl:pb-1">
                      {t("accountPool.logs.cache_rate")}:{" "}
                      {event.cache_rate == null ? (
                        <span>{t("accountPool.dashboard.unknown")}</span>
                      ) : (
                        `${(event.cache_rate * 100).toFixed(1)}%`
                      )}
                    </p>
                  </td>
                  <td className="whitespace-nowrap px-2 py-1.5 text-right @max-xl:col-start-2 @max-xl:row-start-2 @max-xl:text-sm">
                    <OperationLogCost event={event} pricing={pricing} onOpen={() => setEventId(String(event.event_id))} />
                  </td>
                  <td className="whitespace-nowrap px-2 py-1.5 text-right tabular-nums @max-xl:col-start-2 @max-xl:row-start-3">
                    {event.duration_ms == null ? t("accountPool.dashboard.unknown") : `${event.duration_ms} ms`}
                  </td>
                  <td className="whitespace-nowrap px-2 py-1.5 @max-xl:col-start-2 @max-xl:row-start-1 @max-xl:flex @max-xl:items-center @max-xl:justify-end @max-xl:gap-2">
                    <Badge
                      variant={event.final_status === "failed" ? "destructive" : "secondary"}
                      className={
                        event.final_status === "succeeded"
                          ? "border-emerald-500/20 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400"
                          : undefined
                      }
                    >
                      {t(`accountPool.logs.results.${event.final_status}`)}
                    </Badge>
                    <p className="text-muted-foreground">{event.http_status}</p>
                  </td>
                  <td className="min-w-32 max-w-64 px-2 py-1.5 @max-xl:col-span-2 @max-xl:flex @max-xl:items-center @max-xl:justify-between @max-xl:gap-3">
                    <Button
                      variant="link"
                      className="h-auto min-w-0 max-w-full shrink justify-start p-0 text-left text-xs @max-xl:min-h-8"
                      title={eventMessage(event)}
                      onClick={() => setEventId(String(event.event_id))}
                    >
                      <span className="line-clamp-2 whitespace-normal [overflow-wrap:anywhere]">{eventMessage(event)}</span>
                    </Button>
                    <p className="shrink-0 text-[11px] text-muted-foreground">
                      {t(`accountPool.logs.stages.${event.stage}`)}
                    </p>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {query.data.items.length === 0 && (
            <p className="p-6 text-center text-muted-foreground">{t("accountPool.logs.empty")}</p>
          )}
          <DataTablePagination
            page={Math.floor(offset / pageSize)}
            pageSize={pageSize}
            rowCount={query.data.total}
            showPageJump
            isLoading={query.isPending}
            onPageChange={(page) => setOffset(page * pageSize)}
            onPageSizeChange={(size) => {
              setPageSize(size);
              setOffset(0);
            }}
          />
        </div>
      )}
      {storage.data && (
        <details className="rounded-xl border bg-card">
          <summary className="cursor-pointer px-3 py-2 text-xs font-medium focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring">
            日志存储与清理
            <span className="ml-3 text-xs font-normal text-muted-foreground">
              {formatBytes(storage.data.allocated_bytes)}
            </span>
          </summary>
          <div className="flex flex-col gap-3 rounded-md border bg-muted/20 p-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex min-w-0 items-center gap-3">
              <Database className="size-5 shrink-0 text-muted-foreground" />
              <div className="min-w-0">
                <p className="truncate text-sm font-medium">{storage.data.location}</p>
                <p className="mt-0.5 text-xs text-muted-foreground">
                  {t("accountPool.logs.storageUsage", {
                    size: formatBytes(storage.data.allocated_bytes),
                    count: storage.data.row_count,
                  })}
                </p>
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              <Select value={retentionDays} onValueChange={(value) => setRetentionDays(value as typeof retentionDays)}>
                <SelectTrigger className="w-44" aria-label={t("accountPool.logs.clearRange")}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {(["7", "14", "30", "45"] as const).map((days) => (
                    <SelectItem key={days} value={days}>
                      {t("accountPool.logs.olderThanDays", { days })}
                    </SelectItem>
                  ))}
                  <SelectItem value="all">{t("accountPool.logs.allLogs")}</SelectItem>
                </SelectContent>
              </Select>
              <Button type="button" variant="destructive" onClick={() => setClearConfirmOpen(true)}>
                <Trash2 />
                {t("accountPool.logs.clearSelected")}
              </Button>
            </div>
          </div>
        </details>
      )}
      <Dialog
        open={eventId !== null}
        onOpenChange={(open) => {
          if (!open) setEventId(null);
        }}
      >
        <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle>{t("accountPool.logs.detail")}</DialogTitle>
            <DialogDescription>{t("accountPool.logs.chain")}</DialogDescription>
          </DialogHeader>
          {detail.isPending && <p>{t("accountPool.management.loading")}</p>}
          {detail.isError && (
            <div role="alert">
              <p>{t("accountPool.logs.loadFailed")}</p>
              <Button onClick={() => void detail.refetch()}>{t("accountPool.retry")}</Button>
            </div>
          )}
          {detail.data && (
            <>
              <div className="flex flex-wrap items-center gap-3">
                <p className="text-xs text-muted-foreground">
                  会话：{detail.data.event.session_id ?? "未关联"} · 代理：{detail.data.event.proxy_endpoint ?? "未知"}{" "}
                  · Usage：
                  {
                    (
                      {
                        synced: "已同步",
                        standard: "由 LiteLLM 统一记账",
                        failed: "同步失败",
                        pending: "等待同步",
                        unavailable: "数据库不可用",
                      } as Record<string, string>
                    )[detail.data.event.spend_sync_state ?? "pending"]
                  }
                </p>
                {["stored", "truncated"].includes(detail.data.event.full_log_state ?? "disabled") && (
                  <Button variant="outline" onClick={() => setFullEventId(detail.data.event.event_id ?? null)}>
                    查看完整日志
                  </Button>
                )}
                {detail.data.event.full_log_state === "failed" && <p role="alert">完整日志保存失败，日常日志已保留</p>}
              </div>
              <div className="rounded-xl border bg-muted/20 p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="break-words font-mono text-sm font-medium">
                    {detail.data.event.model ?? t("accountPool.dashboard.unknown")}
                  </p>
                  <Badge variant={detail.data.event.final_status === "failed" ? "destructive" : "secondary"}>
                    {t(`accountPool.logs.results.${detail.data.event.final_status}`)}
                  </Badge>
                </div>
                <p className="mt-2 whitespace-pre-wrap break-words text-sm">{eventMessage(detail.data.event)}</p>
                <p className="mt-2 text-xs text-muted-foreground">
                  {formatDateTime(detail.data.event.occurred_at, i18n.language)} · {detail.data.event.method}{" "}
                  {detail.data.event.endpoint}
                </p>
              </div>
              <OperationLogCost event={detail.data.event} pricing={pricing} />
              <details className="rounded-xl border">
                <summary className="cursor-pointer px-4 py-3 text-sm font-medium focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring">
                  请求与关联信息
                </summary>
                <dl className="grid gap-3 border-t p-4 text-sm sm:grid-cols-2">
                  {(
                    [
                      "card_id",
                      "environment_id",
                      "account_id",
                      "card_key_id",
                      "request_id",
                      "upstream_request_id",
                      "trace_id",
                      "model",
                      "reasoning_effort",
                      "endpoint",
                      "method",
                      "http_status",
                      "upstream_code",
                      "duration_ms",
                      "input_tokens",
                      "output_tokens",
                      "cache_read_input_tokens",
                      "cache_creation_input_tokens",
                      "routing_reason",
                    ] as const
                  ).map((field) => (
                    <div className="min-w-0 space-y-1 rounded-lg border bg-muted/10 p-3" key={field}>
                      <dt className="text-xs text-muted-foreground">{t(`accountPool.logs.${field}`)}</dt>
                      <dd className="break-all font-mono text-xs">
                        {detailFieldValue(detail.data.event, field, {
                          unavailable: t("accountPool.management.unavailable"),
                          routeReason: (reason) => t(`accountPool.logs.routingReasons.${reason}`),
                          reasoning: reasoningLabel,
                        })}
                      </dd>
                    </div>
                  ))}
                </dl>
              </details>
              <h3 className="text-sm font-semibold">{t("accountPool.logs.chain")}</h3>
              {detail.data.attempts.map((event) => (
                <article
                  key={event.event_id}
                  className={`rounded-xl border border-l-4 p-4 text-sm ${event.final_status === "failed" ? "border-l-destructive bg-destructive/5" : "border-l-blue-500 bg-muted/10"}`}
                >
                  <p className="text-xs font-medium text-muted-foreground">
                    {t("accountPool.logs.attempt", { count: event.attempt })} ·{" "}
                    {formatDateTime(event.occurred_at, i18n.language)} · {t(`accountPool.logs.stages.${event.stage}`)} ·{" "}
                    {t(`accountPool.logs.results.${event.final_status}`)}
                  </p>
                  <p className="mt-2 whitespace-pre-wrap break-words">{eventMessage(event)}</p>
                  {event.detail && (
                    <details className="mt-3 rounded-lg border bg-background">
                      <summary className="cursor-pointer px-3 py-2 text-xs font-medium">详细记录</summary>
                      <p className="max-h-64 overflow-y-auto whitespace-pre-wrap break-words border-t p-3 font-mono text-xs leading-5">
                        {event.detail}
                      </p>
                    </details>
                  )}
                  <p className="mt-2 text-muted-foreground">
                    {t("accountPool.logs.retryCount", { count: event.retry_count })} ·{" "}
                    {t("accountPool.logs.switched_account")}: {t(`accountPool.management.${event.switched_account}`)}
                  </p>
                  {event.routing_reason && (
                    <p className="mt-1 text-muted-foreground">
                      {t("accountPool.logs.routing_reason")}:{" "}
                      {t(`accountPool.logs.routingReasons.${event.routing_reason}`)}
                    </p>
                  )}
                </article>
              ))}
              {detail.data.has_more && <p>{t("accountPool.logs.moreAttempts")}</p>}
            </>
          )}
        </DialogContent>
      </Dialog>
      <FullLogDialog accessToken={accessToken} eventId={fullEventId} onClose={() => setFullEventId(null)} />
      <ConfirmActionDialog
        open={clearConfirmOpen}
        onOpenChange={setClearConfirmOpen}
        description={
          retentionDays === "all"
            ? t("accountPool.logs.clearConfirm")
            : t("accountPool.logs.clearOlderConfirm", { days: retentionDays })
        }
        onConfirm={() => { setClearConfirmOpen(false); void clearLogs(); }}
      />
    </div>
  );
}
