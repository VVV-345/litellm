import type { MultiSelectOption } from "@/components/shared/MultiSelect";
import type {
  AccountPolicy,
  AccountPoolSettings,
  PolicyView,
} from "@/features/account-pool/api/AccountPoolManagementApi";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";

export type Routing = NonNullable<AccountPolicy["routing"]>;
export type Transport = NonNullable<AccountPolicy["transport"]>;
export type CompatibleIdentity = NonNullable<AccountPolicy["compatible_identity"]>;
export type Codex = NonNullable<AccountPolicy["codex"]>;
export type Claude = NonNullable<AccountPolicy["claude"]>;
export type Kimi = NonNullable<AccountPolicy["kimi"]>;
export type Xai = NonNullable<AccountPolicy["xai"]>;
export type Antigravity = NonNullable<AccountPolicy["antigravity"]>;

export interface MultiFieldProps {
  label: string;
  description: string;
  selected: string[];
  control: {
    entries: MultiSelectOption[];
    change: (next: string[]) => void;
    allowCustomValues?: boolean;
  };
}

export type FormPolicy = Omit<
  AccountPolicy,
  "routing" | "transport" | "codex" | "claude" | "kimi" | "xai" | "antigravity"
> & {
  routing: Routing;
  transport: Transport;
  codex: Codex | null;
  claude: Claude | null;
  kimi: Kimi | null;
  xai: Xai | null;
  antigravity: Antigravity | null;
};

export const compatibleIdentityDefaults: CompatibleIdentity = {
  stable_client_identity: false,
  protect_user_identifiers: false,
  custom_metadata_verified: false,
};

export const normalizeCompatibleIdentity = (
  identity: CompatibleIdentity | null | undefined,
): CompatibleIdentity | undefined => {
  if (!identity) return undefined;
  const stable = identity.stable_client_identity === true;
  const protect = identity.protect_user_identifiers === true;
  if (!stable && !protect) return undefined;
  return {
    stable_client_identity: stable,
    protect_user_identifiers: protect,
    custom_metadata_verified: protect && identity.custom_metadata_verified === true,
  };
};

export const policyForSupplier = (
  policy: FormPolicy,
  supplier: AccountPoolEnvironment["supplier"],
  canEditCompatibleIdentity: boolean,
): AccountPolicy => {
  const {
    compatible_identity: compatibleIdentity,
    codex: parsedCodex,
    claude: parsedClaude,
    kimi: parsedKimi,
    xai: parsedXai,
    antigravity: parsedAntigravity,
    ...rest
  } = policy;
  return {
    ...rest,
    ...(canEditCompatibleIdentity && compatibleIdentity ? { compatible_identity: compatibleIdentity } : {}),
    ...(supplier === "openai_codex" && parsedCodex ? { codex: parsedCodex } : {}),
    ...(supplier === "anthropic_claude" && parsedClaude ? { claude: parsedClaude } : {}),
    ...(supplier === "kimi" && parsedKimi ? { kimi: parsedKimi } : {}),
    ...(supplier === "xai" && parsedXai ? { xai: parsedXai } : {}),
    ...(supplier === "google_antigravity" && parsedAntigravity ? { antigravity: parsedAntigravity } : {}),
  };
};

export const codexDefaults: Codex = {
  allow_valid_access_after_refresh_failure: true,
  identity_fingerprint_mode: "off",
  cli_only: false,
  allow_app_server: false,
  allow_app_server_clients: [],
  responses_compact_enabled: false,
  identity_confuse: false,
  disable_codex_cloaking: false,
};

export const claudeDefaults: Claude = {
  fingerprint_profile: "inherit",
  cloak_mode: "auto",
  rebuild_mid_system_message: false,
};

export const kimiDefaults: Kimi = { fingerprint_profile: "inherit" };
export const xaiDefaults: Xai = { inject_x_search: false };
export const antigravityDefaults: Antigravity = {
  sensitive_words: [],
  signature_cache_enabled: true,
  signature_bypass_strict: false,
};

export const capabilityDescriptions: Partial<
  Record<NonNullable<PolicyView["capabilities"]>[number]["name"], string>
> = {
  routing: "使用 LiteLLM 原生设置；旧卡片路由字段不决定当前跨卡路由",
  retry: "使用 LiteLLM 原生重试设置",
  plan_expiry: "在 LiteLLM Router Settings 中设置套餐、额度和到期时间偏好",
  provider_settings: "同步到供应商运行环境，以上方同步结果为准",
};

export const policyFormDefaults: FormPolicy = {
  tags: [],
  group: "",
  account_ids: [],
  excluded_models: [],
  model_aliases: [],
  routing: {
    strategy: "auto",
    priority: 0,
    weight: 1,
    is_backup: false,
    preferred_account_ids: [],
    session_affinity: true,
    session_affinity_ttl: 3600,
    quota_reserve_percent: 0,
    quota_reserve_5h_percent: null,
    quota_reserve_weekly_percent: null,
    quota_snapshot_max_age: 300,
    token_budget_limit: null,
    token_budget_window_seconds: 3600,
    max_attempts: 1,
    retryable_statuses: [408, 429, 500, 502, 503, 504, 529],
    backoff_ms: 1000,
    fallback_enabled: true,
  },
  transport: {
    supported_protocols: null,
    passthrough_enabled: false,
    image_generation: "inherit",
    websocket: "inherit",
    request_timeout_seconds: 120,
    read_timeout_seconds: null,
    debug_log_enabled: false,
  },
  codex: null,
  claude: null,
  kimi: null,
  xai: null,
  antigravity: null,
};

export const RETRYABLE_STATUSES = new Set([408, 429, 500, 502, 503, 504, 529]);

export const POLICY_SECTION_LABELS = {
  overview: "accountPool.policy.sectionOverview",
  routing: "accountPool.policy.sectionRouting",
  quotaModels: "accountPool.policy.sectionQuotaModels",
  transport: "accountPool.policy.transport",
  provider: "accountPool.policy.provider",
} as const;

export function inheritedPolicyDefaults(settings: AccountPoolSettings | undefined, cardId: string): FormPolicy {
  if (!settings) return policyFormDefaults;
  const commonProfile = (settings.common_profiles ?? []).find(
    (profile) => !profile.inherit_global && profile.card_ids.includes(cardId),
  );
  const networkProfile = (settings.network_profiles ?? []).find(
    (profile) => !profile.inherit_global && profile.card_ids.includes(cardId),
  );
  const cadenceFloor = (settings.quota_refresh_interval_minutes ?? 5) * 120 + 60;
  return {
    ...policyFormDefaults,
    routing: {
      ...policyFormDefaults.routing,
      strategy: commonProfile?.values?.default_route ?? settings.default_route,
      max_attempts: networkProfile?.values?.max_attempts ?? settings.max_attempts,
      quota_reserve_percent: settings.quota_reserve_percent,
      quota_reserve_5h_percent: settings.quota_reserve_5h_percent,
      quota_reserve_weekly_percent: settings.quota_reserve_weekly_percent,
      quota_snapshot_max_age: Math.max(cadenceFloor, settings.quota_snapshot_max_age ?? 300),
    },
    transport: {
      ...policyFormDefaults.transport,
      request_timeout_seconds: networkProfile?.values?.request_timeout_seconds ?? settings.request_timeout_seconds,
    },
  };
}
