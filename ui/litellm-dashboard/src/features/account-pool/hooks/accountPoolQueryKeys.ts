/** 集中定义号池页面的 React Query 键，避免组件各自拼接造成缓存失效范围不一致。 */

const ACCOUNT_POOL_ROOT = ["account-pool"] as const;

export const accountPoolQueryKeys = {
  automation: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "oauth-automation", accessToken] as const,
  emailRebinding: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "email-rebinding", accessToken] as const,
  managerLogsRoot: (accessToken: string) => [...ACCOUNT_POOL_ROOT, "manager-logs", accessToken] as const,
  managerLogs: (
    accessToken: string,
    filters: { session_id?: string | null; card_id?: string | null; offset?: number },
  ) => [...ACCOUNT_POOL_ROOT, "manager-logs", accessToken, filters] as const,
  runtimeCards: (accessToken: string) => [...ACCOUNT_POOL_ROOT, "runtime-cards", accessToken] as const,
  quotaReset: (accessToken: string, id: string) => [...ACCOUNT_POOL_ROOT, "quota-reset", accessToken, id] as const,
  all: ACCOUNT_POOL_ROOT,
  feedbackRoot: (accessToken: string) => [...ACCOUNT_POOL_ROOT, "feedback", accessToken] as const,
  feedback: (accessToken: string, filter: { status: string; q: string; limit: number; offset: number }) =>
    [...ACCOUNT_POOL_ROOT, "feedback", accessToken, filter] as const,
  feedbackTokens: (accessToken: string) => [...ACCOUNT_POOL_ROOT, "feedback-tokens", accessToken] as const,
  environmentsRoot: [...ACCOUNT_POOL_ROOT, "environments"] as const,
  environments: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "environments", accessToken] as const,
  modelCatalog: (accessToken: string | null, cardId: string, version: number) =>
    [...ACCOUNT_POOL_ROOT, "model-catalog", accessToken, cardId, version] as const,
  providerFamilies: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "provider-families", accessToken] as const,
  referencePrices: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "reference-prices", accessToken] as const,
  credentials: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "credentials", accessToken] as const,
  authFileRefresh: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "auth-file-refresh", accessToken] as const,
  onboardingSuppliers: (accessToken: string) => [...ACCOUNT_POOL_ROOT, "onboarding-suppliers", accessToken] as const,
  onboarding: (accessToken: string) => [...ACCOUNT_POOL_ROOT, "onboarding", accessToken] as const,
  onboardingTargets: (accessToken: string) => [...ACCOUNT_POOL_ROOT, "onboarding-targets", accessToken] as const,
  batches: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "batches", accessToken] as const,
  oauthBrowserSession: (accessToken: string, sessionId: string | null) =>
    [...ACCOUNT_POOL_ROOT, "oauth-browser-session", accessToken, sessionId] as const,
  policies: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "policies", accessToken] as const,
  policy: (accessToken: string | null, cardId: string) =>
    [...ACCOUNT_POOL_ROOT, "policy", accessToken, cardId] as const,
  proxyProfiles: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "proxy-profiles", accessToken] as const,
  cardPluginConfig: (accessToken: string | null, cardId: string | null, pluginId: string | null) =>
    [...ACCOUNT_POOL_ROOT, "card-plugin-config", accessToken, cardId, pluginId] as const,
  cardPlugins: (accessToken: string | null, cardId: string | null) =>
    [...ACCOUNT_POOL_ROOT, "card-plugins", accessToken, cardId] as const,
  cardPluginStore: (accessToken: string | null, cardId: string | null) =>
    [...ACCOUNT_POOL_ROOT, "card-plugin-store", accessToken, cardId] as const,
  releases: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "releases", accessToken] as const,
  releaseImages: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "release-images", accessToken] as const,
  autoUpdate: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "auto-update", accessToken] as const,
  releaseCommandsRoot: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "release-commands", accessToken] as const,
  releaseCommands: (accessToken: string | null, pairId?: string) =>
    [...ACCOUNT_POOL_ROOT, "release-commands", accessToken, pairId] as const,
  settings: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "settings", accessToken] as const,
  nativeRouterSettings: (accessToken: string | null) =>
    [...ACCOUNT_POOL_ROOT, "native-router-settings", accessToken] as const,
  nativeGeneralSettings: (accessToken: string | null) =>
    [...ACCOUNT_POOL_ROOT, "native-general-settings", accessToken] as const,
  upstreamSync: (accessToken: string | null, target = "cliproxyapi") =>
    [...ACCOUNT_POOL_ROOT, "upstream-sync", target, accessToken] as const,
  quotaRefreshStatus: (accessToken: string | null) =>
    [...ACCOUNT_POOL_ROOT, "quota-refresh-status", accessToken] as const,
  dashboardStats: (accessToken: string | null, days = 30) =>
    [...ACCOUNT_POOL_ROOT, "dashboard-stats", accessToken, days] as const,
  proxyGatewaysRoot: [...ACCOUNT_POOL_ROOT, "proxy-gateways"] as const,
  proxyGateways: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "proxy-gateways", accessToken] as const,
  proxyGatewayDelays: (accessToken: string | null) =>
    [...ACCOUNT_POOL_ROOT, "proxy-gateway-delays", accessToken] as const,
  proxyGatewayConfiguration: (accessToken: string | null) =>
    [...ACCOUNT_POOL_ROOT, "proxy-gateway-configuration", accessToken] as const,
  proxyConfigurations: (accessToken: string | null) =>
    [...ACCOUNT_POOL_ROOT, "proxy-configurations", accessToken] as const,
  proxyIsps: (accessToken: string | null) => [...ACCOUNT_POOL_ROOT, "proxy-isps", accessToken] as const,
  proxyISPSubscription: (accessToken: string | null) =>
    [...ACCOUNT_POOL_ROOT, "proxy-isp-subscription", accessToken] as const,
  proxyGatewayNodes: (accessToken: string | null) =>
    [...ACCOUNT_POOL_ROOT, "proxy-gateway-nodes", accessToken] as const,
  proxyGatewayISPProbesRoot: (accessToken: string | null) =>
    [...ACCOUNT_POOL_ROOT, "proxy-gateway-isp-probes", accessToken] as const,
  proxyGatewayISPProbe: (accessToken: string | null, port: number) =>
    [...ACCOUNT_POOL_ROOT, "proxy-gateway-isp-probes", accessToken, port] as const,
} as const;
