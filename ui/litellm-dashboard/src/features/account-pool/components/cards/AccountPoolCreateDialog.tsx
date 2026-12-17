/** 本文件从 AI 提供商入口创建卡片，并按供应商展示授权引导。 */

import { Bot, Plus } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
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
import { toast } from "@/lib/toast";

import {
  createAccountPoolEnvironment,
  createDirectCredentialAccountPoolEnvironment,
  createVertexAccountPoolEnvironment,
} from "../../api/AccountPoolApi";
import { cancelAccountPoolOAuthSession } from "../../api/AccountPoolManagementApi";
import { useAccountPoolProxyOptions } from "../../hooks/useAccountPoolProxyOptions";
import { AccountPoolAuthorizationPanel } from "../credentials/AccountPoolAuthorizationPanel";
import { AccountPoolOpenAICompatibleForm } from "./AccountPoolOpenAICompatibleForm";
import {
  isCompatiblePreset,
  type AccountPoolAuthorization,
  type AccountPoolCreationSupplier,
  type AccountPoolEnvironment,
} from "../../utils/AccountPoolTypes";

const DIRECT_CREDENTIAL_SUPPLIERS: ReadonlySet<AccountPoolCreationSupplier> = new Set([
  "gemini",
  "gemini_interactions",
  "openai_compatible",
  "vertex",
]);

interface AccountPoolCreateDialogProps {
  accessToken: string | null;
  initialAuthorization?: AccountPoolAuthorization | null;
  initialSupplier?: AccountPoolCreationSupplier;
  environments?: readonly AccountPoolEnvironment[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated: () => void;
  onAutomation?: (environmentId: string) => void;
}

export const AccountPoolCreateDialog = ({
  accessToken,
  initialAuthorization = null,
  initialSupplier = "openai_codex",
  environments = [],
  open,
  onOpenChange,
  onCreated,
  onAutomation,
}: AccountPoolCreateDialogProps) => {
  const { t } = useTranslation();
  const [name, setName] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [prefix, setPrefix] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [priority, setPriority] = useState(0);
  const [weight, setWeight] = useState(1);
  const [proxyProfileId, setProxyProfileId] = useState("");
  const [useApiKey, setUseApiKey] = useState(false);
  const [location, setLocation] = useState("us-central1");
  const [vertexFile, setVertexFile] = useState<File | null>(null);
  const supplier = initialSupplier;
  const compatiblePreset = isCompatiblePreset(supplier);
  const compatibleForm = supplier === "openai_compatible" || compatiblePreset;
  const [authorization, setAuthorization] = useState<AccountPoolAuthorization | null>(initialAuthorization);
  const [saving, setSaving] = useState(false);
  const requiresOAuthProxy =
    authorization === null && !compatiblePreset && !DIRECT_CREDENTIAL_SUPPLIERS.has(supplier) && !(supplier === "xai" && useApiKey);
  const {
    profilesQuery: proxyProfilesQuery,
    profiles: proxyProfiles,
    options: proxyOptions,
    defaultLabel,
  } = useAccountPoolProxyOptions(accessToken, open && requiresOAuthProxy);
  const selectedProxyProfileExists = proxyProfiles.some((profile) => profile.id === proxyProfileId);
  const proxySelectionReady = selectedProxyProfileExists && proxyProfilesQuery.isSuccess;
  const canStartOAuth = !saving && Boolean(name.trim()) && proxySelectionReady;
  const completionReported = useRef(false);
  // 重新授权时查询缓存可能仍是上一次的成功状态，必须等到本次授权之后的版本。
  const currentEnvironment = environments.find(
    (environment) =>
      authorization !== null &&
      environment.id === authorization.environment.id &&
      environment.version > authorization.environment.version,
  );
  const authorizationComplete =
    currentEnvironment &&
    ["ready", "cooling_down", "disabled"].includes(currentEnvironment.status) &&
    !currentEnvironment.configuration_pending;

  const resetDraft = useCallback(() => {
    setName("");
    setApiKey("");
    setPrefix("");
    setBaseUrl("");
    setPriority(0);
    setWeight(1);
    setProxyProfileId("");
    setUseApiKey(false);
    setLocation("us-central1");
    setVertexFile(null);
    setAuthorization(null);
  }, []);

  const closeDialog = useCallback(() => {
    resetDraft();
    onOpenChange(false);
  }, [onOpenChange, resetDraft]);

  const handleOpenChange = useCallback(
    (nextOpen: boolean) => {
      if (!nextOpen && saving) return;
      if (!nextOpen) resetDraft();
      onOpenChange(nextOpen);
    },
    [onOpenChange, resetDraft, saving],
  );

  useEffect(() => {
    if (!open || !authorizationComplete || completionReported.current) return;
    completionReported.current = true;
    toast.success(t("accountPool.create.authorizationCompleted"));
    closeDialog();
  }, [open, authorizationComplete, closeDialog, t]);

  const handleCreate = async () => {
    if (compatiblePreset) return;
    const trimmedName = name.trim();
    if (!accessToken || !trimmedName) {
      toast.error(t("accountPool.create.environmentNameRequired"));
      return;
    }
    if (!selectedProxyProfileExists) {
      toast.error(t("accountPool.create.proxyProfileRequired"));
      return;
    }
    setSaving(true);
    const createRequest = {
      name: trimmedName,
      provider: "openai" as const,
      channel: "cliproxyapi" as const,
      supplier,
      proxy_profile_id: proxyProfileId,
    };
    try {
      const result = await createAccountPoolEnvironment(accessToken, createRequest);
      setAuthorization(result);
      onCreated();
      toast.success(t("accountPool.create.created"));
    } catch (error) {
      toast.fromError(error);
    } finally {
      setSaving(false);
    }
  };

  const handleDirectCreate = async () => {
    const trimmedName = name.trim();
    if (!accessToken || !trimmedName || !apiKey.trim()) {
      toast.error(t("accountPool.create.directCredentialRequired"));
      return;
    }
    if (supplier !== "gemini" && supplier !== "gemini_interactions" && supplier !== "xai") return;
    setSaving(true);
    try {
      await createDirectCredentialAccountPoolEnvironment(accessToken, {
        name: trimmedName,
        supplier,
        credential: {
          api_key: apiKey.trim(),
          prefix: prefix.trim(),
          priority,
          weight,
          ...(baseUrl.trim() ? { base_url: baseUrl.trim() } : {}),
          headers: [],
        },
      });
      onCreated();
      toast.success(t("accountPool.create.directCredentialCreated"));
      closeDialog();
    } catch (error) {
      toast.fromError(error);
    } finally {
      setSaving(false);
    }
  };

  const handleVertexCreate = async () => {
    const trimmedName = name.trim();
    if (!accessToken) {
      toast.error(t("accountPool.create.vertexRequired"));
      return;
    }
    const requiredVertexInputMissing = !trimmedName || !vertexFile || !location.trim();
    if (requiredVertexInputMissing) {
      toast.error(t("accountPool.create.vertexRequired"));
      return;
    }
    setSaving(true);
    try {
      await createVertexAccountPoolEnvironment(accessToken, trimmedName, location.trim(), vertexFile);
      onCreated();
      toast.success(t("accountPool.create.vertexCreated"));
      closeDialog();
    } catch (error) {
      toast.fromError(error);
    } finally {
      setSaving(false);
    }
  };

  const cancelAuthorization = async () => {
    if (!accessToken || !authorization) return;
    try {
      await cancelAccountPoolOAuthSession(accessToken, authorization.environment.id);
      toast.success(t("accountPool.create.authorizationCancelled"));
      onCreated();
      closeDialog();
    } catch (error) {
      toast.fromError(error);
    }
  };

  const codexOAuth = authorization?.flow === "browser_oauth" && authorization.environment.supplier === "openai_codex";
  const reauthorizingCodex = codexOAuth && authorization.environment.auth_file_bound;
  const dialogTitle = authorization
    ? t("accountPool.create.authorizationTitle")
    : `${t("accountPool.providers.create")} · ${t(`accountPool.supplier.${supplier}`)}`;
  const dialogDescription = reauthorizingCodex
    ? t("accountPool.create.reauthorizationDescription", { name: authorization.environment.name })
    : t(authorization ? "accountPool.create.authorizationDescription" : "accountPool.create.description");
  const renderProxyProfileSelect = () => (
    <div className="grid gap-2">
      <Label htmlFor="account-pool-proxy-profile">{t("accountPool.create.outboundProxy")}</Label>
      <Select items={proxyOptions} value={proxyProfileId} onValueChange={(value) => setProxyProfileId(value ?? "")}>
        <SelectTrigger
          className="w-full"
          id="account-pool-proxy-profile"
          aria-label={t("accountPool.create.outboundProxy")}
        >
          <SelectValue placeholder={t("accountPool.create.selectProxyProfile")} />
        </SelectTrigger>
        <SelectContent>
          {proxyOptions.map((profile) => (
            <SelectItem key={profile.value} value={profile.value}>
              {profile.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <p className="text-sm text-muted-foreground" role="status">
        {defaultLabel}
      </p>
      {proxyProfilesQuery.isError && (
        <p role="alert" className="text-sm text-destructive">
          {t("accountPool.create.proxyProfilesLoadFailed")}
        </p>
      )}
      {proxyProfilesQuery.isSuccess && proxyProfiles.length === 0 && (
        <p className="text-sm text-muted-foreground">{t("accountPool.create.noProxyProfiles")}</p>
      )}
    </div>
  );
  const blankCodexCard =
    codexOAuth && !reauthorizingCodex && authorization.environment.status === "awaiting_authorization";
  const automationEntry = onAutomation && blankCodexCard && (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-blue-200 bg-blue-50/40 p-4 dark:border-blue-900 dark:bg-blue-950/20">
      <p className="text-xs leading-5 text-muted-foreground">
        {t("accountPool.create.codexAutomationHint")}
      </p>
      <Button type="button" size="sm" variant="outline" onClick={() => onAutomation(authorization.environment.id)}>
        <Bot aria-hidden="true" />
        {t("accountPool.create.browserAutomationAction")}
      </Button>
    </div>
  );
  const renderDialogBody = () => {
    if (authorization) {
      return (
        <AccountPoolAuthorizationPanel
          authorization={authorization}
          idPrefix="account-pool"
          error={currentEnvironment?.last_error}
          accessToken={accessToken}
          environmentId={authorization.environment.id}
        >
          {automationEntry}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => void cancelAuthorization()}>
              {t("accountPool.create.cancelAuthorization")}
            </Button>
            <Button type="button" variant="outline" onClick={closeDialog}>
              {t("common.close")}
            </Button>
          </DialogFooter>
        </AccountPoolAuthorizationPanel>
      );
    }
    if (compatibleForm) {
      return (
        <AccountPoolOpenAICompatibleForm
          key={supplier}
          mode={compatiblePreset ? supplier : "compatible"}
          accessToken={accessToken}
          onClose={closeDialog}
          onCreated={onCreated}
        />
      );
    }
    if (["gemini", "gemini_interactions"].includes(supplier) || (supplier === "xai" && useApiKey)) {
      return (
        <div className="grid gap-4">
          <div className="grid gap-2">
            <Label htmlFor="account-pool-name">{t("accountPool.create.environmentName")}</Label>
            <Input
              id="account-pool-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              maxLength={80}
              autoFocus
            />
          </div>
          {supplier === "xai" ? (
            <div className="flex items-center justify-between rounded-md border bg-muted/30 p-3 text-sm">
              <span className="text-muted-foreground">{t("accountPool.create.authenticationMethod")}</span>
              <div className="flex gap-2">
                <Button type="button" variant="outline" onClick={() => setUseApiKey(false)}>
                  {t("accountPool.create.oauth")}
                </Button>
                <Button type="button" variant="default">
                  {t("accountPool.create.apiKey")}
                </Button>
              </div>
            </div>
          ) : null}
          <div className="grid gap-2 rounded-md border p-4">
            <div className="grid gap-2 border-b pb-3">
              <Label htmlFor="account-pool-direct-key">{t("accountPool.create.apiKey")}</Label>
              <Input
                id="account-pool-direct-key"
                type="password"
                value={apiKey}
                onChange={(event) => setApiKey(event.target.value)}
                autoComplete="off"
              />
            </div>
            <div className="grid gap-3 pt-1 sm:grid-cols-2">
              <div className="grid gap-2">
                <Label htmlFor="account-pool-direct-prefix">{t("accountPool.create.modelPrefix")}</Label>
                <Input
                  id="account-pool-direct-prefix"
                  value={prefix}
                  onChange={(event) => setPrefix(event.target.value)}
                />
              </div>
              <div className="grid gap-2">
                <Label htmlFor="account-pool-direct-base-url">{t("accountPool.create.baseUrl")}</Label>
                <Input
                  id="account-pool-direct-base-url"
                  value={baseUrl}
                  onChange={(event) => setBaseUrl(event.target.value)}
                  placeholder="https://..."
                />
              </div>
              <div className="grid gap-2">
                <Label htmlFor="account-pool-direct-priority">{t("accountPool.create.priority")}</Label>
                <Input
                  id="account-pool-direct-priority"
                  type="number"
                  value={priority}
                  onChange={(event) => setPriority(Number(event.target.value))}
                />
              </div>
              <div className="grid gap-2">
                <Label htmlFor="account-pool-direct-weight">{t("accountPool.create.weight")}</Label>
                <Input
                  id="account-pool-direct-weight"
                  type="number"
                  min={1}
                  max={1000000}
                  value={weight}
                  onChange={(event) => setWeight(Number(event.target.value))}
                />
              </div>
            </div>
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => handleOpenChange(false)} disabled={saving}>
              {t("accountPool.cancel")}
            </Button>
            <Button
              type="button"
              onClick={() => void handleDirectCreate()}
              disabled={saving || !name.trim() || !apiKey.trim()}
            >
              <Plus />
              {saving ? t("accountPool.create.creating") : t("accountPool.providers.create")}
            </Button>
          </DialogFooter>
        </div>
      );
    }
    if (supplier === "xai") {
      return (
        <div className="grid gap-4">
          <div className="grid gap-2">
            <Label htmlFor="account-pool-name">{t("accountPool.create.environmentName")}</Label>
            <Input
              id="account-pool-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              maxLength={80}
              autoFocus
            />
          </div>
          <div className="flex items-center justify-between rounded-md border bg-muted/30 p-3 text-sm">
            <span className="text-muted-foreground">{t("accountPool.create.authenticationMethod")}</span>
            <div className="flex gap-2">
              <Button type="button" variant={useApiKey ? "outline" : "default"} onClick={() => setUseApiKey(false)}>
                {t("accountPool.create.oauth")}
              </Button>
              <Button type="button" variant={useApiKey ? "default" : "outline"} onClick={() => setUseApiKey(true)}>
                {t("accountPool.create.apiKey")}
              </Button>
            </div>
          </div>
          {renderProxyProfileSelect()}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => handleOpenChange(false)} disabled={saving}>
              {t("accountPool.cancel")}
            </Button>
            <Button type="button" onClick={() => void handleCreate()} disabled={!canStartOAuth}>
              <Plus />
              {saving ? t("accountPool.create.creating") : t("accountPool.providers.create")}
            </Button>
          </DialogFooter>
        </div>
      );
    }
    if (supplier === "vertex") {
      return (
        <div className="grid gap-4">
          <div className="grid gap-2">
            <Label htmlFor="account-pool-name">{t("accountPool.create.environmentName")}</Label>
            <Input
              id="account-pool-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              maxLength={80}
              autoFocus
            />
          </div>
          <div className="grid gap-3 rounded-md border p-4">
            <div className="grid gap-2 border-b pb-3">
              <Label htmlFor="account-pool-vertex-file">{t("accountPool.create.vertexFile")}</Label>
              <Input
                id="account-pool-vertex-file"
                type="file"
                accept="application/json,.json"
                onChange={(event) => setVertexFile(event.target.files?.[0] ?? null)}
              />
              <p className="text-xs text-muted-foreground">{t("accountPool.create.vertexFileHint")}</p>
            </div>
            <div className="grid gap-2">
              <Label htmlFor="account-pool-vertex-location">{t("accountPool.create.vertexLocation")}</Label>
              <Input
                id="account-pool-vertex-location"
                value={location}
                onChange={(event) => setLocation(event.target.value)}
              />
            </div>
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => handleOpenChange(false)} disabled={saving}>
              {t("accountPool.cancel")}
            </Button>
            <Button
              type="button"
              onClick={() => void handleVertexCreate()}
              disabled={saving || !name.trim() || !vertexFile}
            >
              <Plus />
              {saving ? t("accountPool.create.creating") : t("accountPool.providers.create")}
            </Button>
          </DialogFooter>
        </div>
      );
    }
    return (
      <div className="grid gap-4">
        <div className="grid gap-2">
          <Label htmlFor="account-pool-name">{t("accountPool.create.environmentName")}</Label>
          <Input
            id="account-pool-name"
            value={name}
            onChange={(event) => setName(event.target.value)}
            maxLength={80}
            placeholder={t("accountPool.create.environmentNamePlaceholder")}
            autoFocus
          />
        </div>
        <div className="flex items-center justify-between rounded-md border bg-muted/30 p-3 text-sm">
          <span className="text-muted-foreground">{t("accountPool.supplier.label")}</span>
          <span>
            {t(`accountPool.supplier.${supplier}`)} · {t("accountPool.create.oauth")}
          </span>
        </div>
        {renderProxyProfileSelect()}
        <DialogFooter className="mt-2">
          <Button type="button" variant="outline" onClick={() => handleOpenChange(false)} disabled={saving}>
            {t("accountPool.cancel")}
          </Button>
          <Button type="button" onClick={() => void handleCreate()} disabled={!canStartOAuth}>
            <Plus />
            {saving ? t("accountPool.create.creating") : t("accountPool.providers.create")}
          </Button>
        </DialogFooter>
      </div>
    );
  };

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className={`max-h-[calc(100dvh-2rem)] overflow-y-auto ${
        compatibleForm ? "sm:max-w-5xl" : "sm:max-w-xl"
      }`}>
        <DialogHeader>
          <DialogTitle>{dialogTitle}</DialogTitle>
          <DialogDescription>{dialogDescription}</DialogDescription>
        </DialogHeader>
        {renderDialogBody()}
      </DialogContent>
    </Dialog>
  );
};
