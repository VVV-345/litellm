/** 本文件展示按会话 ID 索引的完整对话记录，提供分栏工作台与纯净问答去重视图。 */
import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  ArrowLeft,
  ChevronRight,
  Database,
  Hash,
  Layers,
  MessagesSquare,
  Search,
  SlidersHorizontal,
  Trash2,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmActionDialog } from "@/components/shared/ConfirmActionDialog";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { toast } from "@/lib/toast";
import { DataTablePagination } from "@/components/shared/DataTable/DataTablePagination";
import { ConversationRecordView } from "./ConversationRecordView";
import { FullLogSessionHeader } from "./FullLogSessionHeader";
import { downloadConversation } from "./conversationExport";
import { conversationInput, formatCleanSessionMarkdown, userPromptSignature } from "./logConversation";
import {
  clearFullLogs,
  fullLogStorage,
  fullLogsQueryOptions,
  fullLogSessionsQueryOptions,
  type FullLogRecord,
  type FullLogSession,
  getFullLog,
  type FullLogFilters,
  type FullLogSummary,
} from "./fullLogsApi";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import { getLiveTailRefetchInterval } from "./log_filter_logic";
import { LogAutoRefresh } from "./LogAutoRefresh";

const formatCount = (value: number | null | undefined) => (value == null ? "0" : value.toLocaleString());

function turnDurationLabel(startedAt: string, finishedAt: string): string {
  const start = Date.parse(startedAt);
  const end = Date.parse(finishedAt);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return "-";
  return `${((end - start) / 1000).toFixed(2)}s`;
}

function sessionDotClass(item: Pick<FullLogSummary, "incomplete" | "result">): string {
  if (item.incomplete || item.result.http_status >= 400) return "bg-amber-500";
  return "bg-emerald-500";
}

function downloadCleanMarkdownFile(content: string) {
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

function groupAttempts(items: FullLogSummary[]) {
  const groups = new Map<string, FullLogSummary[]>();
  for (const item of items) {
    const group = groups.get(item.request_id);
    if (group) group.push(item);
    else groups.set(item.request_id, [item]);
  }
  return Array.from(groups.values(), (group) => group.sort((a, b) => a.attempt - b.attempt));
}

function ConversationTurn({
  id,
  turnNumber,
  attempts,
  accessToken,
  cardName,
  mode,
  showThinking,
  deduplicateUserPrompt,
  onLoaded,
  onOpenRequestLog,
}: {
  id: string;
  turnNumber: number;
  attempts: FullLogSummary[];
  accessToken: string;
  cardName: (id: string) => string;
  mode: "clean" | "detailed";
  showThinking: boolean;
  deduplicateUserPrompt: boolean;
  onLoaded: (record: FullLogRecord) => void;
  onOpenRequestLog?: (requestId: string) => void;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: "fullLogs" });
  const [showAttempts, setShowAttempts] = useState(false);
  const latest = attempts[attempts.length - 1];
  const isError = latest.incomplete || latest.result.http_status >= 400;
  return (
    <section id={id} className="min-w-0 space-y-3 py-5 [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-muted-foreground">
        <span className="inline-flex items-center gap-1.5 font-mono font-medium text-foreground">
          <span aria-hidden="true" className={`size-1.5 rounded-full ${sessionDotClass(latest)}`} />
          #{turnNumber}
        </span>
        <span className={isError ? "font-mono text-amber-700 dark:text-amber-400" : "font-mono"}>
          HTTP {latest.result.http_status}
        </span>
        <span className="font-mono">{turnDurationLabel(latest.started_at, latest.finished_at)}</span>
        <time dateTime={latest.started_at}>{new Date(latest.started_at).toLocaleString()}</time>
        <span>{cardName(latest.card_id)}</span>
        <span className="truncate font-mono">{latest.model}</span>
        {latest.attempt > 1 && <span>{t("attempt", { attempt: latest.attempt })}</span>}
        {attempts.length > 1 && (
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-6 px-0 text-xs"
            aria-expanded={showAttempts}
            onClick={() => setShowAttempts(!showAttempts)}
          >
            {t("toggleAttempts", { action: t(showAttempts ? "hide" : "show"), count: attempts.length - 1 })}
          </Button>
        )}
      </div>
      {showAttempts && attempts.slice(0, -1).map((log) => (
        <div key={log.event_id} className="space-y-3 border-l-2 pl-4">
          <p className="text-xs text-muted-foreground">
            {t("attemptMeta", { attempt: log.attempt, card: cardName(log.card_id), status: log.result.http_status })}
          </p>
          <FullLogContent
            accessToken={accessToken}
            eventId={log.event_id}
            mode="detailed"
            showThinking={showThinking}
            onOpenRequestLog={onOpenRequestLog}
          />
        </div>
      ))}
      <FullLogContent
        accessToken={accessToken}
        eventId={latest.event_id}
        mode={mode}
        showThinking={showThinking}
        deduplicateUserPrompt={deduplicateUserPrompt}
        onLoaded={onLoaded}
        onOpenRequestLog={onOpenRequestLog}
      />
    </section>
  );
}

export function FullLogContent({
  accessToken,
  eventId,
  mode = "clean",
  showThinking = false,
  deduplicateUserPrompt = false,
  onLoaded,
  onOpenRequestLog,
}: {
  accessToken: string;
  eventId: string;
  mode?: "clean" | "detailed";
  showThinking?: boolean;
  deduplicateUserPrompt?: boolean;
  onLoaded?: (record: FullLogRecord) => void;
  onOpenRequestLog?: (requestId: string) => void;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: "fullLogs" });
  const query = useQuery({
    queryKey: ["logs", "full-body", accessToken, eventId],
    queryFn: ({ signal }) => getFullLog(accessToken, eventId, signal),
    refetchOnWindowFocus: false,
    gcTime: 0,
    structuralSharing: false,
    retry: false,
  });
  useEffect(() => {
    if (query.data && onLoaded) onLoaded(query.data);
  }, [query.data, onLoaded]);
  if (query.isPending) return <p role="status" className="py-4 text-sm text-muted-foreground">{t("loadingBody")}</p>;
  if (query.isError) {
    return (
      <p role="alert" className="py-4 text-sm text-destructive">
        {t("bodyError")}
        <Button variant="link" onClick={() => void query.refetch()}>{t("retryItem")}</Button>
      </p>
    );
  }
  return (
    <ConversationRecordView
      log={query.data}
      mode={mode}
      showThinking={showThinking}
      deduplicateUserPrompt={deduplicateUserPrompt}
      onOpenRequestLog={onOpenRequestLog}
    />
  );
}

export function FullLogDialog({
  accessToken,
  eventId,
  onClose,
}: {
  accessToken: string;
  eventId: string | null;
  onClose: () => void;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: "fullLogs" });
  return (
    <Dialog
      open={eventId !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-4xl">
        <DialogHeader>
          <DialogTitle>{t("dialogTitle")}</DialogTitle>
          <DialogDescription>{t("dialogDesc")}</DialogDescription>
        </DialogHeader>
        {eventId && <FullLogContent accessToken={accessToken} eventId={eventId} />}
      </DialogContent>
    </Dialog>
  );
}

export function FullLogsPanel({
  accessToken,
  environments,
  initialCardId,
  initialSessionId,
  onSessionChange,
  onOpenRequestLog,
}: {
  accessToken: string;
  environments: AccountPoolEnvironment[];
  initialCardId?: string;
  initialSessionId?: string;
  onSessionChange?: (sessionId: string | null) => void;
  onOpenRequestLog?: (requestId: string) => void;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: "fullLogs" });
  const [filters, setFilters] = useState<FullLogFilters>({
    card_id: initialCardId,
    ...(initialSessionId ? { session_id: initialSessionId } : {}),
  });
  const [session, setSession] = useState(initialSessionId ?? "");
  const [model, setModel] = useState("");
  const [requestId, setRequestId] = useState("");
  const [resultFilter, setResultFilter] = useState("all");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [showMoreFilters, setShowMoreFilters] = useState(false);
  const [days, setDays] = useState("30");
  const [clearConfirmOpen, setClearConfirmOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [selectedState, setSelectedState] = useState<FullLogSession | null>(null);
  const [dismissedInitialSession, setDismissedInitialSession] = useState<string | null>(null);
  const [detailOffset, setDetailOffset] = useState(0);
  const [detailSize, setDetailSize] = useState(5);
  const [viewMode, setViewMode] = useState<"clean" | "detailed">("clean");
  const [showThinking, setShowThinking] = useState(false);
  const [sortOrder, setSortOrder] = useState<"asc" | "desc">("asc");
  const [loadedRecords, setLoadedRecords] = useState<Record<string, FullLogRecord>>({});
  const [autoRefresh, setAutoRefresh] = useState(true);

  const sessionsQuery = useQuery({
    ...fullLogSessionsQueryOptions(accessToken, filters, getLiveTailRefetchInterval(autoRefresh && !selectedState && !filters.occurred_to && (filters.offset ?? 0) === 0, 0)),
  });
  const selected =
    selectedState ??
    (initialSessionId && dismissedInitialSession !== initialSessionId
      ? sessionsQuery.data?.items.find((item) => item.session_id === initialSessionId) ?? null
      : null);
  const pageSize = selected ? detailSize : filters.limit ?? 50;
  const offset = selected ? detailOffset : filters.offset ?? 0;
  const refreshPaused = offset > 0 || selected !== null || Boolean(filters.occurred_to);
  const refreshInterval = getLiveTailRefetchInterval(autoRefresh && !refreshPaused, 0);

  const cardName = (cardId: string) => environments.find((item) => item.id === cardId)?.name ?? cardId;
  const scopeLabel = initialCardId ? t("scopeCard", { name: cardName(initialCardId) }) : t("scopeAll");
  const hasActiveFilters = Boolean(
    filters.session_id ||
      filters.model ||
      filters.request_id ||
      filters.incomplete !== undefined ||
      filters.occurred_from ||
      filters.occurred_to,
  );
  const hasAdvancedFilters = Boolean(
    filters.model || filters.request_id || filters.incomplete !== undefined || filters.occurred_from || filters.occurred_to,
  );

  const resetFilters = () => {
    setSelectedState(null);
    setDismissedInitialSession(initialSessionId ?? null);
    setLoadedRecords({});
    onSessionChange?.(null);
    setFilters({ card_id: initialCardId });
    setSession("");
    setModel("");
    setRequestId("");
    setResultFilter("all");
    setFrom("");
    setTo("");
  };

  const detailFilters: FullLogFilters = {
    card_id: initialCardId,
    key_id: selected?.key_id,
    session_id: selected?.session_id ?? undefined,
    request_id: selected && !selected.session_id ? selected.request_id : undefined,
    group_by_request: true,
    offset: detailOffset,
    limit: detailSize,
  };

  const recordsQuery = useQuery({
    ...fullLogsQueryOptions(accessToken, detailFilters),
    enabled: selected !== null,
  });
  const query = selected ? recordsQuery : sessionsQuery;
  const counts = recordsQuery.data?.totals ?? selected;
  const storage = useQuery({
    queryKey: ["logs", "full-log-storage", accessToken],
    queryFn: () => fullLogStorage(accessToken),
    retry: false,
    refetchInterval: refreshInterval === false ? false : 60_000,
    refetchIntervalInBackground: false,
  });

  const handleRecordLoaded = useCallback((record: FullLogRecord) => {
    setLoadedRecords((current) => (current[record.event_id] === record ? current : { ...current, [record.event_id]: record }));
  }, []);

  const searchSession = (event: FormEvent) => {
    event.preventDefault();
    if (
      (from && !Number.isFinite(Date.parse(from))) ||
      (to && !Number.isFinite(Date.parse(to))) ||
      (from && to && Date.parse(from) > Date.parse(to))
    ) {
      toast.error("请检查开始和结束时间");
      return;
    }
    setSelectedState(null);
    setDismissedInitialSession(initialSessionId ?? null);
    setLoadedRecords({});
    onSessionChange?.(null);
    setFilters({
      ...filters,
      key_id: session.trim() === filters.session_id ? filters.key_id : undefined,
      session_id: session.trim() || undefined,
      model: model.trim() || undefined,
      request_id: requestId.trim() || undefined,
      incomplete: resultFilter === "all" ? undefined : resultFilter === "failed",
      occurred_from: from ? new Date(from).toISOString() : undefined,
      occurred_to: to ? new Date(to).toISOString() : undefined,
      offset: 0,
    });
  };

  const openSession = (log: FullLogSession) => {
    setSelectedState(log);
    setDetailOffset(0);
    setLoadedRecords({});
    onSessionChange?.(log.session_id ?? null);
  };

  const closeSession = () => {
    setSelectedState(null);
    setDismissedInitialSession(initialSessionId ?? null);
    setLoadedRecords({});
    onSessionChange?.(null);
  };

  const groupedTurns = useMemo(() => {
    const groups = groupAttempts(recordsQuery.data?.items ?? []);
    const ordered = [...groups].sort(
      (left, right) =>
        Date.parse(left[left.length - 1].started_at) - Date.parse(right[right.length - 1].started_at),
    );
    const dedupMap = new Map<string, boolean>();
    let previousSignature: string | null = null;
    for (const attempts of ordered) {
      const latest = attempts[attempts.length - 1];
      const loaded = loadedRecords[latest.event_id];
      if (!loaded) {
        dedupMap.set(latest.event_id, false);
        continue;
      }
      const signature = userPromptSignature(conversationInput(loaded.request));
      if (signature !== null && signature === previousSignature) {
        dedupMap.set(latest.event_id, true);
      } else {
        dedupMap.set(latest.event_id, false);
        if (signature !== null) previousSignature = signature;
      }
    }
    const items = ordered.map((attempts, index) => ({
      attempts,
      latest: attempts[attempts.length - 1],
      turnNumber: detailOffset + index + 1,
      deduplicateUserPrompt: dedupMap.get(attempts[attempts.length - 1].event_id) ?? false,
    }));
    return sortOrder === "desc" ? [...items].reverse() : items;
  }, [recordsQuery.data?.items, loadedRecords, detailOffset, sortOrder]);

  const exportLoadedSession = () => {
    const loadedList = groupedTurns
      .map((item) => loadedRecords[item.latest.event_id])
      .filter((record): record is FullLogRecord => Boolean(record));
    if (loadedList.length === 0) {
      toast.error(t("loadingBody"));
      return;
    }
    if (viewMode === "clean") {
      downloadCleanMarkdownFile(formatCleanSessionMarkdown(loadedList, showThinking));
      return;
    }
    downloadConversation(loadedList, "markdown");
  };

  const jumpToTurn = (turnId: string) => {
    const element = document.getElementById(turnId);
    if (element && typeof element.scrollIntoView === "function") {
      element.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  };

  const renderSessionCard = (log: FullLogSession, compact: boolean) => {
    const title = log.session_title || t("untitled", { time: new Date(log.started_at).toLocaleString() });
    const isActive = selected?.event_id === log.event_id;
    const isError = log.incomplete || log.result.http_status >= 400;
    const cardClass = isActive
      ? "group relative flex items-center justify-between gap-3 bg-accent/60 px-3.5 py-2.5 transition-colors"
      : "group relative flex items-center justify-between gap-3 px-4 py-3 transition-colors hover:bg-muted/35";
    return (
      <article key={log.event_id} className={cardClass}>
        <div className="min-w-0 flex-1 space-y-1.5">
          <div className="flex items-center gap-2">
            <span aria-hidden="true" className={`size-2 shrink-0 rounded-full ${sessionDotClass(log)}`} />
            <button
              type="button"
              className="block w-full truncate text-left text-sm font-medium text-foreground after:absolute after:inset-0 group-hover:text-blue-600 dark:group-hover:text-blue-400"
              onClick={() => openSession(log)}
            >
              {title}
            </button>
          </div>
          <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 pl-4 text-xs text-muted-foreground">
            {!compact && (
              <span
                className="inline-flex min-w-0 items-center gap-1 font-mono text-[11px] [overflow-wrap:anywhere]"
                title={log.session_id ?? log.request_id}
              >
                <Hash className="size-3 shrink-0 opacity-70" />
                {log.session_id ? log.session_id : t("singleRequest", { id: log.request_id })}
              </span>
            )}
            <span className="truncate text-foreground/80">{cardName(log.card_id)}</span>
            <span className="truncate">{log.model}</span>
            <span>
              {t("turnsShort", { count: log.requests })}
              {log.attempts > log.requests ? t("attemptsShort", { count: log.attempts }) : ""}
            </span>
            {isError && (
              <Badge variant="outline" className="h-4 border-amber-500/40 px-1.5 text-[10px] text-amber-700 dark:text-amber-400">
                HTTP {log.result.http_status}
              </Badge>
            )}
            {log.truncated && (
              <Badge variant="outline" className="h-4 px-1.5 text-[10px]">
                {t("truncatedBadge")}
              </Badge>
            )}
          </div>
        </div>
        {!compact && (
          <div className="flex shrink-0 items-center gap-2 text-xs text-muted-foreground">
            <span className="hidden sm:inline">{new Date(log.last_activity).toLocaleString()}</span>
            <ChevronRight className="size-4 opacity-40 transition-transform group-hover:translate-x-0.5 group-hover:opacity-80" />
          </div>
        )}
      </article>
    );
  };

  const changePageSize = (limit: number) => {
    if (selected) {
      setDetailOffset(0);
      setDetailSize(limit);
    } else {
      setFilters({ ...filters, limit, offset: 0 });
    }
  };

  const clear = async () => {
    setBusy(true);
    try {
      const result = await clearFullLogs(accessToken, days === "all" ? null : Number(days));
      toast.success(t("clearSuccess", { count: result.deleted }));
      setSelectedState(null);
      setDismissedInitialSession(initialSessionId ?? null);
      setFilters({ ...filters, offset: 0 });
      await Promise.all([sessionsQuery.refetch(), storage.refetch()]);
    } catch {
      toast.error(t("clearError"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mx-auto max-w-7xl space-y-5 pt-2">
      {/* 顶部范围与状态栏 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2.5">
          {selected ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-8 rounded-md px-3 text-sm"
              onClick={closeSession}
            >
              <ArrowLeft className="size-4" />
              {t("backToList")}
            </Button>
          ) : (
            <h2 className="flex items-center gap-2 text-base font-medium text-foreground">
              <Layers className="size-4 text-blue-600 dark:text-blue-400" />
              <span>{scopeLabel}</span>
              <span className="text-muted-foreground">{t("sessionIndexSuffix")}</span>
            </h2>
          )}
          {!selected && sessionsQuery.data && (
            <span className="rounded-full bg-muted px-2.5 py-0.5 text-xs text-muted-foreground">
              {t("sessionSummary", {
                sessions: formatCount(sessionsQuery.data.total),
                requests: formatCount(sessionsQuery.data.totals?.requests),
              })}
            </span>
          )}
        </div>
        <LogAutoRefresh enabled={autoRefresh} paused={refreshPaused} onChange={setAutoRefresh} />
      </div>

      {/* 会话索引搜索与精简筛选 */}
      {!selected && (
        <form className="space-y-3" onSubmit={searchSession}>
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative min-w-0 flex-1 basis-64">
              <Search className="pointer-events-none absolute top-1/2 left-3.5 size-4 -translate-y-1/2 text-muted-foreground" />
              <Input
                className="h-9 rounded-md bg-background pl-10 pr-4 text-sm"
                aria-label={t("sessionIdLabel")}
                placeholder={t("searchPlaceholder")}
                value={session}
                onChange={(event) => setSession(event.target.value)}
              />
            </div>
            <Button type="submit" variant="default" className="h-9 rounded-md px-4">
              {t("search")}
            </Button>
            <Button
              type="button"
              variant={showMoreFilters || hasAdvancedFilters ? "secondary" : "outline"}
              className="h-9 rounded-md px-3.5"
              onClick={() => setShowMoreFilters((current) => !current)}
            >
              <SlidersHorizontal className="size-4" />
              {t("moreFilters")}
            </Button>
            {hasActiveFilters && (
              <Button type="button" variant="ghost" className="h-9 rounded-md px-3.5" onClick={resetFilters}>
                {t("reset")}
              </Button>
            )}
          </div>
          {showMoreFilters && (
            <div className="grid gap-3 rounded-lg border bg-muted/20 p-4 sm:grid-cols-2 lg:grid-cols-5">
              <Input
                aria-label={t("modelLabel")}
                placeholder={t("modelPlaceholder")}
                value={model}
                onChange={(event) => setModel(event.target.value)}
              />
              <Input
                aria-label={t("requestIdLabel")}
                placeholder={t("requestIdPlaceholder")}
                value={requestId}
                onChange={(event) => setRequestId(event.target.value)}
              />
              <Select
                value={resultFilter}
                items={[
                  { value: "all", label: t("resultAll") },
                  { value: "success", label: t("resultSuccess") },
                  { value: "failed", label: t("resultFailed") },
                ]}
                onValueChange={(value) => {
                  if (value) setResultFilter(value);
                }}
              >
                <SelectTrigger aria-label={t("resultLabel")} className="w-full bg-background">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">{t("resultAll")}</SelectItem>
                  <SelectItem value="success">{t("resultSuccess")}</SelectItem>
                  <SelectItem value="failed">{t("resultFailed")}</SelectItem>
                </SelectContent>
              </Select>
              <Input
                type="datetime-local"
                aria-label={t("fromLabel")}
                value={from}
                onChange={(event) => setFrom(event.target.value)}
              />
              <Input
                type="datetime-local"
                aria-label={t("toLabel")}
                value={to}
                onChange={(event) => setTo(event.target.value)}
              />
            </div>
          )}
        </form>
      )}

      {!selected && query.isPending && (
        <p role="status" className="py-8 text-center text-sm text-muted-foreground">
          {t("loadingList")}
        </p>
      )}
      {!selected && query.isError && (
        <p role="alert" className="py-6 text-center text-sm text-destructive">
          {t("loadError")}
          <Button variant="link" onClick={() => void query.refetch()}>
            {t("retry")}
          </Button>
        </p>
      )}
      {!selected && query.data?.items.length === 0 && (
        <div className="rounded-lg border border-dashed p-12 text-center text-sm text-muted-foreground">
          <MessagesSquare className="mx-auto mb-3 size-8 opacity-60" />
          <p>{t("emptyTitle")}</p>
          <p className="mt-1 text-xs">{t("emptyHint")}</p>
        </div>
      )}

      {/* 未选中会话：全宽会话索引列表 */}
      {!selected && !!sessionsQuery.data?.items.length && (
        <div className="divide-y divide-border/60 overflow-hidden rounded-lg border bg-card">
          {sessionsQuery.data.items.map((log) => renderSessionCard(log, false))}
        </div>
      )}

      {/* 已选中会话：左会话栏 + 右会话工作台 */}
      {selected && (
        <div className="grid gap-4 lg:grid-cols-[300px_minmax(0,1fr)]">
          <aside className="hidden lg:block">
            <div className="sticky top-4 overflow-hidden rounded-lg border bg-card">
              <div className="border-b px-3 py-2 text-xs font-medium text-muted-foreground">
                {scopeLabel}
              </div>
              <div className="max-h-[70vh] divide-y divide-border/60 overflow-y-auto">
                {sessionsQuery.data?.items.map((item) => renderSessionCard(item, true))}
              </div>
            </div>
          </aside>

          <div className="min-w-0 space-y-4">
            <FullLogSessionHeader
              selected={selected}
              scopeLabel={scopeLabel}
              counts={counts}
              viewMode={viewMode}
              showThinking={showThinking}
              sortOrder={sortOrder}
              turnJumps={groupedTurns.map((item) => ({
                eventId: item.latest.event_id,
                turnNumber: item.turnNumber,
                latest: item.latest,
              }))}
              onViewModeChange={setViewMode}
              onShowThinkingChange={setShowThinking}
              onToggleSortOrder={() => setSortOrder((order) => (order === "asc" ? "desc" : "asc"))}
              onExport={exportLoadedSession}
              onJumpToTurn={jumpToTurn}
            />

            {recordsQuery.isPending && (
              <p role="status" className="py-8 text-center text-sm text-muted-foreground">
                {t("loadingList")}
              </p>
            )}
            {recordsQuery.isError && (
              <p role="alert" className="py-6 text-center text-sm text-destructive">
                {t("loadError")}
                <Button variant="link" onClick={() => void recordsQuery.refetch()}>
                  {t("retry")}
                </Button>
              </p>
            )}
            {recordsQuery.data?.items.length === 0 && (
              <div className="rounded-lg border border-dashed p-12 text-center text-sm text-muted-foreground">
                <MessagesSquare className="mx-auto mb-3 size-8 opacity-60" />
                <p>{t("emptyTitle")}</p>
              </div>
            )}
            {!!groupedTurns.length && (
              <div className="divide-y divide-border/60 rounded-lg border bg-card px-5">
                {groupedTurns.map((item) => (
                  <ConversationTurn
                    key={item.latest.event_id}
                    id={`full-turn-${item.latest.event_id}`}
                    turnNumber={item.turnNumber}
                    attempts={item.attempts}
                    accessToken={accessToken}
                    cardName={cardName}
                    mode={viewMode}
                    showThinking={showThinking}
                    deduplicateUserPrompt={item.deduplicateUserPrompt}
                    onLoaded={handleRecordLoaded}
                    onOpenRequestLog={onOpenRequestLog}
                  />
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {query.data && (
        <DataTablePagination
          page={Math.floor(offset / pageSize)}
          pageSize={pageSize}
          pageSizeOptions={selected ? [5, 10, 15] : undefined}
          rowCount={selected ? counts?.requests ?? 0 : sessionsQuery.data?.total ?? 0}
          showPageJump
          isLoading={query.isPending}
          onPageChange={(page) => {
            if (selected) setDetailOffset(page * pageSize);
            else setFilters({ ...filters, offset: page * pageSize });
          }}
          onPageSizeChange={changePageSize}
        />
      )}

      {/* 底部轻量存储与清理栏（不干扰顶部阅读） */}
      <footer className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border/60 bg-muted/15 px-4 py-3 text-xs text-muted-foreground">
        <div className="flex min-w-0 items-center gap-2.5">
          <Database className="size-4 shrink-0 opacity-70" />
          <div className="min-w-0">
            <span className="font-medium text-foreground/80">{t("storageLabel")}</span>
            <span className="break-all">{storage.data?.location ?? t("storageLoading")}</span>
            {storage.data && (
              <span className="ml-2">
                {t("storageSummary", {
                  rows: storage.data.row_count,
                  mb: (storage.data.allocated_bytes / 1024 / 1024).toFixed(2),
                })}
              </span>
            )}
            {storage.isError && <span role="alert" className="ml-2 text-destructive">{t("storageError")}</span>}
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <Select
            value={days}
            items={[
              ...[7, 14, 30, 45].map((value) => ({ value: String(value), label: t("olderThanDays", { days: value }) })),
              { value: "all", label: t("allFullLogs") },
            ]}
            onValueChange={(value) => {
              if (value) setDays(value);
            }}
          >
            <SelectTrigger size="sm" aria-label={t("clearRangeLabel")} className="min-w-28 bg-background text-xs">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {[7, 14, 30, 45].map((value) => (
                <SelectItem key={value} value={String(value)}>
                  {t("olderThanDays", { days: value })}
                </SelectItem>
              ))}
              <SelectItem value="all">{t("allFullLogs")}</SelectItem>
            </SelectContent>
          </Select>
          <Button variant="outline" size="sm" className="h-8 rounded-md px-3 text-xs" disabled={busy} onClick={() => setClearConfirmOpen(true)}>
            <Trash2 className="size-3.5" />
            {t("clear")}
          </Button>
        </div>
      </footer>
      <ConfirmActionDialog
        open={clearConfirmOpen}
        onOpenChange={setClearConfirmOpen}
        title={t("confirmTitle")}
        description={days === "all" ? t("confirmAll") : t("confirmDays", { days })}
        confirmLabel={t("confirmRun")}
        busy={busy}
        onConfirm={() => {
          setClearConfirmOpen(false);
          void clear();
        }}
      />
    </div>
  );
}
