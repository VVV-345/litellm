/** 验证卡片按模型、缓存及币种计算参考价，不把未知费用当零。 */
import { describe, expect, it } from "vitest";
import { catalogPriceIndex, modelPriceCatalog } from "@/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog";
import { cardReferenceSpend, requestReferenceSpend } from "./cardReferenceSpend";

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

describe("requestReferenceSpend", () => {
  const index = catalogPriceIndex(modelPriceCatalog());
  const card = { catalog_providers: ["bigmodel.cn"], model_prefix: "cn-" };
  const request = {
    model: "cn-glm-5", input_tokens: 32000, output_tokens: 200,
    cache_read_input_tokens: 0, endpoint: "/v1/chat/completions",
  };

  it("uses per-request tiers and normalizes native Messages cache hits only once", () => {
    const estimate = (fields: Partial<typeof request>) => requestReferenceSpend({ ...request, ...fields }, card, index);
    expect(estimate({ input_tokens: 31999 })?.amount).toBeCloseTo(0.131596, 8);
    expect(estimate({})?.amount).toBeCloseTo(0.1964, 8);
    expect(estimate({ input_tokens: 31999, cache_read_input_tokens: 1, endpoint: "/v1/messages" })?.amount)
      .toBeCloseTo(0.1963955, 8);
    expect(estimate({ model: "glm-4.7", input_tokens: 1000 })?.amount).toBeCloseTo(0.0058, 8);
    expect(estimate({ model: "glm-4.7", input_tokens: 1000, output_tokens: 199 })?.amount).toBeCloseTo(0.003592, 8);
    expect(estimate({ model: "glm-4.7", input_tokens: 200000 })).toBeNull();
  });

  it("does not guess an endpoint, reuse another card's price, or price incomplete usage", () => {
    expect(requestReferenceSpend(request, { catalog_providers: ["bigmodel.cn", "zai"] }, index)).toBeNull();
    expect(requestReferenceSpend({ ...request, model: "zai/glm-5.3" }, card, index)).toBeNull();
    expect(requestReferenceSpend({ ...request, cache_creation_input_tokens: 10 }, card, index)).toBeNull();
    expect(requestReferenceSpend({ ...request, cache_read_input_tokens: 32001 }, card, index)).toBeNull();
    expect(requestReferenceSpend({ ...request, input_tokens: 0, output_tokens: 0 }, card, index)).toBeNull();
    const go = { catalog_providers: ["opencode_go"] };
    const price = { model: "glm-5", input: 1, output: 2, cache_read: null, cache_write: null };
    const other = catalogPriceIndex(modelPriceCatalog({}, [{ ...go, published_prices: [price] }]));
    const unprefixed = { ...request, model: "glm-5" };
    expect(requestReferenceSpend(unprefixed, go, other)).toBeNull();
    expect(requestReferenceSpend({ ...unprefixed, cache_read_input_tokens: 2 }, { ...go, published_prices: [price] }, other))
      .toBeNull();
  });
});
