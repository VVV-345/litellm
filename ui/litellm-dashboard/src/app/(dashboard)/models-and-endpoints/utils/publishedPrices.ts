/** 号池卡片从 OpenCode 模型列表拿到的公布价，按上游模型名记录，美元计价，已停用卡片也留在合并目录中供参考估算。 */
import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import type { PriceRow } from "./modelPriceCatalog";

export type PublishedPriceCard = Pick<AccountPoolEnvironment, "catalog_providers" | "published_prices">;

const OPENCODE_CATALOGS = ["opencode", "opencode_go"];

export function publishedPriceRows(cards: readonly PublishedPriceCard[]): PriceRow[] {
  const rows = new Map<string, PriceRow>();
  for (const card of cards) {
    for (const catalog of card.catalog_providers ?? []) {
      if (!OPENCODE_CATALOGS.includes(catalog)) continue;
      for (const price of card.published_prices ?? []) {
        const key = JSON.stringify([catalog, price.model, price.input, price.cache_read ?? null, price.output]);
        rows.set(
          key,
          rows.get(key) ?? {
            model: `${catalog}/${price.model}`,
            names: [],
            currency: "USD",
            region: "",
            tier: "",
            input: price.input,
            cache: price.cache_read ?? null,
            output: price.output,
            source: "provider",
            details: "",
          },
        );
      }
    }
  }
  return [...rows.values()];
}
