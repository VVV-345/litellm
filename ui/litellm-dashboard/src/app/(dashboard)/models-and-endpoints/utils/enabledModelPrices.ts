import type { AccountPoolEnvironment } from "@/features/account-pool/utils/AccountPoolTypes";
import type { PriceRow } from "./modelPriceCatalog";

type PriceCard = Pick<
  AccountPoolEnvironment,
  "id" | "enabled" | "supplier" | "provider_family" | "configured_models" | "enabled_models"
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
  const pricesByModel = new Map<string, PriceRow[]>();
  for (const price of catalog) {
    if (price.source === "deployment") continue;
    const provider = price.model.split("/", 1)[0];
    const keys = new Set([
      price.model,
      ...price.names.map((name) => (name.includes("/") ? name : `${provider}/${name}`)),
    ]);
    for (const key of keys) {
      const prices = pricesByModel.get(key) ?? [];
      prices.push(price);
      pricesByModel.set(key, prices);
    }
  }

  const groups = new Map<string, { model: string; cards: Set<string>; prices: Set<PriceRow> }>();
  for (const card of cards) {
    if (!card.enabled) continue;
    const family = card.provider_family || card.supplier;
    const providers = catalogProviders.get(family) ?? [];
    for (const name of card.configured_models ?? card.enabled_models) {
      const lookupName = family === "glm" ? name.replace(/^openai\//, "") : name;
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
