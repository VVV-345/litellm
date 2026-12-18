/** 本文件集中定义号池权限与生命周期操作可用性。 */

import type { AccountPoolEnvironment, AccountPoolStatus } from "./AccountPoolTypes";

export const canManageAccountPool = (userRole: string | null | undefined, isViewOnly: boolean): boolean =>
  (userRole === "Admin" || userRole === "proxy_admin") && !isViewOnly;

const TRANSITIONAL_STATUSES: ReadonlySet<AccountPoolStatus> = new Set([
  "provisioning",
  "awaiting_authorization",
  "validating",
  "deleting",
]);

const AUTHORIZATION_RECOVERY_STATUSES: ReadonlySet<AccountPoolStatus> = new Set(["ready", "cooling_down", "disabled"]);

const PROACTIVE_REAUTHORIZE_STATUSES: ReadonlySet<AccountPoolStatus> = new Set(["ready", "cooling_down"]);

const isConfigurationPending = (environment: AccountPoolEnvironment): boolean =>
  environment.configuration_pending === true;

export const canToggleEnvironment = (environment: AccountPoolEnvironment): boolean =>
  !isConfigurationPending(environment) &&
  !TRANSITIONAL_STATUSES.has(environment.status) &&
  !(environment.status === "error" && environment.available_models.length === 0);

export const canConfigureEnvironment = (environment: AccountPoolEnvironment): boolean =>
  !isConfigurationPending(environment) &&
  !(environment.status === "provisioning" || environment.status === "validating" || environment.status === "deleting");

export const canDeleteEnvironment = (environment: AccountPoolEnvironment): boolean =>
  !isConfigurationPending(environment) && environment.status !== "deleting";

const REAUTHORIZE_SCHEDULE_REASONS: ReadonlySet<string> = new Set([
  "reauthorization_required",
  "refresh_outcome_unknown",
]);

const hasRefreshFailure = (environment: AccountPoolEnvironment): boolean =>
  environment.access_token_fallback?.failure_source === "refresh" ||
  REAUTHORIZE_SCHEDULE_REASONS.has(environment.credential_refresh?.schedule_reason ?? "");

export const isUrgentAuthorization = (environment: AccountPoolEnvironment): boolean => {
  const { status } = environment;
  if (status === "awaiting_authorization" || status === "error") return true;
  return AUTHORIZATION_RECOVERY_STATUSES.has(status) && hasRefreshFailure(environment);
};

const canProactivelyReauthorize = (environment: AccountPoolEnvironment): boolean =>
  environment.supplier === "openai_codex" &&
  environment.authorization_flow === "browser_oauth" &&
  environment.enabled &&
  !environment.manual_cooldown &&
  PROACTIVE_REAUTHORIZE_STATUSES.has(environment.status);

export const canAuthorizeEnvironment = (environment: AccountPoolEnvironment): boolean => {
  const blocked =
    environment.authorization_flow === "direct_credential" ||
    isConfigurationPending(environment) ||
    environment.credential_refresh?.save_pending === true;
  if (blocked) return false;

  return isUrgentAuthorization(environment) || canProactivelyReauthorize(environment);
};
