/** 编辑单张号池卡片的路由、传输和供应商策略。 */

import { useId, useState, type FormEvent, type ReactNode } from "react";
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
import { RuntimePolicyRoutingSection } from "./RuntimePolicyRoutingSection";
import {
  getAccountPolicy,
  saveAccountPolicy,
  type AccountPolicy,
  type PolicyView,
} from "@/features/account-pool/api/AccountPoolManagementApi";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import { accountPoolQueryKeys } from "@/features/account-pool/hooks/accountPoolQueryKeys";
import {
  buildAccountPoolPolicyOptions,
  type AccountPoolPolicyOptions,
} from "@/features/account-pool/utils/accountPoolPolicyOptions";

type Routing = NonNullable<AccountPolicy["routing"]>;
type Transport = NonNullable<AccountPolicy["transport"]>;
type CompatibleIdentity = NonNullable<AccountPolicy["compatible_identity"]>;
type Codex = NonNullable<AccountPolicy["codex"]>;
type Claude = NonNullable<AccountPolicy["claude"]>;
type Kimi = NonNullable<AccountPolicy["kimi"]>;
type Xai = NonNullable<AccountPolicy["xai"]>;
type Antigravity = NonNullable<AccountPolicy["antigravity"]>;

interface MultiFieldProps {
  label: string;
  description: string;
  selected: string[];
  control: {
    entries: MultiSelectOption[];
    change: (next: string[]) => void;
    allowCustomValues?: boolean;
  };
}
type FormPolicy = Omit<AccountPolicy, "routing" | "transport" | "codex" | "claude" | "kimi" | "xai" | "antigravity"> & {
  routing: Routing;
  transport: Transport;
  codex: Codex | null;
  claude: Claude | null;
  kimi: Kimi | null;
  xai: Xai | null;
  antigravity: Antigravity | null;
};

const policyForSupplier = (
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

const compatibleIdentityDefaults: CompatibleIdentity = {
  stable_client_identity: false,
  protect_user_identifiers: false,
  custom_metadata_verified: false,
};
const normalizeCompatibleIdentity = (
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
const codexDefaults: Codex = {
  allow_valid_access_after_refresh_failure: false,
  identity_fingerprint_mode: "off",
  cli_only: false,
  allow_app_server: false,
  allow_app_server_clients: [],
  responses_compact_enabled: false,
  identity_confuse: false,
  disable_codex_cloaking: false,
};
const claudeDefaults: Claude = {
  fingerprint_profile: "inherit",
  cloak_mode: "auto",
  rebuild_mid_system_message: false,
};
const kimiDefaults: Kimi = { fingerprint_profile: "inherit" };
const xaiDefaults: Xai = { inject_x_search: false };
const antigravityDefaults: Antigravity = {
  sensitive_words: [],
  signature_cache_enabled: true,
  signature_bypass_strict: false,
};
const capabilityDescriptions: Partial<Record<NonNullable<PolicyView["capabilities"]>[number]["name"], string>> = {
  routing: "使用 LiteLLM 原生设置；旧卡片路由字段不决定当前跨卡路由",
  retry: "使用 LiteLLM 原生重试设置",
  plan_expiry: "在 LiteLLM Router Settings 中设置套餐、额度和到期时间偏好",
  provider_settings: "同步到供应商运行环境，以上方同步结果为准",
};
const defaults: FormPolicy = {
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
    session_affinity: false,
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

const RETRYABLE_STATUSES = new Set([408, 429, 500, 502, 503, 504, 529]);
const POLICY_SECTION_LABELS = {
  overview: "accountPool.policy.sectionOverview",
  routing: "accountPool.policy.sectionRouting",
  quotaModels: "accountPool.policy.sectionQuotaModels",
  transport: "accountPool.policy.transport",
  provider: "accountPool.policy.provider",
} as const;

const FieldCard = ({ children, className = "" }: { children: ReactNode; className?: string }) => (
  <div className={`min-w-0 rounded-lg border border-border bg-background p-4 ${className}`}>{children}</div>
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
  const options = buildAccountPoolPolicyOptions(environment, environments, policies);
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
        <DialogHeader className="shrink-0 border-b border-border px-6 pt-5 pb-3 pr-12">
          <DialogTitle>{t("accountPool.policy.title", { name: environment.name })}</DialogTitle>
          <DialogDescription>{t("accountPool.policy.cardScopedDescription")}</DialogDescription>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="w-fit"
            onClick={() => {
              if (confirmDiscardChanges()) onOpenRuntimeConfig();
            }}
          >
            {t("accountPool.policy.openRuntimeConfig")}
          </Button>
        </DialogHeader>
        <div className="min-h-0 overflow-y-auto overscroll-contain px-6 scroll-pt-24 scroll-pb-20 max-[360px]:scroll-pt-36 sm:scroll-pt-16">
          {query.isPending && <p className="py-6">{t("accountPool.management.loading")}</p>}
          {query.isError && (
            <div className="grid gap-3 py-6" role="alert">
              <p>{t("accountPool.policy.loadFailed")}</p>
              <Button className="w-fit" onClick={() => void query.refetch()}>
                {t("accountPool.retry")}
              </Button>
            </div>
          )}
          {query.data && (
            <PolicyForm
              key={environment.id}
              value={query.data}
              environment={environment}
              options={options}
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
  save,
}: {
  value: PolicyView;
  environment: AccountPoolEnvironment;
  options: AccountPoolPolicyOptions;
  save: (policy: AccountPolicy, version: number) => Promise<PolicyView>;
}) {
  const { t } = useTranslation();
  const sectionId = useId();
  const canEditCompatibleIdentity =
    environment.supplier === "openai_compatible" &&
    value.capabilities?.some(({ name, status }) => name === "identity" && status === "gateway") === true;
  const source = value.policy ?? defaults;
  const sourceRouting = { ...defaults.routing, ...source.routing };
  const initial: FormPolicy = {
    ...defaults,
    ...source,
    routing: sourceRouting,
    transport: { ...defaults.transport, ...source.transport },
    compatible_identity: normalizeCompatibleIdentity(source.compatible_identity),
    codex: source.codex ?? null,
    claude: source.claude ?? null,
    kimi: source.kimi ?? null,
    xai: source.xai ?? null,
    antigravity: source.antigravity ?? null,
  };
  const [policy, setPolicy] = useState<FormPolicy>(initial);
  const [busy, setBusy] = useState(false);
  const [aliases, setAliases] = useState(policy.model_aliases.map((item) => `${item.alias}=${item.target}`).join(", "));
  const [base, setBase] = useState(value);
  const [baseline, setBaseline] = useState(initial);
  const initialAliases = (input: FormPolicy) =>
    input.model_aliases.map((item) => `${item.alias}=${item.target}`).join(", ");
  const edited = JSON.stringify(policy) !== JSON.stringify(baseline) || aliases !== initialAliases(baseline);
  if (!edited && !busy && base !== value) {
    setBase(value);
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
  const groupOptions = options.groups.map((value) => ({
    label: value,
    value,
  }));
  const selectedGroup = groupOptions.find((option) => option.value === policy.group) ?? null;
  const list = (input: string) =>
    input
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
  const updateRouting = <K extends keyof Routing>(field: K, next: Routing[K]) =>
    setPolicy((current) => ({ ...current, routing: { ...current.routing, [field]: next } }));
  const updateTransport = <K extends keyof Transport>(field: K, next: Transport[K]) =>
    setPolicy((current) => ({ ...current, transport: { ...current.transport, [field]: next } }));
  const updateCodex = <K extends keyof Codex>(field: K, next: Codex[K]) =>
    setPolicy((current) => ({ ...current, codex: { ...(current.codex ?? codexDefaults), [field]: next } }));
  const updateCompatibleIdentity = (field: keyof CompatibleIdentity, next: boolean) =>
    setPolicy((current) => ({
      ...current,
      compatible_identity: normalizeCompatibleIdentity({
        ...compatibleIdentityDefaults,
        ...current.compatible_identity,
        [field]: next,
        ...(field === "protect_user_identifiers" ? { custom_metadata_verified: false } : {}),
      }),
    }));
  const updateClaude = <K extends keyof Claude>(field: K, next: Claude[K]) =>
    setPolicy((current) => ({ ...current, claude: { ...(current.claude ?? claudeDefaults), [field]: next } }));
  const updateKimi = <K extends keyof Kimi>(field: K, next: Kimi[K]) =>
    setPolicy((current) => ({ ...current, kimi: { ...(current.kimi ?? kimiDefaults), [field]: next } }));
  const updateXai = <K extends keyof Xai>(field: K, next: Xai[K]) =>
    setPolicy((current) => ({ ...current, xai: { ...(current.xai ?? xaiDefaults), [field]: next } }));
  const updateAntigravity = <K extends keyof Antigravity>(field: K, next: Antigravity[K]) =>
    setPolicy((current) => ({
      ...current,
      antigravity: { ...(current.antigravity ?? antigravityDefaults), [field]: next },
    }));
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
  const jumpToSection = (section: string) => {
    const heading = document.getElementById(`${sectionId}-${section}`);
    heading?.scrollIntoView?.({ block: "start" });
    heading?.focus({ preventScroll: true });
  };
  const sectionHeading = (section: keyof typeof POLICY_SECTION_LABELS) => (
    <h3 id={`${sectionId}-${section}`} tabIndex={-1} className="font-medium">
      {t(POLICY_SECTION_LABELS[section])}
    </h3>
  );
  return (
    <form className="grid gap-4" onSubmit={handleSubmit}>
      <nav
        aria-label={t("accountPool.policy.sectionNavigation")}
        className="sticky top-0 z-sticky -mx-6 flex flex-wrap gap-1.5 border-b border-border bg-popover px-6 py-2"
      >
        {Object.entries(POLICY_SECTION_LABELS).map(([section, label]) => (
          <Button key={section} type="button" variant="outline" size="sm" onClick={() => jumpToSection(section)}>
            {t(label)}
          </Button>
        ))}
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
      <div className="sticky bottom-0 z-sticky -mx-6 flex items-center justify-between gap-3 border-t border-border bg-popover/95 px-6 py-4 backdrop-blur">
        <p className="text-xs text-muted-foreground">{t("accountPool.policy.version", { version: base.version })}</p>
        <Button type="submit" disabled={busy}>
          {t(busy ? "accountPool.config.saving" : "accountPool.config.save")}
        </Button>
      </div>
    </form>
  );
}
