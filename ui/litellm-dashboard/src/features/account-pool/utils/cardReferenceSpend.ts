/** 按每张卡实际使用的模型和币种估算目录费用，不改动日志金额。 */
import type { components } from "@/lib/http/schema";
import type { AccountPoolEnvironment } from "./AccountPoolTypes";
import { publishedPriceRows } from "@/app/(dashboard)/models-and-endpoints/utils/publishedPrices";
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
    const amount = tokenCost(price, row.input_tokens, row.cache_read_input_tokens, row.output_tokens);
    if (amount == null) continue;
    const { currency } = price;
    const estimate = cards.get(row.card_id) ?? { requests: 0, totals: new Map<string, number>() };
    estimate.totals.set(currency, (estimate.totals.get(currency) ?? 0) + amount);
    estimate.requests += row.requests;
    cards.set(row.card_id, estimate);
  }
  return cards;
}

function tokenCost(price: PriceRow, inputTokens: number, cacheTokens: number, outputTokens: number) {
  const { input, cache, output } = price;
  if (input == null || output == null) return null;
  if (cacheTokens > 0 && cache == null) return null;
  if (price.details && Object.keys(JSON.parse(price.details)).some(
    key => !/^max_.*tokens$|^supported_regions$|^cache_creation_input_token_cost(?:_|$)/.test(key),
  )) return null;
  return ((inputTokens - cacheTokens) * input + cacheTokens * (cache ?? 0) + outputTokens * output) / 1e6;
}

type RequestUsage = Pick<
  components["schemas"]["ErrorLogRecord"],
  "model" | "endpoint" | "input_tokens" | "output_tokens" | "cache_read_input_tokens" | "cache_creation_input_tokens"
>;

type PriceCard = Pick<AccountPoolEnvironment, "catalog_providers" | "published_prices" | "model_prefix">;

function requestPrices(model: string, card: PriceCard, index: ReadonlyMap<string, readonly PriceRow[]>) {
  const providers = card.catalog_providers;
  if (!providers?.length) return [];
  const upstream = card.model_prefix && model.startsWith(card.model_prefix) ? model.slice(card.model_prefix.length) : model;
  const bare = upstream.replace(/^openai\//, "");
  if (!bare.includes("/") && providers.length !== 1) return [];
  const provider = bare.includes("/") ? bare.split("/", 1)[0] : providers[0];
  if (!providers.includes(provider)) return [];
  const key = bare.includes("/") ? bare : `${provider}/${bare}`;
  if (provider === "opencode" || provider === "opencode_go") {
    return publishedPriceRows([card]).filter((price) => price.model === key);
  }
  return index.get(key) ?? [];
}

export function requestReferenceSpend(
  event: RequestUsage,
  card: PriceCard,
  index: ReadonlyMap<string, readonly PriceRow[]>,
) {
  const { input_tokens: input, output_tokens: output, model } = event;
  if (!model || input == null || output == null) return null;
  const cache = event.cache_read_input_tokens ?? 0;
  // Messages excludes cache reads from input; the OpenAI-compatible endpoints include them.
  const total = event.endpoint?.endsWith("/messages") ? input + cache : input;
  if (event.cache_creation_input_tokens || cache > total || total + output === 0) return null;

  const matches = requestPrices(model, card, index).filter(({ range }) => {
    if (!range) return true;
    const inTier = total >= (range.inputFrom ?? 0) && total < (range.inputBelow ?? Infinity);
    return inTier && output >= (range.outputFrom ?? 0) && output < (range.outputBelow ?? Infinity);
  });
  if (matches.length !== 1) return null;
  const [price] = matches;
  const amount = tokenCost(price, total, cache, output);
  return amount == null ? null : { amount, price, uncached: total - cache, cache, output };
}
