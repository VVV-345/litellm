/** 本文件展示当前项目锁定的上游版本、补丁哈希与每日自动检查（24h 缓存）的最新正式版对比。 */
"use client";

import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import { AlertTriangle, CheckCircle2, Clock, ExternalLink, GitBranch, RefreshCw } from "lucide-react";
import { useTranslation } from "react-i18next";

import CopyButton from "@/components/shared/CopyButton";
import { DataTable, DataTableSortHeader } from "@/components/shared/DataTable";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { formatDateTime } from "@/features/account-pool/utils/AccountPoolFormatters";
import { toast } from "@/lib/toast";
import {
  getTrackedProjects,
  type TrackedComparisonStatus,
  type TrackedComponentItem,
  type TrackedProjectItem,
  type TrackedProjectsResponse,
} from "../api/TrackedProjectsApi";

export interface TrackedProjectsPageProps {
  accessToken: string | null;
}

const STATUS_BADGE_VARIANT: Record<TrackedComparisonStatus, "default" | "secondary" | "outline"> = {
  up_to_date: "secondary",
  update_available: "default",
  behind: "default",
  reference_only: "outline",
  unknown: "outline",
};

const shortHash = (value: string): string => (value.length > 14 ? `${value.slice(0, 12)}…` : value);

const safeHttpUrl = (raw: string | null | undefined): string | null => {
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? raw : null;
  } catch {
    return null;
  }
};

export const TrackedProjectsView = ({ accessToken }: TrackedProjectsPageProps) => {
  const { t, i18n } = useTranslation();
  const locale = i18n.language || "zh-CN";
  const queryClient = useQueryClient();
  const [refreshing, setRefreshing] = useState(false);

  const queryKey = useMemo(() => ["tracked-projects", accessToken] as const, [accessToken]);
  const queryOptions = {
    queryKey,
    queryFn: ({ signal }: { signal?: AbortSignal }) => getTrackedProjects(accessToken!, { signal }),
    enabled: Boolean(accessToken),
    retry: false,
    staleTime: 10 * 60_000,
  };
  const trackedQuery = useQuery<TrackedProjectsResponse>(queryOptions);

  const handleRefresh = async () => {
    if (!accessToken || refreshing) return;
    setRefreshing(true);
    try {
      const fresh = await getTrackedProjects(accessToken, { refresh: true });
      queryClient.setQueryData(queryKey, fresh);
      if (fresh.refresh_throttled) {
        toast.info(t("trackedProjects.throttled"));
      } else {
        toast.success(t("trackedProjects.refreshed"));
      }
    } catch (error) {
      const msg = error instanceof Error ? error.message : t("trackedProjects.loadError");
      toast.error(msg);
    } finally {
      setRefreshing(false);
    }
  };

  const data = trackedQuery.data ?? null;
  const projects = useMemo(() => [...(data?.projects ?? [])], [data?.projects]);
  const infraItems = useMemo(
    () => (data?.components ?? []).filter((item) => item.group === "infra"),
    [data?.components],
  );
  const frameworkItems = useMemo(
    () => (data?.components ?? []).filter((item) => item.group === "framework"),
    [data?.components],
  );

  const updateCount = projects.filter(
    (item) => item.status === "update_available" || item.status === "behind",
  ).length;
  const errorCount = projects.filter((item) => item.check_status === "error").length;

  const projectColumns = useMemo<ColumnDef<TrackedProjectItem>[]>(
    () => [
      {
        accessorKey: "name",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("trackedProjects.colProject")} />,
        cell: ({ row }) => {
          const item = row.original;
          return (
            <div className="max-w-[280px] space-y-0.5 whitespace-normal break-words">
              <div className="flex items-center gap-1.5">
                <span className="font-medium text-foreground">{item.name}</span>
                {safeHttpUrl(item.repository) && (
                  <a
                    href={safeHttpUrl(item.repository) ?? undefined}
                    target="_blank"
                    rel="noreferrer noopener"
                    className="inline-flex items-center text-muted-foreground hover:text-foreground"
                    aria-label={t("trackedProjects.openRepo", { name: item.name })}
                  >
                    <ExternalLink className="size-3.5" aria-hidden="true" />
                  </a>
                )}
              </div>
              {item.note_key && (
                <p className="text-xs text-muted-foreground">
                  {t(`trackedProjects.notes.${item.note_key}`, { defaultValue: "" })}
                </p>
              )}
              {item.license && (
                <Badge variant="outline" className="text-[11px] font-normal">
                  {item.license}
                </Badge>
              )}
            </div>
          );
        },
      },
      {
        accessorKey: "current_version",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("trackedProjects.colCurrent")} />,
        cell: ({ row }) => {
          const item = row.original;
          return (
            <div className="space-y-1">
              <div className="font-mono text-xs font-medium text-foreground">{item.current_version}</div>
              {item.current_ref && (
                <div className="inline-flex items-center gap-1 font-mono text-xs text-muted-foreground">
                  <span>{item.current_ref}</span>
                  <CopyButton
                    value={item.current_ref}
                    label={t("trackedProjects.copyRef", { value: item.current_ref })}
                  />
                </div>
              )}
              {item.patch_sha256 && (
                <div className="flex items-center gap-1 font-mono text-[11px] text-muted-foreground">
                  <span>{t("trackedProjects.patchLabel")}: {shortHash(item.patch_sha256)}</span>
                  <CopyButton
                    value={item.patch_sha256}
                    label={t("trackedProjects.copyPatch", { name: item.name })}
                  />
                </div>
              )}
            </div>
          );
        },
      },
      {
        accessorKey: "latest_version",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("trackedProjects.colLatest")} />,
        cell: ({ row }) => {
          const item = row.original;
          const versionText = item.latest_version ?? t("trackedProjects.unavailable");
          return (
            <div className="space-y-1">
              <div className="flex items-center gap-1.5 font-mono text-xs">
                {safeHttpUrl(item.latest_url) ? (
                  <a
                    href={safeHttpUrl(item.latest_url) ?? undefined}
                    target="_blank"
                    rel="noreferrer noopener"
                    className="inline-flex items-center gap-1 text-primary underline underline-offset-2"
                  >
                    <span>{versionText}</span>
                    <ExternalLink className="size-3" aria-hidden="true" />
                  </a>
                ) : (
                  <span className="text-foreground">{versionText}</span>
                )}
              </div>
              {item.observed_date && (
                <div className="text-[11px] text-muted-foreground">
                  {t("trackedProjects.observedAt", { date: item.observed_date })}
                </div>
              )}
              {item.check_status === "error" && (
                <div className="inline-flex items-center gap-1 text-[11px] text-amber-700 dark:text-amber-400">
                  <AlertTriangle className="size-3" aria-hidden="true" />
                  <span>
                    {t("trackedProjects.checkFailed", {
                      reason: t(`trackedProjects.errors.${item.check_error ?? "error"}`, {
                        defaultValue: item.check_error ?? "error",
                      }),
                    })}
                  </span>
                </div>
              )}
            </div>
          );
        },
      },
      {
        accessorKey: "status",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("trackedProjects.colStatus")} />,
        cell: ({ row }) => (
          <Badge variant={STATUS_BADGE_VARIANT[row.original.status]} className="whitespace-nowrap">
            {t(`trackedProjects.status.${row.original.status}`)}
          </Badge>
        ),
      },
    ],
    [t],
  );

  const componentColumns = useMemo<ColumnDef<TrackedComponentItem>[]>(
    () => [
      {
        accessorKey: "name",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("trackedProjects.colComponent")} />,
        cell: ({ row }) => (
          <div className="max-w-[200px] space-y-0.5 whitespace-normal break-words">
            <span className="font-medium text-foreground">{row.original.name}</span>
            {row.original.note_key && (
              <p className="text-xs text-muted-foreground">
                {t(`trackedProjects.componentNotes.${row.original.note_key}`, { defaultValue: "" })}
              </p>
            )}
          </div>
        ),
      },
      {
        accessorKey: "version",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("trackedProjects.colVersion")} />,
        cell: ({ row }) => (
          <span className="block max-w-[300px] whitespace-normal break-all font-mono text-xs text-foreground">
            {row.original.version}
          </span>
        ),
      },
      {
        accessorKey: "source",
        header: ({ column }) => <DataTableSortHeader column={column} title={t("trackedProjects.colSource")} />,
        cell: ({ row }) => (
          <span className="block max-w-[260px] whitespace-normal break-all font-mono text-xs text-muted-foreground">
            {row.original.source}
          </span>
        ),
      },
    ],
    [t],
  );

  if (!accessToken) {
    return (
      <div className="mx-auto max-w-6xl p-6">
        <Alert>
          <AlertTriangle className="size-4" aria-hidden="true" />
          <AlertTitle>{t("trackedProjects.title")}</AlertTitle>
          <AlertDescription>{t("trackedProjects.signInRequired")}</AlertDescription>
        </Alert>
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6" data-testid="tracked-projects-page">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <h1 className="flex items-center gap-2 text-2xl font-semibold tracking-tight text-foreground">
            <GitBranch className="size-6 text-blue-600 dark:text-blue-400" aria-hidden="true" />
            {t("trackedProjects.title")}
          </h1>
          <p className="text-sm text-muted-foreground">{t("trackedProjects.subtitle")}</p>
        </div>
        <Button
          type="button"
          variant="outline"
          onClick={() => void handleRefresh()}
          disabled={refreshing || trackedQuery.isLoading}
        >
          <RefreshCw className={refreshing ? "size-4 animate-spin" : "size-4"} aria-hidden="true" />
          {t("trackedProjects.refresh")}
        </Button>
      </div>

      {trackedQuery.isError && !data && (
        <Alert variant="destructive" role="alert">
          <AlertTriangle className="size-4" aria-hidden="true" />
          <AlertDescription>{t("trackedProjects.loadError")}</AlertDescription>
        </Alert>
      )}

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <Card>
          <CardHeader className="pb-2">
            <CardDescription>{t("trackedProjects.productVersionLabel")}</CardDescription>
            {trackedQuery.isLoading && !data ? (
              <Skeleton className="h-7 w-28" />
            ) : (
              <CardTitle className="font-mono text-2xl tabular-nums">
                {data?.product_tag ?? data?.product_series ?? "--"}
              </CardTitle>
            )}
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            {t("trackedProjects.productSeriesHint", { series: data?.product_series ?? "--" })}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardDescription>{t("trackedProjects.updatesSummaryLabel")}</CardDescription>
            {trackedQuery.isLoading && !data ? (
              <Skeleton className="h-7 w-20" />
            ) : (
              <CardTitle className="flex items-center gap-2 text-2xl tabular-nums">
                {updateCount > 0 ? (
                  <AlertTriangle className="size-5 text-amber-500" aria-hidden="true" />
                ) : (
                  <CheckCircle2 className="size-5 text-emerald-500" aria-hidden="true" />
                )}
                {t("trackedProjects.updatesCount", { count: updateCount })}
              </CardTitle>
            )}
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            {errorCount > 0
              ? t("trackedProjects.partialErrorHint", { count: errorCount })
              : t("trackedProjects.readOnlyNotice")}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardDescription>{t("trackedProjects.checkScheduleLabel")}</CardDescription>
            <CardTitle className="flex items-center gap-1.5 text-base font-medium">
              <Clock className="size-4 text-muted-foreground" aria-hidden="true" />
              {t("trackedProjects.dailyInterval")}
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-0.5 text-xs text-muted-foreground">
            <p>
              {t("trackedProjects.lastChecked")}
              {locale.startsWith("zh") ? "：" : ": "}
              {data?.last_checked_at ? formatDateTime(data.last_checked_at, locale) : t("trackedProjects.neverChecked")}
            </p>
            {data?.next_auto_check_at && (
              <p>
                {t("trackedProjects.nextCheck")}
                {locale.startsWith("zh") ? "：" : ": "}
                {formatDateTime(data.next_auto_check_at, locale)}
              </p>
            )}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-lg">{t("trackedProjects.coreTitle")}</CardTitle>
          <CardDescription>{t("trackedProjects.coreDesc")}</CardDescription>
        </CardHeader>
        <CardContent>
          <DataTable
            data={projects}
            columns={projectColumns}
            getRowId={(row) => row.id}
            size="compact"
            sortingMode="client"
            paginationMode="none"
            maxBodyHeight="60dvh"
            noDataMessage={t("trackedProjects.empty")}
          />
        </CardContent>
      </Card>

      <details className="rounded-lg border bg-card">
        <summary className="cursor-pointer px-5 py-3.5 text-sm font-semibold text-foreground">
          {t("trackedProjects.infraTitle", { count: infraItems.length })}
        </summary>
        <div className="border-t p-4">
          <DataTable
            data={infraItems}
            columns={componentColumns}
            getRowId={(row) => row.id}
            size="compact"
            sortingMode="client"
            paginationMode="none"
            noDataMessage={t("trackedProjects.empty")}
          />
        </div>
      </details>

      <details className="rounded-lg border bg-card">
        <summary className="cursor-pointer px-5 py-3.5 text-sm font-semibold text-foreground">
          {t("trackedProjects.frameworkTitle", { count: frameworkItems.length })}
        </summary>
        <div className="border-t p-4">
          <DataTable
            data={frameworkItems}
            columns={componentColumns}
            getRowId={(row) => row.id}
            size="compact"
            sortingMode="client"
            paginationMode="none"
            noDataMessage={t("trackedProjects.empty")}
          />
        </div>
      </details>
    </div>
  );
};
