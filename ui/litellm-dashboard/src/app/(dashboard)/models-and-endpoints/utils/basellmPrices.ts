/** 随前端打包的 BaseLLM 参考价，由 scripts/sync_basellm_reference_prices.py 生成，这里只负责读取。 */
import { z } from "zod/v4";
import snapshot from "./basellmReferencePrices.json";
import type { PriceRow } from "./modelPriceCatalog";

const rate = z.number().nonnegative();
const costs = {
  input: rate,
  output: rate,
  cache_read: rate.nullable(),
  cache_write: rate.nullable(),
};
const tier = z.object({ ...costs, tier: z.object({ size: rate.positive(), type: z.literal("context") }) });
const price = z.object({ ...costs, currency: z.enum(["CNY", "USD"]), tiers: z.array(tier) });
const schema = z.object({
  catalogs: z.record(z.string(), z.object({ provider: z.string(), cny: z.boolean() })),
  providers: z.record(z.string(), z.object({ models: z.record(z.string(), price) })),
});

const threshold = (size: number) => `${size / 1000}K`;
function tierLabels(sizes: readonly number[]): readonly string[] {
  if (sizes.length === 0) return [""];
  return [
    `input <${threshold(sizes[0])}`,
    ...sizes.map((size, index) =>
      index === sizes.length - 1
        ? `input ≥${threshold(size)}`
        : `${threshold(size)} ≤ input <${threshold(sizes[index + 1])}`,
    ),
  ];
}

export function basellmPriceRows(value: unknown): PriceRow[] {
  const parsed = schema.safeParse(value);
  if (!parsed.success) return [];
  return Object.entries(parsed.data.catalogs).flatMap(([catalog, { provider, cny }]) => {
    const models = parsed.data.providers[provider]?.models ?? {};
    return Object.entries(models).flatMap(([model, entry]) => {
      const currency = cny ? "CNY" : "USD";
      if (entry.currency !== currency) return [];
      const sizes = entry.tiers.map((item) => item.tier.size);
      const labels = tierLabels(sizes);
      return [entry, ...entry.tiers].map((cost, index) => ({
        model: `${catalog}/${model}`,
        names: [],
        currency,
        region: catalog === "zai" ? "International" : "",
        tier: labels[index],
        range: sizes.length ? { inputFrom: sizes[index - 1], inputBelow: sizes[index] } : undefined,
        input: cost.input,
        cache: cost.cache_read ?? entry.cache_read,
        output: cost.output,
        source: "basellm" as const,
        details: "",
      }));
    });
  });
}

export const basellmPrices: readonly PriceRow[] = basellmPriceRows(snapshot);
