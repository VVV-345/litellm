/** 本文件展示紧凑的 ISP 档案卡片，并管理导入、编辑和删除动作。 */

import { Pencil, Trash2 } from "lucide-react";
import { useEffect, useState, type ChangeEvent } from "react";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import { ConfirmActionDialog } from "@/components/shared/ConfirmActionDialog";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";

import type {
  AccountPoolISPProxy,
  AccountPoolISPProxyUpdateRequest,
  AccountPoolISPSubscription,
} from "../../utils/AccountPoolTypes";

interface ISPProxyCatalogPanelProps {
  profiles: AccountPoolISPProxy[];
  subscription: AccountPoolISPSubscription | null;
  subscriptionLoading: boolean;
  subscriptionFailed: boolean;
  probing: boolean;
  probeFailed: boolean;
  onProbe: (ids: string[]) => void;
  onConfigureSubscription: (url: string) => Promise<void>;
  onRefreshSubscription: () => Promise<void>;
  loading: boolean;
  failed: boolean;
  busy: boolean;
  mutationFailed: boolean;
  onImport: (content: string) => Promise<void>;
  onUpdate: (profileId: string, request: AccountPoolISPProxyUpdateRequest) => Promise<void>;
  onDelete: (profileId: string) => void;
}

interface ISPProxyDraft {
  name: string;
  protocol: "http" | "https" | "socks5";
  host: string;
  port: string;
  expires_on: string;
  username: string;
  password: string;
  clear_credentials: boolean;
  enabled: boolean;
}

const ISP_PROBE_MAX_AGE_MS = 24 * 60 * 60 * 1000;

const draftFrom = (profile: AccountPoolISPProxy): ISPProxyDraft => ({
  name: profile.name,
  protocol: profile.protocol ?? "http",
  host: profile.host ?? "",
  port: profile.port == null ? "" : String(profile.port),
  expires_on: profile.expires_on ?? "",
  username: "",
  password: "",
  clear_credentials: false,
  enabled: profile.enabled,
});

export const ISPProxyCatalogPanel = ({
  profiles,
  subscription,
  subscriptionLoading,
  subscriptionFailed,
  probing,
  probeFailed,
  onProbe,
  onConfigureSubscription,
  onRefreshSubscription,
  loading,
  failed,
  busy,
  mutationFailed,
  onImport,
  onUpdate,
  onDelete,
}: ISPProxyCatalogPanelProps) => {
  const { t } = useTranslation();
  const [source, setSource] = useState("");
  const [subscriptionUrl, setSubscriptionUrl] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draft, setDraft] = useState<ISPProxyDraft | null>(null);
  const [imported, setImported] = useState(false);
  const [subscriptionSaved, setSubscriptionSaved] = useState(false);
  const [saving, setSaving] = useState(false);
  const [savedProfileId, setSavedProfileId] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<AccountPoolISPProxy | null>(null);
  const [now, setNow] = useState(Date.now);

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 60_000);
    return () => clearInterval(timer);
  }, []);

  const disabled = busy || saving || probing;
  const probeableProfiles = profiles;
  const unknown = t("accountPool.proxyGateways.ispUnknown");

  const handleFile = async (event: ChangeEvent<HTMLInputElement>) => {
    const file: File | undefined = event.target.files?.[0];
    if (file) setSource(await file.text());
  };

  const importProfiles = async () => {
    setSaving(true);
    setImported(false);
    try {
      await onImport(source.trim());
      setSource("");
      setImported(true);
    } catch {
      setImported(false);
    } finally {
      setSaving(false);
    }
  };

  const configureSubscription = async () => {
    setSaving(true);
    setSubscriptionSaved(false);
    try {
      await onConfigureSubscription(subscriptionUrl.trim());
      setSubscriptionUrl("");
      setSubscriptionSaved(true);
    } catch {
      setSubscriptionSaved(false);
    } finally {
      setSaving(false);
    }
  };

  const refreshSubscription = async () => {
    setSaving(true);
    setSubscriptionSaved(false);
    try {
      await onRefreshSubscription();
      setSubscriptionSaved(true);
    } catch {
      setSubscriptionSaved(false);
    } finally {
      setSaving(false);
    }
  };

  const saveProfile = async (profileId: string, request: AccountPoolISPProxyUpdateRequest) => {
    setSaving(true);
    try {
      await onUpdate(profileId, request);
      setSavedProfileId(profileId);
      setEditingId(null);
    } catch {
      setSavedProfileId(null);
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="mt-5 border-t border-border/60 pt-4" aria-labelledby="isp-proxy-catalog-title">
      <div className="flex items-center justify-between gap-3">
        <h3 id="isp-proxy-catalog-title" className="text-sm font-medium">
          {t("accountPool.proxyGateways.ispsTitle")}
        </h3>
        <span className="text-xs tabular-nums text-muted-foreground">{profiles.length}</span>
      </div>
      <div className="mt-3 grid gap-2 border-b border-border/60 pb-3">
        <Input
          type="url"
          value={subscriptionUrl}
          onChange={(event) => {
            setSubscriptionUrl(event.target.value);
            setSubscriptionSaved(false);
          }}
          placeholder="https://example.com/isp.yaml"
          aria-label={t("accountPool.proxyGateways.ispSubscriptionUrl")}
          disabled={disabled}
        />
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={disabled || !subscriptionUrl.trim()}
            onClick={() => void configureSubscription()}
          >
            {t("accountPool.proxyGateways.ispSubscriptionImport")}
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={disabled || !subscription?.configured}
            onClick={() => void refreshSubscription()}
          >
            {t("accountPool.proxyGateways.ispSubscriptionRefresh")}
          </Button>
          {subscription && (
            <span className="text-xs text-muted-foreground" role="status">
              {subscription.configured
                ? t("accountPool.proxyGateways.ispSubscriptionConfigured", {
                    enabled: subscription.enabled_node_count,
                    total: subscription.node_count,
                  })
                : t("accountPool.proxyGateways.ispSubscriptionNotConfigured")}
            </span>
          )}
          {subscriptionLoading && (
            <span className="text-xs text-muted-foreground">
              {t("accountPool.proxyGateways.ispSubscriptionLoading")}
            </span>
          )}
          {subscription?.refreshed_at && (
            <span className="text-xs text-muted-foreground">
              {t("accountPool.proxyGateways.ispSubscriptionRefreshedAt", {
                value: new Date(subscription.refreshed_at).toLocaleString(),
              })}
            </span>
          )}
          {subscriptionSaved && (
            <span className="text-xs text-muted-foreground" role="status">
              {t("accountPool.proxyGateways.ispSubscriptionSaved")}
            </span>
          )}
        </div>
        {subscriptionFailed && (
          <p className="text-xs text-destructive" role="alert">
            {t("accountPool.proxyGateways.ispSubscriptionFailed")}
          </p>
        )}
      </div>
      <p className="mt-2 text-xs text-muted-foreground">{t("accountPool.proxyGateways.ispProbeHint")}</p>
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="mt-2"
        disabled={disabled || loading || probeableProfiles.length === 0}
        onClick={() => onProbe(probeableProfiles.map((profile) => profile.id))}
      >
        {t("accountPool.proxyGateways.ispProbeAll")}
      </Button>
      {probeFailed && (
        <p className="mt-2 text-xs text-destructive" role="alert">
          {t("accountPool.proxyGateways.ispProbeRequestFailed")}
        </p>
      )}
      <div className="mt-3 grid gap-2">
        <Input
          type="file"
          accept=".txt,.csv,.yaml,.yml,.json,.conf"
          aria-label={t("accountPool.proxyGateways.ispFile")}
          onChange={(event) => void handleFile(event)}
          disabled={disabled}
        />
        <Textarea
          value={source}
          onChange={(event) => {
            setSource(event.target.value);
            setImported(false);
          }}
          placeholder={t("accountPool.proxyGateways.ispImportPlaceholder")}
          rows={3}
          aria-label={t("accountPool.proxyGateways.ispImport")}
          disabled={disabled}
        />
        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={disabled || !source.trim()}
            onClick={() => void importProfiles()}
          >
            {t("accountPool.proxyGateways.importIsps")}
          </Button>
          {imported && (
            <span className="text-xs text-muted-foreground" role="status">
              {t("accountPool.proxyGateways.ispImported")}
            </span>
          )}
          {mutationFailed && (
            <span className="text-xs text-destructive" role="alert">
              {t("accountPool.proxyGateways.ispMutationFailed")}
            </span>
          )}
        </div>
      </div>
      {failed && (
        <p className="mt-3 text-xs text-destructive" role="alert">
          {t("accountPool.proxyGateways.ispsUnavailable")}
        </p>
      )}
      {!loading && !failed && profiles.length === 0 && (
        <p className="mt-3 text-xs text-muted-foreground">{t("accountPool.proxyGateways.ispsEmpty")}</p>
      )}
      <div className="mt-3 grid gap-2 sm:grid-cols-2">
        {profiles.map((profile) => {
          const probe = profile.last_probe;
          const stale = probe != null && now - new Date(probe.checked_at).getTime() > ISP_PROBE_MAX_AGE_MS;
          const cardProbeLabel =
            probe?.status === "ok" && probe.delay_ms != null
              ? t("accountPool.proxyGateways.ispCardLatency", {
                  value: probe.delay_ms,
                  stale: stale ? t("accountPool.proxyGateways.ispProbeStale") : "",
                })
              : t(`accountPool.proxyGateways.ispProbe_${probe?.status ?? "unknown"}`);
          return (
            <article key={profile.id} className="min-w-0 rounded-md border border-border/70 p-3">
              <div className="flex min-w-0 items-start justify-between gap-2">
                <div className="min-w-0">
                  <p className="break-words text-sm font-medium">
                    {profile.name}
                    <span className="ml-2 text-xs font-normal text-muted-foreground">{cardProbeLabel}</span>
                  </p>
                  <p className="mt-0.5 truncate text-xs text-muted-foreground">
                    {profile.source === "manual" && profile.protocol && profile.host && profile.port != null
                      ? `${profile.protocol}://${profile.host}:${profile.port}`
                      : profile.proxy_type}
                  </p>
                </div>
                <div className="flex shrink-0 flex-col items-end gap-1">
                  <span className="text-xs text-muted-foreground">
                    {t(
                      profile.source === "manual"
                        ? "accountPool.proxyGateways.ispSourceManual"
                        : "accountPool.proxyGateways.ispSourceSubscription",
                    )}
                  </span>
                  <span className={`${profile.enabled ? "text-emerald-700" : "text-muted-foreground"} text-xs`}>
                    {t(
                      profile.enabled
                        ? "accountPool.proxyGateways.ispEnabled"
                        : "accountPool.proxyGateways.ispDisabled",
                    )}
                  </span>
                </div>
              </div>
              <p className="mt-2 text-xs text-muted-foreground">
                {t("accountPool.proxyGateways.ispExpires", {
                  date: profile.expires_on ?? t("accountPool.proxyGateways.ispNoExpiry"),
                })}
                {profile.bound_ports.length > 0 &&
                  ` · ${t("accountPool.proxyGateways.ispPorts", { ports: profile.bound_ports.join(", ") })}`}
              </p>
              <div className="mt-2 space-y-1 break-words text-xs text-muted-foreground" aria-live="polite">
                <p>
                  {t("accountPool.proxyGateways.ispProbeStatus", {
                    value: t(`accountPool.proxyGateways.ispProbe_${probe?.status ?? "unknown"}`),
                  })}
                </p>
                <p>{t("accountPool.proxyGateways.ispExitIp", { value: probe?.exit_ip ?? unknown })}</p>
                <p>
                  {t("accountPool.proxyGateways.ispLocation", {
                    value: [probe?.country, probe?.region, probe?.city].filter(Boolean).join(" / ") || unknown,
                  })}
                </p>
                <p>{t("accountPool.proxyGateways.ispOperator", { value: probe?.isp ?? unknown })}</p>
                <p>
                  {t("accountPool.proxyGateways.ispLatency", {
                    value: probe?.delay_ms != null ? `${probe.delay_ms} ms` : unknown,
                  })}
                </p>
                <p>
                  {t("accountPool.proxyGateways.ispCheckedAt", {
                    value: probe ? new Date(probe.checked_at).toLocaleString() : unknown,
                  })}
                </p>
              </div>
              {probe?.error === "subscription_requires_gateway" && (
                <p className="mt-2 text-xs text-destructive" role="alert">
                  {t("accountPool.proxyGateways.ispSubscriptionProbeGateway")}
                </p>
              )}
              {savedProfileId === profile.id && (
                <p className="mt-1 text-xs text-muted-foreground" role="status">
                  {t("accountPool.proxyGateways.ispSaved")}
                </p>
              )}
              <div className="mt-2 flex justify-end gap-1">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={disabled}
                  aria-label={t("accountPool.proxyGateways.ispProbeOne", { name: profile.name })}
                  onClick={() => onProbe([profile.id])}
                >
                  {t(probing ? "accountPool.proxyGateways.ispProbing" : "accountPool.proxyGateways.ispProbe")}
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  aria-label={t("accountPool.proxyGateways.editIsp", { name: profile.name })}
                  title={t("accountPool.proxyGateways.editIsp", { name: profile.name })}
                  disabled={disabled}
                  onClick={() => {
                    setEditingId(profile.id);
                    setDraft(draftFrom(profile));
                  }}
                >
                  <Pencil className="size-4" />
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  aria-label={t("accountPool.proxyGateways.deleteIsp", { name: profile.name })}
                  title={t("accountPool.proxyGateways.deleteIsp", { name: profile.name })}
                  disabled={disabled || profile.bound_ports.length > 0}
                  onClick={() => setPendingDelete(profile)}
                >
                  <Trash2 className="size-4" />
                </Button>
              </div>
              {editingId === profile.id && draft && (
                <div className="mt-2 grid grid-cols-2 gap-2 border-t border-border/60 pt-3">
                  <Input
                    value={draft.name}
                    onChange={(event) => setDraft({ ...draft, name: event.target.value })}
                    aria-label={t("accountPool.proxyGateways.ispName")}
                    disabled={disabled}
                  />
                  {profile.source === "manual" && (
                    <>
                      <Select
                        value={draft.protocol}
                        onValueChange={(value) => {
                          if (value === "http" || value === "https" || value === "socks5") {
                            setDraft({ ...draft, protocol: value });
                          }
                        }}
                        disabled={disabled}
                      >
                        <SelectTrigger aria-label={t("accountPool.proxyGateways.ispProtocol")}>
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="http">HTTP</SelectItem>
                          <SelectItem value="https">HTTPS</SelectItem>
                          <SelectItem value="socks5">SOCKS5</SelectItem>
                        </SelectContent>
                      </Select>
                      <Input
                        value={draft.host}
                        onChange={(event) => setDraft({ ...draft, host: event.target.value })}
                        aria-label={t("accountPool.proxyGateways.ispHost")}
                        disabled={disabled}
                      />
                      <Input
                        type="number"
                        min={1}
                        max={65535}
                        value={draft.port}
                        onChange={(event) => setDraft({ ...draft, port: event.target.value })}
                        aria-label={t("accountPool.proxyGateways.ispPort")}
                        disabled={disabled}
                      />
                      <Input
                        type="date"
                        value={draft.expires_on}
                        onChange={(event) => setDraft({ ...draft, expires_on: event.target.value })}
                        aria-label={t("accountPool.proxyGateways.ispExpiration")}
                        disabled={disabled}
                      />
                    </>
                  )}
                  <label className="flex items-center gap-2 text-xs">
                    <input
                      type="checkbox"
                      checked={draft.enabled}
                      onChange={(event) => setDraft({ ...draft, enabled: event.target.checked })}
                      disabled={disabled}
                    />
                    {t("accountPool.proxyGateways.ispEnabled")}
                  </label>
                  {profile.source === "subscription" && (
                    <p className="col-span-2 text-xs text-muted-foreground">
                      {t("accountPool.proxyGateways.ispSubscriptionEditHint")}
                    </p>
                  )}
                  {profile.source === "manual" && (
                    <>
                      <Input
                        value={draft.username}
                        onChange={(event) =>
                          setDraft({ ...draft, username: event.target.value, clear_credentials: false })
                        }
                        placeholder={t(
                          profile.credentials_configured && !draft.clear_credentials
                            ? "accountPool.proxyGateways.ispUsernamePlaceholder"
                            : "accountPool.proxyGateways.ispUsername",
                        )}
                        aria-label={t("accountPool.proxyGateways.ispUsername")}
                        disabled={disabled}
                      />
                      <Input
                        type="password"
                        value={draft.password}
                        onChange={(event) =>
                          setDraft({ ...draft, password: event.target.value, clear_credentials: false })
                        }
                        placeholder={t(
                          profile.credentials_configured && !draft.clear_credentials
                            ? "accountPool.proxyGateways.ispPasswordPlaceholder"
                            : "accountPool.proxyGateways.ispPassword",
                        )}
                        aria-label={t("accountPool.proxyGateways.ispPassword")}
                        disabled={disabled}
                      />
                      <div className="col-span-2 space-y-1 text-xs text-muted-foreground">
                        <p>
                          {t(
                            profile.credentials_configured
                              ? "accountPool.proxyGateways.ispCredentialsConfigured"
                              : "accountPool.proxyGateways.ispCredentialsNotConfigured",
                          )}
                        </p>
                        {draft.clear_credentials && (
                          <p className="text-destructive" role="alert">
                            {t("accountPool.proxyGateways.ispCredentialsWillClear")}
                          </p>
                        )}
                      </div>
                    </>
                  )}
                  <div className="col-span-2 flex justify-end gap-2">
                    {profile.source === "manual" && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        disabled={disabled || !profile.credentials_configured}
                        onClick={() => setDraft({ ...draft, username: "", password: "", clear_credentials: true })}
                      >
                        {t("accountPool.proxyGateways.ispClearCredentials")}
                      </Button>
                    )}
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => setEditingId(null)}
                      disabled={disabled}
                    >
                      {t("accountPool.cancel")}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      disabled={
                        disabled ||
                        !draft.name.trim() ||
                        (profile.source === "manual" && (!draft.host.trim() || !draft.port))
                      }
                      onClick={() =>
                        void saveProfile(
                          profile.id,
                          profile.source === "subscription"
                            ? {
                                name: draft.name.trim(),
                                enabled: draft.enabled,
                                clear_credentials: false,
                              }
                            : {
                                name: draft.name.trim(),
                                protocol: draft.protocol,
                                host: draft.host.trim(),
                                port: Number(draft.port),
                                expires_on: draft.expires_on || null,
                                enabled: draft.enabled,
                                username: draft.username || null,
                                password: draft.password || null,
                                clear_credentials: draft.clear_credentials,
                              },
                        )
                      }
                    >
                      {t("accountPool.save")}
                    </Button>
                  </div>
                </div>
              )}
            </article>
          );
        })}
      </div>
      <ConfirmActionDialog
        open={pendingDelete !== null}
        onOpenChange={(open) => !open && setPendingDelete(null)}
        description={
          pendingDelete ? t("accountPool.proxyGateways.deleteIspConfirm", { name: pendingDelete.name }) : ""
        }
        onConfirm={() => {
          if (pendingDelete) {
            onDelete(pendingDelete.id);
            setPendingDelete(null);
          }
        }}
      />
    </section>
  );
};
