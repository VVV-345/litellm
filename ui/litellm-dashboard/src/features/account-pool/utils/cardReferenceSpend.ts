/** 按每张卡实际使用的模型和币种估算目录费用，不改动日志金额。 */
import type { components } from "@/lib/http/schema";
import type { PriceRow } from "@/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog";

export type CardEstimate = { requests: number; totals: Map<string, number> };

export function cardReferenceSpend(
  usage: readonly components["schemas"]["CardReferenceUsage"][],
  index: ReadonlyMap<string, readonly PriceRow[]>,
) {
  const cards = new Map<string, CardEstimate>();
  for (const row of usage) {
    const prices = index.get(row.model);
    if (prices?.length !== 1) continue;
    const [price] = prices;
    const { input, cache, output, currency } = price;
    if (input == null || output == null || (row.cache_read_input_tokens > 0 && cache == null)) continue;
    // Context tiers and non-token charges cannot be recovered from a model total.
    if (price.details && Object.keys(JSON.parse(price.details)).some(
      key => !/^max_.*tokens$|^supported_regions$|^cache_creation_input_token_cost(?:_|$)/.test(key),
    )) continue;
    const amount = ((row.input_tokens - row.cache_read_input_tokens) * input
      + row.cache_read_input_tokens * (cache ?? 0) + row.output_tokens * output) / 1e6;
    const estimate = cards.get(row.card_id) ?? { requests: 0, totals: new Map<string, number>() };
    estimate.totals.set(currency, (estimate.totals.get(currency) ?? 0) + amount);
    estimate.requests += row.requests;
    cards.set(row.card_id, estimate);
  }
  return cards;
}
