"use client";

import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { useAccountPoolQuery } from "@/features/account-pool/hooks/useAccountPoolQuery";
import { useAccountPoolReferencePrices } from "@/features/account-pool/hooks/useAccountPoolReferencePrices";
import { canManageAccountPool } from "@/features/account-pool/utils/AccountPoolPermissions";
import useAuthorized from "../../hooks/useAuthorized";
import { useModelCostMap } from "../../hooks/models/useModelCostMap";
import { enabledModelPrices } from "../utils/enabledModelPrices";
import { modelPriceCatalog } from "../utils/modelPriceCatalog";

export default function EnabledModelPricesPanel() {
  const { accessToken, userRole, isViewOnly } = useAuthorized();
  const allowed = canManageAccountPool(userRole, Boolean(isViewOnly));
  if (!allowed || !accessToken) return null;
  return <EnabledModelPricesContent accessToken={accessToken} />;
}

function EnabledModelPricesContent({ accessToken }: { accessToken: string }) {
  const { t } = useTranslation();
  const cards = useAccountPoolQuery(accessToken, true, false);
  const { basellmRows } = useAccountPoolReferencePrices(accessToken, true);
  const priceMap = useModelCostMap();
  const catalog = useMemo(
    () => modelPriceCatalog(priceMap.data, cards.data ?? [], basellmRows),
    [priceMap.data, cards.data, basellmRows],
  );
  const models = useMemo(() => enabledModelPrices(cards.data ?? [], catalog), [cards.data, catalog]);
  const pending = cards.isPending || priceMap.isPending;
  const empty = !cards.isError && models.length === 0;

  return (
    <section className="space-y-3" aria-label={t("models.enabledPrices.title")}>
      <p className="text-sm text-muted-foreground">{t("models.enabledPrices.note")}</p>
      {cards.isError && <p role="alert">{t("models.enabledPrices.cardsFailed")}</p>}
      {priceMap.isError && <p role="alert">{t("models.catalog.loadFailed")}</p>}
      {pending && <p role="status">{t("models.enabledPrices.loading")}</p>}
      {!pending && empty && <p role="status">{t("models.enabledPrices.empty")}</p>}
      {!pending && models.length > 0 && (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>{t("models.catalog.model")}</TableHead>
              <TableHead>{t("models.enabledPrices.cards")}</TableHead>
              {["input", "cache", "output", "unit", "source", "tier"].map((column) => (
                <TableHead key={column}>{t(`models.catalog.${column}`)}</TableHead>
              ))}
            </TableRow>
          </TableHeader>
          {models.map(({ key, model, cardCount, prices }) => (
            <TableBody key={key} className="border-b">
              {(prices.length ? prices : [null]).map((price, index) => (
                <TableRow key={index}>
                  {index === 0 && (
                    <>
                      <TableHead scope="rowgroup" rowSpan={prices.length || 1}>
                        {model}
                      </TableHead>
                      <TableCell rowSpan={prices.length || 1}>{cardCount}</TableCell>
                    </>
                  )}
                  {price ? (
                    <>
                      {[price.input, price.cache, price.output].map((rate, i) => (
                        <TableCell key={i} className="tabular-nums">
                          {rate == null ? t("models.catalog.unknown") : Number(rate.toPrecision(12))}
                        </TableCell>
                      ))}
                      <TableCell>{price.currency} / 1M</TableCell>
                      <TableCell>
                        {t(`models.catalog.${price.source}`)} {price.region}
                      </TableCell>
                      <TableCell>
                        {price.tier}
                        {price.details && (
                          <details>
                            <summary>{t("models.catalog.details")}</summary>
                            <code className="whitespace-normal break-all">{price.details}</code>
                          </details>
                        )}
                      </TableCell>
                    </>
                  ) : (
                    <TableCell colSpan={6}>{t("models.enabledPrices.unpriced")}</TableCell>
                  )}
                </TableRow>
              ))}
            </TableBody>
          ))}
        </Table>
      )}
    </section>
  );
}
