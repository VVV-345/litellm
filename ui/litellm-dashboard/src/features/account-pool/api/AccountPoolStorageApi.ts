/** 本文件封装项目存储空间只读统计接口请求与类型定义。 */

import { apiClient } from "@/components/networking";

export type AccountPoolStorageCategory = "app" | "logs" | "data" | "database";

export interface AccountPoolStorageUsageItem {
  readonly key: string;
  readonly category: AccountPoolStorageCategory;
  readonly label: string;
  readonly bytes: number;
  readonly file_count: number;
  readonly share_percent: number;
  readonly truncated: boolean;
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
