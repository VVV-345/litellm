/** 号池只读榜单：按卡片 ID 关联额度快照与标准请求统计，不触发上游探测。 */
"use client";

import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { useQuery } from "@tanstack/react-query";
import useAuthorized from "@/app/(dashboard)/hooks/useAuthorized";
import { AdminOnlyNotice } from "@/components/shared/AdminOnlyNotice";
import { CellTooltip } from "@/components/shared/table_cells";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/http/client";
import { useAccountPoolQuery } from "@/features/account-pool/hooks/useAccountPoolQuery";
import { useAccountPoolClock } from "@/features/account-pool/hooks/useAccountPoolClock";
import { accountPoolDashboardStatsOptions } from "@/features/account-pool/hooks/accountPoolOptions";
import { canManageAccountPool } from "@/features/account-pool/utils/AccountPoolPermissions";
import { displayedQuota, quotaSnapshotIsStale, statusLabel } from "@/features/account-pool/utils/AccountPoolFormatters";
import { accountPoolFamilyKind, type AccountPoolQuotaWindow } from "@/features/account-pool/utils/AccountPoolTypes";

const columns = ["name", "provider", "short", "weekly", "duration", "requests", "status"] as const;
type Column = (typeof columns)[number];
const dash = "—";

function lowestWindow(windows: readonly AccountPoolQuotaWindow[], minutes: number) {
  return windows.reduce<AccountPoolQuotaWindow | undefined>(
    (lowest, w) =>
      w.window_minutes === minutes && (!lowest || w.remaining_percent < lowest.remaining_percent) ? w : lowest,
    undefined,
  );
}

export default function CardRankingPage() {
  const { t, i18n } = useTranslation();
  const { accessToken, userRole, isViewOnly } = useAuthorized();
  const allowed = canManageAccountPool(userRole, isViewOnly);
  const now = useAccountPoolClock();
  const [days, setDays] = useState(7);
  const [family, setFamily] = useState("");
  const [grouped, setGrouped] = useState(false);
  const [sort, setSort] = useState<{ key: Column; desc: boolean }>({ key: "requests", desc: true });
  const cards = useAccountPoolQuery(accessToken, allowed);
  const stats = useQuery({
    ...accountPoolDashboardStatsOptions(accessToken, days),
    enabled: allowed && !!accessToken,
    refetchInterval: 15000,
  });
  const rows = useMemo(() => {
    const usage = new Map(stats.data?.cards.map((s) => [s.card_id, s]));
    return (cards.data ?? []).map((card) => {
      const counts = usage.get(card.id);
      const quota = displayedQuota(card);
      const short = lowestWindow(quota.windows, 300);
      const weekly = lowestWindow(quota.windows, 10080);
      const kind = accountPoolFamilyKind(card);
      return {
        card,
        counts,
        quota,
        shortWindow: short,
        weeklyWindow: weekly,
        kind,
        name: card.name,
        provider: t(`accountPool.supplier.${kind}`),
        status: statusLabel(t, card.status),
        short: short?.remaining_percent ?? null,
        weekly: weekly?.remaining_percent ?? null,
        duration: stats.isError ? null : counts?.average_duration_ms ?? null,
        requests: stats.data && !stats.isError ? counts?.total_requests ?? 0 : null,
      };
    });
  }, [cards.data, stats.data, stats.isError, t]);
  const providers = [...new Map(rows.map((r) => [r.kind, r.provider])).entries()].sort((a, b) =>
    a[1].localeCompare(b[1], i18n.language),
  );
  const visible = rows
    .filter((r) => !family || r.kind === family)
    .sort((a, b) => {
      const byGroup = grouped ? a.provider.localeCompare(b.provider, i18n.language) : 0;
      if (byGroup) return byGroup;
      const x = a[sort.key],
        y = b[sort.key];
      if (x == null && y != null) return 1;
      if (x != null && y == null) return -1;
      const cmp =
        typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), i18n.language);
      return (
        (sort.desc ? -cmp : cmp) || a.name.localeCompare(b.name, i18n.language) || a.card.id.localeCompare(b.card.id)
      );
    });
  function toggle(key: Column) {
    setSort((prev) => ({ key, desc: prev.key === key ? !prev.desc : ["requests", "short", "weekly"].includes(key) }));
  }
  const date = (s: string | null | undefined) => (s ? new Date(s).toLocaleString(i18n.language) : dash);
  const title = t("nav.card-ranking");
  if (!allowed || [cards.error, stats.error].some((e) => e instanceof ApiError && [401, 403].includes(e.status))) {
    return <AdminOnlyNotice pageTitle={title} />;
  }
  const cell = "px-3 py-2.5 whitespace-nowrap";
  const direction = sort.desc ? "descending" : "ascending";
  const arrow = sort.desc ? "↓" : "↑";
  return (
    <main className="space-y-4 p-6">
      <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
      <p className="text-sm text-muted-foreground">{t("cardRanking.intro")}</p>
      <div className="flex flex-wrap items-center gap-4 text-sm">
        <label>
          {t("cardRanking.provider")}{" "}
          <select
            className="rounded border bg-background p-1.5"
            value={family}
            onChange={(e) => setFamily(e.target.value)}
          >
            <option value="">{t("cardRanking.all")}</option>
            {providers.map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t("cardRanking.range")}{" "}
          <select
            className="rounded border bg-background p-1.5"
            value={days}
            onChange={(e) => setDays(Number(e.target.value))}
          >
            {[1, 7, 30].map((n) => (
              <option key={n} value={n}>
                {t("cardRanking.days", { count: n })}
              </option>
            ))}
          </select>
        </label>
        <label>
          <input type="checkbox" checked={grouped} onChange={(e) => setGrouped(e.target.checked)} />{" "}
          {t("cardRanking.group")}
        </label>
      </div>
      {stats.isError && (
        <p role="alert">
          {t("cardRanking.statsFailed")}{" "}
          <Button variant="outline" size="sm" onClick={() => void stats.refetch()}>
            {t("accountPool.retry")}
          </Button>
        </p>
      )}
      {cards.isError && (
        <p role="alert">
          {t("cardRanking.failed")}{" "}
          <Button variant="outline" size="sm" onClick={() => void cards.refetch()}>
            {t("accountPool.retry")}
          </Button>
        </p>
      )}
      {cards.isPending && (
        <p role="status">{t("cardRanking.loading")}</p>
      )}
      {cards.isSuccess && (
        <div className="overflow-x-auto rounded-lg border">
          <table aria-label={title} className="w-full text-left text-sm tabular-nums">
            <thead className="bg-muted/50">
              <tr>
                {columns.map((key) => (
                  <th
                    key={key}
                    scope="col"
                    className={cell}
                    aria-sort={sort.key === key ? direction : undefined}
                  >
                    <button onClick={() => toggle(key)}>
                      {t(`cardRanking.${key}`)}{" "}
                      <span aria-hidden>{sort.key === key ? arrow : "↕"}</span>
                    </button>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {visible.map((r) => (
                <tr key={r.card.id} className="border-t hover:bg-muted/30">
                  <th scope="row" className={cell}>
                    <CellTooltip
                      trigger={
                        <button type="button" className="font-medium underline decoration-dotted underline-offset-4">
                          {r.name}
                        </button>
                      }
                      content={
                        <div className="max-w-sm space-y-1 break-words">
                          <div>
                            {t("cardRanking.models")}: {r.card.enabled_models.join(", ") || t("cardRanking.none")}
                          </div>
                          <div>
                            {t("cardRanking.updated")}: {date(r.quota.observed_at)}
                          </div>
                          {(
                            [
                              ["short", r.shortWindow],
                              ["weekly", r.weeklyWindow],
                            ] as const
                          ).map(
                            ([key, w]) =>
                              w && (
                                <div key={key}>
                                  {w.name} · {t("cardRanking.reset")}: {date(w.resets_at)}
                                </div>
                              ),
                          )}
                          <div>
                            {t("cardRanking.outcomes")}:{" "}
                            {r.requests == null
                              ? dash
                              : `${r.counts?.succeeded_requests ?? 0} / ${r.counts?.failed_requests ?? 0}`}
                          </div>
                        </div>
                      }
                    />
                  </th>
                  <td className={cell}>{r.provider}</td>
                  {(["short", "weekly"] as const).map((k) => (
                    <td key={k} className={cell}>
                      {r[k] == null ? dash : `${r[k]}%`}
                      {r[k] != null && quotaSnapshotIsStale(r.quota, now) && (
                        <span title={t("cardRanking.stale")} aria-label={t("cardRanking.stale")}>
                          {" "}
                          ⏱
                        </span>
                      )}
                    </td>
                  ))}
                  <td className={cell}>
                    {r.duration == null ? dash : `${Math.round(r.duration).toLocaleString(i18n.language)} ms`}
                  </td>
                  <td className={cell}>{r.requests?.toLocaleString(i18n.language) ?? dash}</td>
                  <td className={cell}>{r.status}</td>
                </tr>
              ))}
              {!visible.length && (
                <tr>
                  <td colSpan={columns.length} className="p-6 text-center text-muted-foreground">
                    {t("cardRanking.empty")}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
    </main>
  );
}
