import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { apiClient } from "@/components/networking";
import { Button } from "@/components/ui/button";
import { ToggleSetting } from "@/components/Settings/RuntimeSettings/RuntimeSettingsFields";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { toast } from "@/lib/toast";
import type { components } from "@/lib/http/schema";

type Settings = components["schemas"]["RequestLogSettings"];
type SettingsView = components["schemas"]["RequestLogSettingsView"];

export function LogSettingsPanel({ accessToken }: { accessToken: string }) {
  const { t } = useTranslation(undefined, { keyPrefix: "logSettings" });
  const query = useQuery({
    queryKey: ["logs", "settings", accessToken],
    queryFn: () => apiClient.get<SettingsView>("/logs/settings", { accessToken }),
    retry: false,
  });
  const [draft, setDraft] = useState<Settings | null>(null);
  const [redactDraft, setRedactDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const values = draft ?? query.data?.values;
  if (query.isPending) return <p role="status">{t("loading")}</p>;
  if (!values || query.isError) return <p role="alert">{t("loadError")}</p>;

  const update = <K extends keyof Settings>(key: K, value: Settings[K]) => setDraft({ ...values, [key]: value });
  const save = async () => {
    if (!query.data) return;
    setBusy(true);
    try {
      const saved = await apiClient.put<SettingsView>("/logs/settings", {
        accessToken,
        body: { version: query.data.version, values },
      });
      await query.refetch();
      setDraft(null);
      setRedactDraft(null);
      toast.success(t(saved.requires_reload ? "savedReload" : "saved"));
    } catch (error) {
      toast.fromError(error);
    } finally {
      setBusy(false);
    }
  };

  const number = (key: keyof Settings, label: string, min: number, max: number) => (
    <div className="space-y-2" key={key}>
      <Label htmlFor={`log-${key}`}>{label}</Label>
      <Input
        id={`log-${key}`}
        type="number"
        min={min}
        max={max}
        value={Number(values[key])}
        disabled={busy}
        onChange={(event) => update(key, Number(event.target.value))}
      />
    </div>
  );
  const toggle = (key: keyof Settings, label: string) => (
    <ToggleSetting
      key={key}
      id={`log-${key}`}
      label={label}
      checked={Boolean(values[key])}
      disabled={busy}
      onChange={(value) => update(key, value)}
    />
  );
  const select = (key: "runtime_log_level" | "runtime_log_format", label: string, options: readonly string[]) => (
    <div className="space-y-2">
      <Label htmlFor={`log-${key}`}>{label}</Label>
      <Select
        value={values[key]}
        disabled={busy}
        items={options.map((option) => ({ value: option, label: option === "inherit" ? t("inherit") : option }))}
        onValueChange={(value) => {
          if (value) update(key, value as Settings[typeof key]);
        }}
      >
        <SelectTrigger id={`log-${key}`} className="w-full bg-background">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {options.map((option) => (
            <SelectItem key={option} value={option}>
              {option === "inherit" ? t("inherit") : option}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
  return (
    <div className="space-y-5 py-4">
      <p className="text-sm text-muted-foreground">{t("intro")}</p>
      <Card>
        <CardHeader>
          <CardTitle>{t("dailyTitle")}</CardTitle>
          <CardDescription>{t("dailyDesc")}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid gap-4 sm:grid-cols-2">
            {number("daily_log_retention_days", t("dailyRetentionDays"), 1, 3650)}
            {number("daily_log_max_rows", t("dailyMaxRows"), 0, 10000000)}
          </div>
          <p className="text-xs text-muted-foreground">{t("dailyCleanupHint")}</p>
          <details className="rounded-lg border p-4">
            <summary className="cursor-pointer font-medium">{t("runtimeSummary")}</summary>
            <p className="my-3 text-xs text-muted-foreground">{t("runtimeHint")}</p>
            <div className="grid gap-4 sm:grid-cols-2">
              {select("runtime_log_level", t("runtimeLevel"), ["inherit", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])}
              {select("runtime_log_format", t("runtimeFormat"), ["inherit", "text", "json"])}
              {toggle("runtime_log_console", t("runtimeConsole"))}
              {toggle("runtime_log_file", t("runtimeFile"))}
              {number("runtime_log_max_mb", t("runtimeMaxMb"), 1, 1000)}
              {number("runtime_log_backups", t("runtimeBackups"), 1, 100)}
              {toggle("runtime_log_stacktrace", t("runtimeStacktrace"))}
              {toggle("runtime_log_quiet_dependencies", t("runtimeQuietDeps"))}
            </div>
            <p className="mt-3 text-xs text-muted-foreground">{t("runtimeFooter")}</p>
          </details>
          <details className="rounded-lg border p-4">
            <summary className="cursor-pointer font-medium">{t("providerSummary")}</summary>
            <div className="mt-4 grid gap-4 sm:grid-cols-2">
              {toggle("file_logging_enabled", t("providerFile"))}
              {toggle("debug_logging_enabled", t("providerDebug"))}
              {toggle("request_log_enabled", t("providerRequest"))}
              {toggle("usage_statistics_enabled", t("providerUsage"))}
              {number("logs_max_total_size_mb", t("providerMaxTotalMb"), 0, 100000)}
              {number("error_logs_max_files", t("providerMaxErrorFiles"), 0, 10000)}
            </div>
            <p className="mt-3 text-xs text-muted-foreground">{t("providerFooter")}</p>
          </details>
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>{t("fullTitle")}</CardTitle>
          <CardDescription>{t("fullDesc")}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid gap-4 sm:grid-cols-2">
            {toggle("full_logging_enabled", t("fullEnabled"))}
            {toggle("full_log_success_enabled", t("fullSuccessEnabled"))}
            {toggle("full_log_skip_failed", t("fullSkipFailed"))}
            {number("full_log_sample_percent", t("fullSamplePercent"), 0, 100)}
            {number("full_log_retention_days", t("fullRetentionDays"), 1, 3650)}
            {number("full_log_max_body_kb", t("fullMaxBodyKb"), 1, 32768)}
            {number("full_log_max_storage_mb", t("fullMaxStorageMb"), 0, 100000)}
          </div>
          <div className="space-y-2">
            <Label htmlFor="log-redact-fields">{t("redactFieldsLabel")}</Label>
            <Input
              id="log-redact-fields"
              disabled={busy}
              value={redactDraft ?? values.log_redact_fields.join(", ")}
              onChange={(event) => {
                setRedactDraft(event.target.value);
                update(
                  "log_redact_fields",
                  event.target.value
                    .split(",")
                    .map((field) => field.trim())
                    .filter(Boolean),
                );
              }}
            />
          </div>
          <p className="text-xs text-muted-foreground">{t("fullFooter1")}</p>
          <p className="text-xs text-muted-foreground">{t("fullFooter2")}</p>
        </CardContent>
      </Card>
      <Button disabled={busy || draft === null} onClick={() => void save()}>
        {t("save")}
      </Button>
    </div>
  );
}
