/** 编辑单张号池卡片的路由、传输和供应商策略。 */

import { useCallback, useId, useMemo, useState, type FormEvent, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { confirmDiscardChanges, useUnsavedChanges } from "@/lib/useUnsavedChanges";
import { useTranslation } from "react-i18next";

import { MultiSelect, type MultiSelectOption } from "@/components/shared/MultiSelect";
import { Button } from "@/components/ui/button";
import {
  Combobox,
  ComboboxContent,
  ComboboxEmpty,
  ComboboxInput,
  ComboboxItem,
  ComboboxList,
} from "@/components/ui/combobox";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { toast } from "@/lib/toast";

import { AccountPoolProviderPolicyFields } from "@/features/account-pool/components/providers/AccountPoolProviderPolicyFields";
import { AccountPoolSupplierLogo } from "@/features/account-pool/components/providers/AccountPoolSupplierLogo";
import {
  antigravityDefaults,
  capabilityDescriptions,
  claudeDefaults,
  codexDefaults,
  compatibleIdentityDefaults,
  inheritedPolicyDefaults,
  kimiDefaults,
  normalizeCompatibleIdentity,
  POLICY_SECTION_LABELS,
  policyForSupplier,
  policyFormDefaults as defaults,
  RETRYABLE_STATUSES,
  xaiDefaults,
  type Antigravity,
  type Claude,
  type Codex,
  type CompatibleIdentity,
  type FormPolicy,
  type Kimi,
  type MultiFieldProps,
  type Routing,
  type Transport,
  type Xai,
} from "./RuntimePolicyDefaults";
import { RuntimePolicyRoutingSection } from "./RuntimePolicyRoutingSection";
import {
  getAccountPolicy,
  getAccountPoolSettings,
  saveAccountPolicy,
  type AccountPolicy,
  type PolicyView,
} from "@/features/account-pool/api/AccountPoolManagementApi";
import { accountPoolFamilyKind, type AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import { accountPoolQueryKeys } from "@/features/account-pool/hooks/accountPoolQueryKeys";
import {
  buildAccountPoolPolicyOptions,
  type AccountPoolPolicyOptions,
} from "@/features/account-pool/utils/accountPoolPolicyOptions";

const FieldCard = ({ children, className = "" }: { children: ReactNode; className?: string }) => (
  <div
    className={`min-w-0 rounded-xl border border-border/80 bg-card/70 p-4 transition-colors hover:border-border ${className}`}
  >
    {children}
  </div>
);

export function RuntimePolicyDialog({
  accessToken,
  environment,
  environments,
  policies,
  onOpenRuntimeConfig,
  onClose,
}: {
  accessToken: string;
  environment: AccountPoolEnvironment;
  environments: readonly AccountPoolEnvironment[];
  policies: readonly PolicyView[];
  onOpenRuntimeConfig: () => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const family = accountPoolFamilyKind(environment);
  const queryOptions = {
    queryKey: accountPoolQueryKeys.policy(accessToken, environment.id),
    queryFn: () => getAccountPolicy(accessToken, environment.id),
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    initialData: () => policies.find((policy) => policy.card_id === environment.id),
    initialDataUpdatedAt: 0,
  };
  const query = useQuery(queryOptions);
  const settingsQuery = useQuery({
    queryKey: accountPoolQueryKeys.settings(accessToken),
    queryFn: () => getAccountPoolSettings(accessToken),
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    enabled: query.data?.version === 0,
  });
  const options = useMemo(
    () => buildAccountPoolPolicyOptions(environment, environments, policies),
    [environment, environments, policies],
  );
  const waitingForInheritedSettings = query.data?.version === 0 && settingsQuery.isLoading;
  const inheritedDefaults = useMemo(
    () =>
      query.data?.version === 0 ? inheritedPolicyDefaults(settingsQuery.data?.values, environment.id) : undefined,
    [environment.id, query.data?.version, settingsQuery.data?.values],
  );
  const save = async (policy: AccountPolicy, version: number) => {
    try {
      const saved = await saveAccountPolicy(accessToken, environment.id, version, policy);
      await queryClient.cancelQueries({ queryKey: queryOptions.queryKey, exact: true });
      queryClient.setQueryData(queryOptions.queryKey, saved);
      void queryClient.invalidateQueries({ queryKey: accountPoolQueryKeys.policies(accessToken) });
      return saved;
    } catch (error) {
      void queryClient.invalidateQueries({ queryKey: queryOptions.queryKey });
      throw error;
    }
  };
  return (
    <Dialog open onOpenChange={(open) => !open && confirmDiscardChanges() && onClose()}>
      <DialogContent className="flex max-h-[calc(100dvh-2rem)] flex-col gap-0 overflow-hidden p-0 sm:max-w-5xl">
        <DialogHeader className="shrink-0 border-b border-border bg-muted/15 px-6 pt-5 pb-4 pr-12">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex min-w-0 items-start gap-3">
              <div className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg border border-border/70 bg-background">
                <AccountPoolSupplierLogo supplier={family} className="size-5 shrink-0" />
              </div>
              <div className="min-w-0 space-y-1">
                <DialogTitle>{t("accountPool.policy.title", { name: environment.name })}</DialogTitle>
                <DialogDescription>{t("accountPool.policy.cardScopedDescription")}</DialogDescription>
              </div>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="w-fit shrink-0"
              onClick={() => {
                if (confirmDiscardChanges()) onOpenRuntimeConfig();
              }}
            >
              {t("accountPool.policy.openRuntimeConfig")}
            </Button>
          </div>
        </DialogHeader>
        <div className="min-h-0 overflow-y-auto overscroll-contain px-6 scroll-pt-24 scroll-pb-20 max-[360px]:scroll-pt-36 sm:scroll-pt-16">
          {(query.isPending || waitingForInheritedSettings) && (
            <p className="py-6">{t("accountPool.management.loading")}</p>
          )}
          {query.isError && (
            <div className="grid gap-3 py-6" role="alert">
              <p>{t("accountPool.policy.loadFailed")}</p>
              <Button className="w-fit" onClick={() => void query.refetch()}>
                {t("accountPool.retry")}
              </Button>
            </div>
          )}
          {query.data && !waitingForInheritedSettings && (
            <PolicyForm
              key={environment.id}
              value={query.data}
              environment={environment}
              options={options}
              inheritedDefaults={inheritedDefaults}
              save={save}
            />
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

function PolicyForm({
  value,
  environment,
  options,
  inheritedDefaults,
  save,
}: {
  value: PolicyView;
  environment: AccountPoolEnvironment;
  options: AccountPoolPolicyOptions;
  inheritedDefaults?: FormPolicy;
  save: (policy: AccountPolicy, version: number) => Promise<PolicyView>;
}) {
  const { t } = useTranslation();
  const sectionId = useId();
  const canEditCompatibleIdentity =
    environment.supplier === "openai_compatible" &&
    value.capabilities?.some(({ name, status }) => name === "identity" && status === "gateway") === true;
  const baseDefaults = value.version === 0 && inheritedDefaults ? inheritedDefaults : defaults;
  const inheritedRouting =
    value.version === 0 && inheritedDefaults
      ? {
          strategy: inheritedDefaults.routing.strategy,
          max_attempts: inheritedDefaults.routing.max_attempts,
          quota_reserve_percent: inheritedDefaults.routing.quota_reserve_percent,
          quota_reserve_5h_percent: inheritedDefaults.routing.quota_reserve_5h_percent,
          quota_reserve_weekly_percent: inheritedDefaults.routing.quota_reserve_weekly_percent,
          quota_snapshot_max_age: inheritedDefaults.routing.quota_snapshot_max_age,
        }
      : {};
  const inheritedTransport =
    value.version === 0 && inheritedDefaults
      ? { request_timeout_seconds: inheritedDefaults.transport.request_timeout_seconds }
      : {};
  const source = value.policy ?? baseDefaults;
  const sourceRouting = { ...baseDefaults.routing, ...source.routing, ...inheritedRouting };
  const initial: FormPolicy = {
    ...baseDefaults,
    ...source,
    routing: sourceRouting,
    transport: { ...baseDefaults.transport, ...source.transport, ...inheritedTransport },
    compatible_identity: normalizeCompatibleIdentity(source.compatible_identity),
    codex: source.codex ?? null,
    claude: source.claude ?? null,
    kimi: source.kimi ?? null,
    xai: source.xai ?? null,
    antigravity: source.antigravity ?? null,
  };
  const [policy, setPolicy] = useState<FormPolicy>(initial);
  const [busy, setBusy] = useState(false);
  const [activeSection, setActiveSection] = useState<keyof typeof POLICY_SECTION_LABELS>("overview");
  const [aliases, setAliases] = useState(policy.model_aliases.map((item) => `${item.alias}=${item.target}`).join(", "));
  const [base, setBase] = useState(value);
  const [baseDefaultsState, setBaseDefaultsState] = useState(inheritedDefaults);
  const [baseline, setBaseline] = useState(initial);
  const initialAliases = (input: FormPolicy) =>
    input.model_aliases.map((item) => `${item.alias}=${item.target}`).join(", ");
  const edited = JSON.stringify(policy) !== JSON.stringify(baseline) || aliases !== initialAliases(baseline);
  if (!edited && !busy && (base !== value || baseDefaultsState !== inheritedDefaults)) {
    setBase(value);
    setBaseDefaultsState(inheritedDefaults);
    setPolicy(initial);
    setBaseline(initial);
    setAliases(initial.model_aliases.map((item) => `${item.alias}=${item.target}`).join(", "));
  }
  useUnsavedChanges(edited || busy);
  const codex = policy.codex ?? codexDefaults;
  const claude = policy.claude ?? claudeDefaults;
  const kimi = policy.kimi ?? kimiDefaults;
  const xai = policy.xai ?? xaiDefaults;
  const antigravity = policy.antigravity ?? antigravityDefaults;
  const groupOptions = useMemo(
    () =>
      options.groups.map((item) => ({
        label: item,
        value: item,
      })),
    [options.groups],
  );
  const selectedGroup = groupOptions.find((option) => option.value === policy.group) ?? null;
  const list = (input: string) =>
    input
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
  const updateRouting = useCallback(
    <K extends keyof Routing>(field: K, next: Routing[K]) =>
      setPolicy((current) => ({ ...current, routing: { ...current.routing, [field]: next } })),
    [],
  );
  const updateTransport = useCallback(
    <K extends keyof Transport>(field: K, next: Transport[K]) =>
      setPolicy((current) => ({ ...current, transport: { ...current.transport, [field]: next } })),
    [],
  );
  const updateCodex = useCallback(
    <K extends keyof Codex>(field: K, next: Codex[K]) =>
      setPolicy((current) => ({ ...current, codex: { ...(current.codex ?? codexDefaults), [field]: next } })),
    [],
  );
  const updateCompatibleIdentity = useCallback(
    (field: keyof CompatibleIdentity, next: boolean) =>
      setPolicy((current) => ({
        ...current,
        compatible_identity: normalizeCompatibleIdentity({
          ...compatibleIdentityDefaults,
          ...current.compatible_identity,
          [field]: next,
          ...(field === "protect_user_identifiers" ? { custom_metadata_verified: false } : {}),
        }),
      })),
    [],
  );
  const updateClaude = useCallback(
    <K extends keyof Claude>(field: K, next: Claude[K]) =>
      setPolicy((current) => ({ ...current, claude: { ...(current.claude ?? claudeDefaults), [field]: next } })),
    [],
  );
  const updateKimi = useCallback(
    <K extends keyof Kimi>(field: K, next: Kimi[K]) =>
      setPolicy((current) => ({ ...current, kimi: { ...(current.kimi ?? kimiDefaults), [field]: next } })),
    [],
  );
  const updateXai = useCallback(
    <K extends keyof Xai>(field: K, next: Xai[K]) =>
      setPolicy((current) => ({ ...current, xai: { ...(current.xai ?? xaiDefaults), [field]: next } })),
    [],
  );
  const updateAntigravity = useCallback(
    <K extends keyof Antigravity>(field: K, next: Antigravity[K]) =>
      setPolicy((current) => ({
        ...current,
        antigravity: { ...(current.antigravity ?? antigravityDefaults), [field]: next },
      })),
    [],
  );
  const description = (field: string) => t(`accountPool.policy.descriptions.${field}`);
  const textField = (label: string, descriptionText: string, current: string, change: (next: string) => void) => (
    <FieldCard>
      <div className="grid min-w-0 gap-2">
        <div className="space-y-1">
          <Label className="block break-words leading-5">{label}</Label>
          <p className="break-words text-xs leading-5 text-muted-foreground">{descriptionText}</p>
        </div>
        <Input aria-label={label} value={current} disabled={busy} onChange={(event) => change(event.target.value)} />
      </div>
    </FieldCard>
  );
  const toggleField = (label: string, descriptionText: string, checked: boolean, change: (next: boolean) => void) => (
    <FieldCard>
      <div className="flex min-w-0 items-start justify-between gap-4">
        <div className="min-w-0 space-y-1">
          <Label className="block break-words leading-5">{label}</Label>
          <p className="break-words text-xs leading-5 text-muted-foreground">{descriptionText}</p>
        </div>
        <Switch
          aria-label={label}
          checked={checked}
          disabled={busy}
          onCheckedChange={(next) => change(next === true)}
        />
      </div>
    </FieldCard>
  );
  const numberField = (label: string, descriptionText: string, current: number, change: (next: number) => void) => (
    <FieldCard>
      <div className="grid min-w-0 gap-2">
        <div className="space-y-1">
          <Label className="block break-words leading-5">{label}</Label>
          <p className="break-words text-xs leading-5 text-muted-foreground">{descriptionText}</p>
        </div>
        <Input
          aria-label={label}
          type="number"
          value={current}
          disabled={busy}
          onChange={(event) => change(Number(event.target.value))}
        />
      </div>
    </FieldCard>
  );
  const optionalNumberField = ({
    label,
    description: descriptionText,
    value: current,
    onChange: change,
    max,
  }: {
    label: string;
    description: string;
    value: number | null | undefined;
    onChange: (next: number | null) => void;
    max?: number;
  }) => (
    <FieldCard>
      <div className="grid min-w-0 gap-2">
        <div className="space-y-1">
          <Label className="block break-words leading-5">{label}</Label>
          <p className="break-words text-xs leading-5 text-muted-foreground">{descriptionText}</p>
        </div>
        <Input
          aria-label={label}
          type="number"
          value={current ?? ""}
          min={max === undefined ? undefined : 0}
          max={max}
          step={1}
          disabled={busy}
          onChange={(event) => change(event.target.value ? Number(event.target.value) : null)}
        />
      </div>
    </FieldCard>
  );
  const selectField = (
    label: string,
    descriptionText: string,
    current: string,
    control: { entries: readonly string[]; change: (next: string) => void },
  ) => (
    <FieldCard>
      <div className="grid min-w-0 gap-2">
        <div className="space-y-1">
          <Label className="block break-words leading-5">{label}</Label>
          <p className="break-words text-xs leading-5 text-muted-foreground">{descriptionText}</p>
        </div>
        <Select value={current} disabled={busy} onValueChange={(next) => next !== null && control.change(next)}>
          <SelectTrigger aria-label={label} className="w-full">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {control.entries.map((option) => (
              <SelectItem key={option} value={option}>
                {t(`accountPool.policy.options.${option}`)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
    </FieldCard>
  );
  const multiField = ({ label, description: descriptionText, selected, control }: MultiFieldProps) => (
    <FieldCard>
      <div className="grid min-w-0 gap-2">
        <div className="space-y-1">
          <Label className="block break-words leading-5">{label}</Label>
          <p className="break-words text-xs leading-5 text-muted-foreground">{descriptionText}</p>
        </div>
        <MultiSelect
          value={selected}
          options={control.entries}
          onValueChange={control.change}
          allowCustomValues={control.allowCustomValues ?? false}
          disabled={busy}
          placeholder={t(
            control.allowCustomValues ? "accountPool.policy.selectOrCreate" : "accountPool.policy.selectOptions",
          )}
          emptyText={t("accountPool.policy.noMatchingOptions")}
        />
      </div>
    </FieldCard>
  );
  const tagsField: MultiFieldProps = {
    label: t("accountPool.policy.tags"),
    description: description("tags"),
    selected: policy.tags,
    control: {
      entries: options.tags,
      change: (tags) => setPolicy((current) => ({ ...current, tags })),
      allowCustomValues: true,
    },
  };
  const excludedModelsField: MultiFieldProps = {
    label: t("accountPool.policy.excluded_models"),
    description: description("excluded_models"),
    selected: policy.excluded_models,
    control: {
      entries: options.models,
      change: (models) => setPolicy((current) => ({ ...current, excluded_models: models })),
      allowCustomValues: true,
    },
  };
  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const aliasValues = list(aliases);
    if (aliasValues.some((item) => !/^\S.*=\s*\S/.test(item))) {
      toast.error(t("accountPool.policy.invalidAliases"));
      return;
    }
    const routing = policy.routing;
    if (routing.max_attempts < 1 || routing.max_attempts > 5) {
      toast.error(t("accountPool.policy.invalidMaxAttempts"));
      return;
    }
    if (routing.backoff_ms < 0 || routing.backoff_ms > 60000) {
      toast.error(t("accountPool.policy.invalidBackoff"));
      return;
    }
    if (routing.session_affinity_ttl < 60 || routing.session_affinity_ttl > 86400) {
      toast.error(t("accountPool.policy.invalidAffinityTtl"));
      return;
    }
    if (
      routing.retryable_statuses.length === 0 ||
      routing.retryable_statuses.some((status) => !RETRYABLE_STATUSES.has(status))
    ) {
      toast.error(t("accountPool.policy.invalidRetryStatuses"));
      return;
    }
    const parsed: FormPolicy = {
      ...policy,
      account_ids: [],
      model_aliases: aliasValues.map((item) => {
        const split = item.indexOf("=");
        return { alias: item.slice(0, split).trim(), target: item.slice(split + 1).trim() };
      }),
    };
    setBusy(true);
    try {
      const saved = await save(
        policyForSupplier(parsed, environment.supplier, canEditCompatibleIdentity),
        base.version,
      );
      setBaseline(policy);
      setAliases(initialAliases(policy));
      setBase({ ...saved });
      toast.success(t("accountPool.policy.saved"));
    } catch (error) {
      toast.fromError(error);
    } finally {
      setBusy(false);
    }
  };
  const jumpToSection = (section: keyof typeof POLICY_SECTION_LABELS) => {
    setActiveSection(section);
    const heading = document.getElementById(`${sectionId}-${section}`);
    heading?.scrollIntoView?.({ block: "start", behavior: "smooth" });
    heading?.focus({ preventScroll: true });
  };
  const sectionHeading = (section: keyof typeof POLICY_SECTION_LABELS) => (
    <h3 id={`${sectionId}-${section}`} tabIndex={-1} className="text-sm font-semibold tracking-tight">
      {t(POLICY_SECTION_LABELS[section])}
    </h3>
  );
  const resetDraft = () => {
    setPolicy(baseline);
    setAliases(initialAliases(baseline));
  };
  return (
    <form className="grid gap-4" onSubmit={handleSubmit}>
      <nav
        aria-label={t("accountPool.policy.sectionNavigation")}
        className="sticky top-0 z-sticky -mx-6 flex flex-wrap gap-1.5 border-b border-border bg-popover/95 px-6 py-2.5 backdrop-blur"
      >
        {(Object.entries(POLICY_SECTION_LABELS) as [keyof typeof POLICY_SECTION_LABELS, string][]).map(
          ([section, label]) => (
            <Button
              key={section}
              type="button"
              variant="outline"
              size="sm"
              className={
                activeSection === section
                  ? "border-blue-500/50 bg-blue-500/10 text-blue-700 hover:bg-blue-500/15 dark:text-blue-300"
                  : undefined
              }
              onClick={() => jumpToSection(section)}
            >
              {t(label)}
            </Button>
          ),
        )}
      </nav>
      {sectionHeading("overview")}
      <div className="grid gap-3 sm:grid-cols-2">
        {multiField(tagsField)}
        <FieldCard>
          <div className="grid min-w-0 gap-2">
            <div className="space-y-1">
              <Label className="block break-words leading-5">{t("accountPool.policy.group")}</Label>
              <p className="break-words text-xs leading-5 text-muted-foreground">{description("group")}</p>
            </div>
            <Combobox
              items={groupOptions}
              value={selectedGroup}
              onValueChange={(group: MultiSelectOption | null) =>
                setPolicy((current) => ({ ...current, group: group?.value ?? "" }))
              }
              inputValue={policy.group}
              onInputValueChange={(group) => setPolicy((current) => ({ ...current, group }))}
              isItemEqualToValue={(option: MultiSelectOption, current: MultiSelectOption) =>
                option.value === current.value
              }
              itemToStringLabel={(option: MultiSelectOption) => option.label}
              filter={(option: MultiSelectOption, query: string) =>
                option.label.toLowerCase().includes(query.trim().toLowerCase())
              }
              openOnInputClick
            >
              <ComboboxInput
                aria-label={t("accountPool.policy.group")}
                placeholder={t("accountPool.policy.selectOrCreateGroup")}
                className="w-full"
                showClear
              />
              <ComboboxContent>
                <ComboboxEmpty>{t("accountPool.policy.createCurrentGroup", { group: policy.group })}</ComboboxEmpty>
                <ComboboxList>
                  {(group: MultiSelectOption) => (
                    <ComboboxItem key={group.value} value={group}>
                      {group.label}
                    </ComboboxItem>
                  )}
                </ComboboxList>
              </ComboboxContent>
            </Combobox>
          </div>
        </FieldCard>
      </div>
      <section className="grid gap-3">
        <div className="space-y-1">
          <h3 className="font-medium">{t("accountPool.policy.capabilityTitle")}</h3>
          <p className="text-sm leading-6 text-muted-foreground">{t("accountPool.policy.pending")}</p>
        </div>
        <div
          className={`rounded-lg border p-3 text-sm ${value.runtime_status === "failed" ? "border-destructive/40 bg-destructive/5" : "bg-muted/20"}`}
          role={value.runtime_status === "failed" ? "alert" : "status"}
        >
          <p className="font-medium">{t(`accountPool.policy.runtimeStatus.${value.runtime_status ?? "partial"}`)}</p>
          {value.runtime_error && <p className="mt-1 text-xs text-muted-foreground">{value.runtime_error}</p>}
        </div>
        <dl className="grid gap-3 sm:grid-cols-2">
          {value.capabilities?.map((capability) => (
            <div key={capability.name} className="min-w-0 rounded-lg border border-border p-3">
              <dt className="break-words font-medium leading-5">
                {t(`accountPool.policy.capabilities.${capability.name}`)}
              </dt>
              <dd className="mt-2 break-words text-xs leading-5 text-muted-foreground">
                {capabilityDescriptions[capability.name] ??
                  t(`accountPool.policy.capabilityStatus.${capability.status}`)}
              </dd>
            </div>
          ))}
        </dl>
      </section>
      <section className="grid gap-3">
        {sectionHeading("routing")}
        <RuntimePolicyRoutingSection
          routing={policy.routing}
          accounts={options.accounts}
          busy={busy}
          onChange={updateRouting}
        />
      </section>
      <section className="grid gap-3 border-t border-border pt-4">
        {sectionHeading("quotaModels")}
        <div className="grid gap-3 sm:grid-cols-2">
          {numberField(
            t("accountPool.policy.quota_reserve_percent"),
            description("quota_reserve_percent"),
            policy.routing.quota_reserve_percent,
            (next) => updateRouting("quota_reserve_percent", next),
          )}
          {optionalNumberField({
            label: t("accountPool.policy.quota_reserve_5h_percent"),
            description: t("accountPool.policy.windowReserveDescription", { window: "5 小时 / 300 min" }),
            value: policy.routing.quota_reserve_5h_percent,
            onChange: (next) => updateRouting("quota_reserve_5h_percent", next),
            max: 100,
          })}
          {optionalNumberField({
            label: t("accountPool.policy.quota_reserve_weekly_percent"),
            description: t("accountPool.policy.windowReserveDescription", { window: "7 天 / 10080 min" }),
            value: policy.routing.quota_reserve_weekly_percent,
            onChange: (next) => updateRouting("quota_reserve_weekly_percent", next),
            max: 100,
          })}
          <p className="text-sm text-muted-foreground sm:col-span-2">{t("accountPool.policy.windowCompatibility")}</p>
          {numberField(
            t("accountPool.policy.quota_snapshot_max_age"),
            description("quota_snapshot_max_age"),
            policy.routing.quota_snapshot_max_age,
            (next) => updateRouting("quota_snapshot_max_age", next),
          )}
          {optionalNumberField({
            label: t("accountPool.policy.token_budget_limit"),
            description: description("token_budget_limit"),
            value: policy.routing.token_budget_limit,
            onChange: (next) => updateRouting("token_budget_limit", next),
          })}
          {numberField(
            t("accountPool.policy.token_budget_window_seconds"),
            description("token_budget_window_seconds"),
            policy.routing.token_budget_window_seconds,
            (next) => updateRouting("token_budget_window_seconds", next),
          )}
          {multiField(excludedModelsField)}
          {textField(t("accountPool.policy.model_aliases"), description("model_aliases"), aliases, setAliases)}
        </div>
      </section>
      <section className="grid gap-3 border-t border-border pt-4">
        {sectionHeading("transport")}
        <div className="grid gap-3 sm:grid-cols-2">
          {toggleField(
            t("accountPool.policy.inheritProtocols"),
            t("accountPool.policy.inheritProtocolsDescription"),
            policy.transport.supported_protocols == null,
            (next) => updateTransport("supported_protocols", next ? null : ["chat", "responses", "messages", "images"]),
          )}
          {policy.transport.supported_protocols != null &&
            multiField({
              label: t("accountPool.policy.supported_protocols"),
              description: t("accountPool.policy.supportedProtocolsDescription"),
              selected: policy.transport.supported_protocols,
              control: {
                entries: ["chat", "responses", "messages", "images"].map((protocol) => ({
                  value: protocol,
                  label: t(`accountPool.policy.protocols.${protocol}`),
                })),
                change: (next) =>
                  updateTransport("supported_protocols", next as NonNullable<Transport["supported_protocols"]>),
              },
            })}
          {toggleField(
            t("accountPool.policy.passthrough_enabled"),
            t("accountPool.policy.passthroughDescription"),
            policy.transport.passthrough_enabled ?? false,
            (next) => updateTransport("passthrough_enabled", next),
          )}
          {selectField(
            t("accountPool.policy.image_generation"),
            description("image_generation"),
            policy.transport.image_generation,
            {
              entries: ["inherit", "enabled", "disabled"],
              change: (next) => updateTransport("image_generation", next as Transport["image_generation"]),
            },
          )}
          {selectField(t("accountPool.policy.websocket"), description("websocket"), policy.transport.websocket, {
            entries: ["inherit", "enabled", "disabled"],
            change: (next) => updateTransport("websocket", next as Transport["websocket"]),
          })}
          {numberField(
            t("accountPool.policy.request_timeout_seconds"),
            description("request_timeout_seconds"),
            policy.transport.request_timeout_seconds,
            (next) => updateTransport("request_timeout_seconds", next),
          )}
          {optionalNumberField({
            label: t("accountPool.policy.read_timeout_seconds"),
            description: description("read_timeout_seconds"),
            value: policy.transport.read_timeout_seconds,
            onChange: (next) => updateTransport("read_timeout_seconds", next),
          })}
          {toggleField(
            t("accountPool.policy.debug_log_enabled"),
            description("debug_log_enabled"),
            policy.transport.debug_log_enabled,
            (next) => updateTransport("debug_log_enabled", next),
          )}
        </div>
      </section>
      <section className="grid gap-3 border-t border-border pt-4">
        <div className="space-y-1">
          {sectionHeading("provider")}
          <p className="text-sm leading-6 text-muted-foreground">{t("accountPool.policy.providerDescription")}</p>
        </div>
        <div className="grid gap-3 lg:grid-cols-2">
          <AccountPoolProviderPolicyFields
            compatibleIdentity={
              canEditCompatibleIdentity ? policy.compatible_identity ?? compatibleIdentityDefaults : undefined
            }
            onCompatibleIdentityChange={updateCompatibleIdentity}
            environment={environment}
            busy={busy}
            codex={codex}
            claude={claude}
            kimi={kimi}
            xai={xai}
            antigravity={antigravity}
            codexClientOptions={options.codexAppServerClients}
            sensitiveWordOptions={options.antigravitySensitiveWords}
            onCodexChange={updateCodex}
            onClaudeChange={updateClaude}
            onKimiChange={updateKimi}
            onXaiChange={updateXai}
            onAntigravityChange={updateAntigravity}
          />
        </div>
      </section>
      <div className="sticky bottom-0 z-sticky -mx-6 flex flex-wrap items-center justify-between gap-3 border-t border-border bg-popover/95 px-6 py-3.5 backdrop-blur">
        <div className="flex flex-wrap items-center gap-2.5 text-xs text-muted-foreground">
          <span>{t("accountPool.policy.version", { version: base.version })}</span>
          {edited && (
            <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 font-medium text-amber-800 dark:text-amber-300">
              <span className="size-1.5 rounded-full bg-amber-500" aria-hidden="true" />
              {t("accountPool.policy.unsavedChanges")}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          {edited && (
            <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={resetDraft}>
              {t("accountPool.policy.discardDraft")}
            </Button>
          )}
          <Button type="submit" disabled={busy}>
            {t(busy ? "accountPool.config.saving" : "accountPool.config.save")}
          </Button>
        </div>
      </div>
    </form>
  );
}
