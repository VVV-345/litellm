"use client";

import { ColumnDef } from "@tanstack/react-table";
import Link from "next/link";
import { Copy, Info, Loader2, Pencil, RefreshCw, Trash2 } from "lucide-react";

import { ProviderLogo } from "@/components/molecules/models/ProviderLogo";
import { ModelData } from "@/components/model_dashboard/types";
import { DataTableSortHeader } from "@/components/shared/DataTable";
import { CellTooltip, DateCell, formatCellDate, IdCell, StatusBadge } from "@/components/shared/table_cells";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import { Switch } from "@/components/ui/switch";
import { getDisplayModelName } from "@/components/view_model/model_name_display";
import { copyToClipboard } from "@/utils/dataUtils";
import { isAdminRole } from "@/utils/roles";
import { useTranslation } from "react-i18next";
import { referenceForDeployment } from "../utils/modelPriceCatalog";

export const MODEL_ID_COLUMN_ID = "model_info_id";
export const MODEL_NAME_COLUMN_ID = "model_name";
export const CREDENTIALS_COLUMN_ID = "litellm_credential_name";
export const CREATED_BY_COLUMN_ID = "model_info_created_by";
export const UPDATED_AT_COLUMN_ID = "model_info_updated_at";
export const COSTS_COLUMN_ID = "input_cost";
export const TEAM_ID_COLUMN_ID = "model_info_team_id";
export const ACCESS_GROUPS_COLUMN_ID = "model_info_access_groups";
export const STATUS_COLUMN_ID = "model_info_db_model";

const COLUMN_ID_TO_SERVER_SORT_FIELD: Record<string, string> = {
  [COSTS_COLUMN_ID]: "costs",
  [STATUS_COLUMN_ID]: "status",
  [CREATED_BY_COLUMN_ID]: "created_at",
  [UPDATED_AT_COLUMN_ID]: "updated_at",
};

export const toServerSortField = (columnId: string): string => COLUMN_ID_TO_SERVER_SORT_FIELD[columnId] ?? columnId;

const formatShortDate = (value: string | null | undefined): string | null => {
  if (!value) {
    return null;
  }
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : formatCellDate(date, "date");
};

function ModelInformationCell({ model, displayName }: { model: ModelData; displayName: string }) {
  const { t } = useTranslation();
  const litellmModelName = model.litellm_model_name || "-";
  const managed = model.model_info.managed_by === "account_pool";
  const priceKey = model.model_info.account_pool_price_reference;
  const provider = managed ? priceKey?.split("/", 1)[0] : model.provider;
  const subtitle = managed ? priceKey ?? t("ui.Unknown provider") : litellmModelName;

  return (
    <HoverCard>
      <HoverCardTrigger
        render={
          <div className="flex min-w-0 items-center gap-2.5" data-testid={`model-information-${model.model_info.id}`} />
        }
      >
        {provider ? (
          <ProviderLogo provider={provider} className="size-6 shrink-0" />
        ) : (
          <span className="flex size-6 shrink-0 items-center justify-center rounded-md bg-muted text-xs text-muted-foreground">
            -
          </span>
        )}
        <span className="flex min-w-0 flex-col gap-0.5">
          <span className="max-w-60 truncate text-sm font-medium text-foreground" title={displayName}>
            {displayName}
          </span>
          <span className="max-w-60 truncate font-mono text-xs text-muted-foreground" title={subtitle}>
            {subtitle}
          </span>
        </span>
      </HoverCardTrigger>
      <HoverCardContent align="start" className="w-80">
        <div className="flex flex-col gap-3">
          <div className="flex items-center gap-2">
            {provider ? <ProviderLogo provider={provider} className="size-4 shrink-0" /> : null}
            <span className="truncate text-xs text-muted-foreground">{provider || t("ui.Unknown provider")}</span>
          </div>
          <div className="flex flex-col gap-0.5">
            <span className="text-xs text-muted-foreground">{t("ui.Public Model Name")}</span>
            <span className="truncate text-sm font-medium text-foreground" title={displayName}>
              {displayName}
            </span>
          </div>
          <div className="flex flex-col gap-0.5">
            <span className="text-xs text-muted-foreground">{t(managed ? "models.catalog.forwardingModel" : "ui.LiteLLM Model Name")}</span>
            <span className="flex min-w-0 items-center gap-1.5">
              <span className="truncate font-mono text-sm text-foreground" title={litellmModelName}>
                {litellmModelName}
              </span>
              <button
                type="button"
                aria-label={t("ui.Copy LiteLLM model name")}
                data-testid={`copy-litellm-model-name-${model.model_info.id}`}
                className="shrink-0 cursor-pointer text-muted-foreground hover:text-foreground"
                onClick={() => void copyToClipboard(litellmModelName, t("ui.LiteLLM model name copied"))}
              >
                <Copy className="size-3.5" />
              </button>
            </span>
          </div>
        </div>
      </HoverCardContent>
    </HoverCard>
  );
}

function CredentialsHeader() {
  const { t } = useTranslation();
  return (
    <span className="flex items-center gap-1">
      {t("ui.Credentials")}
      <HoverCard>
        <HoverCardTrigger
          render={
            <button
              type="button"
              aria-label={t("ui.About credential types")}
              data-testid="credentials-header-info"
              className="cursor-pointer text-muted-foreground hover:text-foreground"
            />
          }
        >
          <Info className="size-3.5" />
        </HoverCardTrigger>
        <HoverCardContent align="start" className="w-80">
          <div className="flex flex-col gap-3">
            <span className="text-sm font-medium text-foreground">{t("ui.Credential types")}</span>
            <div className="flex flex-col gap-1">
              <span className="flex items-center gap-1.5 text-sm font-medium text-info">
                <RefreshCw className="size-3.5" />
                {t("ui.Reusable")}
              </span>
              <span className="text-xs text-muted-foreground">
                {t("ui.Credentials saved in LiteLLM that can be added to models repeatedly.")}
              </span>
            </div>
            <div className="flex flex-col gap-1">
              <span className="flex items-center gap-1.5 text-sm font-medium text-foreground">
                <Pencil className="size-3.5" />
                {t("ui.Manual")}
              </span>
              <span className="text-xs text-muted-foreground">
                {t("ui.Credentials added directly during model creation or defined in the config file.")}
              </span>
            </div>
          </div>
        </HoverCardContent>
      </HoverCard>
    </span>
  );
}

function CredentialsCell({ credentialName }: { credentialName: string | undefined }) {
  const { t } = useTranslation();
  if (!credentialName) {
    return (
      <Badge variant="outline" className="gap-1 font-normal text-muted-foreground">
        <Pencil className="size-3" />
        {t("ui.Manual")}
      </Badge>
    );
  }

  return (
    <span className="flex min-w-0 items-center gap-1.5 text-xs font-medium text-info" title={credentialName}>
      <RefreshCw className="size-3 shrink-0" />
      <span className="truncate">{credentialName}</span>
    </span>
  );
}

function CreatedByCell({ model }: { model: ModelData }) {
  const { t } = useTranslation();
  const isConfigModel = !model.model_info?.db_model;
  const createdAt = formatShortDate(model.model_info.created_at);
  const primary = isConfigModel ? t("ui.Defined in config") : model.model_info.created_by || t("ui.Unknown");
  const secondaryForDbModel = createdAt ?? t("ui.Unknown date");

  return (
    <div className="flex min-w-0 flex-col gap-0.5">
      <span className="max-w-44 truncate text-sm text-foreground" title={primary}>
        {primary}
      </span>
      <span className="truncate text-xs text-muted-foreground">{isConfigModel ? "-" : secondaryForDbModel}</span>
    </div>
  );
}

function CostsCell({ model, canViewCatalog }: { model: ModelData; canViewCatalog: boolean }) {
  const { t } = useTranslation();
  const { input_cost: inputCost, output_cost: outputCost } = model;

  const params = model.litellm_params;
  const reference = referenceForDeployment(params?.model || model.model_name, params?.api_base, model.model_info);
  const source = params?.input_cost_per_token != null || params?.output_cost_per_token != null ? "custom" : "effective";
  const query = reference ?? (params?.model || model.model_name).split("/").pop();

  return (
    <div className="space-y-1">
      {inputCost == null && outputCost == null ? (
        <span>{t("models.catalog.noDeploymentRate")}</span>
      ) : (
        <CellTooltip
          content={t("ui.Cost per 1M tokens")}
          trigger={
            <div className="flex flex-col gap-0.5 whitespace-nowrap">
              <span className="text-[10px] text-muted-foreground">{t(`models.catalog.${source}`)} · USD / 1M</span>
              {inputCost != null && (
                <span className="flex items-baseline gap-1.5">
                  <span className="text-[10px] font-semibold tracking-wider text-muted-foreground">{t("ui.IN")}</span>
                  <span className="text-xs font-medium tabular-nums text-foreground">${inputCost}</span>
                </span>
              )}
              {outputCost != null && (
                <span className="flex items-baseline gap-1.5">
                  <span className="text-[10px] font-semibold tracking-wider text-muted-foreground">{t("ui.OUT")}</span>
                  <span className="text-xs font-medium tabular-nums text-foreground">${outputCost}</span>
                </span>
              )}
            </div>
          }
        />
      )}
      {model.reference_prices?.map((price, index) => (
        <div key={index} className="text-xs tabular-nums">
          <div>{t("models.catalog.referenceOnly")} · {price.currency} / 1M{price.tier && price.tier !== "1M" ? ` · ${price.tier}` : ""}</div>
          <div>{t("models.catalog.input")} {price.input ?? t("models.catalog.unknown")} · {t("models.catalog.output")} {price.output ?? t("models.catalog.unknown")}</div>
          {price.cache != null && <div>{t("models.catalog.cache")} {price.cache}</div>}
        </div>
      ))}
      {canViewCatalog && (
        <Link
          className="block text-xs underline"
          href={{ pathname: "/models-and-endpoints", query: { tab: "price-data", price_model: query } }}
        >
          {t("models.catalog.lookup")}
        </Link>
      )}
    </div>
  );
}

function AccessGroupsCell({ accessGroups }: { accessGroups: string[] | null }) {
  const { t } = useTranslation();
  if (!accessGroups || accessGroups.length === 0) {
    return <span className="text-sm text-muted-foreground">-</span>;
  }

  const [first, ...overflow] = accessGroups;

  return (
    <div className="flex min-w-0 items-center gap-1">
      <Badge variant="outline" className="max-w-36 truncate border-info/20 bg-info/10 font-normal text-info">
        {first}
      </Badge>
      {overflow.length > 0 && (
        <CellTooltip
          content={
            <div className="flex max-w-[280px] flex-col gap-0.5">
              {overflow.map((group) => (
                <span key={group}>{group}</span>
              ))}
            </div>
          }
          trigger={
            <Badge variant="outline" className="shrink-0 cursor-default font-normal">
              +{overflow.length} {t("ui.more")}
            </Badge>
          }
        />
      )}
    </div>
  );
}

interface ModelRowActionsProps {
  model: ModelData;
  userRole: string;
  isViewOnly?: boolean;
  userID: string;
  isPausing: boolean;
  onDeleteClick?: (modelId: string) => void;
  onTogglePauseClick?: (modelId: string, blocked: boolean) => void | Promise<void>;
}

function ModelRowActions({
  model,
  userRole,
  isViewOnly = false,
  userID,
  isPausing,
  onDeleteClick,
  onTogglePauseClick,
}: ModelRowActionsProps) {
  const { t } = useTranslation();
  const modelId = model.model_info?.id;
  const isConfigModel = !model.model_info?.db_model;
  const isAdmin = userRole === "Admin" && !isViewOnly;
  const canEditModel = !isViewOnly && (isAdmin || model.model_info?.created_by === userID);
  const isBlocked = model.model_info?.blocked === true;
  const isPauseToggleable = !isConfigModel && isAdmin && Boolean(onTogglePauseClick);

  const resolvePauseTooltip = (): string => {
    if (isConfigModel) {
      return t("ui.Config models cannot be paused from the dashboard. Pause is DB-backed.");
    }
    if (!isAdmin) {
      return t("ui.Only proxy admins can pause or resume a model.");
    }
    return isBlocked
      ? t("ui.Resume model — restore normal routing.")
      : t("ui.Pause model — stop routing requests until resumed.");
  };

  const deleteTooltip = isConfigModel
    ? t("ui.Config model cannot be deleted on the dashboard. Please delete it from the config file.")
    : t("ui.Delete model");

  return (
    <div className="flex items-center justify-end gap-1.5">
      <span className="flex w-8 shrink-0 items-center justify-center">
        {isPausing ? (
          <Loader2
            className="size-4 animate-spin text-muted-foreground"
            data-testid={`model-pause-pending-${modelId}`}
          />
        ) : (
          <CellTooltip
            content={resolvePauseTooltip()}
            trigger={
              <span className="inline-flex">
                <Switch
                  size="sm"
                  checked={!isBlocked}
                  disabled={!isPauseToggleable}
                  aria-label={isBlocked ? t("ui.Resume model") : t("ui.Pause model")}
                  data-testid={`model-pause-toggle-${modelId}`}
                  onCheckedChange={(nextChecked) => {
                    if (isPauseToggleable && onTogglePauseClick && modelId) {
                      void onTogglePauseClick(modelId, !nextChecked);
                    }
                  }}
                />
              </span>
            }
          />
        )}
      </span>
      <CellTooltip
        content={deleteTooltip}
        trigger={
          <span className="inline-flex">
            <Button
              variant="ghost"
              size="icon-sm"
              aria-label={t("ui.Delete model")}
              data-testid={`model-delete-${modelId}`}
              disabled={isConfigModel || !canEditModel}
              className="text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
              onClick={() => {
                if (onDeleteClick && modelId) {
                  onDeleteClick(modelId);
                }
              }}
            >
              <Trash2 className="size-4" />
            </Button>
          </span>
        }
      />
    </div>
  );
}

export interface ModelsTableColumnDeps {
  userRole: string;
  isViewOnly?: boolean;
  userID: string;
  onModelIdClick: (modelId: string) => void;
  onTeamIdClick: (teamId: string) => void;
  onDeleteClick?: (modelId: string) => void;
  onTogglePauseClick?: (modelId: string, blocked: boolean) => void | Promise<void>;
  pausingModelId?: string | null;
  ui: (value: string) => string;
}

export const getModelsTableColumns = ({
  userRole,
  isViewOnly = false,
  userID,
  onModelIdClick,
  onTeamIdClick,
  onDeleteClick,
  onTogglePauseClick,
  pausingModelId,
  ui,
}: ModelsTableColumnDeps): ColumnDef<ModelData>[] => [
  {
    id: MODEL_ID_COLUMN_ID,
    accessorFn: (row) => row.model_info.id,
    meta: { title: ui("Model ID") },
    header: ui("Model ID"),
    enableSorting: false,
    size: 140,
    minSize: 90,
    cell: ({ row }) => (
      <IdCell
        value={row.original.model_info.id}
        onClick={onModelIdClick}
        dataTestId={`model-id-${row.original.model_info.id}`}
      />
    ),
  },
  {
    id: MODEL_NAME_COLUMN_ID,
    accessorFn: (row) => row.model_name ?? "",
    meta: { title: ui("Model Information"), skeleton: "twoLine" },
    header: ({ column }) => <DataTableSortHeader column={column} title={ui("Model Information")} />,
    enableSorting: true,
    size: 280,
    minSize: 160,
    cell: ({ row }) => (
      <ModelInformationCell model={row.original} displayName={getDisplayModelName(row.original) || "-"} />
    ),
  },
  {
    id: CREDENTIALS_COLUMN_ID,
    accessorFn: (row) => row.litellm_params?.litellm_credential_name ?? "",
    meta: { title: "Credentials" },
    header: () => <CredentialsHeader />,
    enableSorting: false,
    size: 180,
    minSize: 110,
    cell: ({ row }) => <CredentialsCell credentialName={row.original.litellm_params?.litellm_credential_name} />,
  },
  {
    id: CREATED_BY_COLUMN_ID,
    accessorFn: (row) => row.model_info.created_by ?? "",
    meta: { title: ui("Created By"), skeleton: "twoLine" },
    header: ({ column }) => <DataTableSortHeader column={column} title={ui("Created By")} />,
    enableSorting: true,
    size: 180,
    minSize: 110,
    cell: ({ row }) => <CreatedByCell model={row.original} />,
  },
  {
    id: UPDATED_AT_COLUMN_ID,
    accessorFn: (row) => row.model_info.updated_at ?? "",
    meta: { title: ui("Updated At") },
    header: ({ column }) => <DataTableSortHeader column={column} title={ui("Updated At")} />,
    enableSorting: true,
    size: 140,
    minSize: 100,
    cell: ({ row }) => <DateCell value={row.original.model_info.updated_at} precision="date" />,
  },
  {
    id: COSTS_COLUMN_ID,
    accessorFn: (row) => row.input_cost,
    meta: { title: ui("Costs") },
    header: ({ column }) => <DataTableSortHeader column={column} title={ui("Costs")} />,
    enableSorting: true,
    size: 130,
    minSize: 90,
    cell: ({ row }) => <CostsCell model={row.original} canViewCatalog={isAdminRole(userRole)} />,
  },
  {
    id: TEAM_ID_COLUMN_ID,
    accessorFn: (row) => row.model_info.team_id ?? "",
    meta: { title: ui("Team ID") },
    header: ui("Team ID"),
    enableSorting: false,
    size: 140,
    minSize: 90,
    cell: ({ row }) => (
      <IdCell
        value={row.original.model_info.team_id}
        onClick={onTeamIdClick}
        dataTestId={`model-team-id-${row.original.model_info.id}`}
      />
    ),
  },
  {
    id: ACCESS_GROUPS_COLUMN_ID,
    accessorFn: (row) => row.model_info.access_groups ?? [],
    meta: { title: ui("Model Access Group"), skeleton: "chips" },
    header: ui("Model Access Group"),
    enableSorting: false,
    size: 200,
    minSize: 120,
    cell: ({ row }) => <AccessGroupsCell accessGroups={row.original.model_info.access_groups} />,
  },
  {
    id: STATUS_COLUMN_ID,
    accessorFn: (row) => row.model_info.db_model,
    meta: { title: ui("Source"), skeleton: "badge" },
    header: ({ column }) => <DataTableSortHeader column={column} title={ui("Source")} />,
    enableSorting: true,
    size: 140,
    minSize: 100,
    cell: ({ row }) =>
      row.original.model_info.db_model ? (
        <StatusBadge tone="info" label={ui("DB Model")} />
      ) : (
        <StatusBadge tone="neutral" label={ui("Config Model")} />
      ),
  },
  {
    id: "actions",
    meta: { title: ui("Actions"), className: "text-right", headerClassName: "text-right" },
    header: ui("Actions"),
    enableSorting: false,
    enableHiding: false,
    enableResizing: false,
    size: 110,
    minSize: 110,
    cell: ({ row }) => (
      <ModelRowActions
        model={row.original}
        userRole={userRole}
        isViewOnly={isViewOnly}
        userID={userID}
        isPausing={pausingModelId === row.original.model_info?.id}
        onDeleteClick={onDeleteClick}
        onTogglePauseClick={onTogglePauseClick}
      />
    ),
  },
];
