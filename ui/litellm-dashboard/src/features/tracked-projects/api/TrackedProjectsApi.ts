/** 本文件封装「版本与追踪」只读接口请求与类型定义。 */

import { apiClient } from "@/components/networking";

export type TrackedCheckStatus = "snapshot" | "ok" | "error";
export type TrackedComparisonStatus = "up_to_date" | "update_available" | "behind" | "reference_only" | "unknown";
export type TrackedProjectGroup = "core" | "browser" | "infra" | "framework";

export interface TrackedProjectItem {
  readonly id: string;
  readonly name: string;
  readonly group: TrackedProjectGroup;
  readonly repository?: string | null;
  readonly current_version: string;
  readonly current_ref?: string | null;
  readonly patch_sha256?: string | null;
  readonly license?: string | null;
  readonly latest_version?: string | null;
  readonly latest_url?: string | null;
  readonly latest_published_at?: string | null;
  readonly observed_date?: string | null;
  readonly check_status: TrackedCheckStatus;
  readonly check_error?: string | null;
  readonly status: TrackedComparisonStatus;
  readonly note_key?: string | null;
}

export interface TrackedComponentItem {
  readonly id: string;
  readonly name: string;
  readonly group: "infra" | "framework";
  readonly version: string;
  readonly source: string;
  readonly note_key?: string | null;
}

export interface TrackedProjectsResponse {
  readonly product_series: string;
  readonly product_tag?: string | null;
  readonly cache_ttl_seconds: number;
  readonly last_checked_at?: string | null;
  readonly next_auto_check_at?: string | null;
  readonly cached: boolean;
  readonly refresh_throttled: boolean;
  readonly projects: readonly TrackedProjectItem[];
  readonly components: readonly TrackedComponentItem[];
}

export const getTrackedProjects = (
  accessToken: string,
  options?: { refresh?: boolean; signal?: AbortSignal },
): Promise<TrackedProjectsResponse> => {
  const query = options?.refresh ? "?refresh=true" : "";
  return apiClient.get<TrackedProjectsResponse>(`/account_pool/tracked-projects${query}`, {
    accessToken,
    signal: options?.signal,
  });
};
