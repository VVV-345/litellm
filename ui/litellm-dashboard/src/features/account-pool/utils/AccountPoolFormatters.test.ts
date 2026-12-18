import { describe, expect, it } from "vitest";
import i18next from "@/i18n";
import { isUrgentAuthorization } from "./AccountPoolPermissions";

import {
  canAuthorizeEnvironment,
  canConfigureEnvironment,
  canDeleteEnvironment,
  canManageAccountPool,
  canToggleEnvironment,
} from "./AccountPoolPermissions";
import {
  quotaSnapshotIsStale,
  formatCount,
  concurrencyLimitLabel,
  formatQuota,
  formatQuotaAmounts,
  mostConstrainedWindow,
  quotaWindowLabel,
  statusLabel,
} from "./AccountPoolFormatters";
import { validateAccountPoolUpdate, validateProxyProfileSelection } from "./AccountPoolValidation";
import { toUpdateRequest } from "./AccountPoolTypes";
import type { AccountPoolEnvironment, AccountPoolProxyProfile, AccountPoolUpdateRequest } from "./AccountPoolTypes";

const environment = (status: AccountPoolEnvironment["status"]): AccountPoolEnvironment => ({
  id: "00000000-0000-4000-8000-000000000001",
  version: 4,
  configuration_pending: false,
  name: "测试环境",
  provider: "openai",
  channel: "cliproxyapi",
  supplier: "openai_codex",
  authorization_flow: "browser_oauth",
  desired_configuration_version: 0,
  observed_configuration_version: 0,
  automatic_cooldown: false,
  status,
  enabled: true,
  manual_cooldown: false,
  concurrency_limit: 2,
  proxy_mode: "default_gateway",
  proxy_profile_id: null,
  available_models: ["gpt-4o"],
  enabled_models: ["gpt-4o"],
  quota: { observed_at: null, plan_type: null, windows: [], balances: [] },
  model_quotas: [],
  cooldown_until: null,
  last_error: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
});

const profiles: readonly AccountPoolProxyProfile[] = [
  { id: "office", name: "办公代理", proxy_url: "https://proxy.example.test:8443" },
];
const english = i18next.getFixedT("en");
const chinese = i18next.getFixedT("zh-CN");

describe("account pool lifecycle controls", () => {
  it("blocks account pool management for view-only roles", () => {
    expect(canManageAccountPool("proxy_admin", false)).toBe(true);
    expect(canManageAccountPool("proxy_admin_viewer", true)).toBe(false);
    expect(canManageAccountPool("Admin Viewer", true)).toBe(false);
  });

  it("blocks mutations while an environment is transitioning", () => {
    const pending = environment("validating");
    const deleting = environment("deleting");

    expect(canToggleEnvironment(pending)).toBe(false);
    expect(canConfigureEnvironment(pending)).toBe(false);
    expect(canDeleteEnvironment(pending)).toBe(true);
    expect(canDeleteEnvironment(deleting)).toBe(false);
    expect(canAuthorizeEnvironment(environment("awaiting_authorization"))).toBe(true);
    expect(canAuthorizeEnvironment({ ...environment("error"), authorization_flow: "direct_credential" })).toBe(false);
  });

  it("allows reauthorization on refresh failure or active access fallback while keeping safety guards", () => {
    const fallback = {
      enabled: true,
      active: true,
      failure_source: "refresh",
      reason: "temporary_access",
      expires_at: "2090-01-01T00:00:00Z",
      verified_models: ["gpt-4o"],
    };
    const cooldown = { ...environment("cooling_down"), access_token_fallback: fallback };
    const expired = {
      ...cooldown,
      access_token_fallback: { ...fallback, expires_at: "2000-01-01T00:00:00Z" },
    };
    expect(canAuthorizeEnvironment({ ...cooldown, status: "ready" })).toBe(true);
    expect(canAuthorizeEnvironment({ ...cooldown, status: "cooling_down" })).toBe(true);
    expect(canAuthorizeEnvironment({ ...cooldown, status: "disabled" })).toBe(true);
    expect(canAuthorizeEnvironment({ ...cooldown, status: "error" })).toBe(true);
    expect(canAuthorizeEnvironment(expired)).toBe(true);
    expect(canAuthorizeEnvironment({ ...expired, status: "ready" })).toBe(true);
    expect(canAuthorizeEnvironment({ ...expired, status: "validating" })).toBe(false);
    expect(canAuthorizeEnvironment({ ...expired, status: "provisioning" })).toBe(false);
    expect(canAuthorizeEnvironment({ ...expired, status: "deleting" })).toBe(false);
    expect(canAuthorizeEnvironment({ ...expired, configuration_pending: true })).toBe(false);
    expect(canAuthorizeEnvironment({ ...expired, authorization_flow: "direct_credential" })).toBe(false);
    expect(canAuthorizeEnvironment(environment("ready"))).toBe(true);
    expect(canAuthorizeEnvironment(environment("cooling_down"))).toBe(true);
    expect(isUrgentAuthorization(environment("ready"))).toBe(false);
    expect(isUrgentAuthorization(environment("cooling_down"))).toBe(false);
    expect(isUrgentAuthorization(cooldown)).toBe(true);
    expect(isUrgentAuthorization(environment("error"))).toBe(true);
    expect(isUrgentAuthorization(environment("awaiting_authorization"))).toBe(true);
    expect(canAuthorizeEnvironment({ ...environment("ready"), enabled: false })).toBe(false);
    expect(canAuthorizeEnvironment({ ...environment("ready"), manual_cooldown: true })).toBe(false);
    expect(canAuthorizeEnvironment(environment("disabled"))).toBe(false);
    expect(canAuthorizeEnvironment({ ...environment("ready"), supplier: "kimi" })).toBe(false);
    const refresh = {
      running: false,
      save_pending: false,
      last_result: "rejected",
      schedule_reason: "reauthorization_required",
    };
    expect(canAuthorizeEnvironment({ ...environment("ready"), credential_refresh: refresh })).toBe(true);
    expect(isUrgentAuthorization({ ...environment("ready"), credential_refresh: refresh })).toBe(true);
    expect(canAuthorizeEnvironment({ ...environment("cooling_down"), credential_refresh: refresh })).toBe(true);
    expect(
      canAuthorizeEnvironment({
        ...environment("ready"),
        credential_refresh: { ...refresh, last_result: "unknown_outcome", schedule_reason: "refresh_outcome_unknown" },
      }),
    ).toBe(true);
    expect(
      canAuthorizeEnvironment({
        ...cooldown,
        credential_refresh: { ...refresh, save_pending: true },
      }),
    ).toBe(false);
    expect(
      canAuthorizeEnvironment({
        ...environment("error"),
        credential_refresh: { ...refresh, save_pending: true },
      }),
    ).toBe(false);
  });

  it("rejects missing, removed, and unsafe proxy profiles before saving", () => {
    expect(validateProxyProfileSelection(chinese, "profile", null, profiles)).toBe("请选择代理 Profile");
    expect(validateProxyProfileSelection(chinese, "profile", "missing", profiles)).toContain("已删除");
    expect(
      validateProxyProfileSelection(chinese, "profile", "office", [
        { id: "office", name: "办公代理", proxy_url: "ftp://proxy.example.test" },
      ]),
    ).toContain("仅支持 HTTP 或 HTTPS");
  });

  it("requires the current environment version in a valid update", () => {
    const current = environment("ready");
    const request = toUpdateRequest(current);

    expect(request.version).toBe(4);
    expect(validateAccountPoolUpdate(chinese, request, current, profiles)).toBeNull();
    expect(validateAccountPoolUpdate(chinese, { ...request, concurrency_limit: 0 }, current, profiles)).toBeNull();
    const invalidRequest: AccountPoolUpdateRequest = {
      ...request,
      version: 3,
      proxy_mode: "profile",
      proxy_profile_id: null,
    };
    expect(validateAccountPoolUpdate(chinese, invalidRequest, current, profiles)).toBe("请选择代理 Profile");
  });

  it("labels concurrency as an environment-wide limit", () => {
    expect(concurrencyLimitLabel(chinese)).toBe("环境总并发");
  });

  it("labels the most constrained quota window", () => {
    const current = environment("cooling_down");
    const withQuota = {
      ...current,
      quota: {
        observed_at: "2026-01-01T00:00:00Z",
        plan_type: "pro",
        windows: [
          {
            name: "Weekly",
            used_percent: 80,
            remaining_percent: 20,
            window_minutes: 10080,
            resets_at: "2026-01-08T00:00:00Z",
          },
          {
            name: "Monthly",
            used_percent: 95,
            remaining_percent: 5,
            window_minutes: 43200,
            resets_at: "2026-02-01T00:00:00Z",
          },
        ],
        balances: [],
      },
    };

    expect(mostConstrainedWindow(withQuota)?.name).toBe("Monthly");
    expect(formatQuota(chinese, mostConstrainedWindow(withQuota))).toBe("5%");
  });

  it("loads account pool labels from the active locale", () => {
    expect(statusLabel(english, "ready")).toBe("Ready");
    expect(statusLabel(chinese, "ready")).toBe("可用");
    expect(formatQuota(english, null)).toBe("Not observed yet");
    expect(formatQuota(chinese, null)).toBe("尚未观测");
  });

  it("formats exact quota amounts and provider window names", () => {
    const window = {
      name: "Tasks: Frequent",
      used_percent: 10,
      remaining_percent: 90,
      window_minutes: 10080,
      starts_at: "2026-01-01T00:00:00Z",
      resets_at: "2026-01-08T00:00:00Z",
      used: 2,
      total: 20,
      remaining: 18,
      unit: "tasks",
    };

    expect(formatQuotaAmounts(chinese, window, "zh-CN")).toBe("2 / 20 次");
    expect(quotaWindowLabel(chinese, window.name)).toBe("高频任务额度");
    expect(quotaWindowLabel(chinese, "Product: coding")).toBe("产品额度：coding");
    expect(quotaWindowLabel(chinese, "7 day Fable")).toBe("Fable 7 天额度");
    expect(quotaWindowLabel(chinese, "Codex Spark Weekly")).toBe("Codex Spark 周额度");
  });
});

it.each([
  [0, "0"],
  [999, "999"],
  [1200, "1.2K"],
  [1500000, "1.5M"],
  [2300000000, "2.3B"],
])("formats %i as %s", (value, expected) => {
  expect(formatCount(Number(value))).toBe(expected);
});
it("keeps full counts available", () => {
  expect(formatCount(1234567, false)).toBe("1,234,567");
});

it("marks old, failed, and elapsed quota snapshots stale without changing their values", () => {
  const now = new Date("2026-11-19T10:00:00Z").getTime();
  const quota = { observed_at: "2026-11-19T09:59:00Z", refresh_status: "complete" as const, windows: [], balances: [] };
  expect(quotaSnapshotIsStale(quota, now)).toBe(false);
  expect(quotaSnapshotIsStale(quota, now + 300_000)).toBe(true);
  expect(quotaSnapshotIsStale({ ...quota, refresh_status: "failed" }, now)).toBe(true);
  expect(quotaSnapshotIsStale({ ...quota, observed_at: null }, now)).toBe(false);
  expect(
    quotaSnapshotIsStale(
      {
        ...quota,
        windows: [
          {
            name: "5 hour",
            remaining_percent: 0,
            used_percent: 100,
            window_minutes: 300,
            resets_at: "2026-11-19T10:00:00Z",
          },
        ],
      },
      now,
    ),
  ).toBe(true);
});
