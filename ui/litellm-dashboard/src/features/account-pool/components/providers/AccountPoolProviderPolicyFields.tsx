/** 渲染认证摘要和供应商独有的单卡策略字段。 */

import { memo, useId, type ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { MultiSelect } from "@/components/shared/MultiSelect";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";

import { AccountPoolCardQuota } from "../cards/AccountPoolCardQuota";
import type { AccountPolicy } from "../../api/AccountPoolManagementApi";
import type { AccountPoolEnvironment } from "../../utils/AccountPoolTypes";
import type { AccountPoolPolicyOption } from "../../utils/accountPoolPolicyOptions";

type Codex = NonNullable<AccountPolicy["codex"]>;
type Claude = NonNullable<AccountPolicy["claude"]>;
type Kimi = NonNullable<AccountPolicy["kimi"]>;
type Xai = NonNullable<AccountPolicy["xai"]>;
type Antigravity = NonNullable<AccountPolicy["antigravity"]>;
type CompatibleIdentity = NonNullable<AccountPolicy["compatible_identity"]>;

interface AccountPoolProviderPolicyFieldsProps {
  environment: AccountPoolEnvironment;
  busy: boolean;
  codex: Codex;
  claude: Claude;
  kimi: Kimi;
  xai: Xai;
  antigravity: Antigravity;
  compatibleIdentity?: CompatibleIdentity;
  onCompatibleIdentityChange: (field: keyof CompatibleIdentity, next: boolean) => void;
  codexClientOptions: AccountPoolPolicyOption[];
  sensitiveWordOptions: AccountPoolPolicyOption[];
  onCodexChange: <K extends keyof Codex>(field: K, value: Codex[K]) => void;
  onClaudeChange: <K extends keyof Claude>(field: K, value: Claude[K]) => void;
  onKimiChange: <K extends keyof Kimi>(field: K, value: Kimi[K]) => void;
  onXaiChange: <K extends keyof Xai>(field: K, value: Xai[K]) => void;
  onAntigravityChange: <K extends keyof Antigravity>(field: K, value: Antigravity[K]) => void;
}

interface ToggleFieldProps {
  label: string;
  description: string;
  checked: boolean;
  onChange: (next: boolean) => void;
  disabled?: boolean;
  detail?: ReactNode;
}

interface SelectFieldProps {
  label: string;
  description: string;
  value: string;
  options: readonly string[];
  disabledOption?: string;
  onChange: (next: string) => void;
}

interface MultiFieldProps {
  label: string;
  description: string;
  value: string[];
  options: AccountPoolPolicyOption[];
  onChange: (next: string[]) => void;
}

const FieldCard = ({ children }: { children: ReactNode }) => (
  <div className="min-w-0 rounded-xl border border-border/80 bg-card/70 p-4 transition-colors hover:border-border">
    {children}
  </div>
);

const AccountPoolProviderPolicyFieldsComponent = ({
  environment,
  busy,
  codex,
  claude,
  kimi,
  xai,
  antigravity,
  compatibleIdentity,
  onCompatibleIdentityChange,
  codexClientOptions,
  sensitiveWordOptions,
  onCodexChange,
  onClaudeChange,
  onKimiChange,
  onXaiChange,
  onAntigravityChange,
}: AccountPoolProviderPolicyFieldsProps) => {
  const { t } = useTranslation();
  const verificationLabel = useId();
  const toggleField = ({ label, description, checked, onChange, disabled = false, detail }: ToggleFieldProps) => (
    <FieldCard>
      <div className="flex min-w-0 items-start justify-between gap-4">
        <div className="min-w-0 space-y-1">
          <Label className="block break-words leading-5">{label}</Label>
          <p className="break-words text-xs leading-5 text-muted-foreground">{description}</p>
        </div>
        <Switch
          aria-label={label}
          checked={checked}
          disabled={busy || disabled}
          onCheckedChange={(next) => onChange(next === true)}
        />
      </div>
      {detail}
    </FieldCard>
  );
  const selectField = ({ label, description, value, options, disabledOption, onChange }: SelectFieldProps) => (
    <FieldCard>
      <div className="grid min-w-0 gap-2">
        <div className="space-y-1">
          <Label className="block break-words leading-5">{label}</Label>
          <p className="break-words text-xs leading-5 text-muted-foreground">{description}</p>
        </div>
        <Select value={value} disabled={busy} onValueChange={(next) => next !== null && onChange(next)}>
          <SelectTrigger aria-label={label} className="w-full">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {options.map((option) => (
              <SelectItem key={option} value={option} disabled={option === disabledOption}>
                {t(`accountPool.policy.options.${option}`)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
    </FieldCard>
  );
  const multiField = ({ label, description, value, options, onChange }: MultiFieldProps) => (
    <FieldCard>
      <div className="grid min-w-0 gap-2">
        <div className="space-y-1">
          <Label className="block break-words leading-5">{label}</Label>
          <p className="break-words text-xs leading-5 text-muted-foreground">{description}</p>
        </div>
        <MultiSelect
          value={value}
          options={Array.from(
            new Map(
              [...options, ...value.map((item) => ({ label: item, value: item }))].map((item) => [item.value, item]),
            ).values(),
          )}
          onValueChange={onChange}
          allowCustomValues
          disabled={busy}
          placeholder={t("accountPool.policy.selectOrCreate")}
          emptyText={t("accountPool.policy.noMatchingOptions")}
        />
      </div>
    </FieldCard>
  );
  const summary = (
    <div className="grid gap-2 lg:col-span-2">
      <AccountPoolCardQuota environment={environment} />
      <p className="text-xs leading-5 text-muted-foreground">{t("accountPool.policy.subscriptionReadOnly")}</p>
    </div>
  );

  switch (environment.supplier) {
    case "openai_compatible": {
      if (!compatibleIdentity) return summary;
      const stableApp: ToggleFieldProps = {
        label: t("accountPool.policy.stableClientIdentity"),
        description: t("accountPool.policy.stableClientIdentityDescription"),
        checked: compatibleIdentity.stable_client_identity,
        onChange: (next) => onCompatibleIdentityChange("stable_client_identity", next),
      };
      const protectIdentifiers: ToggleFieldProps = {
        label: t("accountPool.policy.protectUserIdentifiers"),
        description: t("accountPool.policy.protectUserIdentifiersDescription"),
        checked: compatibleIdentity.protect_user_identifiers,
        onChange: (next) => onCompatibleIdentityChange("protect_user_identifiers", next),
        detail: compatibleIdentity.protect_user_identifiers && (
          <Label className="mt-3 flex items-start gap-2 border-t pt-3 text-sm font-normal">
            <Checkbox
              aria-labelledby={verificationLabel}
              checked={compatibleIdentity.custom_metadata_verified === true}
              disabled={busy}
              onCheckedChange={(next) => onCompatibleIdentityChange("custom_metadata_verified", next === true)}
            />
            <span id={verificationLabel}>{t("accountPool.policy.verifiedCustomMetadata")}</span>
          </Label>
        ),
      };
      return (
        <>
          {summary}
          <p
            role="status"
            className="rounded-xl border border-blue-500/25 bg-blue-500/5 px-3.5 py-2.5 text-xs leading-5 text-muted-foreground lg:col-span-2"
          >
            {t("accountPool.policy.compatibleDefaultProtectedNotice")}
          </p>
          {toggleField(stableApp)}
          {toggleField(protectIdentifiers)}
        </>
      );
    }
    case "openai_codex": {
      const authFileBound = environment.auth_file_bound ?? environment.configured_models != null;
      const identityModeField: SelectFieldProps = {
        label: t("accountPool.policy.identity_fingerprint_mode"),
        description: t(
          authFileBound
            ? "accountPool.policy.identityFingerprintModeDescription"
            : "accountPool.policy.managedRequiresAuth",
        ),
        value: codex.identity_fingerprint_mode,
        options: ["off", "managed", "device", "session", "full"],
        disabledOption: authFileBound ? undefined : "managed",
        onChange: (next) => onCodexChange("identity_fingerprint_mode", next as Codex["identity_fingerprint_mode"]),
      };
      return (
        <>
          {summary}
          {toggleField({
            label: t("accountPool.credential.fallback"),
            description: t("accountPool.credential.fallbackHelp"),
            checked: codex.allow_valid_access_after_refresh_failure ?? true,
            onChange: (next) => onCodexChange("allow_valid_access_after_refresh_failure", next),
          })}
          {selectField(identityModeField)}
          {toggleField({
            label: t("accountPool.policy.cli_only"),
            description: t("accountPool.policy.cliOnlyDescription"),
            checked: codex.cli_only,
            onChange: (next) => {
              onCodexChange("cli_only", next);
              if (!next) onCodexChange("allow_app_server", false);
            },
          })}
          {toggleField({
            label: t("accountPool.policy.allow_app_server"),
            description: t("accountPool.policy.allowAppServerDescription"),
            checked: codex.allow_app_server,
            disabled: !codex.cli_only,
            onChange: (next) => onCodexChange("allow_app_server", next),
          })}
          {multiField({
            label: t("accountPool.policy.allow_app_server_clients"),
            description: t("accountPool.policy.appServerClientsDescription"),
            value: codex.allow_app_server_clients,
            options: codexClientOptions,
            onChange: (next) => onCodexChange("allow_app_server_clients", next),
          })}
          {toggleField({
            label: t("accountPool.policy.responses_compact_enabled"),
            description: t("accountPool.policy.responsesCompactDescription"),
            checked: codex.responses_compact_enabled,
            onChange: (next) => onCodexChange("responses_compact_enabled", next),
          })}
          {toggleField({
            label: t("accountPool.policy.identity_confuse"),
            description: t("accountPool.policy.identityConfuseDescription"),
            checked: codex.identity_confuse,
            onChange: (next) => onCodexChange("identity_confuse", next),
          })}
          {toggleField({
            label: t("accountPool.policy.disable_codex_cloaking"),
            description: t("accountPool.policy.disableCodexCloakingDescription"),
            checked: codex.disable_codex_cloaking,
            onChange: (next) => onCodexChange("disable_codex_cloaking", next),
          })}
        </>
      );
    }
    case "anthropic_claude":
      return (
        <>
          {summary}
          {selectField({
            label: t("accountPool.policy.fingerprint_profile"),
            description: t("accountPool.policy.claudeFingerprintDescription"),
            value: claude.fingerprint_profile,
            options: ["inherit", "claude-code-cli"],
            onChange: (next) => onClaudeChange("fingerprint_profile", next as Claude["fingerprint_profile"]),
          })}
          {selectField({
            label: t("accountPool.policy.cloak_mode"),
            description: t("accountPool.policy.claudeCloakDescription"),
            value: claude.cloak_mode,
            options: ["auto", "always", "never"],
            onChange: (next) => onClaudeChange("cloak_mode", next as Claude["cloak_mode"]),
          })}
          {toggleField({
            label: t("accountPool.policy.rebuild_mid_system_message"),
            description: t("accountPool.policy.rebuildSystemDescription"),
            checked: claude.rebuild_mid_system_message,
            onChange: (next) => onClaudeChange("rebuild_mid_system_message", next),
          })}
        </>
      );
    case "kimi":
      return (
        <>
          {summary}
          {selectField({
            label: t("accountPool.policy.fingerprint_profile"),
            description: t("accountPool.policy.kimiFingerprintDescription"),
            value: kimi.fingerprint_profile,
            options: ["inherit", "claude-code-cli"],
            onChange: (next) => onKimiChange("fingerprint_profile", next as Kimi["fingerprint_profile"]),
          })}
          <p className="rounded-lg border bg-muted/30 p-4 text-sm leading-6 lg:col-span-2">
            {t("accountPool.policy.kimiDeviceIdAuto")}
          </p>
        </>
      );
    case "xai":
      return (
        <>
          {summary}
          {toggleField({
            label: t("accountPool.policy.inject_x_search"),
            description: t("accountPool.policy.xSearchDescription"),
            checked: xai.inject_x_search,
            onChange: (next) => onXaiChange("inject_x_search", next),
          })}
        </>
      );
    case "google_antigravity":
      return (
        <>
          {summary}
          {multiField({
            label: t("accountPool.policy.sensitive_words"),
            description: t("accountPool.policy.sensitiveWordsDescription"),
            value: antigravity.sensitive_words,
            options: sensitiveWordOptions,
            onChange: (next) => onAntigravityChange("sensitive_words", next),
          })}
          {toggleField({
            label: t("accountPool.policy.signature_cache_enabled"),
            description: t("accountPool.policy.signatureCacheDescription"),
            checked: antigravity.signature_cache_enabled,
            onChange: (next) => onAntigravityChange("signature_cache_enabled", next),
          })}
          {toggleField({
            label: t("accountPool.policy.signature_bypass_strict"),
            description: t("accountPool.policy.signatureBypassDescription"),
            checked: antigravity.signature_bypass_strict,
            onChange: (next) => onAntigravityChange("signature_bypass_strict", next),
          })}
        </>
      );
    default:
      return (
        <>
          {summary}
          <p className="rounded-lg border bg-muted/30 p-4 text-sm leading-6 text-muted-foreground lg:col-span-2">
            {t("accountPool.policy.providerPending")}
          </p>
        </>
      );
  }
};

export const AccountPoolProviderPolicyFields = memo(AccountPoolProviderPolicyFieldsComponent);
