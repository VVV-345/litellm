/** 运行日志右侧检视抽屉：与请求日志一致的状态顶栏、上下条翻阅、复制 JSON 及跨日志跳转。 */
import { Braces, Check, ChevronLeft, ChevronRight, X } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { formatDateTime } from "@/features/account-pool/utils/AccountPoolFormatters";
import { toast } from "@/lib/toast";
import { OperationLogCost, type useOperationPrices } from "./OperationLogCost";
import type { LogDetail } from "./operationLogsApi";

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

const DETAIL_FIELDS: readonly DetailField[] = [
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
];

const SYNC_LABELS: Readonly<Record<string, string>> = {
  synced: "已同步",
  standard: "由 LiteLLM 统一记账",
  failed: "同步失败",
  pending: "等待同步",
  unavailable: "数据库不可用",
};

export function OperationLogDetailSheet({
  open,
  isPending,
  isError,
  data,
  pricing,
  canPrev,
  canNext,
  eventMessage,
  detailFieldValue,
  onPrev,
  onNext,
  onClose,
  onRetry,
  onOpenFullLog,
  onOpenFullSession,
  onOpenRequestLog,
}: {
  open: boolean;
  isPending: boolean;
  isError: boolean;
  data: LogDetail | undefined;
  pricing: ReturnType<typeof useOperationPrices>;
  canPrev: boolean;
  canNext: boolean;
  eventMessage: (event: LogEvent) => string;
  detailFieldValue: (event: LogEvent, field: DetailField) => string | number;
  onPrev: () => void;
  onNext: () => void;
  onClose: () => void;
  onRetry: () => void;
  onOpenFullLog: (eventId: string) => void;
  onOpenFullSession?: (sessionId: string) => void;
  onOpenRequestLog?: (requestId: string) => void;
}) {
  const { t, i18n } = useTranslation();
  const [copiedJson, setCopiedJson] = useState(false);

  const copyDetailJson = async () => {
    if (!data) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(data, null, 2));
      setCopiedJson(true);
      toast.success(t("requestLogs.copiedJson"));
      window.setTimeout(() => setCopiedJson(false), 1200);
    } catch {
      /* clipboard unavailable */
    }
  };

  return (
    <Sheet open={open} onOpenChange={(nextOpen) => !nextOpen && onClose()}>
      <SheetContent side="right" showCloseButton={false} className="w-full gap-0 overflow-hidden p-0 sm:max-w-2xl">
        <div className="flex items-center justify-between gap-2 border-b bg-card px-5 py-2.5">
          <div className="flex items-center gap-2 font-mono text-xs font-medium">
            <span
              aria-hidden="true"
              className={`size-2 rounded-full ${data?.event.final_status === "failed" ? "bg-rose-500" : "bg-emerald-500"}`}
            />
            <span>{data?.event.http_status ?? "-"}</span>
            {data && (
              <span className="font-sans text-muted-foreground">
                {t(`accountPool.logs.results.${data.event.final_status}`)}
              </span>
            )}
          </div>
          <div className="flex items-center gap-1">
            <Button type="button" variant="ghost" size="icon-sm" aria-label={t("ui.Previous")} disabled={!canPrev} onClick={onPrev}>
              <ChevronLeft className="size-4" />
            </Button>
            <Button type="button" variant="ghost" size="icon-sm" aria-label={t("ui.Next")} disabled={!canNext} onClick={onNext}>
              <ChevronRight className="size-4" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="gap-1.5 px-2 text-xs"
              aria-label={t("requestLogs.copyJson")}
              disabled={!data}
              onClick={() => void copyDetailJson()}
            >
              {copiedJson ? <Check className="size-3.5 text-emerald-500" /> : <Braces className="size-3.5" />}
              <span>{copiedJson ? t("requestLogs.copiedJson") : t("requestLogs.copyJson")}</span>
            </Button>
            <Button type="button" variant="ghost" size="icon-sm" aria-label={t("ui.ESC to close")} onClick={onClose}>
              <X className="size-4" />
            </Button>
          </div>
        </div>
        <div className="flex-1 space-y-4 overflow-y-auto p-5">
          <SheetHeader className="p-0">
            <SheetTitle>{t("accountPool.logs.detail")}</SheetTitle>
            <SheetDescription>{t("accountPool.logs.chain")}</SheetDescription>
          </SheetHeader>
          {isPending && <p>{t("accountPool.management.loading")}</p>}
          {isError && (
            <div role="alert">
              <p>{t("accountPool.logs.loadFailed")}</p>
              <Button onClick={onRetry}>{t("accountPool.retry")}</Button>
            </div>
          )}
          {data && (
            <>
              <div className="flex flex-wrap items-center gap-2">
                <p className="text-xs text-muted-foreground">
                  会话：{data.event.session_id ?? "未关联"} · 代理：{data.event.proxy_endpoint ?? "未知"} · Usage：
                  {SYNC_LABELS[data.event.spend_sync_state ?? "pending"]}
                </p>
                {["stored", "truncated"].includes(data.event.full_log_state ?? "disabled") && (
                  <Button variant="outline" size="sm" onClick={() => data.event.event_id && onOpenFullLog(data.event.event_id)}>
                    查看完整日志
                  </Button>
                )}
                {data.event.session_id && onOpenFullSession && (
                  <Button variant="outline" size="sm" onClick={() => onOpenFullSession(data.event.session_id!)}>
                    在完整日志中打开会话
                  </Button>
                )}
                {data.event.request_id && onOpenRequestLog && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      if (data.event.request_id) onOpenRequestLog(data.event.request_id);
                    }}
                  >
                    在请求日志中查看
                  </Button>
                )}
                {data.event.full_log_state === "failed" && <p role="alert">完整日志保存失败，日常日志已保留</p>}
              </div>
              <div className="rounded-xl border bg-muted/20 p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="break-words font-mono text-sm font-medium">
                    {data.event.model ?? t("accountPool.dashboard.unknown")}
                  </p>
                  <Badge variant={data.event.final_status === "failed" ? "destructive" : "secondary"}>
                    {t(`accountPool.logs.results.${data.event.final_status}`)}
                  </Badge>
                </div>
                <p className="mt-2 whitespace-pre-wrap break-words text-sm">{eventMessage(data.event)}</p>
                <p className="mt-2 text-xs text-muted-foreground">
                  {formatDateTime(data.event.occurred_at, i18n.language)} · {data.event.method} {data.event.endpoint}
                </p>
              </div>
              <OperationLogCost event={data.event} pricing={pricing} />
              <details className="rounded-xl border">
                <summary className="cursor-pointer px-4 py-3 text-sm font-medium focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring">
                  请求与关联信息
                </summary>
                <dl className="grid gap-3 border-t p-4 text-sm sm:grid-cols-2">
                  {DETAIL_FIELDS.map((field) => (
                    <div className="min-w-0 space-y-1 rounded-lg border bg-muted/10 p-3" key={field}>
                      <dt className="text-xs text-muted-foreground">{t(`accountPool.logs.${field}`)}</dt>
                      <dd className="break-all font-mono text-xs">{detailFieldValue(data.event, field)}</dd>
                    </div>
                  ))}
                </dl>
              </details>
              <h3 className="text-sm font-semibold">{t("accountPool.logs.chain")}</h3>
              {data.attempts.map((event) => (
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
              {data.has_more && <p>{t("accountPool.logs.moreAttempts")}</p>}
            </>
          )}
        </div>
      </SheetContent>
    </Sheet>
  );
}
