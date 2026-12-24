/** 按职责分类编辑路由、卡内默认和运行参数，保留各分组的未保存草稿。 */
"use client";

import { AdminOnlyNotice } from "@/components/shared/AdminOnlyNotice";
import { ConfirmActionDialog } from "@/components/shared/ConfirmActionDialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { getCallbacksCall, setCallbacksCall } from "@/components/networking";
import { RuntimeConfigDialog } from "@/components/Settings/RuntimeSettings/RuntimeConfigDialog";
import RuntimeSettings from "@/components/Settings/RuntimeSettings/RuntimeSettings";
import { RuntimePolicyDialog } from "@/components/Settings/RuntimeSettings/RuntimePolicyDialog";
import type { RuntimeSettingsCategory } from "@/components/Settings/RuntimeSettings/RuntimeSettingsSection";
import {
  AccountPoolRoutingFields,
  accountPoolRoutingValue,
} from "@/components/router_settings/AccountPoolRoutingFields";
import useAuthorized from "@/app/(dashboard)/hooks/useAuthorized";
import {
  getAccountPoolRoutingStatus,
  getAccountPoolSettings,
  resetAccountPolicy,
  updateAccountPoolSettings,
  type AccountPoolRoutingStatus,
  type AccountPoolSettingsView,
  type PolicyView,
} from "@/features/account-pool/api/AccountPoolManagementApi";
import { accountPoolPolicyOptions } from "@/features/account-pool/hooks/accountPoolOptions";
import { accountPoolQueryKeys } from "@/features/account-pool/hooks/accountPoolQueryKeys";
import { useAccountPoolQuery } from "@/features/account-pool/hooks/useAccountPoolQuery";
import { canManageAccountPool } from "@/features/account-pool/utils/AccountPoolPermissions";
import { accountPoolFamilyKind, type AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import { AccountPoolSupplierLogo } from "@/features/account-pool/components/providers/AccountPoolSupplierLogo";
import { toast } from "@/lib/toast";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  Gauge,
  KeyRound,
  Layers3,
  ListFilter,
  Network,
  Route,
  Settings2,
  SlidersHorizontal,
  Waves,
  type LucideIcon,
} from "lucide-react";
import { useMemo, useState } from "react";
import { useSearchParams } from "next/navigation";
import { useTranslation } from "react-i18next";
import { AccountPoolWorkspace } from "@/features/account-pool/components/shared/AccountPoolWorkspace";

const REASON_KEYS = new Map<string, string>([
  ["model_cooldown", "policyCenter.reasons.model_cooldown"],
  ["subscription_expired", "policyCenter.reasons.subscription_expired"],
  ["quota_exhausted", "policyCenter.reasons.quota_exhausted"],
  ["quota_snapshot_missing", "policyCenter.reasons.quota_snapshot_missing"],
  ["quota_snapshot_expired", "policyCenter.reasons.quota_snapshot_expired"],
]);

const FRESHNESS_KEYS = new Map<string, string>([
  ["fresh", "policyCenter.freshness.fresh"],
  ["stale", "policyCenter.freshness.stale"],
  ["expired", "policyCenter.freshness.expired"],
  ["missing", "policyCenter.freshness.missing"],
]);

const GATE_KEYS = new Map<string, string>([
  ["model_cooldown", "policyCenter.gates.model_cooldown"],
  ["subscription", "policyCenter.gates.subscription"],
  ["quota", "policyCenter.gates.quota"],
  ["freshness", "policyCenter.gates.freshness"],
]);

type DefaultsDraft = {
  quota_reserve_percent: string;
  quota_reserve_5h_percent: string;
  quota_reserve_weekly_percent: string;
  quota_snapshot_max_age: string;
};

const draftFrom = (view: AccountPoolSettingsView): DefaultsDraft => ({
  quota_reserve_percent: String(view.values.quota_reserve_percent ?? 0),
  quota_reserve_5h_percent:
    view.values.quota_reserve_5h_percent === null || view.values.quota_reserve_5h_percent === undefined
      ? ""
      : String(view.values.quota_reserve_5h_percent),
  quota_reserve_weekly_percent:
    view.values.quota_reserve_weekly_percent === null || view.values.quota_reserve_weekly_percent === undefined
      ? ""
      : String(view.values.quota_reserve_weekly_percent),
  quota_snapshot_max_age: String(view.values.quota_snapshot_max_age ?? 300),
});

const integer = (value: string, fallback: number): number => {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
};

const optionalInteger = (value: string): number | null => (value.trim() === "" ? null : integer(value, 0));

type SettingsCategory = { value: RuntimeSettingsCategory; labelKey: string; icon: LucideIcon };

const routingCategories: readonly SettingsCategory[] = [
  { value: "common", icon: Settings2, labelKey: "policyCenter.tabs.common" },
  { value: "access", icon: KeyRound, labelKey: "policyCenter.tabs.access" },
  { value: "network", icon: Network, labelKey: "policyCenter.tabs.network" },
  { value: "quota", icon: Gauge, labelKey: "policyCenter.tabs.quota" },
];

const runtimeCategories: readonly SettingsCategory[] = [
  { value: "streaming", icon: Waves, labelKey: "policyCenter.tabs.streaming" },
  { value: "advanced", icon: SlidersHorizontal, labelKey: "policyCenter.tabs.advanced" },
  { value: "payload", icon: ListFilter, labelKey: "policyCenter.tabs.payload" },
];

function PolicyDefaultsForm({
  view,
  accessToken,
  onSaved,
}: {
  view: AccountPoolSettingsView;
  accessToken: string;
  onSaved: () => Promise<void>;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState<DefaultsDraft>(() => draftFrom(view));
  const [saving, setSaving] = useState(false);
  const update = (field: keyof DefaultsDraft, value: string) => setDraft((current) => ({ ...current, [field]: value }));

  const save = async () => {
    setSaving(true);
    try {
      await updateAccountPoolSettings(
        accessToken,
        {
          version: view.version,
          values: {
            ...view.values,
            quota_reserve_percent: integer(draft.quota_reserve_percent, 0),
            quota_reserve_5h_percent: optionalInteger(draft.quota_reserve_5h_percent),
            quota_reserve_weekly_percent: optionalInteger(draft.quota_reserve_weekly_percent),
            quota_snapshot_max_age: integer(draft.quota_snapshot_max_age, 300),
          },
        },
        "policy",
      );
      await onSaved();
      toast.success(t("policyCenter.defaults.saved"));
    } catch {
      toast.error(t("policyCenter.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="grid gap-4">
      <div className="grid gap-4 md:grid-cols-2">
        <div className="space-y-2">
          <Label htmlFor="quota-reserve">{t("policyCenter.defaults.quotaReserve")}</Label>
          <Input
            id="quota-reserve"
            type="number"
            min={0}
            max={100}
            value={draft.quota_reserve_percent}
            onChange={(event) => update("quota_reserve_percent", event.target.value)}
          />
          <p className="text-xs text-muted-foreground">{t("policyCenter.defaults.quotaReserveHelp")}</p>
        </div>
        <div className="space-y-2">
          <Label htmlFor="snapshot-max-age">{t("policyCenter.defaults.snapshotMaxAge")}</Label>
          <Input
            id="snapshot-max-age"
            type="number"
            min={10}
            value={draft.quota_snapshot_max_age}
            onChange={(event) => update("quota_snapshot_max_age", event.target.value)}
          />
          <p className="text-xs text-muted-foreground">{t("policyCenter.defaults.snapshotMaxAgeHelp")}</p>
        </div>
        <div className="space-y-2">
          <Label htmlFor="quota-reserve-5h">{t("policyCenter.defaults.quotaReserve5h")}</Label>
          <Input
            id="quota-reserve-5h"
            type="number"
            min={0}
            max={100}
            placeholder={t("policyCenter.defaults.inheritPlaceholder")}
            value={draft.quota_reserve_5h_percent}
            onChange={(event) => update("quota_reserve_5h_percent", event.target.value)}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="quota-reserve-weekly">{t("policyCenter.defaults.quotaReserveWeekly")}</Label>
          <Input
            id="quota-reserve-weekly"
            type="number"
            min={0}
            max={100}
            placeholder={t("policyCenter.defaults.inheritPlaceholder")}
            value={draft.quota_reserve_weekly_percent}
            onChange={(event) => update("quota_reserve_weekly_percent", event.target.value)}
          />
        </div>
      </div>
      <div>
        <Button onClick={save} disabled={saving}>
          {saving ? t("policyCenter.defaults.saving") : t("policyCenter.defaults.save")}
        </Button>
      </div>
    </div>
  );
}

function RoutingStatusPanel({
  cards,
  accessToken,
}: {
  cards: { id: string; name: string; enabled_models: string[] }[];
  accessToken: string;
}) {
  const { t } = useTranslation();
  const [cardId, setCardId] = useState("");
  const [model, setModel] = useState("");
  const [status, setStatus] = useState<AccountPoolRoutingStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const selected = cards.find((card) => card.id === cardId);
  const models = selected?.enabled_models ?? [];

  const selectCard = (value: string | null) => {
    if (!value) return;
    setCardId(value);
    setStatus(null);
    setModel(cards.find((card) => card.id === value)?.enabled_models[0] ?? "");
  };

  const inspect = async () => {
    if (!cardId || !model) {
      setError(t("policyCenter.routingStatus.missingInputs"));
      return;
    }
    setLoading(true);
    setError(null);
    try {
      setStatus(await getAccountPoolRoutingStatus(accessToken, cardId, model));
    } catch {
      setStatus(null);
      setError(t("policyCenter.routingStatus.unavailable"));
    } finally {
      setLoading(false);
    }
  };

  const reasonText = (reason: string | null | undefined): string => {
    if (!reason) return "";
    const key = REASON_KEYS.get(reason);
    return key ? t(key) : reason;
  };
  const freshnessText = (detail: string | null | undefined): string => {
    if (!detail) return t("policyCenter.routingStatus.unknown");
    const key = FRESHNESS_KEYS.get(detail);
    return key ? t(key) : detail;
  };
  const gateText = (gate: string): string => {
    const key = GATE_KEYS.get(gate);
    return key ? t(key) : gate;
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle>{t("policyCenter.routingStatus.title")}</CardTitle>
        <CardDescription>{t("policyCenter.routingStatus.description")}</CardDescription>
      </CardHeader>
      <CardContent className="grid gap-4">
        <div className="grid gap-3 md:grid-cols-[1fr_1fr_auto]">
          <Select value={cardId} onValueChange={selectCard}>
            <SelectTrigger className="w-full">
              <SelectValue placeholder={t("policyCenter.routingStatus.selectCard")} />
            </SelectTrigger>
            <SelectContent>
              {cards.map((card) => (
                <SelectItem key={card.id} value={card.id}>
                  {card.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Input
            list="routing-status-models"
            placeholder={t("policyCenter.routingStatus.modelPlaceholder")}
            value={model}
            onChange={(event) => setModel(event.target.value)}
          />
          <datalist id="routing-status-models">
            {models.map((name) => (
              <option key={name} value={name} />
            ))}
          </datalist>
          <Button onClick={inspect} disabled={loading}>
            {loading ? t("policyCenter.routingStatus.checking") : t("policyCenter.routingStatus.check")}
          </Button>
        </div>
        {error && <p className="text-sm text-destructive">{error}</p>}
        {status && (
          <div className="grid gap-3 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant={status.eligible ? "default" : "destructive"}>
                {status.eligible ? t("policyCenter.routingStatus.eligible") : reasonText(status.reason)}
              </Badge>
              <span className="text-muted-foreground">
                {t("policyCenter.routingStatus.modelAge", {
                  model: status.resolved_model,
                  age:
                    status.age_seconds == null
                      ? t("policyCenter.routingStatus.unknown")
                      : t("policyCenter.routingStatus.ageSeconds", { seconds: Math.round(status.age_seconds) }),
                })}
              </span>
              <span className="text-muted-foreground">
                {t("policyCenter.routingStatus.sourceLabel", {
                  source: status.inherits_global
                    ? t("policyCenter.inheritGlobal")
                    : t("policyCenter.independentVersion", { version: status.policy_version }),
                })}
              </span>
              <span className="text-muted-foreground">
                {t("policyCenter.routingStatus.maxAgeGrace", {
                  maxAge: status.max_age_seconds,
                  grace: status.stale_grace_seconds,
                })}
              </span>
            </div>
            {status.windows.length > 0 && (
              <div className="grid gap-2">
                {status.windows.map((window, index) => (
                  <div
                    key={`${window.window_minutes ?? "unknown"}-${index}`}
                    className="flex flex-wrap items-center justify-between gap-2 rounded border px-3 py-2"
                  >
                    <span>
                      {window.window_minutes
                        ? t("policyCenter.routingStatus.windowMinutes", { minutes: window.window_minutes })
                        : t("policyCenter.routingStatus.generalWindow")}
                    </span>
                    <span className={window.tripped ? "text-destructive" : "text-muted-foreground"}>
                      {t("policyCenter.routingStatus.windowStats", {
                        remaining: window.remaining_percent.toFixed(1),
                        threshold: window.threshold_percent,
                        state: window.tripped
                          ? t("policyCenter.routingStatus.tripped")
                          : t("policyCenter.routingStatus.notTripped"),
                      })}
                    </span>
                  </div>
                ))}
              </div>
            )}
            <div className="grid gap-1 text-muted-foreground">
              {status.gates.map((gate) => {
                const isFreshness = gate.gate === "freshness";
                const resultText = isFreshness
                  ? `${freshnessText(gate.detail)}${t("policyCenter.routingStatus.infoOnlySuffix")}`
                  : t(gate.passed ? "policyCenter.routingStatus.passed" : "policyCenter.routingStatus.blocked");
                const detailText = !isFreshness && gate.detail ? ` (${gate.detail})` : "";
                return (
                  <span key={gate.gate}>
                    {t("policyCenter.routingStatus.gateLine", {
                      gate: gateText(gate.gate),
                      result: resultText,
                      detail: detailText,
                    })}
                  </span>
                );
              })}
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export default function PolicyCenterPage() {
  const { t } = useTranslation();
  const { accessToken, userId, userRole, isViewOnly } = useAuthorized();
  const canManage = canManageAccountPool(userRole, isViewOnly);
  const queryClient = useQueryClient();
  const section = useSearchParams()?.get("section") ?? "";
  const [routing, setRouting] = useState<ReturnType<typeof accountPoolRoutingValue> | null>(null);
  const [policyCard, setPolicyCard] = useState<AccountPoolEnvironment | null>(null);
  const [runtimeCard, setRuntimeCard] = useState<AccountPoolEnvironment | null>(null);
  const [pendingReset, setPendingReset] = useState<{ id: string; name: string } | null>(null);
  const environments = useAccountPoolQuery(accessToken, canManage, false);
  const policies = useQuery({ ...accountPoolPolicyOptions(accessToken), enabled: Boolean(accessToken && canManage) });
  const hasIdentity = Boolean(accessToken && userId && userRole);
  const routerConfigEnabled = hasIdentity && canManage;
  const settingsQuery = {
    queryKey: [...accountPoolQueryKeys.settings(accessToken), "policy-center"],
    queryFn: () => getAccountPoolSettings(accessToken as string),
    enabled: Boolean(accessToken && canManage),
    retry: false,
  };
  const routerConfigQuery = {
    queryKey: ["router-config", accessToken],
    queryFn: () => getCallbacksCall(accessToken as string, userId as string, userRole as string),
    enabled: routerConfigEnabled,
    retry: false,
  };
  const settings = useQuery(settingsQuery);
  const routerConfig = useQuery(routerConfigQuery);

  const cards = useMemo(() => environments.data ?? [], [environments.data]);
  const policyByCard = useMemo(() => {
    const map = new Map<string, PolicyView>();
    for (const policy of policies.data ?? []) map.set(policy.card_id, policy);
    return map;
  }, [policies.data]);
  const independent = cards.filter((card) => (policyByCard.get(card.id)?.version ?? 0) > 0);
  const inherited = cards.length - independent.length;
  const currentRouting = routing ?? accountPoolRoutingValue(routerConfig.data?.router_settings?.account_pool_routing);
  const routingCards = useMemo(
    () => cards.map((card) => ({ id: card.id, name: card.name, enabled_models: card.enabled_models })),
    [cards],
  );

  const saveRouting = async () => {
    if (!accessToken || !routerConfig.data) return;
    try {
      await setCallbacksCall(accessToken, {
        router_settings: {
          ...(routerConfig.data.router_settings ?? {}),
          account_pool_routing: currentRouting,
        },
      });
      toast.success(t("policyCenter.router.saved"));
      await queryClient.invalidateQueries({ queryKey: ["router-config", accessToken] });
    } catch {
      toast.error(t("policyCenter.saveFailed"));
    }
  };

  const resetPolicy = async (cardId: string) => {
    if (!accessToken) return;
    try {
      await resetAccountPolicy(accessToken, cardId);
      toast.success(t("policyCenter.cards.resetSuccess"));
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: accountPoolQueryKeys.policies(accessToken) }),
        queryClient.invalidateQueries({ queryKey: accountPoolQueryKeys.environmentsRoot }),
        queryClient.invalidateQueries({ queryKey: accountPoolQueryKeys.settings(accessToken) }),
      ]);
    } catch {
      toast.error(t("policyCenter.cards.resetFailed"));
    }
  };
  const confirmPendingReset = () => {
    if (!pendingReset) return;
    const target = pendingReset;
    setPendingReset(null);
    void resetPolicy(target.id);
  };

  if (!canManage) return <AdminOnlyNotice pageTitle={t("policyCenter.title")} />;
  if (!accessToken) return null;

  return (
    <div className="mx-auto grid w-full max-w-7xl gap-4 p-4 sm:p-6">
      <div>
        <h1 className="text-2xl font-semibold">{t("policyCenter.title")}</h1>
        <p className="mt-1 text-sm text-muted-foreground">{t("policyCenter.subtitle")}</p>
      </div>

      <p className="text-xs text-muted-foreground">
        {t("policyCenter.summary", { inherited, independent: independent.length })}
      </p>
      <AccountPoolWorkspace
        key={section}
        title={t("policyCenter.workspaceTitle")}
        defaultValue={section || "router"}
        defaultOpen={Boolean(section)}
        items={[
          {
            value: "router",
            icon: Route,
            label: t("policyCenter.tabs.router"),
            summary: t("policyCenter.tabs.routerSummary"),
            content: (
              <Card className="border-0 shadow-none">
                <CardHeader>
                  <CardTitle>{t("policyCenter.router.title")}</CardTitle>
                  <CardDescription>{t("policyCenter.router.description")}</CardDescription>
                </CardHeader>
                <CardContent className="grid gap-4">
                  {routerConfig.isLoading ? (
                    <p className="text-sm text-muted-foreground">{t("policyCenter.loading")}</p>
                  ) : (
                    <AccountPoolRoutingFields value={currentRouting} onChange={setRouting} />
                  )}
                  <div>
                    <Button onClick={saveRouting} disabled={!routerConfig.data}>
                      {t("policyCenter.router.save")}
                    </Button>
                  </div>
                </CardContent>
              </Card>
            ),
          },
          {
            value: "defaults",
            icon: Gauge,
            label: t("policyCenter.tabs.defaults"),
            summary: t("policyCenter.tabs.defaultsSummary"),
            content: (
              <Card className="border-0 shadow-none">
                <CardHeader>
                  <CardTitle>{t("policyCenter.defaults.title")}</CardTitle>
                  <CardDescription>
                    {t("policyCenter.defaults.description", { inherited, independent: independent.length })}
                  </CardDescription>
                </CardHeader>
                <CardContent className="grid gap-6">
                  {settings.data ? (
                    <PolicyDefaultsForm
                      key={settings.data.version}
                      view={settings.data}
                      accessToken={accessToken}
                      onSaved={() =>
                        queryClient.invalidateQueries({ queryKey: accountPoolQueryKeys.settings(accessToken) })
                      }
                    />
                  ) : (
                    <p className="text-sm text-muted-foreground">{t("policyCenter.loading")}</p>
                  )}
                </CardContent>
              </Card>
            ),
          },
          ...[...routingCategories, ...runtimeCategories].map((category) => ({
            value: category.value,
            label: t(category.labelKey),
            icon: category.icon,
            content: <RuntimeSettings category={category.value} />,
          })),
          {
            value: "cards",
            icon: Layers3,
            label: t("policyCenter.tabs.cards"),
            summary: `${independent.length} / ${cards.length}`,
            content: (
              <Card className="border-0 shadow-none">
                <CardHeader>
                  <CardTitle>{t("policyCenter.cards.title")}</CardTitle>
                  <CardDescription>{t("policyCenter.cards.description")}</CardDescription>
                </CardHeader>
                <CardContent className="grid gap-2">
                  {cards.map((card) => {
                    const policy = policyByCard.get(card.id);
                    const independentCard = (policy?.version ?? 0) > 0;
                    const failoverDisabled = policy?.policy?.routing?.fallback_enabled === false;
                    return (
                      <div
                        key={card.id}
                        className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border/80 bg-card/60 px-3.5 py-2.5 transition-colors hover:border-border"
                      >
                        <div className="flex flex-wrap items-center gap-2.5">
                          <AccountPoolSupplierLogo supplier={accountPoolFamilyKind(card)} className="size-4 shrink-0" />
                          <span className="font-medium">{card.name}</span>
                          <Badge variant={independentCard ? "secondary" : "outline"}>
                            {independentCard
                              ? t("policyCenter.independentVersion", { version: policy?.version })
                              : t("policyCenter.inheritGlobal")}
                          </Badge>
                          {failoverDisabled && (
                            <Badge
                              variant="outline"
                              className="border-amber-500/50 bg-amber-500/10 text-amber-800 dark:text-amber-300"
                            >
                              {t("policyCenter.cards.failoverDisabled")}
                            </Badge>
                          )}
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <Button variant="outline" size="sm" onClick={() => setPolicyCard(card)}>
                            {independentCard
                              ? t("policyCenter.cards.editOverride")
                              : t("policyCenter.cards.setOverride")}
                          </Button>
                          {independentCard && (
                            <Button
                              variant="outline"
                              size="sm"
                              onClick={() => setPendingReset({ id: card.id, name: card.name })}
                            >
                              {t("policyCenter.cards.resetGlobal")}
                            </Button>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </CardContent>
              </Card>
            ),
          },
          {
            value: "status",
            icon: Activity,
            label: t("policyCenter.tabs.status"),
            summary: t("policyCenter.tabs.statusSummary"),
            content: <RoutingStatusPanel cards={routingCards} accessToken={accessToken} />,
          },
        ]}
      />

      {policyCard && (
        <RuntimePolicyDialog
          accessToken={accessToken}
          environment={policyCard}
          environments={cards}
          policies={policies.data ?? []}
          onOpenRuntimeConfig={() => {
            setRuntimeCard(policyCard);
            setPolicyCard(null);
          }}
          onClose={() => setPolicyCard(null)}
        />
      )}
      {runtimeCard && (
        <RuntimeConfigDialog
          accessToken={accessToken}
          environment={runtimeCard}
          open
          onOpenChange={(open) => !open && setRuntimeCard(null)}
          onOpenPolicy={() => {
            setPolicyCard(runtimeCard);
            setRuntimeCard(null);
          }}
          onRefresh={async () => {
            await queryClient.invalidateQueries({ queryKey: accountPoolQueryKeys.environmentsRoot });
          }}
          onSaved={async () => {
            setRuntimeCard(null);
            await queryClient.invalidateQueries({ queryKey: accountPoolQueryKeys.environmentsRoot });
          }}
        />
      )}
      <ConfirmActionDialog
        open={pendingReset !== null}
        onOpenChange={(open) => !open && setPendingReset(null)}
        title={t("policyCenter.cards.resetDialogTitle")}
        description={
          pendingReset ? t("policyCenter.cards.resetDialogDescription", { name: pendingReset.name }) : ""
        }
        confirmLabel={t("policyCenter.cards.resetConfirm")}
        onConfirm={confirmPendingReset}
      />
    </div>
  );
}
