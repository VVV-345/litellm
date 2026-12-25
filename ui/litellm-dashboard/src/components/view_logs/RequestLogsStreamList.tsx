/** OpenCode Console 风格的极简流式请求日志列表，支持深浅主题与服务端分页。 */
"use client";

import type { KeyboardEvent, ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { SparkleIcon } from "./TypeBadges";
import { getProviderLogoAndName } from "../provider_info_helpers";
import type { LogEntry } from "./columns";
import { extractRequestTelemetry, formatDurationCompact, formatStreamTimestamp } from "./requestTelemetry";
import { getSpendString } from "@/utils/dataUtils";

interface RequestLogsStreamListProps {
  data: LogEntry[];
  selectedLogId?: string | null;
  isLoading: boolean;
  emptyState: ReactNode;
  onRowClick: (log: LogEntry) => void;
  onSessionClick: (sessionId: string) => void;
  showSessionId?: boolean;
  showRequestId?: boolean;
}

function statusDotClass(outcome: "succeeded" | "failed", httpStatus: number | null): string {
  if (outcome === "succeeded") return "bg-emerald-500";
  if (httpStatus === 401 || httpStatus === 403 || httpStatus === 429) return "bg-amber-500";
  return "bg-rose-500";
}

function statusTextClass(outcome: "succeeded" | "failed", httpStatus: number | null): string {
  if (outcome === "succeeded") return "text-emerald-600 dark:text-emerald-400";
  if (httpStatus === 401 || httpStatus === 403 || httpStatus === 429) return "text-amber-600 dark:text-amber-400";
  return "text-rose-600 dark:text-rose-400";
}

function statusReasonLabel(
  t: (key: string) => string,
  outcome: "succeeded" | "failed",
  httpStatus: number | null,
): string {
  if (outcome === "succeeded") return "";
  if (httpStatus === 403) return t("requestLogs.denied");
  if (httpStatus === 429) return t("requestLogs.rateLimited");
  if (httpStatus === 401) return t("requestLogs.unauthorized");
  return t("ui.Failure");
}

function actorBadgeText(log: LogEntry): string {
  const source = log.user || log.end_user || log.api_key || "S";
  return source.trim().charAt(0).toUpperCase() || "S";
}

function StreamRow({
  row,
  isSelected,
  onRowClick,
  onSessionClick,
  showSessionId,
  showRequestId,
}: {
  row: LogEntry;
  isSelected: boolean;
  onRowClick: (log: LogEntry) => void;
  onSessionClick: (sessionId: string) => void;
  showSessionId: boolean;
  showRequestId: boolean;
}) {
  const { t, i18n } = useTranslation();
  const telemetry = extractRequestTelemetry(row);
  const providerInfo = telemetry.provider ? getProviderLogoAndName(telemetry.provider) : null;
  const statusReason = statusReasonLabel(t, telemetry.outcome, telemetry.httpStatus);
  const errorPreview =
    telemetry.outcome === "failed"
      ? telemetry.errorClass || telemetry.errorCode || telemetry.errorMessage || ""
      : "";
  const sessionCount = row.session_total_count || 1;
  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      onRowClick(row);
    }
  };
  const handleSessionBadgeClick = (event: React.MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    if (row.session_id) onSessionClick(row.session_id);
  };
  const rowClass = isSelected
    ? "flex cursor-pointer flex-wrap items-center gap-x-4 gap-y-1.5 bg-accent/70 px-4 py-2.5 transition-colors sm:flex-nowrap"
    : "flex cursor-pointer flex-wrap items-center gap-x-4 gap-y-1.5 px-4 py-2.5 transition-colors hover:bg-muted/50 sm:flex-nowrap";

  return (
    <div
      role="button"
      tabIndex={0}
      data-row-id={row.request_id}
      aria-selected={isSelected}
      className={rowClass}
      onClick={() => onRowClick(row)}
      onKeyDown={handleKeyDown}
    >
      <time
        dateTime={row.startTime}
        className="w-32 shrink-0 font-mono text-xs tabular-nums text-muted-foreground sm:w-36"
      >
        {formatStreamTimestamp(row.startTime, i18n.language)}
      </time>

      <div className="w-28 shrink-0 sm:w-32">
        <div className={`flex items-center gap-1.5 font-mono text-xs font-medium ${statusTextClass(telemetry.outcome, telemetry.httpStatus)}`}>
          <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full ${statusDotClass(telemetry.outcome, telemetry.httpStatus)}`} />
          <span>{telemetry.shortStatusLabel}</span>
          {statusReason && <span className="truncate font-sans">{statusReason}</span>}
        </div>
        {errorPreview && (
          <p className="mt-0.5 truncate text-[11px] text-muted-foreground">{errorPreview}</p>
        )}
      </div>

      <div className="flex min-w-0 flex-1 items-center gap-2.5">
        <div className="flex size-7 shrink-0 items-center justify-center overflow-hidden rounded-md border border-border/70 bg-muted/40">
          {providerInfo?.logo ? (
            <img
              src={providerInfo.logo}
              alt={providerInfo.displayName || telemetry.provider || ""}
              className="size-4 object-contain"
              onError={(event) => {
                (event.currentTarget as HTMLImageElement).style.display = "none";
              }}
            />
          ) : (
            <span className="text-[11px] font-semibold text-muted-foreground">
              {(telemetry.provider || telemetry.model || "M").charAt(0).toUpperCase()}
            </span>
          )}
        </div>
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-2">
            <span className="truncate text-sm font-medium text-foreground">{telemetry.model || "-"}</span>
            {sessionCount > 1 && (
              <span className="inline-flex shrink-0 items-center gap-1 rounded-full border border-info/20 bg-info/10 px-1.5 py-0.5 text-[11px] font-medium text-info">
                <SparkleIcon />
                <span>{sessionCount}</span>
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-muted-foreground">
            <span className="truncate">{providerInfo?.displayName || telemetry.provider || "-"}</span>
            {showSessionId && row.session_id && (
              <button
                type="button"
                className="font-mono text-primary hover:underline"
                onClick={handleSessionBadgeClick}
              >
                {row.session_id}
              </button>
            )}
            {showRequestId && <span className="font-mono">{row.request_id}</span>}
          </div>
        </div>
      </div>

      <div className="ml-auto flex shrink-0 items-center gap-3 font-mono text-xs tabular-nums text-muted-foreground">
        <span className="hidden md:inline">{formatDurationCompact(telemetry.durationMs)}</span>
        <span className="hidden lg:inline">
          {row.total_tokens > 0 ? `${row.total_tokens.toLocaleString()} tok` : "-"}
          {telemetry.reasoningTokens > 0 ? ` (${t("requestLogs.reasoningShort")} ${telemetry.reasoningTokens.toLocaleString()})` : ""}
        </span>
        <span className="hidden sm:inline">{getSpendString(telemetry.cost)}</span>
        <span
          aria-hidden="true"
          className="flex size-6 shrink-0 items-center justify-center rounded-full border border-border/70 bg-muted/60 font-sans text-[11px] font-medium text-muted-foreground"
        >
          {actorBadgeText(row)}
        </span>
      </div>
    </div>
  );
}

export function RequestLogsStreamList({
  data,
  selectedLogId = null,
  isLoading,
  emptyState,
  onRowClick,
  onSessionClick,
  showSessionId = false,
  showRequestId = false,
}: RequestLogsStreamListProps) {
  const { t } = useTranslation();

  if (isLoading && data.length === 0) {
    return (
      <div
        role="status"
        aria-label={t("ui.Loading request logs…")}
        className="divide-y divide-border/60 rounded-lg border border-border/70 bg-card"
      >
        {["a", "b", "c", "d", "e"].map((key) => (
          <div key={key} className="flex items-center gap-4 px-4 py-3">
            <div className="h-3.5 w-28 animate-pulse rounded bg-muted" />
            <div className="h-3.5 w-20 animate-pulse rounded bg-muted" />
            <div className="h-3.5 flex-1 animate-pulse rounded bg-muted" />
            <div className="h-3.5 w-24 animate-pulse rounded bg-muted" />
          </div>
        ))}
      </div>
    );
  }

  if (data.length === 0) {
    return (
      <div className="rounded-lg border border-border/70 bg-card p-6 text-center">
        {emptyState}
      </div>
    );
  }

  return (
    <div
      role="list"
      aria-label={t("ui.Request Logs")}
      className="divide-y divide-border/60 overflow-hidden rounded-lg border border-border/70 bg-card"
    >
      {data.map((row) => (
        <StreamRow
          key={row.request_id}
          row={row}
          isSelected={selectedLogId === row.request_id}
          onRowClick={onRowClick}
          onSessionClick={onSessionClick}
          showSessionId={showSessionId}
          showRequestId={showRequestId}
        />
      ))}
    </div>
  );
}
