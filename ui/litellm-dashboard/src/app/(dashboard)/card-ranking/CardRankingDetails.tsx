/** 卡片榜单详情展开区：展示全部额度窗口、请求与 Token 统计、启用模型筛选标签及卡片元数据。 */
"use client";

import Link from "next/link";
import { useTranslation } from "react-i18next";
import { ExternalLink } from "lucide-react";
import {
  formatCount,
  formatQuotaAmounts,
  quotaWindowLabel,
} from "@/features/account-pool/utils/AccountPoolFormatters";
import type { CardRankingRow } from "./cardRankingUtils";

const dash = "—";

export function CardRankingDetailRow({
  row,
  colSpan,
  modelFilter,
  onToggleModel,
  formatDate,
}: {
  row: CardRankingRow;
  colSpan: number;
  modelFilter: string;
  onToggleModel: (model: string) => void;
  formatDate: (value: string | null | undefined) => string;
}) {
  const { t, i18n } = useTranslation();

  return (
    <tr className="border-t bg-muted/20 @max-5xl:block">
      <td colSpan={colSpan} className="px-3 py-4 wrap-anywhere @max-5xl:block @5xl:px-6">
        <div className="grid gap-4 @3xl:grid-cols-3">
          <div className="space-y-2">
            <div className="text-xs font-semibold text-muted-foreground">{t("cardRanking.allWindows")}</div>
            {row.allWindows.length === 0 ? (
              <p className="text-xs text-muted-foreground">{t("cardRanking.none")}</p>
            ) : (
              <ul className="space-y-1.5 text-xs">
                {row.allWindows.map(({ group, window }) => {
                  const amounts = formatQuotaAmounts(t, window, i18n.language);
                  return (
                    <li
                      key={`${group ?? "card"}:${window.name}`}
                      className="flex flex-col gap-0.5 rounded border bg-background px-2.5 py-1.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium">
                          {group ? `${group} · ${quotaWindowLabel(t, window.name)}` : quotaWindowLabel(t, window.name)}
                        </span>
                        <span className="font-semibold">{`${window.remaining_percent}%`}</span>
                      </div>
                      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
                        <span>{amounts ?? ""}</span>
                        <span>
                          {t("cardRanking.reset")}: {formatDate(window.resets_at)}
                        </span>
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>

          <div className="space-y-2 text-xs">
            <div className="font-semibold text-muted-foreground">
              {t("cardRanking.requestBreakdown")} &amp; {t("cardRanking.tokenBreakdown")}
            </div>
            <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 rounded border bg-background p-2.5">
              <dt className="text-muted-foreground">{t("accountPool.logs.results.succeeded")}</dt>
              <dd className="text-right font-medium">{row.succeeded?.toLocaleString(i18n.language) ?? dash}</dd>
              <dt className="text-muted-foreground">{t("accountPool.logs.results.failed")}</dt>
              <dd className="text-right font-medium">{row.failed?.toLocaleString(i18n.language) ?? dash}</dd>
              <dt className="text-muted-foreground">{t("cardRanking.retried")}</dt>
              <dd className="text-right font-medium">{row.retried?.toLocaleString(i18n.language) ?? dash}</dd>
              <dt className="text-muted-foreground">{t("cardRanking.inputTokens")}</dt>
              <dd className="text-right font-medium">
                {row.inputTokens == null ? dash : formatCount(row.inputTokens)}
              </dd>
              <dt className="text-muted-foreground">{t("cardRanking.outputTokens")}</dt>
              <dd className="text-right font-medium">
                {row.outputTokens == null ? dash : formatCount(row.outputTokens)}
              </dd>
              <dt className="text-muted-foreground">{t("cardRanking.cacheRate")}</dt>
              <dd className="text-right font-medium">
                {row.cacheRate == null ? dash : `${(row.cacheRate * 100).toFixed(1)}%`}
              </dd>
              <dt className="text-muted-foreground">{t("cardRanking.loggedCost")}</dt>
              <dd className="text-right font-medium">{row.costUsd == null ? dash : `$${row.costUsd.toFixed(4)}`}</dd>
            </dl>
          </div>

          <div className="space-y-2 text-xs">
            <div className="flex items-center justify-between">
              <span className="font-semibold text-muted-foreground">{t("cardRanking.models")}</span>
              <Link href="/account-pool" className="inline-flex items-center gap-1 text-primary hover:underline">
                <span>{t("cardRanking.openPool")}</span>
                <ExternalLink className="h-3 w-3" aria-hidden />
              </Link>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {row.card.enabled_models.length === 0 ? (
                <span className="text-muted-foreground">{t("cardRanking.none")}</span>
              ) : (
                row.card.enabled_models.map((model) => {
                  const activeModel = modelFilter === model;
                  return (
                    <button
                      key={model}
                      type="button"
                      aria-pressed={activeModel}
                      aria-label={t(activeModel ? "cardRanking.clearModelFilter" : "cardRanking.filterByModel", {
                        model,
                      })}
                      onClick={() => onToggleModel(activeModel ? "" : model)}
                      className={`max-w-full rounded border px-2 py-0.5 font-mono text-[11px] transition-colors @max-5xl:min-h-9 ${
                        activeModel ? "border-primary bg-primary text-primary-foreground" : "bg-background hover:bg-muted"
                      }`}
                    >
                      {model}
                    </button>
                  );
                })
              )}
            </div>
            <div className="space-y-1 rounded border bg-background p-2.5 text-[11px]">
              <div className="flex justify-between gap-2">
                <span className="shrink-0 text-muted-foreground">{t("cardRanking.cardId")}</span>
                <span className="text-right font-mono">{row.card.id}</span>
              </div>
              <div className="flex justify-between gap-2">
                <span className="text-muted-foreground">{t("cardRanking.updated")}</span>
                <span>{formatDate(row.quota.observed_at)}</span>
              </div>
              {row.quota.plan_type && (
                <div className="flex justify-between gap-2">
                  <span className="text-muted-foreground">{t("cardRanking.planType")}</span>
                  <span>{row.quota.plan_type}</span>
                </div>
              )}
              <div className="flex justify-between gap-2">
                <span className="text-muted-foreground">{t("cardRanking.concurrency")}</span>
                <span>{row.card.concurrency_limit ?? dash}</span>
              </div>
              <div className="flex justify-between gap-2">
                <span className="text-muted-foreground">{t("cardRanking.manualCooldown")}</span>
                <span>{t(row.card.manual_cooldown ? "cardRanking.yes" : "cardRanking.no")}</span>
              </div>
              {row.card.last_error && (
                <div className="pt-1 text-rose-600 dark:text-rose-400">
                  {t("cardRanking.lastError")}: {row.card.last_error}
                </div>
              )}
            </div>
          </div>
        </div>
      </td>
    </tr>
  );
}
