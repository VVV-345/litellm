"use client";

import dynamic from "next/dynamic";
import ModuleLoading from "@/components/shared/ModuleLoading";
import { canManageAccountPool } from "@/features/account-pool/utils/AccountPoolPermissions";

import {
  loadModelInfoView,
  loadTeamInfoView,
  loadAutoRoutersTabPanel,
  loadAddModelPanel,
  loadLlmCredentialsPanel,
  loadPassThroughPanel,
  loadHealthStatusPanel,
  loadAccessGroupBudgetsPanel,
  loadPriceDataPanel,
  loadModelRuntimeConfiguration,
} from "./preloadModels";

const ModelInfoView = dynamic(loadModelInfoView, { loading: ModuleLoading });
const TeamInfoView = dynamic(loadTeamInfoView, { loading: ModuleLoading });
const AutoRoutersTabPanel = dynamic(loadAutoRoutersTabPanel, {
  loading: ModuleLoading,
});
const AddModelPanel = dynamic(loadAddModelPanel, {
  loading: ModuleLoading,
});
const LlmCredentialsPanel = dynamic(loadLlmCredentialsPanel, {
  loading: ModuleLoading,
});
const PassThroughPanel = dynamic(loadPassThroughPanel, {
  loading: ModuleLoading,
});
const HealthStatusPanel = dynamic(loadHealthStatusPanel, {
  loading: ModuleLoading,
});
const AccessGroupBudgetsPanel = dynamic(loadAccessGroupBudgetsPanel, { loading: ModuleLoading });
const PriceDataPanel = dynamic(loadPriceDataPanel, {
  loading: ModuleLoading,
});
const EnabledModelPricesPanel = dynamic(() => import("./panels/EnabledModelPricesPanel"), { loading: ModuleLoading });
const ModelRuntimeConfiguration = dynamic(loadModelRuntimeConfiguration, { loading: ModuleLoading });

import { useId, useMemo, useState } from "react";
import { ChevronDown, RefreshCw } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { accountPoolQueryKeys } from "@/features/account-pool/hooks/accountPoolQueryKeys";
import useAuthorized from "@/app/(dashboard)/hooks/useAuthorized";
import { modelCostMapQueryOptions } from "@/app/(dashboard)/hooks/models/useModelCostMap";
import { useTeams } from "@/app/(dashboard)/hooks/teams/useTeams";
import { useUISettings } from "@/app/(dashboard)/hooks/uiSettings/useUISettings";
import { all_admin_roles, internalUserRoles } from "@/utils/roles";
import { canCreateModels } from "@/utils/modelPermissions";
import BetaBadge from "@/components/BetaBadge";
import CostOptimizationFeedbackBanner from "@/components/molecules/cost_optimization_feedback_banner";
import { useModelDetailRouting } from "@/app/(dashboard)/models-and-endpoints/detailNavigation";
import { useModelDashboardData } from "@/app/(dashboard)/models-and-endpoints/useModelDashboardData";
import AllModelsPanel from "@/app/(dashboard)/models-and-endpoints/panels/AllModelsPanel";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { DashboardSection } from "@/components/shared/DashboardSection";
import { useSearchParams } from "next/navigation";

type ModelTabSlug =
  | "add"
  | "auto-routers"
  | "llm-credentials"
  | "pass-through"
  | "health"
  | "access-group-budgets"
  | "enabled-prices"
  | "price-data";

const BASE_TAB_KEY = "all-models";
const ADVANCED_TABS = new Set(["llm-credentials", "access-group-budgets", "price-data"]);

const TAB_LABEL_KEYS: Record<ModelTabSlug, string> = {
  add: "models.addModel",
  "auto-routers": "models.autoRouters",
  "llm-credentials": "models.llmCredentials",
  "pass-through": "models.passThrough",
  health: "models.health",
  "access-group-budgets": "models.accessGroupBudgets",
  "enabled-prices": "models.enabledPrices.title",
  "price-data": "models.priceDataReload",
};

const renderPanel = (key: string) => {
  switch (key) {
    case BASE_TAB_KEY:
      return <AllModelsPanel />;
    case "auto-routers":
      return <AutoRoutersTabPanel />;
    case "add":
      return <AddModelPanel />;
    case "llm-credentials":
      return <LlmCredentialsPanel />;
    case "pass-through":
      return <PassThroughPanel />;
    case "health":
      return <HealthStatusPanel />;
    case "access-group-budgets":
      return <AccessGroupBudgetsPanel />;
    case "price-data":
      return <PriceDataPanel />;
    case "enabled-prices":
      return <EnabledModelPricesPanel />;
    default:
      return null;
  }
};

export default function ModelsAndEndpointsPage() {
  const { t } = useTranslation();
  const { accessToken, userRole, userId: userID, premiumUser, isViewOnly } = useAuthorized();
  const { data: teams } = useTeams();
  const { data: uiSettings } = useUISettings();
  const queryClient = useQueryClient();
  const { modelId, teamId, close } = useModelDetailRouting();
  const { availableModelAccessGroups, allModelsOnProxy } = useModelDashboardData();
  const searchParams = useSearchParams();
  const accountId = searchParams?.get("account_id");

  const requestedTab = searchParams?.get("tab") ?? BASE_TAB_KEY;
  const [tabSelection, setTabSelection] = useState<{ query: string; value: string } | null>(null);
  const selectedTab = tabSelection?.query === requestedTab ? tabSelection.value : requestedTab;
  const setActiveKey = (value: string) => setTabSelection({ query: requestedTab, value });
  const [lastRefreshed, setLastRefreshed] = useState("");
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const advancedTabsId = useId();

  const isInternalUser = userRole && internalUserRoles.includes(userRole);
  const canCreate = canCreateModels(
    { userRole, userID },
    {
      teams: teams ?? null,
      disabledForInternalUsers:
        isInternalUser === true && uiSettings?.values?.disable_model_add_for_internal_users === true,
    },
  );
  const isAdmin = all_admin_roles.includes(userRole);
  const canViewEnabledPrices = canManageAccountPool(userRole, isViewOnly);

  const visibleSlugs = useMemo<Array<"" | ModelTabSlug>>(
    () => [
      "",
      ...(canCreate ? (["add"] as const) : []),
      ...(isAdmin || canCreate ? (["auto-routers"] as const) : []),
      ...(canViewEnabledPrices ? (["enabled-prices"] as const) : []),
      ...(isAdmin
        ? ([
            "llm-credentials",
            "pass-through",
            "health",
            "access-group-budgets",
            "price-data",
          ] as const)
        : []),
    ],
    [canCreate, canViewEnabledPrices, isAdmin],
  );

  const activeKey = visibleSlugs.some((slug) => (slug || BASE_TAB_KEY) === selectedTab) ? selectedTab : BASE_TAB_KEY;
  const advancedVisible = advancedOpen || ADVANCED_TABS.has(activeKey);
  const allModelsLabel = isAdmin ? t("models.allModels") : t("models.yourModels");
  const tabLabel = (slug: "" | ModelTabSlug): React.ReactNode => {
    if (!slug) return allModelsLabel;
    if (slug === "pass-through") return t("nativeWorkspace.endpoints");
    if (slug === "auto-routers" || slug === "access-group-budgets") {
      return (
        <span className="flex items-center gap-2">
          {t(TAB_LABEL_KEYS[slug])} <BetaBadge />
        </span>
      );
    }
    return t(TAB_LABEL_KEYS[slug]);
  };

  const handleRefreshClick = () => {
    setLastRefreshed(new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }));
    if (activeKey === "enabled-prices") {
      void queryClient.invalidateQueries({ queryKey: accountPoolQueryKeys.environments(accessToken) });
      void queryClient.invalidateQueries({ queryKey: modelCostMapQueryOptions().queryKey });
      return;
    }
    queryClient.invalidateQueries({ queryKey: ["models", "list"] });
  };

  const invalidateModels = () => queryClient.invalidateQueries({ queryKey: ["models", "list"] });

  if (teamId) {
    return (
      <div className="w-full h-full">
        <TeamInfoView
          teamId={teamId}
          onClose={close}
          accessToken={accessToken}
          is_team_admin={userRole === "Admin"}
          is_proxy_admin={userRole === "Proxy Admin"}
          userModels={allModelsOnProxy}
          editTeam={false}
          onUpdate={invalidateModels}
          premiumUser={premiumUser}
        />
      </div>
    );
  }

  return (
    <div className="min-w-0 p-4 lg:p-6">
      <div className="flex min-w-0 w-full flex-col gap-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold">{t("models.title")}</h2>
            {isAdmin ? (
              <p className="text-sm text-muted-foreground">{t("models.adminDescription")}</p>
            ) : (
              <p className="text-sm text-muted-foreground">{t("models.teamDescription")}</p>
            )}
          </div>
        </div>

        <CostOptimizationFeedbackBanner />
        {canViewEnabledPrices && accountId && <DashboardSection title={t("ui.Advanced Settings")} collapsible>
          <ModelRuntimeConfiguration accountId={accountId} />
        </DashboardSection>}

        {modelId ? (
          <ModelInfoView
            modelId={modelId}
            onClose={close}
            accessToken={accessToken}
            userID={userID}
            userRole={userRole}
            isViewOnly={isViewOnly}
            onModelUpdate={invalidateModels}
            modelAccessGroups={availableModelAccessGroups}
          />
        ) : (
          <Tabs value={activeKey} onValueChange={setActiveKey} className="min-w-0 gap-4">
            <div className="flex min-w-0 flex-wrap items-start gap-3 rounded-xl border bg-card p-3 shadow-sm">
              <TabsList variant="line" className="h-auto group-data-horizontal/tabs:h-auto min-w-0 flex-1 basis-80 flex-wrap justify-start gap-2">
                {visibleSlugs.filter((slug) => !ADVANCED_TABS.has(slug)).map((slug) => {
                  const key = slug || BASE_TAB_KEY;
                  return <TabsTrigger key={key} value={key} className="flex-none">{tabLabel(slug)}</TabsTrigger>;
                })}
                <div id={advancedTabsId} role="presentation" className={advancedVisible ? "flex basis-full flex-wrap gap-2 border-t pt-2" : "hidden"}>
                  {advancedVisible && visibleSlugs.filter((slug) => ADVANCED_TABS.has(slug)).map((slug) => (
                    <TabsTrigger key={slug} value={slug} className="flex-none rounded-lg border px-3 py-2">
                      {tabLabel(slug)}
                    </TabsTrigger>
                  ))}
                </div>
              </TabsList>
              <div className="ml-auto flex flex-wrap items-center gap-2">
                {visibleSlugs.some((slug) => ADVANCED_TABS.has(slug)) && (
                  <Button variant="outline" size="sm" aria-expanded={advancedVisible} aria-controls={advancedTabsId}
                    onClick={() => {
                      if (advancedVisible && ADVANCED_TABS.has(activeKey)) setActiveKey(BASE_TAB_KEY);
                      setAdvancedOpen(!advancedVisible);
                    }}>
                    <ChevronDown className={advancedVisible ? "rotate-180" : ""} aria-hidden="true" />
                    {t("nativeWorkspace.advancedConnections")}
                  </Button>
                )}
                {lastRefreshed && (
                  <span className="text-xs text-muted-foreground">
                    {t("models.lastRefreshed", { time: lastRefreshed })}
                  </span>
                )}
                <Button variant="ghost" size="icon-sm" onClick={handleRefreshClick} aria-label={t("models.refresh")}>
                  <RefreshCw />
                </Button>
              </div>
            </div>
            {visibleSlugs.map((slug) => {
              const key = slug || BASE_TAB_KEY;
              return (
                <TabsContent key={key} value={key} className="min-w-0 rounded-xl border bg-card p-4 shadow-sm">
                  {renderPanel(key)}
                </TabsContent>
              );
            })}
          </Tabs>
        )}
      </div>
    </div>
  );
}
