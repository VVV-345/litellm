import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { catalogPriceIndex, modelPriceCatalog } from "@/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog";
import { useAccountPoolReferencePrices } from "@/features/account-pool/hooks/useAccountPoolReferencePrices";
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import { requestReferenceSpend } from "@/features/account-pool/utils/cardReferenceSpend";
import type { LogDetail } from "./operationLogsApi";

const options: Intl.NumberFormatOptions = {
  style: "currency",
  currencyDisplay: "narrowSymbol",
  minimumFractionDigits: 2,
  maximumFractionDigits: 10,
};
const usd = new Intl.NumberFormat("en-US", { ...options, currency: "USD" });
const cny = new Intl.NumberFormat("en-US", { ...options, currency: "CNY" });

export const formatCost = (value: number | null | undefined) => value == null ? null : usd.format(value);

export function useOperationPrices(accessToken: string, environments: AccountPoolEnvironment[]) {
  const { basellmRows } = useAccountPoolReferencePrices(accessToken, environments.length > 0);
  const prices = useMemo(() => catalogPriceIndex(modelPriceCatalog({}, [], basellmRows)), [basellmRows]);
  const cards = useMemo(() => new Map(environments.map((card) => [card.id, card])), [environments]);
  return { cards, prices };
}

function resolveOperationCost(event: LogDetail["event"], pricing: ReturnType<typeof useOperationPrices>) {
  const logged = formatCost(event.cost_usd);
  const card = pricing.cards.get(event.account_id);
  const completed = event.operation === "model_request" && event.final_status === "succeeded";
  const estimate = logged == null && completed && card
    ? requestReferenceSpend(event, card, pricing.prices)
    : null;
  const formatter = estimate?.price.currency === "CNY" ? cny : usd;
  const amount = estimate ? formatter.format(estimate.amount) : logged;
  const incomplete = completed && (event.input_tokens == null || event.output_tokens == null);
  return { card, estimate, formatter, amount, incomplete };
}

export function OperationLogCost({
  event,
  pricing,
  onOpen,
}: {
  event: LogDetail["event"];
  pricing: ReturnType<typeof useOperationPrices>;
  onOpen?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const { card, estimate, formatter, amount, incomplete } = resolveOperationCost(event, pricing);
  const unavailable = incomplete ? t("accountPool.logs.missingUsage") : t("accountPool.logs.unpriced");

  if (onOpen) {
    return (
      <button
        type="button"
        onClick={onOpen}
        className="min-h-6 cursor-pointer rounded-sm text-right tabular-nums hover:underline focus-visible:outline focus-visible:outline-ring"
      >
        <span className={amount ? "font-mono font-medium" : "text-muted-foreground"}>{amount ?? unavailable}</span>
        {estimate && <span className="mt-1 block text-[11px] text-muted-foreground">{t("accountPool.logs.estimate")}</span>}
      </button>
    );
  }

  const openCode = card?.catalog_providers?.some((id) => id === "opencode" || id === "opencode_go");
  const suggestRefresh = amount == null && openCode && !incomplete;
  return (
    <section className="space-y-2 rounded-xl border p-4 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-semibold">{t("accountPool.logs.requestCost")}</h3>
        <span className="font-mono text-base font-semibold tabular-nums">{amount ?? unavailable}</span>
      </div>
      {estimate ? (
        <>
          <p className="break-words text-xs text-muted-foreground">
            {t("accountPool.logs.estimate")} · {card?.name} · {estimate.price.model} · {estimate.price.currency}
            {estimate.price.tier && ` · ${estimate.price.tier}`}
          </p>
          <dl className="grid gap-3 rounded-lg bg-muted/40 p-3 sm:grid-cols-3">
            {[
              [t("accountPool.logs.uncachedInput"), estimate.uncached, estimate.price.input],
              [t("accountPool.logs.cache_read_input_tokens"), estimate.cache, estimate.price.cache],
              [t("accountPool.logs.output_tokens"), estimate.output, estimate.price.output],
            ].map(([label, tokens, rate]) => (
              <div key={label} className="text-xs">
                <dt className="text-muted-foreground">{label}</dt>
                <dd className="mt-1 font-mono tabular-nums">
                  <span>{tokens?.toLocaleString(i18n.language)}</span>
                  {typeof rate === "number" && ` × ${formatter.format(rate)} / 1M`}
                </dd>
              </div>
            ))}
          </dl>
          <p className="text-xs text-muted-foreground">
            {event.cache_read_input_tokens == null && t("accountPool.logs.unknownCacheNote")}
            {t("accountPool.logs.estimateNote")}
          </p>
        </>
      ) : (
        <p className="text-xs text-muted-foreground">
          {amount == null ? t("accountPool.logs.unpricedNote") : t("accountPool.logs.recordedCost")}
          {suggestRefresh && t("accountPool.logs.refreshPriceHint")}
        </p>
      )}
    </section>
  );
}
