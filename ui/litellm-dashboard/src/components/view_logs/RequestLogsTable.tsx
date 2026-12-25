"use client";

import {
  getCoreRowModel,
  useReactTable,
  type ColumnFiltersState,
  type OnChangeFn,
  type PaginationState,
  type SortingState,
  type VisibilityState,
} from "@tanstack/react-table";
import { AlertCircle, List, ScrollText, Table2 } from "lucide-react";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";

import {
  DataTable,
  DataTableFilterDrawer,
  DataTablePagination,
  DataTableToolbar,
} from "@/components/shared/DataTable";
import { Button } from "@/components/ui/button";

import type { Team } from "../key_team_helpers/key_list";
import type { LogEntry } from "./columns";
import { getLogFilterLabels, LOG_FILTER_IDS, type LogsWindow } from "./log_filter_logic";
import { RequestLogsFilters, RequestLogsQuickFilters } from "./RequestLogsFilters";
import { RequestLogsStreamList } from "./RequestLogsStreamList";
import { getRequestLogsTableColumns } from "./RequestLogsTableColumns";

type RequestLogsViewMode = "stream" | "table";
const DEFAULT_COLUMN_VISIBILITY: VisibilityState = {
  session_id: false,
  request_id: false,
  team_alias: false,
  key_hash: false,
  user: false,
  end_user: false,
  request_tags: false,
  ttft_ms: false,
  key_alias: false,
};

interface RequestLogsTableProps {
  data: LogEntry[];
  selectedLogId?: string | null;
  rowCount: number;
  isLoading: boolean;
  isRefreshing: boolean;
  pagination: PaginationState;
  onPaginationChange: OnChangeFn<PaginationState>;
  sorting: SortingState;
  onSortingChange: OnChangeFn<SortingState>;
  columnFilters: ColumnFiltersState;
  onColumnFiltersChange: OnChangeFn<ColumnFiltersState>;
  searchValue: string;
  onSearchChange: (value: string) => void;
  onRefresh: () => void;
  onRowClick: (log: LogEntry) => void;
  onKeyHashClick: (keyHash: string) => void;
  onSessionClick: (sessionId: string) => void;
  teams: Team[];
  logsWindow: LogsWindow;
  toolbarChildren?: ReactNode;
}

function RequestLogsEmptyState({ filtered }: { filtered: boolean }) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-col items-center gap-1 py-6">
      <div className="mb-1 flex size-10 items-center justify-center rounded-lg bg-muted">
        <ScrollText className="size-5 text-muted-foreground" />
      </div>
      <div className="text-sm font-medium text-foreground">
        {filtered ? t("ui.No matching requests") : t("ui.No requests yet")}
      </div>
      <div className="max-w-xs text-center text-sm text-muted-foreground">
        {filtered
          ? t("ui.No requests match your filters for this time range.")
          : t("ui.Requests proxied through LiteLLM will appear here.")}
      </div>
    </div>
  );
}

export function RequestLogsTable({
  data,
  selectedLogId = null,
  rowCount,
  isLoading,
  isRefreshing,
  pagination,
  onPaginationChange,
  sorting,
  onSortingChange,
  columnFilters,
  onColumnFiltersChange,
  searchValue,
  onSearchChange,
  onRefresh,
  onRowClick,
  onKeyHashClick,
  onSessionClick,
  teams,
  logsWindow,
  toolbarChildren,
}: RequestLogsTableProps) {
  const { t } = useTranslation();
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [viewMode, setViewMode] = useState<RequestLogsViewMode>(() => {
    if (typeof window === "undefined") return "stream";
    return window.sessionStorage.getItem("requestLogsViewMode") === "table" ? "table" : "stream";
  });
  const [columnVisibility, setColumnVisibility] = useState<VisibilityState>(DEFAULT_COLUMN_VISIBILITY);

  useEffect(() => {
    if (typeof window !== "undefined") {
      window.sessionStorage.setItem("requestLogsViewMode", viewMode);
    }
  }, [viewMode]);

  const columns = useMemo(() => {
    const deps = { onKeyHashClick, onSessionClick, t };
    const primary = ["startTime", "model", "status", "spend", "request_duration_ms", "total_tokens", "type"];
    const rank = (id: string | undefined) => {
      const index = primary.indexOf(id ?? "");
      return index === -1 ? primary.length : index;
    };
    return getRequestLogsTableColumns(deps).sort((left, right) => rank(left.id) - rank(right.id));
  }, [onKeyHashClick, onSessionClick, t]);

  const pageCount = pagination.pageSize > 0 ? Math.ceil(rowCount / pagination.pageSize) : 0;
  const streamTable = useReactTable({
    data,
    columns,
    getCoreRowModel: getCoreRowModel(),
    getRowId: (row) => row.request_id,
    manualPagination: true,
    manualSorting: true,
    manualFiltering: true,
    pageCount,
    state: { pagination, sorting, columnFilters, columnVisibility },
    onPaginationChange,
    onSortingChange,
    onColumnFiltersChange,
    onColumnVisibilityChange: setColumnVisibility,
  });

  const isFiltered = columnFilters.length > 0 || searchValue !== "";
  const statusFilter = columnFilters.find((filter) => filter.id === LOG_FILTER_IDS.STATUS)?.value;
  const errorsOnly = statusFilter === "failure";
  const toggleErrorsOnly = () => {
    onColumnFiltersChange((current) => [
      ...current.filter((filter) => filter.id !== LOG_FILTER_IDS.STATUS),
      ...(errorsOnly ? [] : [{ id: LOG_FILTER_IDS.STATUS, value: "failure" }]),
    ]);
  };
  const viewAndErrorControls = (
    <>
      <Button
        type="button"
        size="sm"
        variant={errorsOnly ? "destructive" : "outline"}
        aria-pressed={errorsOnly}
        onClick={toggleErrorsOnly}
        className="gap-1.5"
      >
        <AlertCircle aria-hidden="true" className="size-3.5" />
        {t("requestLogs.errorsOnly")}
      </Button>
      <div className="inline-flex items-center rounded-md border border-border p-0.5" role="group" aria-label={t("requestLogs.viewMode")}>
        <Button
          type="button"
          size="icon-sm"
          variant={viewMode === "stream" ? "secondary" : "ghost"}
          aria-pressed={viewMode === "stream"}
          aria-label={t("requestLogs.streamView")}
          onClick={() => setViewMode("stream")}
        >
          <List aria-hidden="true" className="size-3.5" />
        </Button>
        <Button
          type="button"
          size="icon-sm"
          variant={viewMode === "table" ? "secondary" : "ghost"}
          aria-pressed={viewMode === "table"}
          aria-label={t("requestLogs.tableView")}
          onClick={() => setViewMode("table")}
        >
          <Table2 aria-hidden="true" className="size-3.5" />
        </Button>
      </div>
    </>
  );

  if (viewMode === "stream") {
    const setFilter = (id: string, value: unknown) => {
      onColumnFiltersChange((current) => [
        ...current.filter((filter) => filter.id !== id),
        ...(value === undefined || value === "" ? [] : [{ id, value }]),
      ]);
    };
    const handlePageChange = (page: number) => {
      onPaginationChange((current) => ({ ...current, pageIndex: page }));
    };
    const handlePageSizeChange = (pageSize: number) => {
      onPaginationChange({ pageIndex: 0, pageSize });
    };
    return (
      <div className="space-y-3">
        <DataTableToolbar
          table={streamTable}
          searchValue={searchValue}
          onSearchChange={onSearchChange}
          searchPlaceholder={t("ui.Search by Request ID")}
          onRefresh={onRefresh}
          isRefreshing={isRefreshing}
          onOpenFilters={() => setFiltersOpen(true)}
          filterLabels={getLogFilterLabels(t)}
          showViewOptions
        >
          {toolbarChildren}
          {viewAndErrorControls}
        </DataTableToolbar>
        <RequestLogsQuickFilters
          get={(id) => columnFilters.find((filter) => filter.id === id)?.value}
          set={setFilter}
        />
        <RequestLogsStreamList
          data={data}
          selectedLogId={selectedLogId}
          isLoading={isLoading}
          emptyState={<RequestLogsEmptyState filtered={isFiltered} />}
          onRowClick={onRowClick}
          onSessionClick={onSessionClick}
          showSessionId={Boolean(columnVisibility.session_id)}
          showRequestId={Boolean(columnVisibility.request_id)}
        />
        <DataTablePagination
          page={pagination.pageIndex}
          pageSize={pagination.pageSize}
          rowCount={rowCount}
          onPageChange={handlePageChange}
          onPageSizeChange={handlePageSizeChange}
          isLoading={isLoading}
        />
        <DataTableFilterDrawer
          table={streamTable}
          open={filtersOpen}
          onOpenChange={setFiltersOpen}
          title={t("ui.Filters")}
          description={t("ui.Narrow down request logs")}
        >
          {({ get, set }) => <RequestLogsFilters get={get} set={set} teams={teams} logsWindow={logsWindow} advancedOnly />}
        </DataTableFilterDrawer>
      </div>
    );
  }

  return (
    <DataTable
      data={data}
      columns={columns}
      defaultColumnVisibility={DEFAULT_COLUMN_VISIBILITY}
      getRowId={(row) => row.request_id}
      sortingMode="server"
      sorting={sorting}
      onSortingChange={onSortingChange}
      paginationMode="server"
      pagination={pagination}
      onPaginationChange={onPaginationChange}
      rowCount={rowCount}
      filterMode="server"
      columnFilters={columnFilters}
      onColumnFiltersChange={onColumnFiltersChange}
      isLoading={isLoading}
      loadingMessage={t("ui.Loading request logs…")}
      noDataMessage={<RequestLogsEmptyState filtered={isFiltered} />}
      size="compact"
      onRowClick={onRowClick}
      toolbar={(table) => (
        <>
          <DataTableToolbar
            table={table}
            searchValue={searchValue}
            onSearchChange={onSearchChange}
            searchPlaceholder={t("ui.Search by Request ID")}
            onRefresh={onRefresh}
            isRefreshing={isRefreshing}
            onOpenFilters={() => setFiltersOpen(true)}
            filterLabels={getLogFilterLabels(t)}
            showViewOptions
          >
            {toolbarChildren}
            {viewAndErrorControls}
          </DataTableToolbar>
          <RequestLogsQuickFilters
            get={(id) => table.getState().columnFilters.find((filter) => filter.id === id)?.value}
            set={(id, value) => table.setColumnFilters((current) => [
              ...current.filter((filter) => filter.id !== id),
              ...(value === undefined || value === "" ? [] : [{ id, value }]),
            ])}
          />
          <DataTableFilterDrawer
            table={table}
            open={filtersOpen}
            onOpenChange={setFiltersOpen}
            title={t("ui.Filters")}
            description={t("ui.Narrow down request logs")}
          >
            {({ get, set }) => <RequestLogsFilters get={get} set={set} teams={teams} logsWindow={logsWindow} advancedOnly />}
          </DataTableFilterDrawer>
        </>
      )}
    />
  );
}
