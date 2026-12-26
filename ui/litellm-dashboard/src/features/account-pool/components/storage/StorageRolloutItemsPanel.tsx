/** 本文件展示 runtime-rollouts 逐条备份目录，保护活跃条目并支持勾选删除非活跃缓存。 */
"use client";

import { useState } from "react";
import { ChevronDown, ChevronRight, Lock, Trash2 } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import type { AccountPoolStorageRolloutItem } from "../../api/AccountPoolStorageApi";
import { formatStorageBytes } from "../dashboard/AccountPoolStorageCard";

export interface StorageRolloutItemsPanelProps {
  items: readonly AccountPoolStorageRolloutItem[];
  disabled: boolean;
  locale: string;
  onDeleteSelected: (releaseIds: string[]) => void;
}

const formatCount = (value: number, locale: string): string => new Intl.NumberFormat(locale).format(value);

export const StorageRolloutItemsPanel = ({
  items,
  disabled,
  locale,
  onDeleteSelected,
}: StorageRolloutItemsPanelProps) => {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);

  if (items.length === 0) return null;

  const validIds = new Set(items.filter((item) => !item.active).map((item) => item.release_id));
  const effectiveSelected = selected.filter((id) => validIds.has(id));

  const toggle = (releaseId: string, checked: boolean) => {
    setSelected((prev) => {
      const current = prev.filter((id) => validIds.has(id));
      if (!checked) return current.filter((id) => id !== releaseId);
      return current.includes(releaseId) ? current : [...current, releaseId];
    });
  };

  const renderStatusBadge = (item: AccountPoolStorageRolloutItem) => {
    if (item.active) {
      return (
        <Badge variant="outline" className="inline-flex items-center gap-1">
          <Lock className="size-3" aria-hidden="true" />
          {t("storageSettings.rolloutActive")}
        </Badge>
      );
    }
    if (item.cleanable) {
      return <Badge variant="secondary">{t("storageSettings.rolloutExpired")}</Badge>;
    }
    return <Badge variant="outline">{t("storageSettings.rolloutRecent")}</Badge>;
  };

  return (
    <div className="mt-3 rounded-lg border bg-muted/20 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          className="inline-flex items-center gap-1.5 text-xs font-medium text-foreground hover:underline"
          aria-expanded={expanded}
          onClick={() => setExpanded((prev) => !prev)}
        >
          {expanded ? <ChevronDown className="size-3.5" aria-hidden="true" /> : <ChevronRight className="size-3.5" aria-hidden="true" />}
          {t("storageSettings.rolloutInspect", { count: formatCount(items.length, locale) })}
        </button>
        {expanded && (
          <Button
            type="button"
            variant="destructive"
            size="sm"
            disabled={disabled || effectiveSelected.length === 0}
            onClick={() => onDeleteSelected(effectiveSelected)}
          >
            <Trash2 className="size-3.5" aria-hidden="true" />
            {t("storageSettings.deleteSelectedRollouts", { count: effectiveSelected.length })}
          </Button>
        )}
      </div>
      {expanded && (
        <div className="mt-3 max-h-64 divide-y overflow-auto rounded-md border bg-background">
          {items.map((item) => {
            const isChecked = effectiveSelected.includes(item.release_id);
            return (
              <div key={item.release_id} className="flex flex-wrap items-center justify-between gap-3 px-3 py-2 text-xs">
                <div className="flex min-w-0 flex-1 items-center gap-2.5">
                  <Checkbox
                    aria-label={t("storageSettings.selectRollout", { id: item.release_id })}
                    checked={isChecked}
                    disabled={disabled || item.active}
                    onCheckedChange={(checked) => toggle(item.release_id, checked === true)}
                  />
                  <span className="min-w-0 break-all font-mono text-foreground">{item.release_id}</span>
                  {renderStatusBadge(item)}
                </div>
                <div className="flex items-center gap-3 font-mono tabular-nums text-muted-foreground">
                  <span>{formatStorageBytes(item.bytes)}</span>
                  <span>{t("storageSettings.files", { count: formatCount(item.file_count, locale) })}</span>
                  <span>{t("storageSettings.rolloutAgeHours", { hours: item.age_hours.toFixed(1) })}</span>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};
