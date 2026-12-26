/** 本文件提供侧边栏「存储空间」设置页，展示项目、日志、卡片与数据库占用并提供受控清理操作。 */
"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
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
import { DataTable, DataTableSortHeader } from "@/components/shared/DataTable";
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
import { toast } from "@/lib/toast";
import { listReleases, type ReleaseView } from "../../api/AccountPoolReleasesApi";
import {
  cleanupAccountPoolStorage,
  clearAccountPoolManagerLogs,
  getAccountPoolStorageUsage,
  type AccountPoolCleanupTarget,
  type AccountPoolStorageCardItem,
  type AccountPoolStorageSummaryCategory,
  type AccountPoolStorageUsage,
  type AccountPoolStorageUsageItem,
} from "../../api/AccountPoolStorageApi";
import { accountPoolQueryKeys } from "../../hooks/accountPoolQueryKeys";
import { formatDateTime } from "../../utils/AccountPoolFormatters";
import { canManageAccountPool } from "../../utils/AccountPoolPermissions";
import { formatStorageBytes } from "../dashboard/AccountPoolStorageCard";
import { releaseBackupBytes, StorageReleaseCleanupCard } from "./StorageReleaseCleanupCard";
import { StorageRolloutItemsPanel } from "./StorageRolloutItemsPanel";

type RetentionChoice = "all" | "7" | "14" | "30" | "45";
type ManagerLogRetentionChoice = "7" | "14" | "30" | "45";
type PendingAction =
  | { kind: "full_logs"; days: RetentionChoice }
  | { kind: "operation_logs"; days: RetentionChoice }
  | { kind: "manager_logs"; days: ManagerLogRetentionChoice }
  | { kind: AccountPoolCleanupTarget; entryNames?: string[] };

export interface AccountPoolStorageSettingsProps {
  accessToken: string | null;
  userRole: string | null;
  isViewOnly?: boolean;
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

const SUMMARY_KEYS: ReadonlySet<string> = new Set<AccountPoolStorageSummaryCategory>([
  "logs",
  "cards",
  "database",
  "data",
  "app",
]);

const formatNumber = (value: number, locale: string): string => new Intl.NumberFormat(locale).format(value);

export const AccountPoolStorageSettings = ({
  accessToken,
  userRole,
  isViewOnly = false,
}: AccountPoolStorageSettingsProps) => {
  const { t, i18n } = useTranslation();
  const locale = i18n.language || "zh-CN";
  const categoryLabel = (category: string): string =>
    SUMMARY_KEYS.has(category) ? t(`storageSettings.category.${category}`) : category;
  const retentionLabel = (value: RetentionChoice | ManagerLogRetentionChoice): string =>
    value === "all" ? t("storageSettings.retentionAll") : t("storageSettings.retentionDays", { days: value });
  const queryClient = useQueryClient();
  const authorized = Boolean(accessToken && userRole && canManageAccountPool(userRole, isViewOnly));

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

  const releasesQuery = useQuery<ReleaseView>({
    queryKey: accountPoolQueryKeys.releases(accessToken),
    queryFn: () => listReleases(accessToken!),
    enabled: authorized,
    retry: false,
    staleTime: 30_000,
  });

  const refreshReleases = async () => {
    await queryClient.invalidateQueries({ queryKey: accountPoolQueryKeys.releases(accessToken) });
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
        refreshReleases(),
      ]);
    } catch (error) {
      const message = error instanceof Error ? error.message : t("storageSettings.loadError");
      setFeedback({ kind: "error", message });
      toast.error(message);
    } finally {
      setRefreshing(false);
    }
  };

  const confirmMessage = (action: PendingAction): string => {
    if (action.kind === "full_logs") {
      return t("storageSettings.confirmFullLogs", { range: retentionLabel(action.days) });
    }
    if (action.kind === "operation_logs") {
      return t("storageSettings.confirmOperationLogs", { range: retentionLabel(action.days) });
    }
    if (action.kind === "manager_logs") {
      return t("storageSettings.confirmManagerLogs", { range: retentionLabel(action.days) });
    }
    if (action.kind === "oauth_browser_temp") {
      return t("storageSettings.confirmOauthTemp");
    }
    if (action.entryNames && action.entryNames.length > 0) {
      return t("storageSettings.confirmSelectedRollouts", { count: action.entryNames.length });
    }
    return t("storageSettings.confirmRollouts");
  };

  const executeCleanup = async () => {
    if (!pendingAction || !accessToken) return;
    const action = pendingAction;
    setPendingAction(null);
    setBusyAction(action.kind);
    setFeedback(null);
    try {
      let message = "";
      if (action.kind === "full_logs") {
        const result = await clearFullLogs(accessToken, action.days === "all" ? null : Number(action.days));
        message = t("storageSettings.cleanedRows", {
          name: t("storageSettings.fullLogsTitle"),
          deleted: formatNumber(result.deleted, locale),
        });
      } else if (action.kind === "operation_logs") {
        const days = action.days === "all" ? undefined : (Number(action.days) as 7 | 14 | 30 | 45);
        const result = await clearOperationLogs(accessToken, days);
        message = t("storageSettings.cleanedRows", {
          name: t("storageSettings.opLogsTitle"),
          deleted: formatNumber(result.deleted, locale),
        });
      } else if (action.kind === "manager_logs") {
        const result = await clearAccountPoolManagerLogs(accessToken, Number(action.days) as 7 | 14 | 30 | 45);
        message = t("storageSettings.cleanedRows", {
          name: t("storageSettings.managerLogsTitle"),
          deleted: formatNumber(result.deleted, locale),
        });
      } else {
        const result =
          action.kind === "runtime_rollouts" && action.entryNames?.length
            ? await cleanupAccountPoolStorage(accessToken, action.kind, action.entryNames)
            : await cleanupAccountPoolStorage(accessToken, action.kind);
        const name = t(
          action.kind === "oauth_browser_temp" ? "storageSettings.oauthTempTitle" : "storageSettings.rolloutsTitle",
        );
        message = t("storageSettings.cleanedDirs", {
          name,
          count: formatNumber(result.removed_count, locale),
          freed: formatStorageBytes(result.freed_bytes),
        });
      }
      setFeedback({ kind: "success", message });
      toast.success(message);
      await refreshAll();
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      const message = t("storageSettings.actionFailed", { message: msg });
      setFeedback({ kind: "error", message });
      toast.error(message);
    } finally {
      setBusyAction(null);
    }
  };

  const usage = storageQuery.data ?? null;
  const shareWidth = usage ? Math.max(0, Math.min(100, usage.disk.project_share_percent)) : 0;
  const categories = usage?.categories ?? [];
  const cards = useMemo(() => [...(usage?.cards ?? [])], [usage?.cards]);
  const storageItems = useMemo(() => [...(usage?.items ?? [])], [usage?.items]);
  const cardColumns = useMemo<ColumnDef<AccountPoolStorageCardItem>[]>(
    () => [
      {
        accessorKey: "name",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colCard")} />,
        cell: ({ row }) => <span className="font-medium text-foreground">{row.original.name}</span>,
      },
      {
        accessorKey: "provider",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colProvider")} />,
        cell: ({ row }) => (
          <span className="text-xs text-muted-foreground">
            {t(`accountPool.supplier.${row.original.provider}`, { defaultValue: row.original.provider })}
          </span>
        ),
      },
      {
        accessorKey: "status",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colStatus")} />,
        cell: ({ row }) => (
          <Badge variant="outline" className="text-xs">
            {t(`accountPool.status.${row.original.status}`, { defaultValue: row.original.status })}
          </Badge>
        ),
      },
      {
        accessorKey: "bytes",
        meta: { numeric: true },
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colSize")} />,
        cell: ({ row }) => (
          <span className="font-mono tabular-nums text-foreground">{formatStorageBytes(row.original.bytes)}</span>
        ),
      },
      {
        accessorKey: "file_count",
        meta: { numeric: true },
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colFiles")} />,
        cell: ({ row }) => (
          <span className="font-mono tabular-nums text-muted-foreground">
            {formatNumber(row.original.file_count, locale)}
          </span>
        ),
      },
      {
        accessorKey: "share_percent",
        meta: { numeric: true },
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colShare")} />,
        cell: ({ row }) => (
          <span className="font-mono tabular-nums text-muted-foreground">
            {row.original.share_percent.toFixed(1)}%
          </span>
        ),
      },
    ],
    [locale, t],
  );
  const itemColumns = useMemo<ColumnDef<AccountPoolStorageUsageItem>[]>(
    () => [
      {
        accessorKey: "label",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colItem")} />,
        cell: ({ row }) => (
          <span className="inline-flex items-center gap-1.5 font-mono text-xs text-foreground">
            <span>{row.original.label}</span>
            <CopyButton value={row.original.label} label={t("storageSettings.copyItem", { label: row.original.label })} />
          </span>
        ),
      },
      {
        accessorKey: "category",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colCategory")} />,
        cell: ({ row }) => (
          <Badge variant="secondary">
            {SUMMARY_KEYS.has(row.original.category)
              ? t(`storageSettings.category.${row.original.category}`)
              : row.original.category}
          </Badge>
        ),
      },
      {
        accessorKey: "bytes",
        meta: { numeric: true },
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colSize")} />,
        cell: ({ row }) => (
          <span className="font-mono tabular-nums text-foreground">{formatStorageBytes(row.original.bytes)}</span>
        ),
      },
      {
        accessorKey: "file_count",
        meta: { numeric: true },
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colFiles")} />,
        cell: ({ row }) => (
          <span className="font-mono tabular-nums text-muted-foreground">
            {formatNumber(row.original.file_count, locale)}
          </span>
        ),
      },
      {
        accessorKey: "share_percent",
        meta: { numeric: true },
        header: ({ column }) => <DataTableSortHeader column={column} title={t("storageSettings.colShare")} />,
        cell: ({ row }) => (
          <span className="font-mono tabular-nums text-muted-foreground">
            {row.original.share_percent.toFixed(1)}%
          </span>
        ),
      },
    ],
    [locale, t],
  );

  if (!authorized) {
    return (
      <div className="mx-auto max-w-5xl p-6">
        <Alert>
          <AlertTriangle className="size-4" aria-hidden="true" />
          <AlertTitle>{t("storageSettings.title")}</AlertTitle>
          <AlertDescription>{t("storageSettings.adminOnly")}</AlertDescription>
        </Alert>
      </div>
    );
  }

  const cleanableMap = new Map((usage?.cleanable ?? []).map((item) => [item.key, item]));
  const oauthTemp = cleanableMap.get("oauth_browser_temp");
  const rollouts = cleanableMap.get("runtime_rollouts");
  const rolloutItems = usage?.rollout_items ?? [];
  const backedVersions = (releasesQuery.data?.versions ?? []).filter((item) => item.backup !== null && item.backup !== undefined);
  const releaseBackupTotal = backedVersions.reduce((sum, item) => sum + releaseBackupBytes(item), 0);

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6" data-testid="storage-settings-page">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <h1 className="flex items-center gap-2 text-2xl font-semibold tracking-tight text-foreground">
            <HardDrive className="size-6 text-blue-600 dark:text-blue-400" aria-hidden="true" />
            {t("storageSettings.title")}
          </h1>
          <p className="text-sm text-muted-foreground">{t("storageSettings.subtitle")}</p>
        </div>
        <Button type="button" variant="outline" onClick={() => void refreshAll()} disabled={refreshing || storageQuery.isLoading}>
          <RefreshCw className={refreshing ? "size-4 animate-spin" : "size-4"} aria-hidden="true" />
          {t("storageSettings.refresh")}
        </Button>
      </div>

      {feedback && (
        <Alert variant={feedback.kind === "error" ? "destructive" : "default"} role="status">
          <AlertTitle>{t(feedback.kind === "error" ? "storageSettings.errTitle" : "storageSettings.doneTitle")}</AlertTitle>
          <AlertDescription>{feedback.message}</AlertDescription>
        </Alert>
      )}

      {storageQuery.isError && !usage && (
        <Alert variant="destructive" role="alert">
          <AlertTriangle className="size-4" aria-hidden="true" />
          <AlertDescription>{t("storageSettings.loadError")}</AlertDescription>
        </Alert>
      )}

      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <div>
              <CardDescription>{t("storageSettings.totalLabel")}</CardDescription>
              {storageQuery.isLoading && !usage ? (
                <Skeleton className="mt-1 h-8 w-36" />
              ) : (
                <CardTitle className="mt-0.5 font-mono text-3xl tabular-nums">
                  {usage ? formatStorageBytes(usage.project_bytes) : "--"}
                </CardTitle>
              )}
              {backedVersions.length > 0 && (
                <p className="mt-1 text-xs text-muted-foreground">
                  {t("storageSettings.releaseBackupSummary", {
                    size: formatStorageBytes(releaseBackupTotal),
                    count: formatNumber(backedVersions.length, locale),
                  })}
                </p>
              )}
            </div>
            {usage && (
              <div className="text-right text-xs text-muted-foreground">
                <p>
                  {t("storageSettings.diskShare", {
                    share: usage.disk.project_share_percent.toFixed(2),
                    free: formatStorageBytes(usage.disk.free_bytes),
                    total: formatStorageBytes(usage.disk.total_bytes),
                  })}
                </p>
                <p className="mt-0.5">
                  {t("storageSettings.files", { count: formatNumber(usage.project_file_count, locale) })} ·{" "}
                  {t("storageSettings.updated")}
                  {locale.startsWith("zh") ? "：" : ": "}
                  {formatDateTime(usage.collected_at, locale)}
                  {usage.cached ? ` (${t("storageSettings.cached")})` : ""}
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
            <p className="text-xs text-amber-700 dark:text-amber-400">{t("storageSettings.truncated")}</p>
          )}
          {usage && !usage.manager_included && (
            <p className="text-xs text-amber-700 dark:text-amber-400">{t("storageSettings.managerMissing")}</p>
          )}
          {categories.length > 0 && (
            <div className="pt-2">
              <p className="mb-2 text-xs font-medium text-muted-foreground">{t("storageSettings.categoriesTitle")}</p>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
                {categories.map((cat) => (
                  <div key={cat.category} className="rounded-lg border bg-card p-3">
                    <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                      <span className="inline-flex items-center gap-1.5">
                        <span className={`size-2 rounded-full ${SUMMARY_COLORS[cat.category]}`} aria-hidden="true" />
                        {categoryLabel(cat.category)}
                      </span>
                      <span className="tabular-nums">{cat.share_percent.toFixed(1)}%</span>
                    </div>
                    <p className="mt-1.5 font-mono text-base font-semibold tabular-nums text-foreground">
                      {formatStorageBytes(cat.bytes)}
                    </p>
                    <p className="text-[11px] text-muted-foreground">
                      {t("storageSettings.files", { count: formatNumber(cat.file_count, locale) })}
                    </p>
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
            {t("storageSettings.cleanupTitle")}
          </CardTitle>
          <CardDescription>{t("storageSettings.cleanupDesc")}</CardDescription>
        </CardHeader>
        <CardContent className="divide-y">
          <div className="flex flex-wrap items-center justify-between gap-4 py-3 first:pt-0">
            <div className="min-w-0 flex-1 space-y-0.5">
              <div className="flex flex-wrap items-center gap-2">
                <ScrollText className="size-4 text-amber-600 dark:text-amber-400" aria-hidden="true" />
                <span className="font-medium text-foreground">{t("storageSettings.fullLogsTitle")}</span>
                {fullLogStorageQuery.data && (
                  <Badge variant="secondary" className="font-mono tabular-nums">
                    {formatStorageBytes(fullLogStorageQuery.data.allocated_bytes)} ·{" "}
                    {t("storageSettings.rows", { count: formatNumber(fullLogStorageQuery.data.row_count, locale) })}
                  </Badge>
                )}
              </div>
              <p className="text-xs text-muted-foreground">{t("storageSettings.fullLogsDesc")}</p>
            </div>
            <div className="flex items-center gap-2">
              <Select value={fullLogDays} onValueChange={(value) => value && setFullLogDays(value as RetentionChoice)}>
                <SelectTrigger className="w-36" aria-label={t("storageSettings.fullLogsTitle")}>
                  <SelectValue>{retentionLabel(fullLogDays)}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {RETENTION_CHOICES.map((option) => (
                    <SelectItem key={option} value={option}>
                      {retentionLabel(option)}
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
                {t("storageSettings.clean")}
              </Button>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 py-3">
            <div className="min-w-0 flex-1 space-y-0.5">
              <div className="flex flex-wrap items-center gap-2">
                <Database className="size-4 text-indigo-600 dark:text-indigo-400" aria-hidden="true" />
                <span className="font-medium text-foreground">{t("storageSettings.opLogsTitle")}</span>
                {operationLogStorageQuery.data && (
                  <Badge variant="secondary" className="font-mono tabular-nums">
                    {formatStorageBytes(operationLogStorageQuery.data.allocated_bytes)} ·{" "}
                    {t("storageSettings.rows", { count: formatNumber(operationLogStorageQuery.data.row_count, locale) })}
                  </Badge>
                )}
              </div>
              <p className="text-xs text-muted-foreground">{t("storageSettings.opLogsDesc")}</p>
            </div>
            <div className="flex items-center gap-2">
              <Select
                value={operationLogDays}
                onValueChange={(value) => value && setOperationLogDays(value as RetentionChoice)}
              >
                <SelectTrigger className="w-36" aria-label={t("storageSettings.opLogsTitle")}>
                  <SelectValue>{retentionLabel(operationLogDays)}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {RETENTION_CHOICES.map((option) => (
                    <SelectItem key={option} value={option}>
                      {retentionLabel(option)}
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
                {t("storageSettings.clean")}
              </Button>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 py-3">
            <div className="min-w-0 flex-1 space-y-0.5">
              <div className="flex flex-wrap items-center gap-2">
                <ScrollText className="size-4 text-slate-600 dark:text-slate-400" aria-hidden="true" />
                <span className="font-medium text-foreground">{t("storageSettings.managerLogsTitle")}</span>
              </div>
              <p className="text-xs text-muted-foreground">{t("storageSettings.managerLogsDesc")}</p>
            </div>
            <div className="flex items-center gap-2">
              <Select
                value={managerLogDays}
                onValueChange={(value) => value && setManagerLogDays(value as ManagerLogRetentionChoice)}
              >
                <SelectTrigger className="w-36" aria-label={t("storageSettings.managerLogsTitle")}>
                  <SelectValue>{retentionLabel(managerLogDays)}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {MANAGER_RETENTION_CHOICES.map((option) => (
                    <SelectItem key={option} value={option}>
                      {retentionLabel(option)}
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
                {t("storageSettings.clean")}
              </Button>
            </div>
          </div>

          {oauthTemp && (
            <div className="flex flex-wrap items-center justify-between gap-4 py-3">
              <div className="min-w-0 flex-1 space-y-0.5">
                <div className="flex flex-wrap items-center gap-2">
                  <FolderOpen className="size-4 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
                  <span className="font-medium text-foreground">{t("storageSettings.oauthTempTitle")}</span>
                  <Badge variant="secondary" className="font-mono tabular-nums">
                    {formatStorageBytes(oauthTemp.bytes)} ·{" "}
                    {t("storageSettings.dirs", { count: formatNumber(oauthTemp.item_count, locale) })}
                  </Badge>
                </div>
                <p className="text-xs text-muted-foreground">
                  {t("storageSettings.oauthTempDesc", { hours: oauthTemp.min_age_hours })}
                </p>
              </div>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busyAction !== null || oauthTemp.item_count === 0}
                onClick={() => setPendingAction({ kind: "oauth_browser_temp" })}
              >
                <Trash2 className="size-3.5" aria-hidden="true" />
                {t(oauthTemp.item_count === 0 ? "storageSettings.nothingToClean" : "storageSettings.clean")}
              </Button>
            </div>
          )}

          {rollouts && (
            <div className="py-3 last:pb-0">
              <div className="flex flex-wrap items-center justify-between gap-4">
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <FolderOpen className="size-4 text-blue-600 dark:text-blue-400" aria-hidden="true" />
                    <span className="font-medium text-foreground">{t("storageSettings.rolloutsTitle")}</span>
                    <Badge variant="secondary" className="font-mono tabular-nums">
                      {formatStorageBytes(rollouts.bytes)} · {t("storageSettings.dirs", { count: formatNumber(rollouts.item_count, locale) })}
                    </Badge>
                  </div>
                  <p className="text-xs text-muted-foreground">{t("storageSettings.rolloutsDesc", { hours: rollouts.min_age_hours })}</p>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={busyAction !== null || rollouts.item_count === 0}
                  onClick={() => setPendingAction({ kind: "runtime_rollouts" })}
                >
                  <Trash2 className="size-3.5" aria-hidden="true" />
                  {t(rollouts.item_count === 0 ? "storageSettings.nothingToClean" : "storageSettings.clean")}
                </Button>
              </div>
              <StorageRolloutItemsPanel
                items={rolloutItems}
                disabled={busyAction !== null}
                locale={locale}
                onDeleteSelected={(entryNames) => setPendingAction({ kind: "runtime_rollouts", entryNames })}
              />
            </div>
          )}
        </CardContent>
      </Card>

      {accessToken && (
        <StorageReleaseCleanupCard
          accessToken={accessToken}
          locale={locale}
          releasesView={releasesQuery.data}
          releasesLoading={releasesQuery.isLoading}
          releasesError={releasesQuery.error}
          onReleasesChanged={refreshAll}
          onFeedback={setFeedback}
        />
      )}

      <Card>
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle className="flex items-center gap-2 text-lg">
              <Layers3 className="size-4 text-blue-600 dark:text-blue-400" aria-hidden="true" />
              {t("storageSettings.cardsTitle")}
            </CardTitle>
            <CardDescription>{t("storageSettings.cardsDesc")}</CardDescription>
          </div>
          <Link
            href={pageHref("account-pool")}
            className="text-xs font-medium text-blue-600 underline underline-offset-2 hover:text-blue-700 dark:text-blue-400"
          >
            {t("storageSettings.manageCards")}
          </Link>
        </CardHeader>
        <CardContent>
          <DataTable
            data={cards}
            columns={cardColumns}
            getRowId={(row) => row.card_id}
            size="compact"
            sortingMode="client"
            defaultSorting={[{ id: "bytes", desc: true }]}
            paginationMode="none"
            maxBodyHeight="55dvh"
            noDataMessage={t("storageSettings.noCards")}
          />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-lg">{t("storageSettings.itemsTitle")}</CardTitle>
          <CardDescription>{t("storageSettings.itemsDesc")}</CardDescription>
        </CardHeader>
        <CardContent>
          <DataTable
            data={storageItems}
            columns={itemColumns}
            getRowId={(row) => row.key}
            size="compact"
            sortingMode="client"
            defaultSorting={[{ id: "bytes", desc: true }]}
            paginationMode="none"
            maxBodyHeight="55dvh"
            noDataMessage={t("storageSettings.emptyItems")}
          />
        </CardContent>
      </Card>

      <AlertDialog open={pendingAction !== null} onOpenChange={(open) => !open && setPendingAction(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("storageSettings.confirmTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{pendingAction ? confirmMessage(pendingAction) : ""}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("storageSettings.confirmCancel")}</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={() => void executeCleanup()}>
              {t("storageSettings.confirmRun")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
};
