import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import { catalogPriceIndex, type PriceRow } from "./modelPriceCatalog";

type PriceCard = Pick<
  AccountPoolEnvironment,
  | "id"
  | "enabled"
  | "supplier"
  | "provider_family"
  | "configured_models"
  | "enabled_models"
  | "catalog_providers"
  | "model_prefix"
  | "published_prices"
>;

const catalogProviders = new Map([
  ["openai_codex", ["openai"]],
  ["anthropic_claude", ["anthropic"]],
  ["google_antigravity", ["gemini", "anthropic"]],
  ["gemini", ["gemini"]],
  ["gemini_interactions", ["gemini"]],
  ["vertex", ["vertex_ai"]],
  ["kimi", ["moonshot"]],
  ["xai", ["xai"]],
  ["glm", ["bigmodel.cn", "zai"]],
  ["bailian_coding", ["dashscope"]],
]);

function priceGroupIdentity(family: string, lookupName: string, keys: readonly string[], price: PriceRow | null) {
  if (family === "glm") {
    const model = `glm/${(price?.model ?? lookupName).replace(/^(?:bigmodel\.cn|zai)\//, "")}`;
    return { model, key: model };
  }
  const model = price?.model ?? (keys.length === 1 ? keys[0] : `${family}/${lookupName}`);
  return { model, key: price ? model : JSON.stringify([family, model]) };
}

export function enabledModelPrices(cards: readonly PriceCard[], catalog: readonly PriceRow[]) {
  return enabledModelPricesFromIndex(cards, catalogPriceIndex(catalog));
}

export function enabledModelPricesFromIndex(
  cards: readonly PriceCard[],
  pricesByModel: ReadonlyMap<string, readonly PriceRow[]>,
) {
  const groups = new Map<string, { model: string; cards: Set<string>; prices: Set<PriceRow> }>();
  for (const card of cards) {
    if (!card.enabled) continue;
    const family = card.provider_family || card.supplier;
    const providers = card.catalog_providers ?? catalogProviders.get(family) ?? [];
    for (const name of card.configured_models ?? card.enabled_models) {
      const upstream =
        card.model_prefix && name.startsWith(card.model_prefix) ? name.slice(card.model_prefix.length) : name;
      const lookupName = providers.length ? upstream.replace(/^openai\//, "") : upstream;
      const keys = lookupName.includes("/") ? [lookupName] : providers.map((provider) => `${provider}/${lookupName}`);
      const matches = keys
        .flatMap((key) => pricesByModel.get(key) ?? [])
        .filter((price) => providers.includes(price.model.split("/", 1)[0]));
      for (const price of matches.length ? matches : [null]) {
        const { model, key } = priceGroupIdentity(family, lookupName, keys, price);
        const group = groups.get(key) ?? { model, cards: new Set<string>(), prices: new Set<PriceRow>() };
        group.cards.add(card.id);
        if (price) group.prices.add(price);
        groups.set(key, group);
      }
    }
  }

  return Array.from(groups, ([key, { model, cards, prices }]) => ({
    key,
    model,
    cardCount: cards.size,
    prices: [...prices],
  })).sort((a, b) => a.model.localeCompare(b.model));
}
