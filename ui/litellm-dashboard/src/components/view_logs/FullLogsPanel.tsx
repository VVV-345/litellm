/** 本文件展示按会话 ID 索引的完整对话记录，正文只在用户展开时按需加载。 */
import { useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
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
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { toast } from "@/lib/toast";
import { DataTablePagination } from "@/components/shared/DataTable/DataTablePagination";
import { ConversationRecordView } from "./ConversationRecordView";
import {
  clearFullLogs,
  fullLogStorage,
  fullLogsQueryOptions,
  fullLogSessionsQueryOptions,
  type FullLogSession,
  getFullLog,
  type FullLogFilters,
  type FullLogSummary,
} from "./fullLogsApi";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import { getLiveTailRefetchInterval } from "./log_filter_logic";
import { LogAutoRefresh } from "./LogAutoRefresh";

const formatCount = (value: number | null | undefined) => (value == null ? "0" : value.toLocaleString());

function logStatus(log: FullLogSummary): string {
  if (log.incomplete) return "未完成";
  return log.truncated ? "已截断" : "已保存";
}

export function FullLogContent({ accessToken, eventId }: { accessToken: string; eventId: string }) {
  const query = useQuery({
    queryKey: ["logs", "full-body", accessToken, eventId],
    queryFn: () => getFullLog(accessToken, eventId),
    gcTime: 0,
    structuralSharing: false,
    retry: false,
  });
  if (query.isPending) return <p role="status" className="py-4 text-sm text-muted-foreground">正在读取对话内容…</p>;
  if (query.isError) return <p role="alert" className="py-4 text-sm text-destructive">完整日志未保存、已清理或暂时不可用</p>;
  return <ConversationRecordView log={query.data} />;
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
  return (
    <Dialog
      open={eventId !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-4xl">
        <DialogHeader>
          <DialogTitle>完整对话</DialogTitle>
          <DialogDescription>查看本次对话的用户提问与模型回答</DialogDescription>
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
}: {
  accessToken: string;
  environments: AccountPoolEnvironment[];
  initialCardId?: string;
}) {
  const [filters, setFilters] = useState<FullLogFilters>({ card_id: initialCardId });
  const [session, setSession] = useState("");
  const [model, setModel] = useState("");
  const [requestId, setRequestId] = useState("");
  const [resultFilter, setResultFilter] = useState("all");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [showMoreFilters, setShowMoreFilters] = useState(false);
  const [days, setDays] = useState("30");
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState<FullLogSession | null>(null);
  const [detailOffset, setDetailOffset] = useState(0);
  const [expanded, setExpanded] = useState<string | null>(null);
  const pageSize = filters.limit ?? 50;
  const offset = selected ? detailOffset : filters.offset ?? 0;
  const [autoRefresh, setAutoRefresh] = useState(true);
  const refreshPaused = offset > 0 || expanded !== null || selected !== null || Boolean(filters.occurred_to);
  const refreshInterval = getLiveTailRefetchInterval(autoRefresh && !refreshPaused, 0);

  const cardName = (cardId: string) => environments.find((item) => item.id === cardId)?.name ?? cardId;
  const scopeLabel = initialCardId ? `卡片：${cardName(initialCardId)}` : "全部卡片";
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
    setSelected(null);
    setFilters({ card_id: initialCardId });
    setSession("");
    setModel("");
    setRequestId("");
    setResultFilter("all");
    setFrom("");
    setTo("");
    setExpanded(null);
  };

  const detailFilters: FullLogFilters = {
    card_id: initialCardId,
    key_id: selected?.key_id,
    session_id: selected?.session_id ?? undefined,
    request_id: selected && !selected.session_id ? selected.request_id : undefined,
    offset: detailOffset,
    limit: pageSize,
  };

  const sessionsQuery = useQuery({
    ...fullLogSessionsQueryOptions(accessToken, filters, refreshInterval),
    enabled: selected === null,
  });
  const recordsQuery = useQuery({
    ...fullLogsQueryOptions(accessToken, detailFilters),
    enabled: selected !== null,
  });
  const query = selected ? recordsQuery : sessionsQuery;
  const storage = useQuery({
    queryKey: ["logs", "full-log-storage", accessToken],
    queryFn: () => fullLogStorage(accessToken),
    retry: false,
    refetchInterval: refreshInterval === false ? false : 60_000,
    refetchIntervalInBackground: false,
  });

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
    setSelected(null);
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
    setExpanded(null);
  };

  const openSession = (log: FullLogSession) => {
    setSelected(log);
    setDetailOffset(0);
    setExpanded(log.event_id);
  };

  const changePageSize = (limit: number) => {
    setDetailOffset(0);
    setFilters({ ...filters, limit, offset: 0 });
    setExpanded(null);
  };

  const clear = async () => {
    if (
      !window.confirm(
        days === "all" ? "清理全部完整日志？日常日志不受影响。" : `清理 ${days} 天以前的完整日志？日常日志不受影响。`,
      )
    )
      return;
    setBusy(true);
    try {
      const result = await clearFullLogs(accessToken, days === "all" ? null : Number(days));
      toast.success(`已清理 ${result.deleted} 条完整日志`);
      setExpanded(null);
      setSelected(null);
      setFilters({ ...filters, offset: 0 });
      await Promise.all([sessionsQuery.refetch(), storage.refetch()]);
    } catch {
      toast.error("完整日志清理失败，请重试");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mx-auto max-w-5xl space-y-5 pt-2">
      {/* 顶部范围与状态栏 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2.5">
          {selected ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-8 rounded-full px-3 text-sm"
              onClick={() => {
                setSelected(null);
                setExpanded(null);
              }}
            >
              <ArrowLeft className="size-4" />
              返回列表
            </Button>
          ) : (
            <h2 className="flex items-center gap-2 text-base font-medium text-foreground">
              <Layers className="size-4 text-blue-600 dark:text-blue-400" />
              <span>{scopeLabel}</span>
              <span className="text-muted-foreground">· 会话索引</span>
            </h2>
          )}
          {!selected && sessionsQuery.data && (
            <span className="rounded-full bg-muted px-2.5 py-0.5 text-xs text-muted-foreground">
              {formatCount(sessionsQuery.data.total)} 个会话 · {formatCount(sessionsQuery.data.totals?.requests)} 轮对话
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
                className="h-10 rounded-full bg-background pl-10 pr-4 text-sm"
                aria-label="会话 ID"
                placeholder="按会话 ID 搜索对话…"
                value={session}
                onChange={(event) => setSession(event.target.value)}
              />
            </div>
            <Button type="submit" variant="default" className="h-10 rounded-full px-5">
              查询
            </Button>
            <Button
              type="button"
              variant={showMoreFilters || hasAdvancedFilters ? "secondary" : "outline"}
              className="h-10 rounded-full px-4"
              onClick={() => setShowMoreFilters((current) => !current)}
            >
              <SlidersHorizontal className="size-4" />
              更多筛选
            </Button>
            {hasActiveFilters && (
              <Button type="button" variant="ghost" className="h-10 rounded-full px-4" onClick={resetFilters}>
                重置
              </Button>
            )}
          </div>
          {showMoreFilters && (
            <div className="grid gap-3 rounded-2xl border bg-muted/20 p-4 sm:grid-cols-2 lg:grid-cols-5">
              <Input
                aria-label="完整日志模型"
                placeholder="模型名称"
                value={model}
                onChange={(event) => setModel(event.target.value)}
              />
              <Input
                aria-label="完整日志请求 ID"
                placeholder="请求 ID"
                value={requestId}
                onChange={(event) => setRequestId(event.target.value)}
              />
              <select
                aria-label="完整日志结果"
                value={resultFilter}
                onChange={(event) => setResultFilter(event.target.value)}
                className="h-9 rounded-md border bg-background pl-3 pr-10 text-sm"
              >
                <option value="all">全部结果</option>
                <option value="success">成功</option>
                <option value="failed">失败或中断</option>
              </select>
              <Input
                type="datetime-local"
                aria-label="完整日志开始时间"
                value={from}
                onChange={(event) => setFrom(event.target.value)}
              />
              <Input
                type="datetime-local"
                aria-label="完整日志结束时间"
                value={to}
                onChange={(event) => setTo(event.target.value)}
              />
            </div>
          )}
        </form>
      )}

      {/* 会话阅读页头 */}
      {selected && (
        <header className="mx-auto max-w-3xl space-y-2 border-b border-border/70 pb-4">
          <h3 className="text-lg font-medium text-foreground">
            {selected.session_title || `对话 · ${new Date(selected.started_at).toLocaleString()}`}
          </h3>
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <span className="inline-flex items-center gap-1 rounded-full bg-muted px-2.5 py-0.5 font-mono text-foreground/80">
              <Hash className="size-3" />
              {selected.session_id ?? selected.request_id}
            </span>
            <span className="rounded-full bg-muted/70 px-2.5 py-0.5">{scopeLabel}</span>
            <span>
              {recordsQuery.data?.totals?.requests ?? selected.requests} 轮对话
            </span>
          </div>
        </header>
      )}

      {query.isPending && (
        <p role="status" className="py-8 text-center text-sm text-muted-foreground">
          正在读取对话列表…
        </p>
      )}
      {query.isError && (
        <p role="alert" className="py-6 text-center text-sm text-destructive">
          完整日志加载失败
          <Button variant="link" onClick={() => void query.refetch()}>
            重试
          </Button>
        </p>
      )}
      {query.data?.items.length === 0 && (
        <div className="rounded-2xl border border-dashed p-12 text-center text-sm text-muted-foreground">
          <MessagesSquare className="mx-auto mb-3 size-8 opacity-60" />
          <p>当前范围下暂无会话记录</p>
          <p className="mt-1 text-xs">可在「日志设置」中开启完整记录，或切换上方账号与筛选条件</p>
        </div>
      )}

      {/* 会话索引列表（按会话 ID 清晰区分） */}
      {!selected && !!sessionsQuery.data?.items.length && (
        <div className="overflow-hidden rounded-2xl border bg-card divide-y divide-border/60">
          {sessionsQuery.data.items.map((log) => {
            const title = log.session_title || `对话 · ${new Date(log.started_at).toLocaleString()}`;
            return (
              <article
                key={log.event_id}
                className="group relative flex items-center justify-between gap-4 px-5 py-4 transition-colors hover:bg-muted/35"
              >
                <div className="min-w-0 flex-1 space-y-2">
                  <button
                    type="button"
                    className="block w-full truncate text-left text-[15px] font-medium text-foreground after:absolute after:inset-0 group-hover:text-blue-600 dark:group-hover:text-blue-400"
                    onClick={() => openSession(log)}
                  >
                    {title}
                  </button>
                  <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                    <span
                      className="inline-flex max-w-md items-center gap-1 truncate rounded-full bg-muted px-2.5 py-0.5 font-mono text-[11px] text-foreground/80"
                      title={log.session_id ?? log.request_id}
                    >
                      <Hash className="size-3 shrink-0 opacity-70" />
                      {log.session_id ? log.session_id : `单次请求 · ${log.request_id}`}
                    </span>
                    <span className="rounded-full bg-blue-500/8 px-2.5 py-0.5 text-blue-700 dark:bg-blue-400/15 dark:text-blue-300">
                      {cardName(log.card_id)}
                    </span>
                    <span className="rounded-full bg-muted/70 px-2.5 py-0.5">{log.model}</span>
                    <span>
                      {log.requests} 轮{log.attempts > log.requests ? ` · ${log.attempts} 次尝试` : ""}
                    </span>
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-2 text-xs text-muted-foreground">
                  <span className="hidden sm:inline">{new Date(log.last_activity).toLocaleString()}</span>
                  <ChevronRight className="size-4 opacity-40 transition-transform group-hover:translate-x-0.5 group-hover:opacity-80" />
                </div>
              </article>
            );
          })}
        </div>
      )}

      {/* 会话内容阅读流（符合人类阅读习惯） */}
      {selected && !!recordsQuery.data?.items.length && (
        <div className="mx-auto max-w-3xl space-y-4">
          {recordsQuery.data.items.map((log, index) => {
            const isOpen = expanded === log.event_id;
            return (
              <section
                key={log.event_id}
                className="min-w-0 rounded-2xl border border-border/70 bg-card transition-colors"
              >
                <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5">
                  <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                    <span className="font-medium text-foreground">第 {offset + index + 1} 轮</span>
                    <span>·</span>
                    <span className="rounded-full bg-muted px-2 py-0.5 text-foreground/80">
                      {cardName(log.card_id)}
                    </span>
                    <span>{log.model}</span>
                    <span>·</span>
                    <span>{new Date(log.started_at).toLocaleString()}</span>
                    {log.attempt > 1 && (
                      <Badge variant="outline" className="h-5 rounded-full px-2 text-[11px]">
                        重试 #{log.attempt}
                      </Badge>
                    )}
                    {log.incomplete && (
                      <Badge variant="destructive" className="h-5 rounded-full px-2 text-[11px]">
                        {logStatus(log)}
                      </Badge>
                    )}
                  </div>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-7 rounded-full px-3 text-xs"
                    onClick={() => setExpanded(isOpen ? null : log.event_id)}
                  >
                    {isOpen ? "收起本轮" : "展开本轮"}
                  </Button>
                </div>
                {isOpen && (
                  <div className="border-t border-border/60 px-5 py-5">
                    <FullLogContent accessToken={accessToken} eventId={log.event_id} />
                  </div>
                )}
              </section>
            );
          })}
        </div>
      )}

      {query.data && (
        <DataTablePagination
          page={Math.floor(offset / pageSize)}
          pageSize={pageSize}
          rowCount={selected ? recordsQuery.data?.totals?.attempts ?? 0 : sessionsQuery.data?.total ?? 0}
          showPageJump
          isLoading={query.isPending}
          onPageChange={(page) => {
            if (selected) setDetailOffset(page * pageSize);
            else setFilters({ ...filters, offset: page * pageSize });
            setExpanded(null);
          }}
          onPageSizeChange={changePageSize}
        />
      )}

      {/* 底部轻量存储与清理栏（不干扰顶部阅读） */}
      <footer className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-border/60 bg-muted/15 px-4 py-3 text-xs text-muted-foreground">
        <div className="flex min-w-0 items-center gap-2.5">
          <Database className="size-4 shrink-0 opacity-70" />
          <div className="min-w-0">
            <span className="font-medium text-foreground/80">完整日志存储：</span>
            <span className="break-all">{storage.data?.location ?? "正在读取存储信息"}</span>
            {storage.data && (
              <span className="ml-2">
                （{storage.data.row_count} 条 · {(storage.data.allocated_bytes / 1024 / 1024).toFixed(2)} MiB）
              </span>
            )}
            {storage.isError && <span role="alert" className="ml-2 text-destructive">存储信息读取失败</span>}
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <select
            aria-label="完整日志清理范围"
            className="h-8 rounded-full border bg-background pl-3 pr-9 text-xs"
            value={days}
            onChange={(event) => setDays(event.target.value)}
          >
            {[7, 14, 30, 45].map((value) => (
              <option key={value} value={value}>
                {value} 天以前
              </option>
            ))}
            <option value="all">全部完整日志</option>
          </select>
          <Button variant="outline" size="sm" className="h-8 rounded-full px-3 text-xs" disabled={busy} onClick={() => void clear()}>
            <Trash2 className="size-3.5" />
            清理
          </Button>
        </div>
      </footer>
    </div>
  );
}
