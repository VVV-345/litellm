import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Braces, Check, ChevronLeft, ChevronRight, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { toast } from "@/lib/toast";
import { LogEntry } from "../columns";
import { buildOpenCodeEventJson, extractRequestTelemetry, formatDetailTimestamp, formatDurationCompact } from "../requestTelemetry";
import { AutoRouterTag } from "@/components/shared/table_cells";
import { ClassifyTag } from "./ClassifyTag";
import { SidebarToggle } from "./SidebarToggle";
import { getProviderLogoAndName } from "../../provider_info_helpers";
import { COLOR_BACKGROUND, COLOR_BORDER } from "./constants";

interface DrawerHeaderProps {
  log: LogEntry;
  onClose: () => void;
  onPrevious: () => void;
  onNext: () => void;
  statusLabel: string;
  statusColor: "error" | "success";
  environment: string;
  isSidebarCollapsed: boolean;
  onToggleSidebar: () => void;
}

function headerStatusDot(outcome: "succeeded" | "failed", httpStatus: number | null): string {
  if (outcome === "succeeded") return "bg-emerald-500";
  if (httpStatus === 401 || httpStatus === 403 || httpStatus === 429) return "bg-amber-500";
  return "bg-rose-500";
}

function headerStatusText(outcome: "succeeded" | "failed", httpStatus: number | null): string {
  if (outcome === "succeeded") return "text-emerald-600 dark:text-emerald-400";
  if (httpStatus === 401 || httpStatus === 403 || httpStatus === 429) return "text-amber-600 dark:text-amber-400";
  return "text-rose-600 dark:text-rose-400";
}

export function DrawerHeader({
  log,
  onClose,
  onPrevious,
  onNext,
  statusLabel,
  environment,
  isSidebarCollapsed,
  onToggleSidebar,
}: DrawerHeaderProps) {
  const { t, i18n } = useTranslation();
  const [copiedJson, setCopiedJson] = useState(false);
  const telemetry = extractRequestTelemetry(log);
  const provider = log.custom_llm_provider || "";
  const providerInfo = provider ? getProviderLogoAndName(provider) : null;
  const hasModelTitle = Boolean(providerInfo || log.model);
  const showToggleWithModel = isSidebarCollapsed && hasModelTitle;
  const showToggleWithRequestId = isSidebarCollapsed && !showToggleWithModel;

  const handleCopyJson = async () => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(buildOpenCodeEventJson(log), null, 2));
      setCopiedJson(true);
      toast.success(t("requestLogs.copiedJson"));
      window.setTimeout(() => setCopiedJson(false), 1200);
    } catch {
      /* clipboard unavailable in non-secure contexts */
    }
  };

  return (
    <div
      className="z-chrome sticky top-0"
      style={{ borderBottom: `1px solid ${COLOR_BORDER}`, backgroundColor: COLOR_BACKGROUND }}
    >
      <div className="flex items-center justify-between gap-2 border-b border-border/50 px-5 py-2">
        <div className={`flex items-center gap-2 font-mono text-xs font-medium ${headerStatusText(telemetry.outcome, telemetry.httpStatus)}`}>
          <span aria-hidden="true" className={`size-2 shrink-0 rounded-full ${headerStatusDot(telemetry.outcome, telemetry.httpStatus)}`} />
          <span>{telemetry.shortStatusLabel}</span>
          {telemetry.outcome === "failed" && <span className="font-sans">{statusLabel}</span>}
        </div>
        <div className="flex items-center gap-1">
          <Button type="button" variant="ghost" size="icon-sm" aria-label={t("ui.Previous")} onClick={onPrevious}>
            <ChevronLeft className="size-4" />
          </Button>
          <Button type="button" variant="ghost" size="icon-sm" aria-label={t("ui.Next")} onClick={onNext}>
            <ChevronRight className="size-4" />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="gap-1.5 px-2 text-xs"
            aria-label={t("requestLogs.copyJson")}
            onClick={() => void handleCopyJson()}
          >
            {copiedJson ? <Check className="size-3.5 text-emerald-500" /> : <Braces className="size-3.5" />}
            <span>{copiedJson ? t("requestLogs.copiedJson") : t("requestLogs.copyJson")}</span>
          </Button>
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger render={<Button type="button" variant="ghost" size="icon-sm" aria-label={t("ui.ESC to close")} onClick={onClose} />}>
                <X className="size-4" />
              </TooltipTrigger>
              <TooltipContent>{t("ui.ESC to close")}</TooltipContent>
            </Tooltip>
          </TooltipProvider>
        </div>
      </div>

      <div className="px-5 py-3.5">
        {hasModelTitle ? (
          <div className="flex min-w-0 items-center gap-2.5">
            {showToggleWithModel && <SidebarToggle isCollapsed onToggle={onToggleSidebar} />}
            <div className="flex size-8 shrink-0 items-center justify-center overflow-hidden rounded-lg border border-border/70 bg-muted/40">
              {providerInfo?.logo ? (
                <img
                  src={providerInfo.logo}
                  alt={providerInfo.displayName || t("ui.Provider")}
                  className="size-5 object-contain"
                  onError={(event) => {
                    (event.currentTarget as HTMLImageElement).style.display = "none";
                  }}
                />
              ) : (
                <span className="text-xs font-semibold text-muted-foreground">
                  {(provider || log.model || "M").charAt(0).toUpperCase()}
                </span>
              )}
            </div>
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2">
                <span className="truncate text-base font-semibold text-foreground">{log.model}</span>
                <AutoRouterTag modelGroup={log.model_group} />
                <ClassifyTag origin={log.metadata?.internal_call_origin} />
              </div>
              <div className="mt-0.5 flex flex-wrap items-center gap-2 text-xs text-muted-foreground tabular-nums">
                <span>{formatDetailTimestamp(log.startTime, i18n.language)}</span>
                <span aria-hidden="true">·</span>
                <span className="font-mono">{formatDurationCompact(telemetry.durationMs)}</span>
                <Badge variant="outline" className="ml-1 h-4 px-1.5 text-[10px] font-normal">
                  {environment}
                </Badge>
              </div>
            </div>
          </div>
        ) : (
          <div className="flex min-w-0 items-center gap-2">
            {showToggleWithRequestId && <SidebarToggle isCollapsed onToggle={onToggleSidebar} />}
            <span className="truncate font-mono text-sm font-semibold text-foreground">{log.request_id}</span>
            <Badge variant="outline" className="h-4 px-1.5 text-[10px] font-normal">
              {environment}
            </Badge>
          </div>
        )}
      </div>
    </div>
  );
}
