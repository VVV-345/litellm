/** 验证卡片按模型、缓存及币种计算参考价，不把未知费用当零。 */
import { describe, expect, it } from "vitest";
import { catalogPriceIndex, modelPriceCatalog } from "@/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog";
import { cardReferenceSpend } from "./cardReferenceSpend";

const usage = (card_id: string, model: string) => ({
  card_id,
  model,
  requests: 1,
  input_tokens: 1000000,
  cache_read_input_tokens: 250000,
  output_tokens: 500000,
});

describe("cardReferenceSpend", () => {
  it("separates providers, currencies and cards; excludes missing and ambiguous prices", () => {
    const prices = catalogPriceIndex(modelPriceCatalog());
    const result = cardReferenceSpend(
      [
        usage("old", "bigmodel.cn/glm-5.3"),
        usage("old", "bigmodel.cn/glm-5.3-flash"),
        usage("old", "zai/glm-5.3"),
        usage("old", "bigmodel.cn/glm-unlisted"),
        usage("old", "bigmodel.cn/glm-5"),
        usage("new", "bigmodel.cn/glm-5.3"),
        usage("other", "openai/glm-5.3"),
      ],
      prices,
    );
    expect(result.get("old")?.totals.get("CNY")).toBeCloseTo(20.5 + 2.0575);
    expect(result.get("old")?.totals.get("USD")).toBeCloseTo(3.315);
    expect(result.get("old")?.requests).toBe(3);
    expect(result.get("new")?.totals.get("CNY")).toBe(20.5);
    expect(result.has("other")).toBe(false);
    expect(cardReferenceSpend([usage("c", "bigmodel.cn/glm-5.4")], prices).get("c")?.totals.get("CNY")).toBe(20.5);
  });

  it("estimates dollars for an OpenCode card from its published price even when the card is disabled", () => {
    const zen = {
      catalog_providers: ["opencode"],
      published_prices: [{ model: "glm-5.3", input: 1, output: 2, cache_read: 0.1, cache_write: null }],
    };
    const index = catalogPriceIndex(modelPriceCatalog({}, [zen]));
    expect(cardReferenceSpend([usage("zen", "opencode/glm-5.3")], index).get("zen")?.totals).toEqual(
      new Map([["USD", 1.775]]),
    );
  });

  it("uses a new provider's catalog rate, including explicit free pricing, but never a deployment or missing cache rate", () => {
    const priced = { litellm_provider: "vendor", input_cost_per_token: 0, output_cost_per_token: 0 };
    const index = catalogPriceIndex(
      modelPriceCatalog({
        free: { ...priced, cache_read_input_token_cost: 0 },
        incomplete: priced,
        deployment: { ...priced, id: "deployment" },
        tiered: { ...priced, cache_read_input_token_cost: 0, input_cost_per_token_above_128k_tokens: 1 },
      }),
    );
    const result = cardReferenceSpend(
      ["free", "incomplete", "deployment", "tiered"].map((model) => usage("card", "vendor/" + model)),
      index,
    );
    expect(result.get("card")).toEqual({ requests: 1, totals: new Map([["USD", 0]]) });
  });
});
