/** 本文件封装项目备份版本接口，浏览器只提交确认票据，不持有部署令牌。 */
import { apiClient } from "@/components/networking";
import type { components } from "@/lib/http/schema";

export type ReleaseAction = Omit<
  components["schemas"]["ReleaseConfirmation"]["action"],
  "action" | "text" | "force" | "force_acknowledgement" | "version_ids"
> & {
  action: components["schemas"]["ReleaseConfirmation"]["action"]["action"] | "prune_dangling_images";
  text?: string;
  force?: boolean;
  force_acknowledgement?: string;
  allow_unbacked?: boolean;
  version_ids?: string[];
};
export type ReleaseConfirmation = Omit<components["schemas"]["ReleaseConfirmation"], "action"> & {
  action: ReleaseAction;
};
export type ReleaseJob = Omit<components["schemas"]["ReleaseJob"], "action"> & {
  action: ReleaseAction;
};
export type ReleaseView = Omit<components["schemas"]["ReleaseView"], "job"> & {
  job?: ReleaseJob | null;
};
export type ReleaseVersion = components["schemas"]["ReleaseVersion"];
export type ReleaseCommands = components["schemas"]["ReleaseCommands"];
export type ReleaseImageView = components["schemas"]["ReleaseImageView"] & {
  dangling_image_count?: number;
  dangling_image_bytes?: number;
  supports_unbacked_delete?: boolean;
  supports_dangling_prune?: boolean;
};
export type RuntimeCardsView = components["schemas"]["RuntimeCardsView"];
export type AutoUpdateView = components["schemas"]["AutoUpdateView"];
export type AutoUpdateSettings = components["schemas"]["AutoUpdateSettings"];

export const listReleases = (accessToken: string) =>
  apiClient.get<ReleaseView>("/account_pool/releases", { accessToken });
export const listRuntimeCards = (accessToken: string) =>
  apiClient.get<RuntimeCardsView>("/account_pool/releases/cards", { accessToken });
export const scanReleaseImages = (accessToken: string) =>
  apiClient.get<ReleaseImageView>("/account_pool/releases/images", { accessToken });
export const prepareRelease = (accessToken: string, body: ReleaseAction) =>
  apiClient.post<ReleaseConfirmation>("/account_pool/releases/prepare", {
    accessToken,
    body,
    invalidateOnSuccess: false,
  });
export const executeRelease = (accessToken: string, token: string, acknowledgement = "") =>
  apiClient.post<ReleaseJob>("/account_pool/releases/execute", { accessToken, body: { token, acknowledgement } });
export const releaseCommands = (accessToken: string, id: string) =>
  apiClient.get<ReleaseCommands>(`/account_pool/releases/${encodeURIComponent(id)}/commands`, { accessToken });
export const getAutoUpdate = (accessToken: string) =>
  apiClient.get<AutoUpdateView>("/account_pool/releases/auto-update", { accessToken });
export const saveAutoUpdate = (accessToken: string, body: AutoUpdateSettings) =>
  apiClient.post<AutoUpdateView>("/account_pool/releases/auto-update", { accessToken, body });
export const checkAutoUpdate = (accessToken: string) =>
  apiClient.post<AutoUpdateView>("/account_pool/releases/auto-update/check", { accessToken });
