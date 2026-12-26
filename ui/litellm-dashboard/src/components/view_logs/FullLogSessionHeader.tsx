/** 完整日志会话工作台吸顶页头：汇总指标、纯净/完整模式切换与轮次导航。 */
import { ArrowDownUp, Download, Hash } from "lucide-react";
import { useTranslation } from "react-i18next";
import CopyButton from "@/components/shared/CopyButton";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import type { FullLogSession, FullLogSummary } from "./fullLogsApi";

interface FullLogTotalsView {
  requests: number;
  attempts: number;
  input_tokens?: number;
  output_tokens?: number;
  cache_read_input_tokens?: number;
  cache_creation_input_tokens?: number;
  cost_usd?: number | null;
}

export interface FullLogTurnJumpItem {
  eventId: string;
  turnNumber: number;
  latest: Pick<FullLogSummary, "incomplete" | "result">;
}

const formatCount = (value: number | null | undefined) => (value == null ? "0" : value.toLocaleString());

const dotClass = (item: Pick<FullLogSummary, "incomplete" | "result">) =>
  item.incomplete || item.result.http_status >= 400 ? "bg-amber-500" : "bg-emerald-500";

export function FullLogSessionHeader({
  selected,
  scopeLabel,
  counts,
  viewMode,
  showThinking,
  sortOrder,
  turnJumps,
  onViewModeChange,
  onShowThinkingChange,
  onToggleSortOrder,
  onExport,
  exporting = false,
  onJumpToTurn,
}: {
  selected: FullLogSession;
  scopeLabel: string;
  counts: FullLogTotalsView | null;
  viewMode: "clean" | "detailed";
  showThinking: boolean;
  sortOrder: "asc" | "desc";
  turnJumps: readonly FullLogTurnJumpItem[];
  onViewModeChange: (mode: "clean" | "detailed") => void;
  onShowThinkingChange: (checked: boolean) => void;
  onToggleSortOrder: () => void;
  onExport: () => void;
  exporting?: boolean;
  onJumpToTurn: (turnId: string) => void;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: "fullLogs" });
  return (
    <div className="sticky top-0 z-sticky space-y-3 rounded-lg border bg-card/95 p-4 backdrop-blur">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1 [overflow-wrap:anywhere]">
          <h3 className="text-base font-semibold text-foreground">
            {selected.session_title || t("untitled", { time: new Date(selected.started_at).toLocaleString() })}
          </h3>
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <span className="inline-flex min-w-0 items-center gap-1 font-mono">
              <Hash className="size-3" />
              {selected.session_id ?? selected.request_id}
              <CopyButton value={selected.session_id ?? selected.request_id} label={t("copySessionId")} />
            </span>
            <span className="rounded-full bg-muted/70 px-2 py-0.5">{scopeLabel}</span>
            <span>{t("turns", { count: counts?.requests })}</span>
            {counts && counts.attempts > counts.requests && (
              <span>{t("attemptsPaged", { count: counts.attempts })}</span>
            )}
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="inline-flex rounded-md border p-0.5" role="group" aria-label={t("viewMode")}>
            <Button
              type="button"
              size="sm"
              variant={viewMode === "clean" ? "secondary" : "ghost"}
              className="h-7 px-2.5 text-xs"
              aria-pressed={viewMode === "clean"}
              onClick={() => onViewModeChange("clean")}
            >
              {t("cleanMode")}
            </Button>
            <Button
              type="button"
              size="sm"
              variant={viewMode === "detailed" ? "secondary" : "ghost"}
              className="h-7 px-2.5 text-xs"
              aria-pressed={viewMode === "detailed"}
              onClick={() => onViewModeChange("detailed")}
            >
              {t("detailedMode")}
            </Button>
          </div>
          {viewMode === "clean" && (
            <label className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
              <Switch
                checked={showThinking}
                onCheckedChange={onShowThinkingChange}
                aria-label={t("showThinking")}
              />
              <span>{t("showThinking")}</span>
            </label>
          )}
          <Button type="button" variant="outline" size="sm" className="h-8 gap-1 text-xs" onClick={onToggleSortOrder}>
            <ArrowDownUp className="size-3.5" />
            {t(sortOrder === "asc" ? "orderOldest" : "orderNewest")}
          </Button>
          <Button type="button" variant="outline" size="sm" className="h-8 gap-1 text-xs" disabled={exporting} onClick={onExport}>
            <Download className="size-3.5" />
            {t("exportSession")}
          </Button>
        </div>
      </div>

      {counts && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t pt-2.5 text-xs text-muted-foreground tabular-nums">
          <span>{t("totalInputTokens", { count: formatCount(counts.input_tokens) })}</span>
          <span>{t("totalOutputTokens", { count: formatCount(counts.output_tokens) })}</span>
          <span>{t("totalCacheRead", { count: formatCount(counts.cache_read_input_tokens) })}</span>
          <span>{t("totalCacheWrite", { count: formatCount(counts.cache_creation_input_tokens) })}</span>
          <span>
            {t("totalCost", {
              cost: counts.cost_usd == null ? t("costUnknown") : `$${counts.cost_usd.toFixed(6)}`,
            })}
          </span>
        </div>
      )}

      {turnJumps.length > 1 && (
        <div className="flex flex-wrap items-center gap-1.5 border-t pt-2.5" aria-label={t("turnJumpLabel")}>
          {turnJumps.map((item) => (
            <button
              key={item.eventId}
              type="button"
              onClick={() => onJumpToTurn(`full-turn-${item.eventId}`)}
              className="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-mono text-[11px] hover:bg-muted"
            >
              <span aria-hidden="true" className={`size-1.5 rounded-full ${dotClass(item.latest)}`} />
              #{item.turnNumber}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
