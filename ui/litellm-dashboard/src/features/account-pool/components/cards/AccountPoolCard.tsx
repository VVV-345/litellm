/** 本文件渲染单个号池环境卡片，负责展示状态与触发页面级操作。 */

import { ChevronDown, PlugZap, KeyRound, RefreshCw, ScrollText, ShieldCheck, SlidersHorizontal, Trash2, Settings2 } from "lucide-react";
import Link from "next/link";
import { memo, useId, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import type { TFunction } from "i18next";

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { pageHref } from "@/utils/migratedPages";

import {
  canAuthorizeEnvironment,
  canConfigureEnvironment,
  canDeleteEnvironment,
  canToggleEnvironment,
  isUrgentAuthorization,
} from "../../utils/AccountPoolPermissions";
import {
  displayedQuota,
  formatCount,
  formatDateTime,
  formatQuota,
  mostConstrainedWindow,
  statusLabel,
  statusVariant,
} from "../../utils/AccountPoolFormatters";
import { enabledModelPricesFromIndex } from "@/app/(dashboard)/models-and-endpoints/utils/enabledModelPrices";
import type { PriceRow } from "@/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog";
import type { CardEstimate } from "../../utils/cardReferenceSpend";
import type { ErrorStats } from "../../api/AccountPoolManagementApi";
import type { AccountPolicy, PolicyView } from "../../api/AccountPoolManagementApi";
import type {
  AccountPoolEnvironment,
  AccountPoolProxyGateway,
  AccountPoolProxyGatewayDelay,
  AccountPoolISPProbe,
} from "../../utils/AccountPoolTypes";
import { accountPoolFamilyKind } from "../../utils/AccountPoolTypes";
import { accountPoolLatency } from "../../utils/accountPoolLatency";
import { AccountPoolCardQuota } from "./AccountPoolCardQuota";
import { AccountPoolEmailRebinding } from "../credentials/AccountPoolEmailRebinding";
import { AccountPoolSupplierLogo } from "../providers/AccountPoolSupplierLogo";
import {
  accountPoolHiddenModelCount,
  accountPoolUsableModels,
  accountPoolVisibleModels,
} from "../../utils/accountPoolDashboardSelectors";

interface AccountPoolCardProps {
  accessToken?: string | null;
  environment: AccountPoolEnvironment;
  proxyGateway?: AccountPoolProxyGateway;
  proxyName?: string;
  proxyDelay?: AccountPoolProxyGatewayDelay;
  ispProbe?: AccountPoolISPProbe | null;
  onConfigure: (environment: AccountPoolEnvironment) => void;
  onEditPolicy?: (environment: AccountPoolEnvironment) => void;
  onEnabledChange: (environment: AccountPoolEnvironment, enabled: boolean) => void;
  onAuthorize: (environment: AccountPoolEnvironment) => void;
  onDelete: (environment: AccountPoolEnvironment) => void;
  onManageKey: (environment: AccountPoolEnvironment) => void;
  onTest?: (environment: AccountPoolEnvironment) => void;
  onQuotaReset?: (environment: AccountPoolEnvironment) => void;
  onRefreshCredentials?: (environment: AccountPoolEnvironment) => void;
  onVerifyAccess?: (environment: AccountPoolEnvironment) => void;
  onRefresh?: (environment: AccountPoolEnvironment) => void;
  refreshing?: boolean;
  onViewLogs?: (environment: AccountPoolEnvironment) => void;
  requestStats?: ErrorStats;
  referenceSpend?: CardEstimate;
  priceIndex?: ReadonlyMap<string, readonly PriceRow[]>;
  priceNotice?: string;
  compactNumbers?: boolean;
  tags?: string[];
  group?: string;
  policy?: PolicyView;
  disabled?: boolean;
}

const codexPolicySummary = (policy: NonNullable<AccountPolicy["codex"]>, t: TFunction): string => {
  const enabled = [
    policy.identity_fingerprint_mode !== "off" &&
      `${t("accountPool.policy.identity_fingerprint_mode")}: ${t(
        `accountPool.policy.options.${policy.identity_fingerprint_mode}`,
      )}`,
    policy.cli_only && t("accountPool.policy.cli_only"),
    policy.allow_app_server && t("accountPool.policy.allow_app_server"),
    policy.identity_confuse && t("accountPool.policy.identity_confuse"),
    policy.disable_codex_cloaking && t("accountPool.policy.disable_codex_cloaking"),
  ].filter(Boolean);
  return enabled.length > 0 ? enabled.join(" / ") : t("accountPool.policy.options.disabled");
};

const compatibleIdentitySummary = (
  policy: NonNullable<AccountPolicy["compatible_identity"]>,
  t: TFunction,
): string | null => {
  const enabled = [
    policy.stable_client_identity && t("accountPool.policy.stableClientIdentity"),
    policy.protect_user_identifiers &&
      (policy.custom_metadata_verified
        ? `${t("accountPool.policy.protectUserIdentifiers")} (${t("accountPool.policy.pseudonymsEnabled")})`
        : t("accountPool.policy.protectUserIdentifiers")),
  ].filter(Boolean);
  return enabled.length > 0 ? enabled.join(" / ") : null;
};

const latencyToneClass = (status: string, delay: number | null | undefined): string => {
  if (status !== "ok" || delay == null) return "text-muted-foreground";
  if (delay < 300) return "text-emerald-700 dark:text-emerald-400";
  if (delay < 800) return "text-amber-700 dark:text-amber-400";
  return "text-rose-700 dark:text-rose-400";
};

const healthToneClass = (status: AccountPoolEnvironment["status"]): string => {
  if (status === "ready") return "text-emerald-700 dark:text-emerald-400";
  if (status === "error") return "text-rose-700 dark:text-rose-400";
  return "";
};

const AccountPoolCardComponent = ({
  accessToken = null,
  environment,
  proxyGateway,
  proxyName,
  proxyDelay,
  ispProbe,
  onConfigure,
  onEditPolicy,
  onEnabledChange,
  onAuthorize,
  onDelete,
  onManageKey,
  onViewLogs,
  onTest,
  onQuotaReset,
  onRefreshCredentials,
  onVerifyAccess,
  onRefresh,
  refreshing = false,
  requestStats,
  referenceSpend,
  priceIndex,
  priceNotice,
  compactNumbers = true,
  tags = [],
  group,
  policy,
  disabled = false,
}: AccountPoolCardProps) => {
  const { t, i18n } = useTranslation();
  const titleId = useId();
  const latency = accountPoolLatency(proxyGateway, proxyDelay, ispProbe);
  const quotaWindow = mostConstrainedWindow(environment);
  const quota = displayedQuota(environment);
  const configuredPort = environment.proxy_profile_id?.match(/^clash-gateway-(\d+)$/)?.[1];
  const proxyPort = proxyGateway?.port ?? configuredPort;
  const proxyLabel = proxyPort
    ? t("accountPool.proxyGateways.assignment", {
        port: proxyPort,
        node: proxyGateway?.current_node ?? t("accountPool.proxyGateways.currentNodeUnknown"),
      })
    : environment.proxy_profile_id;
  const authorizationAction =
    environment.status === "awaiting_authorization"
      ? t("accountPool.continueAuthorization")
      : t("accountPool.reauthorize");
  const canAuthorize = canAuthorizeEnvironment(environment);
  const urgentAuthorize = isUrgentAuthorization(environment);
  const [confirmReauthorizeOpen, setConfirmReauthorizeOpen] = useState(false);
  const handleAuthorizeClick = () => {
    if (urgentAuthorize) {
      onAuthorize(environment);
      return;
    }
    setConfirmReauthorizeOpen(true);
  };
  const usableModels = accountPoolUsableModels(environment);
  const visibleModels = accountPoolVisibleModels(environment);
  const hiddenModelCount = accountPoolHiddenModelCount(environment);
  const family = accountPoolFamilyKind(environment);
  const showQuota =
    ["openai_codex", "glm", "opencode"].includes(family) ||
    quota.windows.length > 0 ||
    quota.balances.length > 0 ||
    quota.prepaid_balance != null ||
    Boolean(quota.observed_at) ||
    Boolean(quota.refresh_error);
  const showPlan = environment.supplier !== "openai_codex" && Boolean(environment.quota.plan_type);
  const showLabels = showPlan || Boolean(group) || tags.length > 0;
  const policyValues = policy?.policy;
  const completedRequests = (requestStats?.succeeded_requests ?? 0) + (requestStats?.failed_requests ?? 0);
  const successRate =
    completedRequests === 0 ? null : ((requestStats?.succeeded_requests ?? 0) / completedRequests) * 100;
  const concurrencyLimitLabel =
    environment.concurrency_limit === 0 ? t("accountPool.config.unlimited") : String(environment.concurrency_limit);
  const concurrencyDisplay =
    typeof environment.in_flight === "number"
      ? `${environment.in_flight} / ${concurrencyLimitLabel}`
      : concurrencyLimitLabel;
  const providerSummary = (() => {
    if (environment.supplier === "kimi" && !policyValues?.kimi) {
      return t("accountPool.policy.kimiDeviceIdAuto");
    }
    if (!policyValues) return null;
    if (environment.supplier === "openai_codex" && policyValues.codex) {
      return codexPolicySummary(policyValues.codex, t);
    }
    if (environment.supplier === "anthropic_claude" && policyValues.claude) {
      return `${t(`accountPool.policy.options.${policyValues.claude.fingerprint_profile}`)} / ${t(
        `accountPool.policy.options.${policyValues.claude.cloak_mode}`,
      )}`;
    }
    if (environment.supplier === "kimi") {
      if (!policyValues.kimi) return null;
      return `${t(`accountPool.policy.options.${policyValues.kimi.fingerprint_profile}`)} / ${t(
        "accountPool.policy.kimiDeviceIdAuto",
      )}`;
    }
    if (environment.supplier === "xai" && policyValues.xai) {
      return t(`accountPool.policy.options.${policyValues.xai.inject_x_search ? "enabled" : "disabled"}`);
    }
    if (environment.supplier === "google_antigravity" && policyValues.antigravity) {
      return `${t("accountPool.policy.sensitiveWordCount", {
        count: policyValues.antigravity.sensitive_words.length,
      })} / ${t(
        `accountPool.policy.options.${policyValues.antigravity.signature_cache_enabled ? "enabled" : "disabled"}`,
      )}`;
    }
    if (environment.supplier === "openai_compatible" && policyValues.compatible_identity) {
      return compatibleIdentitySummary(policyValues.compatible_identity, t);
    }
    return null;
  })();
  const healthLabel = (() => {
    if (environment.status === "ready") return t("accountPool.dashboard.healthy");
    if (environment.status === "error") return t("accountPool.dashboard.unhealthy");
    return t("accountPool.dashboard.checking");
  })();
  const spendUsd = (requestStats?.known_cost_requests ?? 0) > 0 ? requestStats?.total_cost_usd : null;
  const unitPrices = useMemo(
    () => (priceIndex ? enabledModelPricesFromIndex([environment], priceIndex) : []),
    [environment, priceIndex],
  );
  const formatReferenceCurrency = (currency: string, amount: number) => {
    const symbols: Record<string, string> = { CNY: "¥", USD: "$" };
    const symbol = symbols[currency] ?? `${currency} `;
    const formatted =
      amount > 0 && amount < 0.01
        ? amount.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 })
        : amount.toFixed(2);
    return `${symbol}${formatted}`;
  };
  const unpriced = Math.max(
    0,
    (requestStats?.succeeded_requests ?? requestStats?.total_requests ?? 0) - (referenceSpend?.requests ?? 0),
  );
  const estimateAmounts = Array.from(referenceSpend?.totals ?? [], ([currency, amount]) =>
    formatReferenceCurrency(currency, amount),
  ).join(" · ");
  const showSpendLine = !estimateAmounts || (spendUsd != null && spendUsd > 0);
  const spendAmount =
    spendUsd == null
      ? t("accountPool.stats.costUnavailable")
      : `$${
          spendUsd > 0 && spendUsd < 0.01
            ? spendUsd.toLocaleString("en-US", { maximumSignificantDigits: 6 })
            : spendUsd.toFixed(2)
        }`;
  const failoverDisabled = policyValues?.routing?.fallback_enabled === false;
  const latencyTone = latencyToneClass(latency.status, latency.delay);
  return (
    <Card
      className="@container/card min-w-0 gap-3 border-border/80 shadow-xs transition-[border-color,box-shadow] duration-150 hover:border-primary/30 hover:shadow-sm [--card-spacing:--spacing(4)]"
      data-testid={`account-pool-card-${environment.id}`}
    >
      <CardHeader className="grid-cols-1 gap-2.5">
        <div className="flex min-w-0 items-start justify-between gap-3 pr-8 @max-xs/card:flex-col">
          <div className="flex min-w-0 items-start gap-3">
            <div className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg border border-border/70 bg-muted/30">
              <AccountPoolSupplierLogo supplier={family} className="size-5 shrink-0" />
            </div>
            <div className="min-w-0">
              <CardTitle id={titleId} className="text-base font-semibold leading-6 tracking-tight [overflow-wrap:anywhere]">
                {environment.name}
              </CardTitle>
              <p className="mt-0.5 text-xs text-muted-foreground [overflow-wrap:anywhere]">
                {t(`accountPool.channel.${environment.channel}`)} · {t(`accountPool.supplier.${family}`)}
              </p>
              {environment.oauth_verification_pending && (
                <p className="mt-1.5 text-xs text-amber-700 dark:text-amber-400" role="status">
                  {environment.oauth_model_check_deferred
                    ? t("accountPool.oauthModelCheckDeferred")
                    : t("accountPool.oauthVerificationPending")}
                </p>
              )}
              {environment.configuration_pending && (
                <p className="mt-1.5 text-xs text-muted-foreground" role="status">
                  {t("accountPool.configurationSyncing")}
                </p>
              )}
              {environment.status === "awaiting_authorization" && (
                <p className="mt-1.5 text-xs text-muted-foreground" role="status">
                  {t("accountPool.preAuthorizationProxyHint")}
                </p>
              )}
            </div>
          </div>
          <div className="flex shrink-0 flex-col items-end gap-1.5 @max-xs/card:flex-row @max-xs/card:flex-wrap @max-xs/card:items-center">
            <Badge variant={statusVariant(environment.status)}>{statusLabel(t, environment.status)}</Badge>
            {failoverDisabled && (
              <Badge
                variant="outline"
                className="border-amber-500/50 bg-amber-500/10 text-amber-800 dark:text-amber-300"
                title={t("accountPool.policy.failoverOffHint")}
              >
                {t("accountPool.policy.failoverOffBadge")}
              </Badge>
            )}
            <Link href={pageHref("policy-center")} className="text-xs text-muted-foreground underline underline-offset-2 hover:text-foreground">
              {(policy?.version ?? 0) > 0
                ? t("accountPool.policy.independentBadge", { version: policy?.version })
                : t("accountPool.policy.inheritedBadge")}
            </Link>
          </div>
        </div>
        <details className="group/prices rounded-lg bg-muted/40 text-xs tabular-nums [overflow-wrap:anywhere]">
          <summary className="flex min-h-11 cursor-pointer list-none flex-wrap items-center gap-x-2 gap-y-1 rounded-lg px-3 py-2 hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring">
            <span className="grid min-w-0 gap-1">
              {showSpendLine && <span>{t("accountPool.spendUsed", { amount: spendAmount })}</span>}
              <span className={estimateAmounts ? "font-semibold" : "text-muted-foreground"}>
                {t("accountPool.referenceSpend", { amount: estimateAmounts || t("accountPool.stats.costUnavailable") })}
                {unpriced > 0 && ` · ${t("accountPool.unpricedRequests", { count: unpriced })}`}
              </span>
            </span>
            <span className="ml-auto inline-flex items-center gap-1 text-muted-foreground">
              {unitPrices.length > 0 && t("models.enabledPrices.title")}
              <ChevronDown aria-hidden="true" className="size-4 shrink-0 group-open/prices:rotate-180" />
            </span>
          </summary>
          <div className="grid gap-2 border-t border-border/60 px-3 py-2 leading-5">
            <p className="text-muted-foreground">{t("accountPool.referenceSpendHint")}</p>
            {unitPrices.map(({ key, model, prices }) => (
              <div key={key}>
                <strong>{model}</strong>
                {prices.length === 0 ? ` · ${priceNotice ?? t("models.enabledPrices.unpriced")}` : prices.map((price, i) => (
                  <div key={i}>
                    {price.currency} / 1M · {t("models.catalog.input")} {price.input ?? "—"} · {t("models.catalog.cache")} {price.cache ?? "—"} · {t("models.catalog.output")} {price.output ?? "—"} {price.tier}
                  </div>
                ))}
              </div>
            ))}
          </div>
        </details>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <span>{t("accountPool.enabled")}</span>
            <Switch
              checked={environment.enabled}
              onCheckedChange={(checked) => onEnabledChange(environment, checked === true)}
              disabled={disabled || !canToggleEnvironment(environment)}
              aria-label={t("accountPool.enableEnvironment", { name: environment.name })}
            />
          </div>
          <div className="flex flex-wrap justify-between gap-0.5 rounded-lg border border-border/60 bg-muted/25 p-0.5 @max-sm/card:w-full">
            {onRefresh && (
              <SimpleTooltip content={t("accountPool.refresh")}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  onClick={() => onRefresh(environment)}
                  disabled={disabled || refreshing}
                  aria-label={`${t("accountPool.refresh")} ${environment.name}`}
                >
                  <RefreshCw className={refreshing ? "animate-spin" : undefined} />
                </Button>
              </SimpleTooltip>
            )}
            {onTest && (
              <SimpleTooltip content={t("accountPool.modelTest.short")}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  onClick={() => onTest(environment)}
                  disabled={disabled || !environment.enabled || usableModels.length === 0}
                  aria-label={t("accountPool.modelTest.title", { name: environment.name })}
                >
                  <PlugZap />
                </Button>
              </SimpleTooltip>
            )}
            <SimpleTooltip content={t("accountPool.keys.manageShort")}>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                onClick={() => onManageKey(environment)}
                disabled={disabled}
                aria-label={t("accountPool.keys.manage", { name: environment.name })}
              >
                <KeyRound />
              </Button>
            </SimpleTooltip>
            <SimpleTooltip content={t("accountPool.configure")}>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                onClick={() => onConfigure(environment)}
                disabled={disabled || !canConfigureEnvironment(environment)}
                aria-label={t("accountPool.configureEnvironment", { name: environment.name })}
              >
                <Settings2 />
              </Button>
            </SimpleTooltip>
            {onEditPolicy && (
              <SimpleTooltip content={t("accountPool.policy.manageShort")}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  onClick={() => onEditPolicy(environment)}
                  disabled={disabled}
                  aria-label={t("accountPool.policy.manage", { name: environment.name })}
                >
                  <SlidersHorizontal />
                </Button>
              </SimpleTooltip>
            )}
            <SimpleTooltip content={t("accountPool.delete")}>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                onClick={() => onDelete(environment)}
                disabled={disabled || !canDeleteEnvironment(environment)}
                aria-label={t("accountPool.deleteEnvironment", { name: environment.name })}
              >
                <Trash2 />
              </Button>
            </SimpleTooltip>
          </div>
        </div>
      </CardHeader>
      <CardContent className="grid grid-cols-1 gap-3 text-sm [overflow-wrap:anywhere]">
        {showQuota && (
          <AccountPoolCardQuota
            environment={environment}
            maxAgeSeconds={policyValues?.routing?.quota_snapshot_max_age}
          />
        )}
        {(environment.manual_cooldown || environment.cooldown_until) && (
          <p
            role="status"
            className="rounded-lg border border-amber-500/35 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-800 dark:text-amber-300"
          >
            {environment.manual_cooldown ? t("accountPool.config.manualCooldown") : t("accountPool.status.cooling_down")}
            {environment.cooldown_until ? ` · ${formatDateTime(environment.cooldown_until, i18n.language)}` : ""}
          </p>
        )}
        {!showQuota &&
          (environment.model_cooldowns ?? []).map((cooldown) => (
            <p
              key={cooldown.model}
              role="status"
              className="break-words rounded-lg border border-amber-500/35 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-800 dark:text-amber-300"
            >
              {t("accountPool.quotas.modelCooldown", {
                model: cooldown.model,
                time: formatDateTime(cooldown.retry_at, i18n.language),
              })}
            </p>
          ))}
        {environment.access_token_fallback?.active && (
          <p
            role="status"
            className="rounded-lg border border-amber-500/35 bg-amber-500/10 px-2.5 py-1.5 text-xs font-medium text-amber-800 dark:text-amber-300"
          >
            {t("accountPool.credential.temporary")}
          </p>
        )}
        {environment.access_token_fallback?.enabled &&
          environment.access_token_fallback.failure_source === "refresh" && (
            <p className="text-xs text-muted-foreground">
              {t("accountPool.cardUi.fallbackVerifiedOnlyHint")}
            </p>
          )}
        {environment.credential_refresh?.access_expires_at && (
          <p className="text-xs tabular-nums text-muted-foreground">
            {t("accountPool.credential.expires")}:{" "}
            {formatDateTime(environment.credential_refresh.access_expires_at, i18n.language)}
          </p>
        )}
        {environment.credential_refresh &&
          ["failed", "rejected", "unknown_outcome", "save_pending", "binding_unconfirmed"].includes(
            environment.credential_refresh.last_result ?? "",
          ) && (
            <p
              role="status"
              className="rounded-lg border border-destructive/35 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive"
            >
              {t(`accountPool.credential.result.${environment.credential_refresh.last_result}`)}
            </p>
          )}
        {environment.last_error && (
          <p className="break-words rounded-lg border border-destructive/35 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive">
            {environment.last_error}
          </p>
        )}
        <div role="group" aria-label={t("ui.Actions")} className="flex flex-wrap gap-2">
          {canAuthorize && (
            <Button
              type="button"
              size="sm"
              variant={urgentAuthorize ? "default" : "outline"}
              disabled={disabled}
              onClick={handleAuthorizeClick}
            >
              <ShieldCheck aria-hidden="true" />
              {authorizationAction}
            </Button>
          )}
          {onViewLogs && (
            <Button variant="secondary" size="sm" aria-describedby={titleId} onClick={() => onViewLogs(environment)}>
              <ScrollText aria-hidden="true" />
              {t("accountPool.logs.cardLogs")}
            </Button>
          )}
          {environment.supplier === "openai_codex" && onRefreshCredentials && (
            <Button
              size="sm"
              variant="outline"
              disabled={disabled || !environment.enabled || environment.credential_refresh?.running}
              onClick={() => onRefreshCredentials(environment)}
            >
              {t("accountPool.credential.refresh")}
            </Button>
          )}
          {environment.supplier === "openai_codex" &&
            onVerifyAccess &&
            policyValues?.codex?.allow_valid_access_after_refresh_failure && (
              <Button
                size="sm"
                variant="outline"
                disabled={disabled || !environment.enabled}
                onClick={() => onVerifyAccess(environment)}
              >
                {t("accountPool.credential.verify")}
              </Button>
            )}
          {(environment.supplier === "openai_codex" || family === "glm") && onQuotaReset && (
            <Button size="sm" variant="outline" disabled={disabled} onClick={() => onQuotaReset(environment)}>
              {t("accountPool.quotaReset.action")}
            </Button>
          )}
          {accessToken &&
            environment.supplier === "openai_codex" &&
            environment.authorization_flow === "browser_oauth" && (
              <AccountPoolEmailRebinding accessToken={accessToken} environment={environment} />
            )}
        </div>
        <div className="grid gap-1.5 rounded-lg border border-border/60 bg-muted/20 px-3 py-2">
          <div className="min-w-0">
            <p className="text-xs text-muted-foreground">{t("accountPool.config.outboundProxy")}</p>
            <p className="mt-0.5 break-words text-sm font-medium">
              {proxyLabel && proxyPort ? proxyLabel : proxyName || proxyLabel || t("accountPool.config.defaultGateway")}
            </p>
          </div>
          <div
            className="flex items-center justify-between gap-2 border-t border-border/50 pt-1.5 text-xs"
            title={latency.checkedAt ? formatDateTime(latency.checkedAt, i18n.language) : undefined}
          >
            <span className="text-muted-foreground">{t("accountPool.nodeLatency.label")}</span>
            <span className={`font-medium tabular-nums ${latencyTone}`}>
              {latency.status === "ok" ? `${latency.delay} ms` : t(`accountPool.nodeLatency.${latency.status}`)}
            </span>
          </div>
        </div>
        <div className="grid grid-cols-2 gap-2 @sm/card:grid-cols-4">
          <div className="rounded-lg bg-muted/25 px-2.5 py-2">
            <p className="text-[11px] text-muted-foreground">{t("accountPool.cardUi.failedRequests")}</p>
            <p
              className={`mt-1 font-semibold tabular-nums ${
                (requestStats?.failed_requests ?? 0) > 0 ? "text-rose-700 dark:text-rose-400" : ""
              }`}
            >
              {requestStats ? formatCount(requestStats.failed_requests, compactNumbers) : "-"}
            </p>
          </div>
          <div className="rounded-lg bg-muted/25 px-2.5 py-2">
            <p className="text-[11px] text-muted-foreground">Tokens</p>
            <p className="mt-1 font-semibold tabular-nums">
              {requestStats ? formatCount(requestStats.input_tokens + requestStats.output_tokens, compactNumbers) : "-"}
            </p>
          </div>
          <div className="rounded-lg bg-muted/25 px-2.5 py-2">
            <p className="text-[11px] text-muted-foreground">{t("accountPool.dashboard.requests")}</p>
            <p className="mt-1 font-semibold tabular-nums">
              {requestStats ? formatCount(requestStats.total_requests, compactNumbers) : "-"}
            </p>
          </div>
          <div className="rounded-lg bg-muted/25 px-2.5 py-2">
            <p className="text-[11px] text-muted-foreground">{t("accountPool.config.concurrencyLimit")}</p>
            <p className="mt-1 font-semibold tabular-nums">{concurrencyDisplay}</p>
          </div>
          <div className="rounded-lg bg-muted/25 px-2.5 py-2">
            <p className="text-[11px] text-muted-foreground">{t("accountPool.dashboard.cardSuccessRate")}</p>
            <p className="mt-1 font-semibold tabular-nums">{successRate === null ? "-" : `${successRate.toFixed(1)}%`}</p>
          </div>
          <div className="rounded-lg bg-muted/25 px-2.5 py-2">
            <p className="text-[11px] text-muted-foreground">{t("accountPool.dashboard.health")}</p>
            <p className={`mt-1 font-semibold ${healthToneClass(environment.status)}`}>
              {healthLabel}
            </p>
          </div>
          {environment.supplier !== "openai_codex" && (
            <>
              <div className="rounded-lg bg-muted/25 px-2.5 py-2">
                <p className="text-[11px] text-muted-foreground">{t("accountPool.remainingQuota")}</p>
                <p className="mt-1 font-semibold tabular-nums">{formatQuota(t, quotaWindow)}</p>
              </div>
              <div className="rounded-lg bg-muted/25 px-2.5 py-2">
                <p className="text-[11px] text-muted-foreground">{t("accountPool.nextReset")}</p>
                <p className="mt-1 font-semibold tabular-nums">{formatDateTime(quotaWindow?.resets_at, i18n.language)}</p>
              </div>
            </>
          )}
          {environment.supplier === "xai" &&
            environment.quota.has_grok_code_access !== null &&
            environment.quota.has_grok_code_access !== undefined && (
              <div className="rounded-lg bg-muted/25 px-2.5 py-2">
                <p className="text-[11px] text-muted-foreground">{t("accountPool.grokCodeAccess")}</p>
                <p className="mt-1 font-semibold">
                  {t(environment.quota.has_grok_code_access ? "accountPool.available" : "accountPool.unavailable")}
                </p>
              </div>
            )}
        </div>
        <details className="min-w-0 border-t pt-2">
          <summary className="cursor-pointer text-xs text-muted-foreground focus-visible:outline-2">
            {t("accountPool.credential.details")}
          </summary>
          <div className="mt-3 grid min-w-0 gap-3">
            <p className="break-all text-xs text-muted-foreground">ID: {environment.id}</p>
            <p className="text-xs text-muted-foreground">
              {t("accountPool.config.versions", {
                desired: environment.desired_configuration_version ?? 0,
                observed: environment.observed_configuration_version ?? 0,
              })}
            </p>
            {environment.credential_refresh && (
              <dl className="grid gap-1 text-xs">
                <dt>{t("accountPool.credential.next")}</dt>
                <dd>
                  {t(
                    `accountPool.credential.schedule.${environment.credential_refresh.schedule_reason ?? "unavailable"}`,
                  )}
                  {environment.credential_refresh.next_refresh_at &&
                    ` · ${formatDateTime(environment.credential_refresh.next_refresh_at, i18n.language)}`}
                </dd>
                <dt>{t("accountPool.credential.last")}</dt>
                <dd>
                  {t(`accountPool.credential.result.${environment.credential_refresh.last_result ?? "unknown"}`)} ·{" "}
                  {formatDateTime(
                    environment.credential_refresh.last_attempt_at ?? environment.credential_refresh.last_success_at,
                    i18n.language,
                  )}
                </dd>
              </dl>
            )}
            {showLabels && (
              <div className="flex flex-wrap gap-1.5">
                {showPlan && <Badge variant="outline">{environment.quota.plan_type}</Badge>}
                {group && <Badge variant="secondary">{group}</Badge>}
                {tags.map((tag) => (
                  <Badge key={tag} variant="outline">
                    {tag}
                  </Badge>
                ))}
              </div>
            )}
            <p className="border-t border-border pt-2 text-xs text-muted-foreground">
              {t("accountPool.cardUi.routingManagedInLiteLLM")}
            </p>
            {providerSummary && (
              <div className="grid gap-1 border-t border-border pt-2">
                <p className="text-xs text-muted-foreground">{t("accountPool.policy.providerSummary")}</p>
                <p className="font-medium">{providerSummary}</p>
              </div>
            )}
            <div>
              <p className="text-xs text-muted-foreground">{t("accountPool.availableModels")}</p>
              <div className="mt-2 flex flex-wrap gap-1.5">
                {usableModels.length > 0 ? (
                  <>
                    {visibleModels.map((model) => (
                      <Badge key={model} variant="outline">
                        {model}
                      </Badge>
                    ))}
                    {hiddenModelCount > 0 && (
                      <Badge
                        variant="secondary"
                        title={usableModels.slice(3).join("\n")}
                        aria-label={t("accountPool.dashboard.moreModels", { count: hiddenModelCount })}
                      >
                        +{hiddenModelCount}
                      </Badge>
                    )}
                  </>
                ) : (
                  <span className="text-muted-foreground">{t("accountPool.noEnabledModels")}</span>
                )}
              </div>
            </div>
          </div>
        </details>
      </CardContent>
      {canAuthorize && !urgentAuthorize && (
        <AlertDialog open={confirmReauthorizeOpen} onOpenChange={setConfirmReauthorizeOpen}>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>{t("accountPool.confirmReauthorizeTitle")}</AlertDialogTitle>
              <AlertDialogDescription>
                {t("accountPool.confirmReauthorizeDescription", { name: environment.name })}
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel disabled={disabled}>{t("accountPool.cancel")}</AlertDialogCancel>
              <AlertDialogAction
                disabled={disabled}
                onClick={() => {
                  setConfirmReauthorizeOpen(false);
                  onAuthorize(environment);
                }}
              >
                {t("accountPool.confirmReauthorize")}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      )}
    </Card>
  );
};

export const AccountPoolCard = memo(AccountPoolCardComponent);
