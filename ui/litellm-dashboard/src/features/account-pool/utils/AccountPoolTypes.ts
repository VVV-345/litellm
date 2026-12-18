/** 本文件集中声明号池页面使用的 API 类型和表单载荷，并给出供应商家族判定，避免组件重复定义协议。 */

import type { components } from "@/lib/http/schema";

type GeneratedAccountPoolEnvironment = components["schemas"]["AccountPoolEnvironment"];
type GeneratedAccountPoolAuthorization = components["schemas"]["AccountPoolAuthorization"];
type GeneratedAccountPoolUpdateRequest = components["schemas"]["AccountPoolUpdateRequest"];

export type AccountPoolEnvironment = Omit<
  GeneratedAccountPoolEnvironment,
  "oauth_verification_pending" | "oauth_model_check_deferred" | "version" | "configuration_pending" | "model_cooldowns" | "provider_family"
  | "published_prices" | "in_flight"
> & {
  version: number;
  published_prices?: GeneratedAccountPoolEnvironment["published_prices"];
  oauth_verification_pending?: boolean;
  oauth_model_check_deferred?: boolean;
  configuration_pending: boolean;
  model_cooldowns?: GeneratedAccountPoolEnvironment["model_cooldowns"];
  provider_family?: string;
  spend_usd?: number;
  in_flight?: number;
};
export type AccountPoolAuthorization = Omit<GeneratedAccountPoolAuthorization, "environment"> & {
  environment: AccountPoolEnvironment;
};
export type AccountPoolProxyProfile = components["schemas"]["AccountPoolProxyProfile"] & {
  url?: string | null;
  proxy_url?: string | null;
  protocol?: string | null;
  scheme?: string | null;
};
export type AccountPoolUpdateRequest = Omit<GeneratedAccountPoolUpdateRequest, "proxy_profile_id"> & {
  version: number;
  proxy_profile_id: string | null;
};
export type AccountPoolQuotaSnapshot = components["schemas"]["AccountPoolQuotaSnapshot"];
export type AccountPoolQuotaWindow = components["schemas"]["AccountPoolQuotaWindow"];
export type AccountPoolProxyGateway = {
  port: number;
  profile_id: string;
  name: string;
  proxy_url: string;
  current_node: string | null;
  isp_profile_id?: string | null;
  front_node_name?: string | null;
};
export type AccountPoolProxyGatewayConfiguration = {
  config_path: string | null;
};
export type AccountPoolProxyGatewayConfigurationRequest = {
  name?: string;
  content?: string;
  url?: string;
};
export type AccountPoolISPProbe = components["schemas"]["AccountPoolISPProbe"];
export type AccountPoolISPProxy = components["schemas"]["AccountPoolISPProxy"];
export type AccountPoolISPProxyUpdateRequest = components["schemas"]["AccountPoolISPUpdate"];
export type AccountPoolISPSubscription = components["schemas"]["AccountPoolISPSubscription"];
export type AccountPoolGatewayISPProbe = components["schemas"]["AccountPoolGatewayISPProbe"];
export type AccountPoolProxyConfigurationProfile = {
  id: string;
  name: string;
  created_at: string;
  active: boolean;
};
export type AccountPoolProxyConfigurationProfileRequest = {
  name: string;
  content?: string;
  url?: string;
};
export type AccountPoolProxyGatewayDelay = components["schemas"]["AccountPoolProxyGatewayDelay"];
export type AccountPoolClashNode = {
  name: string;
  proxy_type: string;
};

export type AccountPoolStatus = AccountPoolEnvironment["status"];

export type AccountPoolSupplier = AccountPoolEnvironment["supplier"] | "openai_compatible";
const compatiblePresets = ["glm", "opencode", "volcengine_coding", "byteplus_coding", "kimi_code", "bailian_coding"] as const;
export type CompatiblePreset = (typeof compatiblePresets)[number];
export const isCompatiblePreset = (kind: string): kind is CompatiblePreset => compatiblePresets.some((preset) => preset === kind);
export type AccountPoolFamilyKind = AccountPoolSupplier | CompatiblePreset;
export type AccountPoolCreationSupplier = AccountPoolFamilyKind;
export type AccountPoolCreateRequest = components["schemas"]["AccountPoolCreateRequest"];

export const accountPoolFamilyKind = (environment: AccountPoolEnvironment): AccountPoolFamilyKind =>
  (environment.provider_family || environment.supplier) as AccountPoolFamilyKind;

export const toUpdateRequest = (
  environment: AccountPoolEnvironment,
  changes: Partial<AccountPoolUpdateRequest> = {},
): AccountPoolUpdateRequest => ({
  version: environment.version,
  name: environment.name,
  concurrency_limit: environment.concurrency_limit,
  enabled: environment.enabled,
  manual_cooldown: environment.manual_cooldown,
  proxy_mode: environment.proxy_mode,
  proxy_profile_id: environment.proxy_profile_id,
  enabled_models: environment.configured_models ?? environment.enabled_models,
  ...changes,
});
