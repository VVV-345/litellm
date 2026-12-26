/** 本文件封装项目存储空间只读统计接口请求与类型定义。 */

import { apiClient } from "@/components/networking";

export type AccountPoolStorageCategory = "app" | "logs" | "data" | "database";
export type AccountPoolStorageSummaryCategory = "app" | "logs" | "cards" | "data" | "database";
export type AccountPoolCleanupTarget = "oauth_browser_temp" | "runtime_rollouts";

export interface AccountPoolStorageUsageItem {
  readonly key: string;
  readonly category: AccountPoolStorageCategory;
  readonly label: string;
  readonly bytes: number;
  readonly file_count: number;
  readonly share_percent: number;
  readonly truncated: boolean;
}

export interface AccountPoolStorageCardItem {
  readonly card_id: string;
  readonly name: string;
  readonly provider: string;
  readonly status: string;
  readonly bytes: number;
  readonly file_count: number;
  readonly share_percent: number;
  readonly truncated: boolean;
}

export interface AccountPoolStorageCleanableItem {
  readonly key: AccountPoolCleanupTarget;
  readonly bytes: number;
  readonly item_count: number;
  readonly min_age_hours: number;
  readonly truncated: boolean;
}

export interface AccountPoolStorageRolloutItem {
  readonly release_id: string;
  readonly bytes: number;
  readonly file_count: number;
  readonly age_hours: number;
  readonly active: boolean;
  readonly cleanable: boolean;
  readonly truncated: boolean;
}

export interface AccountPoolStorageCategorySummary {
  readonly category: AccountPoolStorageSummaryCategory;
  readonly bytes: number;
  readonly file_count: number;
  readonly share_percent: number;
}

export interface AccountPoolStorageCleanupResult {
  readonly target: AccountPoolCleanupTarget;
  readonly removed_count: number;
  readonly freed_bytes: number;
}

export interface AccountPoolStorageDiskSummary {
  readonly total_bytes: number;
  readonly used_bytes: number;
  readonly free_bytes: number;
  readonly project_share_percent: number;
}

export interface AccountPoolStorageUsage {
  readonly project_bytes: number;
  readonly project_file_count: number;
  readonly disk: AccountPoolStorageDiskSummary;
  readonly items: readonly AccountPoolStorageUsageItem[];
  readonly cards?: readonly AccountPoolStorageCardItem[];
  readonly cleanable?: readonly AccountPoolStorageCleanableItem[];
  readonly rollout_items?: readonly AccountPoolStorageRolloutItem[];
  readonly categories?: readonly AccountPoolStorageCategorySummary[];
  readonly collected_at: string;
  readonly cached: boolean;
  readonly truncated: boolean;
  readonly manager_included: boolean;
}

export const getAccountPoolStorageUsage = (
  accessToken: string,
  options?: { refresh?: boolean; signal?: AbortSignal },
): Promise<AccountPoolStorageUsage> => {
  const query = options?.refresh ? "?refresh=true" : "";
  return apiClient.get<AccountPoolStorageUsage>(`/account_pool/storage-usage${query}`, {
    accessToken,
    signal: options?.signal,
  });
};

export const cleanupAccountPoolStorage = (
  accessToken: string,
  target: AccountPoolCleanupTarget,
  entryNames?: readonly string[],
): Promise<AccountPoolStorageCleanupResult> =>
  apiClient.post<AccountPoolStorageCleanupResult>("/account_pool/storage-cleanup", {
    accessToken,
    body: entryNames && entryNames.length > 0 ? { target, entry_names: [...entryNames] } : { target },
  });

export const clearAccountPoolManagerLogs = (
  accessToken: string,
  olderThanDays: 7 | 14 | 30 | 45,
): Promise<{ deleted: number }> =>
  apiClient.delete<{ deleted: number }>("/account_pool/manager-logs", {
    accessToken,
    query: { older_than_days: olderThanDays },
  });
