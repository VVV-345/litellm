/** 本文件编辑已授权号池环境的运行配置，并将表单变更一次性提交给管理 API。 */

import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { ApiError } from "@/lib/http/client";
import { toast } from "@/lib/toast";
import { confirmDiscardChanges, useUnsavedChanges } from "@/lib/useUnsavedChanges";

import {
  getAccountPoolEnvironment,
  updateAccountPoolEnvironment,
} from "@/features/account-pool/api/AccountPoolApi";
import { canConfigureEnvironment } from "@/features/account-pool/utils/AccountPoolPermissions";
import {
  concurrencyLimitLabel,
  formatDateTime,
  formatQuota,
  mostConstrainedWindow,
  quotaRows,
} from "@/features/account-pool/utils/AccountPoolFormatters";
import {
  validateAccountPoolUpdate,
  validateProxyProfileSelection,
} from "@/features/account-pool/utils/AccountPoolValidation";
import { toUpdateRequest } from "@/features/account-pool/utils/AccountPoolTypes";
import { accountPoolFamilyKind, type AccountPoolEnvironment, type AccountPoolUpdateRequest } from "@/features/account-pool/utils/AccountPoolTypes";
import { AccountPoolSupplierLogo } from "@/features/account-pool/components/providers/AccountPoolSupplierLogo";
import { useProxyGatewayQuery } from "@/features/account-pool/hooks/useProxyGateways";
import { accountPoolProxyProfileOptions } from "@/features/account-pool/hooks/accountPoolOptions";
import { RuntimeModelChoices, useRuntimeModelCatalog } from "./RuntimeModelChoices";

interface RuntimeConfigDialogProps {
  accessToken: string | null;
  environment: AccountPoolEnvironment;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onRefresh: () => void;
  onSaved: (environment: AccountPoolEnvironment) => void;
  onOpenPolicy?: () => void;
}

export const RuntimeConfigDialog = ({
  accessToken,
  environment,
  open,
  onOpenChange,
  onRefresh,
  onSaved,
  onOpenPolicy,
}: RuntimeConfigDialogProps) => {
  const { t, i18n } = useTranslation();
  const family = accountPoolFamilyKind(environment);
  const [form, setForm] = useState<AccountPoolUpdateRequest>(() => toUpdateRequest(environment));
  const [saving, setSaving] = useState(false);
  const [initialForm, setInitialForm] = useState(() => toUpdateRequest(environment));
  const dirty = JSON.stringify(form) !== JSON.stringify(initialForm);
  useUnsavedChanges(dirty || saving);
  const lifecycleDisabled = !canConfigureEnvironment(environment);
  const modelCatalog = useRuntimeModelCatalog(accessToken, environment, open && !lifecycleDisabled);
  const profilesQuery = useQuery({
    ...accountPoolProxyProfileOptions(accessToken),
    enabled: open && accessToken !== null,
  });
  const profiles = profilesQuery.data ?? [];
  const gatewaysQuery = useProxyGatewayQuery(accessToken, open);
  const gateways = gatewaysQuery.data ?? [];
  const profilesLoading = profilesQuery.isLoading;
  const profilesError = profilesQuery.isError ? t("accountPool.config.proxyProfilesLoadFailed") : null;
  const profileSelectionError =
    form.proxy_mode === "profile" && !profilesError
      ? validateProxyProfileSelection(t, form.proxy_mode, form.proxy_profile_id, profiles)
      : null;

  const quotaWindow = useMemo(() => mostConstrainedWindow(environment), [environment]);
  const rows = useMemo(() => quotaRows(t, environment), [environment, t]);
  const update = <K extends keyof AccountPoolUpdateRequest>(key: K, value: AccountPoolUpdateRequest[K]) => {
    setForm((current) => ({ ...current, [key]: value }));
  };

  const handleProxyModeChange = (value: string | null) => {
    if (value === "default_gateway") {
      setForm((current) => ({ ...current, proxy_mode: "default_gateway", proxy_profile_id: null }));
    } else if (value === "profile") {
      setForm((current) => ({ ...current, proxy_mode: "profile" }));
    }
  };

  const handleSave = async () => {
    if (!accessToken || lifecycleDisabled) return;
    const validationError = validateAccountPoolUpdate(
      t, form, { ...environment, available_models: modelCatalog.models }, profiles,
    );
    if (validationError) {
      toast.error(validationError);
      return;
    }
    setSaving(true);
    try {
      const saved = await updateAccountPoolEnvironment(accessToken, environment.id, form);
      const savedForm = toUpdateRequest(saved);
      setForm(savedForm);
      setInitialForm(savedForm);
      onSaved(saved);
      onOpenChange(false);
      toast.success(t("accountPool.config.saved"));
    } catch (error) {
      if (
        error instanceof ApiError &&
        error.status === 503 &&
        /saved|保存/i.test(error.message) &&
        /gateway|网关|synchron|同步/i.test(error.message)
      ) {
        try {
          const saved = await getAccountPoolEnvironment(accessToken, environment.id);
          const savedForm = toUpdateRequest(saved);
          setForm(savedForm);
          setInitialForm(savedForm);
          onSaved(saved);
        } catch {
          onRefresh();
        }
        toast.warning(t("accountPool.config.savedPendingSync"), {
          description: t("accountPool.config.savedPendingSyncDescription"),
        });
      } else {
        toast.fromError(error);
        onRefresh();
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && (saving || !confirmDiscardChanges())) return;
        onOpenChange(nextOpen);
      }}
    >
      <DialogContent className="flex max-h-[calc(100dvh-2rem)] flex-col gap-0 overflow-hidden p-0 sm:max-w-2xl">
        <DialogHeader className="shrink-0 border-b border-border bg-muted/15 px-6 pt-5 pb-4 pr-12">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex min-w-0 items-start gap-3">
              <div className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg border border-border/70 bg-background">
                <AccountPoolSupplierLogo supplier={family} className="size-5 shrink-0" />
              </div>
              <div className="min-w-0 space-y-1">
                <DialogTitle>{t("accountPool.config.title")}</DialogTitle>
                <DialogDescription>{t("accountPool.config.description")}</DialogDescription>
              </div>
            </div>
            {onOpenPolicy && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="w-fit shrink-0"
                onClick={() => {
                  if (confirmDiscardChanges()) onOpenPolicy();
                }}
              >
                {t("accountPool.policy.openCardPolicy")}
              </Button>
            )}
          </div>
        </DialogHeader>
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-6 py-5">
          {lifecycleDisabled && (
            <p
              className="mb-4 rounded-xl border border-border bg-muted/30 px-3.5 py-2.5 text-sm text-muted-foreground"
              role="status"
            >
              {t("accountPool.config.lifecycleDisabled")}
            </p>
          )}
          <div className="grid gap-5">
            <section className="grid gap-4 rounded-xl border border-border/80 bg-card/60 p-4">
              <h3 className="text-sm font-semibold tracking-tight">{t("accountPool.config.sectionBasic")}</h3>
              <div className="grid gap-2">
                <Label htmlFor="account-pool-config-name">{t("accountPool.config.name")}</Label>
                <Input
                  id="account-pool-config-name"
                  value={form.name}
                  onChange={(event) => update("name", event.target.value)}
                  disabled={saving || lifecycleDisabled}
                  maxLength={80}
                />
              </div>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div className="grid gap-2">
                <Label htmlFor="account-pool-concurrency">{concurrencyLimitLabel(t)}</Label>
                <div className="flex items-center justify-between gap-3 rounded-md border border-border px-3 py-2">
                  <span className="text-sm">{t("accountPool.config.unlimitedConcurrency")}</span>
                  <Switch
                    id="account-pool-unlimited-concurrency"
                    checked={form.concurrency_limit === 0}
                    onCheckedChange={(checked) => update("concurrency_limit", checked === true ? 0 : 1)}
                    disabled={saving || lifecycleDisabled}
                  />
                </div>
                <Input
                  id="account-pool-concurrency"
                  type="number"
                  min={1}
                  max={1000}
                  value={form.concurrency_limit === 0 ? 1 : form.concurrency_limit}
                  onChange={(event) =>
                    update("concurrency_limit", Math.max(1, Math.min(1000, Number(event.target.value) || 1)))
                  }
                  disabled={saving || lifecycleDisabled || form.concurrency_limit === 0}
                />
                <p className="text-xs text-muted-foreground">{t("accountPool.config.unlimitedConcurrencyHint")}</p>
              </div>
              <div className="flex items-end justify-between gap-3 rounded-md border border-border px-3 py-2">
                <div>
                  <Label htmlFor="account-pool-enabled">{t("accountPool.config.environmentSwitch")}</Label>
                  <p className="mt-1 text-xs text-muted-foreground">
                    {t("accountPool.config.environmentSwitchDescription")}
                  </p>
                </div>
                <Switch
                  id="account-pool-enabled"
                  checked={form.enabled}
                  onCheckedChange={(checked) => update("enabled", checked === true)}
                  disabled={saving || lifecycleDisabled}
                />
              </div>
            </div>
            <div className="flex items-center justify-between gap-3 rounded-lg border border-border px-3 py-3">
              <div>
                <Label htmlFor="account-pool-cooldown">{t("accountPool.config.manualCooldown")}</Label>
                <p className="mt-1 text-xs text-muted-foreground">
                  {t("accountPool.config.manualCooldownDescription")}
                </p>
              </div>
              <Switch
                id="account-pool-cooldown"
                checked={form.manual_cooldown}
                onCheckedChange={(checked) => update("manual_cooldown", checked === true)}
                disabled={saving || lifecycleDisabled}
              />
            </div>
            </section>
            <section className="grid gap-2 rounded-xl border border-border/80 bg-card/60 p-4">
              <h3 className="text-sm font-semibold tracking-tight">{t("accountPool.config.sectionProxy")}</h3>
              <Label>{t("accountPool.config.outboundProxy")}</Label>
              <Select value={form.proxy_mode} onValueChange={handleProxyModeChange}>
                <SelectTrigger className="w-full" disabled={saving || lifecycleDisabled}>
                  <SelectValue placeholder={t("accountPool.config.selectProxyMode")} />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="default_gateway">{t("accountPool.config.defaultGateway")}</SelectItem>
                  <SelectItem value="profile">{t("accountPool.config.proxyProfile")}</SelectItem>
                </SelectContent>
              </Select>
              {form.proxy_mode === "profile" && (
                <>
                  {profilesLoading && (
                    <p className="text-xs text-muted-foreground">{t("accountPool.config.loadingProxyProfiles")}</p>
                  )}
                  {profilesError && (
                    <div className="flex items-center justify-between gap-2" role="alert">
                      <p className="text-xs text-destructive">{profilesError}</p>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => void profilesQuery.refetch()}
                        disabled={saving || profilesLoading}
                      >
                        {t("accountPool.retry")}
                      </Button>
                    </div>
                  )}
                  {!profilesLoading && !profilesError && profiles.length === 0 && (
                    <p className="text-xs text-destructive">{t("accountPool.config.noProxyProfiles")}</p>
                  )}
                  {!profilesLoading && !profilesError && profileSelectionError && profiles.length > 0 && (
                    <p className="text-xs text-destructive" role="alert">
                      {profileSelectionError}
                    </p>
                  )}
                  <Select
                    items={profiles.map((profile) => ({ value: profile.id, label: profile.name }))}
                    value={form.proxy_profile_id}
                    onValueChange={(value) => update("proxy_profile_id", value)}
                  >
                    <SelectTrigger
                      className="w-full"
                      disabled={saving || lifecycleDisabled || profilesLoading || profiles.length === 0}
                    >
                      <SelectValue placeholder={t("accountPool.config.selectProxyProfile")} />
                    </SelectTrigger>
                    <SelectContent>
                      {profiles.map((profile) => (
                        <SelectItem key={profile.id} value={profile.id}>
                          {profile.name}
                          {profile.id.startsWith("clash-gateway-")
                            ? ` · ${
                                gateways.find((gateway) => gateway.profile_id === profile.id)?.current_node ??
                                t("accountPool.proxyGateways.currentNodeUnknown")
                              }`
                            : ""}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </>
              )}
            </section>
            <section className="rounded-xl border border-border/80 bg-card/60 p-4">
              <RuntimeModelChoices
                catalog={modelCatalog}
                selected={form.enabled_models}
                disabled={saving || lifecycleDisabled || accessToken === null}
                onChange={(models) => update("enabled_models", models)}
              />
            </section>
            <section className="grid gap-3 rounded-xl border border-border/80 bg-muted/15 p-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <p className="text-sm font-semibold">{t("accountPool.config.currentQuota")}</p>
                  <p className="text-xs text-muted-foreground">
                    {t("accountPool.config.mostConstrainedWindow", { quota: formatQuota(t, quotaWindow) })}
                  </p>
                </div>
                <p className="text-xs tabular-nums text-muted-foreground">
                  {t("accountPool.config.resetsAt", {
                    time: formatDateTime(quotaWindow?.resets_at, i18n.language),
                  })}
                </p>
              </div>
              {rows.map((row) => (
                <div key={row.key} className="grid gap-2">
                  <div className="flex justify-between text-xs">
                    <span>{row.label}</span>
                    <span className="tabular-nums">
                      {row.quota.windows.length
                        ? formatQuota(t, row.quota.windows[0])
                        : t("accountPool.config.notObserved")}
                    </span>
                  </div>
                  {row.quota.windows.map((window) => (
                    <div
                      key={`${row.key}-${window.name}`}
                      className="flex justify-between text-xs tabular-nums text-muted-foreground"
                    >
                      <span>{window.name}</span>
                      <span>
                        {formatQuota(t, window)}，{formatDateTime(window.resets_at, i18n.language)}{" "}
                        {t("accountPool.config.reset")}
                      </span>
                    </div>
                  ))}
                </div>
              ))}
            </section>
          </div>
        </div>
        <DialogFooter className="shrink-0 items-center justify-between border-t border-border bg-popover/95 px-6 py-3.5 backdrop-blur sm:justify-between">
          <div>
            {dirty && (
              <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-500/40 bg-amber-500/10 px-2.5 py-0.5 text-xs font-medium text-amber-800 dark:text-amber-300">
                <span className="size-1.5 rounded-full bg-amber-500" aria-hidden="true" />
                {t("accountPool.policy.unsavedChanges")}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="outline"
              onClick={() => {
                if (confirmDiscardChanges()) onOpenChange(false);
              }}
              disabled={saving}
            >
              {t("accountPool.cancel")}
            </Button>
            <Button
              type="button"
              onClick={() => void handleSave()}
              disabled={saving || lifecycleDisabled || profilesLoading || !form.name.trim()}
            >
              {saving ? t("accountPool.config.saving") : t("accountPool.config.save")}
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};
