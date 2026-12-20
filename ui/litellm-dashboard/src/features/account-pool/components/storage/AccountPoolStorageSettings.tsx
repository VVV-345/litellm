/** 本文件提供侧边栏「存储空间」设置页，展示项目、日志、卡片与数据库占用并提供受控清理操作。 */
"use client";

import { useState } from "react";
import Link from "next/link";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Database,
  FolderOpen,
  HardDrive,
  Layers3,
  RefreshCw,
  ScrollText,
  Trash2,
} from "lucide-react";
import { useTranslation } from "react-i18next";

import CopyButton from "@/components/shared/CopyButton";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { clearFullLogs, fullLogStorage } from "@/components/view_logs/fullLogsApi";
import { clearOperationLogs, getOperationLogStorage } from "@/components/view_logs/operationLogsApi";
import { pageHref } from "@/utils/migratedPages";
import { isAdminRole } from "@/utils/roles";
import {
  cleanupAccountPoolStorage,
  clearAccountPoolManagerLogs,
  getAccountPoolStorageUsage,
  type AccountPoolCleanupTarget,
  type AccountPoolStorageSummaryCategory,
  type AccountPoolStorageUsage,
} from "../../api/AccountPoolStorageApi";
import { accountPoolQueryKeys } from "../../hooks/accountPoolQueryKeys";
import { formatDateTime } from "../../utils/AccountPoolFormatters";
import { formatStorageBytes } from "../dashboard/AccountPoolStorageCard";

type RetentionChoice = "all" | "7" | "14" | "30" | "45";
type ManagerLogRetentionChoice = "7" | "14" | "30" | "45";
type PendingAction =
  | { kind: "full_logs"; days: RetentionChoice }
  | { kind: "operation_logs"; days: RetentionChoice }
  | { kind: "manager_logs"; days: ManagerLogRetentionChoice }
  | { kind: AccountPoolCleanupTarget };

export interface AccountPoolStorageSettingsProps {
  accessToken: string | null;
  userRole: string | null;
}

const RETENTION_CHOICES: readonly RetentionChoice[] = ["all", "7", "14", "30", "45"];
const MANAGER_RETENTION_CHOICES: readonly ManagerLogRetentionChoice[] = ["7", "14", "30", "45"];

const SUMMARY_COLORS: Record<AccountPoolStorageSummaryCategory, string> = {
  logs: "bg-amber-500",
  cards: "bg-blue-500",
  database: "bg-indigo-500",
  data: "bg-emerald-500",
  app: "bg-slate-500",
};

const SUMMARY_LABELS: Record<AccountPoolStorageSummaryCategory, { zh: string; en: string }> = {
  logs: { zh: "日志", en: "Logs" },
  cards: { zh: "号池卡片", en: "Cards" },
  database: { zh: "数据库", en: "Database" },
  data: { zh: "其他数据", en: "Other Data" },
  app: { zh: "应用代码", en: "Application" },
};

const itemCategoryLabel = (category: string, isEn: boolean): string => {
  const key = category as AccountPoolStorageSummaryCategory;
  if (key in SUMMARY_LABELS) {
    return isEn ? SUMMARY_LABELS[key].en : SUMMARY_LABELS[key].zh;
  }
  return category;
};

const formatRetentionLabel = (value: RetentionChoice | ManagerLogRetentionChoice, isEn: boolean): string => {
  if (value === "all") return isEn ? "All records" : "全部记录";
  return isEn ? `Older than ${value} days` : `${value} 天前`;
};

const formatNumber = (value: number, locale: string): string => new Intl.NumberFormat(locale).format(value);

export const AccountPoolStorageSettings = ({ accessToken, userRole }: AccountPoolStorageSettingsProps) => {
  const { i18n } = useTranslation();
  const isEn = (i18n.language ?? "").toLowerCase().startsWith("en");
  const locale = i18n.language || "zh-CN";
  const queryClient = useQueryClient();
  const authorized = Boolean(accessToken && userRole && isAdminRole(userRole));

  const [fullLogDays, setFullLogDays] = useState<RetentionChoice>("30");
  const [operationLogDays, setOperationLogDays] = useState<RetentionChoice>("30");
  const [managerLogDays, setManagerLogDays] = useState<ManagerLogRetentionChoice>("30");
  const [pendingAction, setPendingAction] = useState<PendingAction | null>(null);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [feedback, setFeedback] = useState<{ kind: "success" | "error"; message: string } | null>(null);

  const storageQuery = useQuery<AccountPoolStorageUsage>({
    queryKey: accountPoolQueryKeys.storageUsage(accessToken),
    queryFn: ({ signal }) => getAccountPoolStorageUsage(accessToken!, { signal }),
    enabled: authorized,
    retry: false,
    staleTime: 30_000,
  });

  const fullLogStorageQuery = useQuery({
    queryKey: ["storage", "full-logs", accessToken],
    queryFn: ({ signal }) => fullLogStorage(accessToken!, signal),
    enabled: authorized,
    retry: false,
    staleTime: 30_000,
  });

  const operationLogStorageQuery = useQuery({
    queryKey: ["storage", "operation-logs", accessToken],
    queryFn: () => getOperationLogStorage(accessToken!),
    enabled: authorized,
    retry: false,
    staleTime: 30_000,
  });

  const copy = isEn
    ? {
        title: "Storage",
        subtitle: "Inspect disk usage across logs, cards, databases, and application files, and clean up safely.",
        adminOnly: "Proxy admin access is required to inspect or clean up project storage.",
        refresh: "Refresh",
        totalLabel: "Project Total",
        diskShare: (share: number, free: string, total: string) =>
          `${share.toFixed(2)}% of disk · ${free} free / ${total} total`,
        files: (count: number) => `${formatNumber(count, locale)} files`,
        updated: "Updated",
        cached: "Cached",
        truncated: "Scan limit reached; numbers reflect a partial snapshot.",
        managerMissing: "Manager data and card sizes are temporarily unavailable.",
        loadError: "Failed to load storage statistics.",
        categoriesTitle: "Usage by Category",
        cleanupTitle: "Safe Cleanup",
        cleanupDesc: "Only logs and expired temporary artifacts can be removed here. Active cards and credentials are never deleted.",
        fullLogsTitle: "Full Conversation Logs",
        fullLogsDesc: "Compressed request/response SQLite database (auto-vacuum enabled).",
        opLogsTitle: "Operation & Error Logs",
        opLogsDesc: "PostgreSQL account_pool_error_log table.",
        managerLogsTitle: "OAuth Browser Diagnostics",
        managerLogsDesc: "Structured browser session events stored by Manager.",
        oauthTempTitle: "Expired OAuth Browser Temp Dirs",
        oauthTempDesc: (hours: number) => `Temporary browser directories inactive for over ${hours}h.`,
        rolloutsTitle: "Old Upgrade Rollout Caches",
        rolloutsDesc: (hours: number) => `Historical rollout backups inactive for over ${hours}h.`,
        rows: (count: number) => `${formatNumber(count, locale)} records`,
        dirs: (count: number) => `${formatNumber(count, locale)} dirs`,
        clean: "Clean up",
        nothingToClean: "Nothing eligible",
        cardsTitle: "Card Storage Usage",
        cardsDesc: "Per-card runtime directory usage. Manage or delete cards from Account Pool.",
        manageCards: "Open Account Pool",
        noCards: "No card environment directories found.",
        colCard: "Card",
        colProvider: "Provider",
        colStatus: "Status",
        colSize: "Size",
        colFiles: "Files",
        colShare: "Share",
        itemsTitle: "Directory & Data Breakdown",
        itemsDesc: "Top items collected from LiteLLM and Manager.",
        emptyItems: "No storage items available.",
        colItem: "Item",
        colCategory: "Category",
        confirmTitle: "Confirm Cleanup",
        confirmCancel: "Cancel",
        confirmRun: "Confirm Delete",
        doneTitle: "Cleanup completed",
        errTitle: "Cleanup failed",
        cleanedRows: (name: string, deleted: number) => `${name}: removed ${formatNumber(deleted, locale)} records.`,
        cleanedDirs: (name: string, count: number, freed: string) =>
          `${name}: removed ${formatNumber(count, locale)} dirs, freed ${freed}.`,
        actionFailed: (message: string) => `Cleanup failed: ${message}`,
      }
    : {
        title: "存储空间",
        subtitle: "查看当前项目在日志、号池卡片、数据库与应用目录上的空间占用，并提供安全清理。",
        adminOnly: "仅代理管理员可查看或清理项目存储空间。",
        refresh: "刷新统计",
        totalLabel: "项目总占用",
        diskShare: (share: number, free: string, total: string) =>
          `占服务器磁盘 ${share.toFixed(2)}% · 剩余 ${free} / 共 ${total}`,
        files: (count: number) => `${formatNumber(count, locale)} 个文件`,
        updated: "统计时间",
        cached: "缓存",
        truncated: "已达安全扫描上限，当前数值为部分统计结果。",
        managerMissing: "Manager 侧数据与卡片占用暂不可用，仅显示 LiteLLM 本机统计。",
        loadError: "存储空间统计加载失败，请稍后重试。",
        categoriesTitle: "分类占用汇总",
        cleanupTitle: "日志与临时文件清理",
        cleanupDesc: "仅支持清理日志与已过期的临时目录，绝不会删除正在使用的卡片环境、认证凭据或业务数据。",
        fullLogsTitle: "完整对话日志",
        fullLogsDesc: "压缩存储的请求/响应 SQLite 数据库（已开启自动回收空间）。",
        opLogsTitle: "运行与错误日志",
        opLogsDesc: "PostgreSQL 中的 account_pool_error_log 表。",
        managerLogsTitle: "OAuth 浏览器诊断日志",
        managerLogsDesc: "Manager 保存的结构化浏览器会话诊断事件。",
        oauthTempTitle: "过期 OAuth 浏览器临时目录",
        oauthTempDesc: (hours: number) => `超过 ${hours} 小时未变动的 oauth-browser-* 临时目录。`,
        rolloutsTitle: "历史升级回滚缓存",
        rolloutsDesc: (hours: number) => `超过 ${hours} 小时未变动的 runtime-rollouts 历史备份目录。`,
        rows: (count: number) => `${formatNumber(count, locale)} 条记录`,
        dirs: (count: number) => `${formatNumber(count, locale)} 个目录`,
        clean: "清理",
        nothingToClean: "无可清理项",
        cardsTitle: "卡片空间占用",
        cardsDesc: "按卡片显示其运行环境目录占用；删除卡片请前往号池页面按完整生命周期操作。",
        manageCards: "前往号池管理",
        noCards: "暂无已匹配的卡片环境目录。",
        colCard: "卡片",
        colProvider: "供应商",
        colStatus: "状态",
        colSize: "占用大小",
        colFiles: "文件数",
        colShare: "占比",
        itemsTitle: "目录与数据明细",
        itemsDesc: "汇总 LiteLLM 与 Manager 侧体积最大的目录和数据库项。",
        emptyItems: "暂无目录占用明细。",
        colItem: "项目",
        colCategory: "分类",
        confirmTitle: "确认清理",
        confirmCancel: "取消",
        confirmRun: "确认清理",
        doneTitle: "清理完成",
        errTitle: "清理失败",
        cleanedRows: (name: string, deleted: number) => `${name}：已清理 ${formatNumber(deleted, locale)} 条记录。`,
        cleanedDirs: (name: string, count: number, freed: string) =>
          `${name}：已移除 ${formatNumber(count, locale)} 个目录，释放 ${freed}。`,
        actionFailed: (message: string) => `清理失败：${message}`,
      };

  const refreshAll = async () => {
    if (!accessToken || refreshing) return;
    setRefreshing(true);
    try {
      const fresh = await getAccountPoolStorageUsage(accessToken, { refresh: true });
      queryClient.setQueryData(accountPoolQueryKeys.storageUsage(accessToken), fresh);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["storage", "full-logs", accessToken] }),
        queryClient.invalidateQueries({ queryKey: ["storage", "operation-logs", accessToken] }),
      ]);
    } catch (error) {
      setFeedback({
        kind: "error",
        message: error instanceof Error ? error.message : copy.loadError,
      });
    } finally {
      setRefreshing(false);
    }
  };

  const confirmMessage = (action: PendingAction): string => {
    if (action.kind === "full_logs") {
      return isEn
        ? `Delete ${formatRetentionLabel(action.days, true).toLowerCase()} from full conversation logs?`
        : `确定清理「${copy.fullLogsTitle}」中的${formatRetentionLabel(action.days, false)}？清理后无法恢复。`;
    }
    if (action.kind === "operation_logs") {
      return isEn
        ? `Delete ${formatRetentionLabel(action.days, true).toLowerCase()} from operation & error logs?`
        : `确定清理「${copy.opLogsTitle}」中的${formatRetentionLabel(action.days, false)}？清理后无法恢复。`;
    }
    if (action.kind === "manager_logs") {
      return isEn
        ? `Delete OAuth browser diagnostic logs ${formatRetentionLabel(action.days, true).toLowerCase()}?`
        : `确定清理「${copy.managerLogsTitle}」中${formatRetentionLabel(action.days, false)}的事件？清理后无法恢复。`;
    }
    if (action.kind === "oauth_browser_temp") {
      return isEn
        ? "Remove all expired OAuth browser temporary directories?"
        : "确定移除所有已过期的 OAuth 浏览器临时目录？活跃会话不会被删除。";
    }
    return isEn
      ? "Remove all expired upgrade rollout backup caches?"
      : "确定移除所有超过保留时间的历史升级回滚缓存？";
  };

  const executeCleanup = async () => {
    if (!pendingAction || !accessToken) return;
    const action = pendingAction;
    setPendingAction(null);
    setBusyAction(action.kind);
    setFeedback(null);
    try {
      if (action.kind === "full_logs") {
        const result = await clearFullLogs(accessToken, action.days === "all" ? null : Number(action.days));
        setFeedback({ kind: "success", message: copy.cleanedRows(copy.fullLogsTitle, result.deleted) });
      } else if (action.kind === "operation_logs") {
        const days = action.days === "all" ? undefined : (Number(action.days) as 7 | 14 | 30 | 45);
        const result = await clearOperationLogs(accessToken, days);
        setFeedback({ kind: "success", message: copy.cleanedRows(copy.opLogsTitle, result.deleted) });
      } else if (action.kind === "manager_logs") {
        const result = await clearAccountPoolManagerLogs(accessToken, Number(action.days) as 7 | 14 | 30 | 45);
        setFeedback({ kind: "success", message: copy.cleanedRows(copy.managerLogsTitle, result.deleted) });
      } else {
        const result = await cleanupAccountPoolStorage(accessToken, action.kind);
        const label = action.kind === "oauth_browser_temp" ? copy.oauthTempTitle : copy.rolloutsTitle;
        setFeedback({
          kind: "success",
          message: copy.cleanedDirs(label, result.removed_count, formatStorageBytes(result.freed_bytes)),
        });
      }
      await refreshAll();
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      setFeedback({ kind: "error", message: copy.actionFailed(msg) });
    } finally {
      setBusyAction(null);
    }
  };

  if (!authorized) {
    return (
      <div className="mx-auto max-w-5xl p-6">
        <Alert>
          <AlertTriangle className="size-4" aria-hidden="true" />
          <AlertTitle>{copy.title}</AlertTitle>
          <AlertDescription>{copy.adminOnly}</AlertDescription>
        </Alert>
      </div>
    );
  }

  const usage = storageQuery.data ?? null;
  const shareWidth = usage ? Math.max(0, Math.min(100, usage.disk.project_share_percent)) : 0;
  const categories = usage?.categories ?? [];
  const cards = usage?.cards ?? [];
  const cleanableMap = new Map((usage?.cleanable ?? []).map((item) => [item.key, item]));
  const oauthTemp = cleanableMap.get("oauth_browser_temp");
  const rollouts = cleanableMap.get("runtime_rollouts");

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6" data-testid="storage-settings-page">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <h1 className="flex items-center gap-2 text-2xl font-semibold tracking-tight text-foreground">
            <HardDrive className="size-6 text-blue-600 dark:text-blue-400" aria-hidden="true" />
            {copy.title}
          </h1>
          <p className="text-sm text-muted-foreground">{copy.subtitle}</p>
        </div>
        <Button type="button" variant="outline" onClick={() => void refreshAll()} disabled={refreshing || storageQuery.isLoading}>
          <RefreshCw className={refreshing ? "size-4 animate-spin" : "size-4"} aria-hidden="true" />
          {copy.refresh}
        </Button>
      </div>

      {feedback && (
        <Alert variant={feedback.kind === "error" ? "destructive" : "default"} role="status">
          <AlertTitle>{feedback.kind === "error" ? copy.errTitle : copy.doneTitle}</AlertTitle>
          <AlertDescription>{feedback.message}</AlertDescription>
        </Alert>
      )}

      {storageQuery.isError && !usage && (
        <Alert variant="destructive" role="alert">
          <AlertTriangle className="size-4" aria-hidden="true" />
          <AlertDescription>{copy.loadError}</AlertDescription>
        </Alert>
      )}

      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <div>
              <CardDescription>{copy.totalLabel}</CardDescription>
              {storageQuery.isLoading && !usage ? (
                <Skeleton className="mt-1 h-8 w-36" />
              ) : (
                <CardTitle className="mt-0.5 font-mono text-3xl tabular-nums">
                  {usage ? formatStorageBytes(usage.project_bytes) : "--"}
                </CardTitle>
              )}
            </div>
            {usage && (
              <div className="text-right text-xs text-muted-foreground">
                <p>
                  {copy.diskShare(
                    usage.disk.project_share_percent,
                    formatStorageBytes(usage.disk.free_bytes),
                    formatStorageBytes(usage.disk.total_bytes),
                  )}
                </p>
                <p className="mt-0.5">
                  {copy.files(usage.project_file_count)} · {copy.updated}：{formatDateTime(usage.collected_at, locale)}
                  {usage.cached ? ` (${copy.cached})` : ""}
                </p>
              </div>
            )}
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="h-2.5 w-full overflow-hidden rounded-full bg-muted" aria-hidden="true">
            <div
              className="h-full rounded-full bg-blue-600 transition-[width]"
              style={{ width: `${shareWidth > 0 ? Math.max(shareWidth, 1) : 0}%` }}
            />
          </div>
          {usage?.truncated && (
            <p className="text-xs text-amber-700 dark:text-amber-400">{copy.truncated}</p>
          )}
          {usage && !usage.manager_included && (
            <p className="text-xs text-amber-700 dark:text-amber-400">{copy.managerMissing}</p>
          )}
          {categories.length > 0 && (
            <div className="pt-2">
              <p className="mb-2 text-xs font-medium text-muted-foreground">{copy.categoriesTitle}</p>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
                {categories.map((cat) => (
                  <div key={cat.category} className="rounded-lg border bg-card p-3">
                    <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                      <span className="inline-flex items-center gap-1.5">
                        <span className={`size-2 rounded-full ${SUMMARY_COLORS[cat.category]}`} aria-hidden="true" />
                        {isEn ? SUMMARY_LABELS[cat.category].en : SUMMARY_LABELS[cat.category].zh}
                      </span>
                      <span className="tabular-nums">{cat.share_percent.toFixed(1)}%</span>
                    </div>
                    <p className="mt-1.5 font-mono text-base font-semibold tabular-nums text-foreground">
                      {formatStorageBytes(cat.bytes)}
                    </p>
                    <p className="text-[11px] text-muted-foreground">{copy.files(cat.file_count)}</p>
                  </div>
                ))}
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-lg">
            <Trash2 className="size-4 text-muted-foreground" aria-hidden="true" />
            {copy.cleanupTitle}
          </CardTitle>
          <CardDescription>{copy.cleanupDesc}</CardDescription>
        </CardHeader>
        <CardContent className="divide-y">
          <div className="flex flex-wrap items-center justify-between gap-4 py-3 first:pt-0">
            <div className="min-w-0 flex-1 space-y-0.5">
              <div className="flex flex-wrap items-center gap-2">
                <ScrollText className="size-4 text-amber-600 dark:text-amber-400" aria-hidden="true" />
                <span className="font-medium text-foreground">{copy.fullLogsTitle}</span>
                {fullLogStorageQuery.data && (
                  <Badge variant="secondary" className="font-mono tabular-nums">
                    {formatStorageBytes(fullLogStorageQuery.data.allocated_bytes)} ·{" "}
                    {copy.rows(fullLogStorageQuery.data.row_count)}
                  </Badge>
                )}
              </div>
              <p className="text-xs text-muted-foreground">{copy.fullLogsDesc}</p>
            </div>
            <div className="flex items-center gap-2">
              <Select value={fullLogDays} onValueChange={(value) => value && setFullLogDays(value as RetentionChoice)}>
                <SelectTrigger className="w-36" aria-label={copy.fullLogsTitle}>
                  <SelectValue>{formatRetentionLabel(fullLogDays, isEn)}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {RETENTION_CHOICES.map((option) => (
                    <SelectItem key={option} value={option}>
                      {formatRetentionLabel(option, isEn)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busyAction !== null}
                onClick={() => setPendingAction({ kind: "full_logs", days: fullLogDays })}
              >
                <Trash2 className="size-3.5" aria-hidden="true" />
                {copy.clean}
              </Button>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 py-3">
            <div className="min-w-0 flex-1 space-y-0.5">
              <div className="flex flex-wrap items-center gap-2">
                <Database className="size-4 text-indigo-600 dark:text-indigo-400" aria-hidden="true" />
                <span className="font-medium text-foreground">{copy.opLogsTitle}</span>
                {operationLogStorageQuery.data && (
                  <Badge variant="secondary" className="font-mono tabular-nums">
                    {formatStorageBytes(operationLogStorageQuery.data.allocated_bytes)} ·{" "}
                    {copy.rows(operationLogStorageQuery.data.row_count)}
                  </Badge>
                )}
              </div>
              <p className="text-xs text-muted-foreground">{copy.opLogsDesc}</p>
            </div>
            <div className="flex items-center gap-2">
              <Select
                value={operationLogDays}
                onValueChange={(value) => value && setOperationLogDays(value as RetentionChoice)}
              >
                <SelectTrigger className="w-36" aria-label={copy.opLogsTitle}>
                  <SelectValue>{formatRetentionLabel(operationLogDays, isEn)}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {RETENTION_CHOICES.map((option) => (
                    <SelectItem key={option} value={option}>
                      {formatRetentionLabel(option, isEn)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busyAction !== null}
                onClick={() => setPendingAction({ kind: "operation_logs", days: operationLogDays })}
              >
                <Trash2 className="size-3.5" aria-hidden="true" />
                {copy.clean}
              </Button>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 py-3">
            <div className="min-w-0 flex-1 space-y-0.5">
              <div className="flex flex-wrap items-center gap-2">
                <ScrollText className="size-4 text-slate-600 dark:text-slate-400" aria-hidden="true" />
                <span className="font-medium text-foreground">{copy.managerLogsTitle}</span>
              </div>
              <p className="text-xs text-muted-foreground">{copy.managerLogsDesc}</p>
            </div>
            <div className="flex items-center gap-2">
              <Select
                value={managerLogDays}
                onValueChange={(value) => value && setManagerLogDays(value as ManagerLogRetentionChoice)}
              >
                <SelectTrigger className="w-36" aria-label={copy.managerLogsTitle}>
                  <SelectValue>{formatRetentionLabel(managerLogDays, isEn)}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {MANAGER_RETENTION_CHOICES.map((option) => (
                    <SelectItem key={option} value={option}>
                      {formatRetentionLabel(option, isEn)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busyAction !== null}
                onClick={() => setPendingAction({ kind: "manager_logs", days: managerLogDays })}
              >
                <Trash2 className="size-3.5" aria-hidden="true" />
                {copy.clean}
              </Button>
            </div>
          </div>

          {oauthTemp && (
            <div className="flex flex-wrap items-center justify-between gap-4 py-3">
              <div className="min-w-0 flex-1 space-y-0.5">
                <div className="flex flex-wrap items-center gap-2">
                  <FolderOpen className="size-4 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
                  <span className="font-medium text-foreground">{copy.oauthTempTitle}</span>
                  <Badge variant="secondary" className="font-mono tabular-nums">
                    {formatStorageBytes(oauthTemp.bytes)} · {copy.dirs(oauthTemp.item_count)}
                  </Badge>
                </div>
                <p className="text-xs text-muted-foreground">{copy.oauthTempDesc(oauthTemp.min_age_hours)}</p>
              </div>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busyAction !== null || oauthTemp.item_count === 0}
                onClick={() => setPendingAction({ kind: "oauth_browser_temp" })}
              >
                <Trash2 className="size-3.5" aria-hidden="true" />
                {oauthTemp.item_count === 0 ? copy.nothingToClean : copy.clean}
              </Button>
            </div>
          )}

          {rollouts && (
            <div className="flex flex-wrap items-center justify-between gap-4 py-3 last:pb-0">
              <div className="min-w-0 flex-1 space-y-0.5">
                <div className="flex flex-wrap items-center gap-2">
                  <FolderOpen className="size-4 text-blue-600 dark:text-blue-400" aria-hidden="true" />
                  <span className="font-medium text-foreground">{copy.rolloutsTitle}</span>
                  <Badge variant="secondary" className="font-mono tabular-nums">
                    {formatStorageBytes(rollouts.bytes)} · {copy.dirs(rollouts.item_count)}
                  </Badge>
                </div>
                <p className="text-xs text-muted-foreground">{copy.rolloutsDesc(rollouts.min_age_hours)}</p>
              </div>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busyAction !== null || rollouts.item_count === 0}
                onClick={() => setPendingAction({ kind: "runtime_rollouts" })}
              >
                <Trash2 className="size-3.5" aria-hidden="true" />
                {rollouts.item_count === 0 ? copy.nothingToClean : copy.clean}
              </Button>
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle className="flex items-center gap-2 text-lg">
              <Layers3 className="size-4 text-blue-600 dark:text-blue-400" aria-hidden="true" />
              {copy.cardsTitle}
            </CardTitle>
            <CardDescription>{copy.cardsDesc}</CardDescription>
          </div>
          <Link
            href={pageHref("account-pool")}
            className="text-xs font-medium text-blue-600 underline underline-offset-2 hover:text-blue-700 dark:text-blue-400"
          >
            {copy.manageCards}
          </Link>
        </CardHeader>
        <CardContent>
          {cards.length === 0 ? (
            <p className="text-sm text-muted-foreground">{copy.noCards}</p>
          ) : (
            <div className="scroll-fade-e max-h-[55dvh] overflow-auto">
              <table className="w-full text-left text-sm">
                <thead className="sticky top-0 z-chrome border-b bg-card/95 text-xs text-muted-foreground backdrop-blur-xs">
                  <tr>
                    <th className="py-2 pr-4 font-medium">{copy.colCard}</th>
                    <th className="py-2 pr-4 font-medium">{copy.colProvider}</th>
                    <th className="py-2 pr-4 font-medium">{copy.colStatus}</th>
                    <th className="py-2 pr-4 text-right font-medium">{copy.colSize}</th>
                    <th className="py-2 pr-4 text-right font-medium">{copy.colFiles}</th>
                    <th className="py-2 text-right font-medium">{copy.colShare}</th>
                  </tr>
                </thead>
                <tbody className="divide-y">
                  {cards.map((card) => (
                    <tr key={card.card_id}>
                      <td className="py-2.5 pr-4 font-medium text-foreground">{card.name}</td>
                      <td className="py-2.5 pr-4 font-mono text-xs text-muted-foreground">{card.provider}</td>
                      <td className="py-2.5 pr-4">
                        <Badge variant="outline" className="font-mono text-xs">
                          {card.status}
                        </Badge>
                      </td>
                      <td className="py-2.5 pr-4 text-right font-mono tabular-nums text-foreground">
                        {formatStorageBytes(card.bytes)}
                      </td>
                      <td className="py-2.5 pr-4 text-right font-mono tabular-nums text-muted-foreground">
                        {formatNumber(card.file_count, locale)}
                      </td>
                      <td className="py-2.5 text-right font-mono tabular-nums text-muted-foreground">
                        {card.share_percent.toFixed(1)}%
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-lg">{copy.itemsTitle}</CardTitle>
          <CardDescription>{copy.itemsDesc}</CardDescription>
        </CardHeader>
        <CardContent>
          {!usage || usage.items.length === 0 ? (
            <p className="text-sm text-muted-foreground">{copy.emptyItems}</p>
          ) : (
            <div className="scroll-fade-e max-h-[55dvh] overflow-auto">
              <table className="w-full text-left text-sm">
                <thead className="sticky top-0 z-chrome border-b bg-card/95 text-xs text-muted-foreground backdrop-blur-xs">
                  <tr>
                    <th className="py-2 pr-4 font-medium">{copy.colItem}</th>
                    <th className="py-2 pr-4 font-medium">{copy.colCategory}</th>
                    <th className="py-2 pr-4 text-right font-medium">{copy.colSize}</th>
                    <th className="py-2 pr-4 text-right font-medium">{copy.colFiles}</th>
                    <th className="py-2 text-right font-medium">{copy.colShare}</th>
                  </tr>
                </thead>
                <tbody className="divide-y">
                  {usage.items.map((item) => (
                    <tr key={item.key}>
                      <td className="py-2.5 pr-4 font-mono text-xs text-foreground">
                        <span className="inline-flex items-center gap-1.5">
                          <span>{item.label}</span>
                          <CopyButton value={item.label} label={isEn ? `Copy ${item.label}` : `复制 ${item.label}`} />
                        </span>
                      </td>
                      <td className="py-2.5 pr-4">
                        <Badge variant="secondary">{itemCategoryLabel(item.category, isEn)}</Badge>
                      </td>
                      <td className="py-2.5 pr-4 text-right font-mono tabular-nums text-foreground">
                        {formatStorageBytes(item.bytes)}
                      </td>
                      <td className="py-2.5 pr-4 text-right font-mono tabular-nums text-muted-foreground">
                        {formatNumber(item.file_count, locale)}
                      </td>
                      <td className="py-2.5 text-right font-mono tabular-nums text-muted-foreground">
                        {item.share_percent.toFixed(1)}%
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>

      <AlertDialog open={pendingAction !== null} onOpenChange={(open) => !open && setPendingAction(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{copy.confirmTitle}</AlertDialogTitle>
            <AlertDialogDescription>{pendingAction ? confirmMessage(pendingAction) : ""}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{copy.confirmCancel}</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={() => void executeCleanup()}>
              {copy.confirmRun}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
};
