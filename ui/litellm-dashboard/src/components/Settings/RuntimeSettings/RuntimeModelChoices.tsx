import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { discoverAccountPoolModelCatalog } from "@/features/account-pool/api/AccountPoolApi";
import { accountPoolQueryKeys } from "@/features/account-pool/hooks/accountPoolQueryKeys";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";

const changesBetween = (before: string[], after: string[]) => ({
  added: after.filter((model) => !before.includes(model)),
  removed: before.filter((model) => !after.includes(model)),
});

export function useRuntimeModelCatalog(accessToken: string | null, environment: AccountPoolEnvironment, open: boolean) {
  const queryClient = useQueryClient();
  const isCodex = environment.channel === "cliproxyapi" && environment.supplier === "openai_codex";
  const sourceDiscovery = environment.channel === "openai_compatible";
  const supportedChannel = isCodex || sourceDiscovery;
  const lifecycleReady = ["ready", "cooling_down", "disabled", "error"].includes(environment.status);
  const supportsDiscovery = supportedChannel && lifecycleReady && !environment.configuration_pending;
  const [lastChanges, setLastChanges] = useState<ReturnType<typeof changesBetween>>();
  const options = {
    queryKey: accountPoolQueryKeys.modelCatalog(accessToken, environment.id, environment.version),
    queryFn: async ({ signal }: { signal: AbortSignal }) => {
      const models = await discoverAccountPoolModelCatalog(accessToken!, environment.id, signal);
      const environmentsKey = accountPoolQueryKeys.environments(accessToken);
      const environmentsState = queryClient.getQueryState(environmentsKey);
      if (!signal.aborted && environmentsState?.status === "success") {
        queryClient.setQueryData<AccountPoolEnvironment[]>(
          environmentsKey,
          (cards) =>
            cards?.map((card) =>
              card.id === environment.id && card.version === environment.version
                ? { ...card, available_models: models }
                : card,
            ),
          { updatedAt: environmentsState.dataUpdatedAt },
        );
      }
      return models;
    },
    enabled: open && accessToken !== null && supportsDiscovery,
    staleTime: Infinity,
    retry: false as const,
  };
  const catalog = useQuery(options);
  const models = catalog.data ?? environment.available_models;
  return {
    models,
    supportsDiscovery,
    sourceDiscovery,
    loading: catalog.isFetching,
    error: catalog.isError,
    changes: lastChanges ?? (catalog.data ? changesBetween(environment.available_models, models) : undefined),
    discover: async () => {
      const result = await catalog.refetch();
      if (result.isSuccess) setLastChanges(changesBetween(models, result.data));
    },
  };
}

export function RuntimeModelChoices({
  catalog,
  selected,
  disabled,
  onChange,
}: {
  catalog: ReturnType<typeof useRuntimeModelCatalog>;
  selected: string[];
  disabled: boolean;
  onChange: (models: string[]) => void;
}) {
  const { t } = useTranslation();
  const { models, supportsDiscovery, sourceDiscovery, loading, error, changes, discover } = catalog;
  const [query, setQuery] = useState("");
  const discoveryKey = sourceDiscovery ? "accountPool.config.fetchModels" : "accountPool.config.discoverModels";
  const filteredModels = useMemo(() => {
    const trimmed = query.trim().toLowerCase();
    return trimmed ? models.filter((model) => model.toLowerCase().includes(trimmed)) : models;
  }, [models, query]);
  let message: string | null = null;
  if (error) {
    message = t("accountPool.config.modelCatalogFailed");
  } else if (changes) {
    message =
      changes.added.length || changes.removed.length
        ? t("accountPool.config.modelCatalogChanges", {
            added: changes.added.join(", ") || "—",
            removed: changes.removed.join(", ") || "—",
          })
        : t("accountPool.config.modelCatalogUnchanged");
  }
  return (
    <div className="grid gap-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Label>{t("accountPool.config.enabledModels")}</Label>
          {models.length > 0 && (
            <Badge variant="secondary" className="tabular-nums">
              {t("accountPool.config.selectedModelsCount", { selected: selected.length, total: models.length })}
            </Badge>
          )}
        </div>
        {supportsDiscovery && (
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={disabled || loading}
              onClick={() => void discover()}
            >
              {t(loading ? "accountPool.config.discoveringModels" : discoveryKey)}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={disabled || models.every((model) => selected.includes(model))}
              onClick={() => onChange([...new Set([...selected, ...models])])}
            >
              {t("accountPool.config.enableAllModels")}
            </Button>
            {selected.length > 0 && (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                disabled={disabled}
                onClick={() => onChange([])}
              >
                {t("accountPool.config.clearModels")}
              </Button>
            )}
          </div>
        )}
      </div>
      {supportsDiscovery && message && (
        <p className="text-xs text-muted-foreground" role="status">
          {message}
        </p>
      )}
      {models.length > 6 && (
        <Input
          aria-label={t("accountPool.config.searchModelsPlaceholder")}
          placeholder={t("accountPool.config.searchModelsPlaceholder")}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          disabled={disabled}
        />
      )}
      <div className="grid max-h-56 gap-1.5 overflow-y-auto rounded-lg border border-border p-2.5 sm:grid-cols-2">
        {filteredModels.map((model) => (
          <label
            key={model}
            className="flex cursor-pointer items-center gap-2 rounded-md px-2 py-1.5 text-sm transition-colors hover:bg-muted/50"
          >
            <Checkbox
              checked={selected.includes(model)}
              disabled={disabled}
              onCheckedChange={(next) =>
                onChange(next === true ? [...selected, model] : selected.filter((id) => id !== model))
              }
            />
            <span className="truncate">{model}</span>
          </label>
        ))}
        {filteredModels.length === 0 && (
          <p className="px-2 py-1 text-sm text-muted-foreground">{t("accountPool.config.noAvailableModels")}</p>
        )}
      </div>
    </div>
  );
}
