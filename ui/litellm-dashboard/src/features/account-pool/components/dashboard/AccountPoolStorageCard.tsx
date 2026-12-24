/** 本文件展示当前服务器中本项目自身占用的存储空间及目录分布，支持只读缓存展示与手动刷新。 */

import { HardDrive, RefreshCw } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import type { AccountPoolStorageCategory, AccountPoolStorageUsage } from "../../api/AccountPoolStorageApi";
import { formatDateTime } from "../../utils/AccountPoolFormatters";

export interface AccountPoolStorageCardProps {
  usage: AccountPoolStorageUsage | null;
  loading?: boolean;
  refreshing?: boolean;
  error?: boolean;
  onRefresh?: () => void;
}

export const formatStorageBytes = (bytes: number): string => {
  if (!Number.isFinite(bytes) || bytes < 0) return "--";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ["KB", "MB", "GB", "TB"] as const;
  let value = bytes / 1024;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  const digits = value >= 100 ? 1 : 2;
  return `${value.toFixed(digits)} ${units[unitIndex]}`;
};

const CATEGORY_LABELS: Record<AccountPoolStorageCategory, { zh: string; en: string }> = {
  app: { zh: "应用", en: "App" },
  logs: { zh: "日志", en: "Logs" },
  data: { zh: "数据", en: "Data" },
  database: { zh: "数据库", en: "Database" },
};

export const AccountPoolStorageCard = ({
  usage,
  loading = false,
  refreshing = false,
  error = false,
  onRefresh,
}: AccountPoolStorageCardProps) => {
  const { i18n } = useTranslation();
  const isEn = (i18n.language ?? "").toLowerCase().startsWith("en");
  const copy = isEn
    ? {
        title: "Project Storage",
        refresh: "Refresh Storage",
        loadError: "Storage usage is temporarily unavailable.",
        diskShare: (share: number, free: string, total: string) =>
          `${share.toFixed(2)}% of disk · ${free} free / ${total} total`,
        files: (count: number) => `${new Intl.NumberFormat("en-US").format(count)} files`,
        updated: "Updated",
        cached: "Cached",
        truncated: "Partial scan (limit reached)",
        details: "Storage breakdown",
        empty: "No breakdown items",
      }
    : {
        title: "项目存储空间占用",
        refresh: "刷新存储统计",
        loadError: "存储空间统计暂不可用，不影响号池主服务。",
        diskShare: (share: number, free: string, total: string) =>
          `占服务器磁盘 ${share.toFixed(2)}% · 剩余 ${free} / 共 ${total}`,
        files: (count: number) => `${new Intl.NumberFormat("zh-CN").format(count)} 个文件`,
        updated: "统计时间",
        cached: "缓存",
        truncated: "已达安全扫描上限（部分统计）",
        details: "查看目录与数据占用明细",
        empty: "暂无明细数据",
      };

  const shareWidth = usage ? Math.max(0, Math.min(100, usage.disk.project_share_percent)) : 0;

  const renderSummary = () => {
    if (loading && !usage) {
      return <Skeleton className="h-4 w-48" />;
    }
    if (error && !usage) {
      return (
        <span role="status" className="text-amber-700 dark:text-amber-400">
          {copy.loadError}
        </span>
      );
    }
    if (!usage) {
      return null;
    }
    return (
      <>
        <span className="font-mono text-sm font-semibold text-foreground tabular-nums">
          {formatStorageBytes(usage.project_bytes)}
        </span>
        <span>
          {copy.diskShare(
            usage.disk.project_share_percent,
            formatStorageBytes(usage.disk.free_bytes),
            formatStorageBytes(usage.disk.total_bytes),
          )}
        </span>
        <span>{copy.files(usage.project_file_count)}</span>
      </>
    );
  };

  return (
    <section
      aria-label={copy.title}
      data-testid="account-pool-storage-card"
      className="rounded-lg border px-3 py-2.5 text-xs text-muted-foreground"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span className="inline-flex items-center gap-1.5 font-medium text-foreground">
            <HardDrive className="size-3.5 text-blue-600 dark:text-blue-400" aria-hidden="true" />
            {copy.title}
          </span>
          {renderSummary()}
        </div>
        <div className="flex items-center gap-2">
          {usage && (
            <span className="text-[11px]">
              {copy.updated}：{formatDateTime(usage.collected_at, i18n.language)}
              {usage.cached ? ` (${copy.cached})` : ""}
            </span>
          )}
          {onRefresh && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={onRefresh}
              disabled={refreshing || loading}
            >
              <RefreshCw className={refreshing ? "animate-spin" : undefined} aria-hidden="true" />
              {copy.refresh}
            </Button>
          )}
        </div>
      </div>
      {usage && (
        <>
          <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-muted" aria-hidden="true">
            <div
              className="h-full rounded-full bg-blue-500 transition-[width]"
              style={{ width: `${shareWidth > 0 ? Math.max(shareWidth, 1) : 0}%` }}
            />
          </div>
          {usage.truncated && (
            <p className="mt-1 text-[11px] text-amber-700 dark:text-amber-400">{copy.truncated}</p>
          )}
          <details className="mt-2 text-[11px]">
            <summary className="cursor-pointer font-medium">{copy.details}</summary>
            {usage.items.length === 0 ? (
              <p className="mt-1.5">{copy.empty}</p>
            ) : (
              <div className="mt-2 grid grid-cols-1 gap-1.5 sm:grid-cols-2 lg:grid-cols-3">
                {usage.items.map((item) => (
                  <div
                    key={item.key}
                    className="flex items-center justify-between gap-2 rounded-md border bg-card px-2.5 py-1.5"
                  >
                    <div className="min-w-0 truncate">
                      <span className="mr-1.5 rounded bg-muted px-1 py-0.5 text-[10px] text-muted-foreground">
                        {isEn ? CATEGORY_LABELS[item.category].en : CATEGORY_LABELS[item.category].zh}
                      </span>
                      <span className="font-mono text-foreground">{item.label}</span>
                    </div>
                    <span className="shrink-0 font-mono tabular-nums text-foreground">
                      {formatStorageBytes(item.bytes)} ({item.share_percent.toFixed(1)}%)
                    </span>
                  </div>
                ))}
              </div>
            )}
          </details>
        </>
      )}
    </section>
  );
};
