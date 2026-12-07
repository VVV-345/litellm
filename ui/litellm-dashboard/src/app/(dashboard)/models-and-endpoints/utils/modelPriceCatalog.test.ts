import { describe, expect, it } from "vitest";
import { cardReferenceSpend } from "@/features/account-pool/utils/cardReferenceSpend";
import { catalogPriceIndex, modelPriceCatalog } from "./modelPriceCatalog";

const published = (
  id: string,
  model: string,
  [input, cache, output]: readonly [number, number | null, number],
  catalog = "opencode",
) => ({
  id,
  enabled: true,
  catalog_providers: [catalog],
  published_prices: [{ model, input, output, cache_read: cache, cache_write: null }],
});
const rates = (
  rows: readonly {
    model: string;
    source: string;
    tier: string;
    input: number | null;
    cache: number | null;
    output: number | null;
  }[],
  model: string,
) => rows.filter((row) => row.model === model).map((row) => [row.source, row.tier, row.input, row.cache, row.output]);
const runtime = (input: number, output: number, cache?: number) => ({
  litellm_provider: "",
  input_cost_per_token: input * 1e-6,
  output_cost_per_token: output * 1e-6,
  cache_read_input_token_cost: cache == null ? undefined : cache * 1e-6,
});
const costMap = {
  "glm-5.3": { ...runtime(9, 30, 3), litellm_provider: "bigmodel.cn" },
  "glm-4.5-air": { ...runtime(1, 8, 0.2), litellm_provider: "bigmodel.cn" },
  "deepseek-v4-pro": { ...runtime(1, 2), litellm_provider: "deepseek" },
  "glm-unlisted": { ...runtime(1, 2), litellm_provider: "bigmodel.cn" },
  "openai-published": { ...runtime(5, 5), litellm_provider: "openai", base_model: "glm-5.3" },
};

const deployment = {
  "deployment-id": { ...runtime(1, 2), id: "deployment-id", litellm_provider: "bigmodel.cn", base_model: "glm-5.3" },
};

describe("modelPriceCatalog", () => {
  it("lets the verified price cover the BaseLLM and runtime rows of the same model", () => {
    expect(rates(modelPriceCatalog(costMap), "bigmodel.cn/glm-5.3")).toEqual([["official", "1M", 8, 2, 28]]);
    expect(rates(modelPriceCatalog(costMap), "zai/glm-5.3")).toEqual([["official", "", 1.4, 0.26, 4.4]]);
    expect(rates(modelPriceCatalog(costMap), "bigmodel.cn/glm-5.4")).toEqual([["official", "1M", 8, 2, 28]]);
    expect(rates(modelPriceCatalog(costMap), "zai/glm-5.4")).toEqual([["official", "", 1.4, 0.26, 4.4]]);
  });

  it("lets the domestic BaseLLM price cover the runtime table", () => {
    expect(rates(modelPriceCatalog(costMap), "bigmodel.cn/glm-4.5-air")).toEqual([
      ["basellm", "input <32K", 0.8, 0.16, 6],
      ["basellm", "input ≥32K", 1.2, 0.24, 8],
    ]);
  });

  it("lets the runtime table cover the international BaseLLM price", () => {
    expect(rates(modelPriceCatalog(costMap), "deepseek/deepseek-v4-pro")).toEqual([["catalog", "", 1, null, 2]]);
    expect(rates(modelPriceCatalog(costMap), "bigmodel.cn/glm-unlisted")).toEqual([["catalog", "", 1, null, 2]]);
  });

  it("keeps deployment rows beside the reference rows of the same model", () => {
    expect(
      rates(
        modelPriceCatalog({ ...costMap, ...deployment }, [published("zen", "glm-5.3", [1, 0.1, 2])]),
        "bigmodel.cn/glm-5.3",
      ),
    ).toEqual([
      ["deployment", "", 1, null, 2],
      ["official", "1M", 8, 2, 28],
    ]);
    expect(rates(modelPriceCatalog({ ...costMap, ...deployment }), "bigmodel.cn/glm-unlisted")).toEqual([
      ["catalog", "", 1, null, 2],
    ]);
  });

  it("still lists verified and BaseLLM prices when the runtime table is empty", () => {
    const rows = modelPriceCatalog();

    expect(rows.length).toBeGreaterThan(80);
    expect(rows.every((row) => row.source !== "catalog" && row.source !== "deployment")).toBe(true);
    expect(rates(rows, "volcengine/doubao-seed-1-6-251015").map(([source]) => source)).toEqual([
      "basellm",
      "basellm",
      "basellm",
    ]);
  });

  it("uses the published price before any other source and leaves a model without one to the other sources", () => {
    const rows = modelPriceCatalog(costMap, [published("zen", "glm-5.3", [1, 0.1, 2])]);

    expect(rates(rows, "opencode/glm-5.3")).toEqual([["provider", "", 1, 0.1, 2]]);
    expect(rates(rows, "openai/glm-5.3")).toEqual([["catalog", "", 5, null, 5]]);
    expect(rates(rows, "bigmodel.cn/glm-5.3")).toEqual([["official", "1M", 8, 2, 28]]);
  });

  it("lists one row per model and tier across the reference sources", () => {
    const rows = modelPriceCatalog(costMap, [published("zen", "glm-5.3", [1, 0.1, 2])]).filter(
      (row) => row.source !== "deployment",
    );
    const keys = rows.map((row) => JSON.stringify([row.model, row.tier]));

    expect(new Set(keys).size).toBe(keys.length);
  });

  it("keeps both published prices when two cards disagree, includes disabled cards, and overrides runtime rows", () => {
    const cards = [
      published("zen", "glm-5.3", [1, 0.1, 2]),
      published("go", "glm-5.3", [2, 0.2, 4], "opencode_go"),
      {
        id: "disabled-zen",
        enabled: false,
        catalog_providers: ["opencode"],
        published_prices: [{ model: "legacy-model", input: 9, output: 9, cache_read: null, cache_write: null }],
      },
    ];
    const disagreeing = [published("zen", "glm-5.3", [1, 0.1, 2]), published("other", "glm-5.3", [3, 0.3, 6])];
    const usage = (card_id: string, model: string) => ({
      card_id,
      model,
      requests: 1,
      input_tokens: 1000000,
      cache_read_input_tokens: 0,
      output_tokens: 1000000,
    });

    expect(
      rates(
        modelPriceCatalog(
          { "opencode/glm-5.3": { ...runtime(99, 99), litellm_provider: "opencode" } },
          cards,
        ),
        "opencode/glm-5.3",
      ),
    ).toEqual([["provider", "", 1, 0.1, 2]]);
    expect(rates(modelPriceCatalog({}, cards), "opencode_go/glm-5.3")).toEqual([["provider", "", 2, 0.2, 4]]);
    expect(rates(modelPriceCatalog({}, cards), "opencode/legacy-model")).toEqual([["provider", "", 9, null, 9]]);
    expect(rates(modelPriceCatalog({}, disagreeing), "opencode/glm-5.3")).toEqual([
      ["provider", "", 1, 0.1, 2],
      ["provider", "", 3, 0.3, 6],
    ]);
    expect(
      cardReferenceSpend([usage("zen", "opencode/glm-5.3")], catalogPriceIndex(modelPriceCatalog({}, disagreeing)))
        .size,
    ).toBe(0);
    expect(
      cardReferenceSpend([usage("zen", "opencode/glm-5.3")], catalogPriceIndex(modelPriceCatalog({}, cards))).get("zen")
        ?.totals,
    ).toEqual(new Map([["USD", 3]]));
  });

  it("includes official glm-5.4 CN and International prices and allows runtime BaseLLM rows override", () => {
    const catalog = modelPriceCatalog({});
    const cn = catalog.find((row) => row.model === "bigmodel.cn/glm-5.4");
    const intl = catalog.find((row) => row.model === "zai/glm-5.4");
    expect(cn).toMatchObject({ source: "official", currency: "CNY", input: 8, cache: 2, output: 28 });
    expect(intl).toMatchObject({ source: "official", currency: "USD", input: 1.4, cache: 0.26, output: 4.4 });

    const liveRows = [
      {
        model: "bigmodel.cn/glm-5.9",
        names: [],
        currency: "CNY",
        region: "",
        tier: "",
        input: 9,
        cache: 2.5,
        output: 30,
        source: "basellm" as const,
        details: "",
      },
      {
        model: "zai/glm-5.9",
        names: [],
        currency: "USD",
        region: "International",
        tier: "",
        input: 1.8,
        cache: 0.4,
        output: 5.5,
        source: "basellm" as const,
        details: "",
      },
    ];
    const refreshed = modelPriceCatalog({}, [], liveRows);
    expect(refreshed.find((row) => row.model === "bigmodel.cn/glm-5.9")).toMatchObject({
      source: "basellm",
      currency: "CNY",
      input: 9,
    });
    expect(refreshed.find((row) => row.model === "zai/glm-5.9")).toMatchObject({
      source: "basellm",
      currency: "USD",
      input: 1.8,
    });
    expect(refreshed.some((row) => row.model === "bigmodel.cn/glm-5-turbo" && row.source === "basellm")).toBe(false);
  });
});
