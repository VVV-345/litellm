import { describe, expect, it } from "vitest";
import { enabledModelPrices } from "./enabledModelPrices";
import { modelPriceCatalog } from "./modelPriceCatalog";

const card = (id: string, fields: Partial<Parameters<typeof enabledModelPrices>[0][number]> = {}) => ({
  id,
  enabled: true,
  supplier: "anthropic_claude" as const,
  enabled_models: ["claude-example"],
  ...fields,
});

const costMap = {
  "claude-example": { litellm_provider: "anthropic", input_cost_per_token: 0.000003, output_cost_per_token: 0.000015 },
  "deployment-id": {
    id: "deployment-id",
    litellm_provider: "anthropic",
    base_model: "claude-example",
    input_cost_per_token: 1,
  },
  "gemini/gemini-example": { litellm_provider: "gemini", input_cost_per_token: 0.000002 },
  "xai/grok-example": { litellm_provider: "xai", output_cost_per_token: 0.000004 },
  "openai/claude-example": { litellm_provider: "openai", input_cost_per_token: 0.000005 },
};
const catalog = modelPriceCatalog(costMap);

describe("enabledModelPrices", () => {
  it("deduplicates provider-qualified names and counts enabled cards without taking deployment overrides", () => {
    const rows = enabledModelPrices(
      [
        card("one", { enabled_models: ["claude-example", "anthropic/claude-example"] }),
        card("two", { enabled_models: [], configured_models: ["claude-example"] }),
        card("disabled", { enabled: false }),
        card("cleared", { configured_models: [] }),
      ],
      catalog,
    );

    expect(rows).toMatchObject([
      { model: "anthropic/claude-example", cardCount: 2, prices: [{ input: 3, output: 15, source: "catalog" }] },
    ]);
  });

  it("matches non-OpenAI rates and leaves unknown suppliers or models unpriced", () => {
    const rows = enabledModelPrices(
      [
        card("gemini", { supplier: "google_antigravity", enabled_models: ["gemini-example"] }),
        card("xai", { supplier: "xai", enabled_models: ["grok-example"] }),
        card("custom", { supplier: "openai_compatible" }),
        card("openai", { supplier: "openai_codex" }),
        card("missing", { enabled_models: ["unpriced"] }),
      ],
      catalog,
    );
    expect(rows).toHaveLength(5);
    expect(rows).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ model: "anthropic/unpriced", prices: [] }),
        expect.objectContaining({
          model: "gemini/gemini-example",
          prices: [expect.objectContaining({ input: 2, output: null })],
        }),
        expect.objectContaining({ model: "openai/claude-example", prices: [expect.objectContaining({ input: 5 })] }),
        expect.objectContaining({ model: "openai_compatible/claude-example", prices: [] }),
        expect.objectContaining({ model: "xai/grok-example", prices: [expect.objectContaining({ output: 4 })] }),
      ]),
    );
  });

  it("respects explicit upstreams, including an explicitly unidentified endpoint", () => {
    const [glm] = enabledModelPrices(
      [
        card("domestic", {
          provider_family: "glm",
          catalog_providers: ["bigmodel.cn"],
          model_prefix: "pool:",
          enabled_models: ["pool:openai/glm-5.3"],
        }),
      ],
      catalog,
    );
    expect(glm.prices.map((p) => p.currency)).toEqual(["CNY"]);
    const [claude] = enabledModelPrices(
      [
        card("wrapped", {
          catalog_providers: ["anthropic"],
          enabled_models: ["openai/claude-example"],
        }),
      ],
      catalog,
    );
    expect(claude.prices.map((p) => p.input)).toEqual([3]);
    expect(enabledModelPrices([card("unknown", { catalog_providers: [] })], catalog)[0].prices).toEqual([]);
  });

  it("uses only the plan platform's reference for a shared model ID and leaves unlisted plans unpriced", () => {
    const platforms = ["volcengine", "byteplus", "kimi_code", "dashscope"];
    const plans = platforms.map((platform) =>
      card(platform, {
        supplier: "openai_compatible",
        provider_family: platform,
        catalog_providers: [platform],
        enabled_models: ["openai/shared"],
      }),
    );
    const prices = modelPriceCatalog({
      "openai/shared": { litellm_provider: "openai", input_cost_per_token: 1 },
      "volcengine/shared": { litellm_provider: "volcengine", input_cost_per_token: 0.000002 },
      "dashscope/shared": { litellm_provider: "dashscope", input_cost_per_token: 0.000003 },
    });
    expect(enabledModelPrices(plans, prices).map(({ model, prices }) => [model, prices.map((p) => p.input)])).toEqual([
      ["byteplus/shared", []],
      ["dashscope/shared", [3]],
      ["kimi_code/shared", []],
      ["volcengine/shared", [2]],
    ]);
  });

  it("counts each GLM card once per model while keeping regional and context-tier prices", () => {
    expect(
      enabledModelPrices(
        [
          card("domestic", {
            supplier: "openai_compatible",
            provider_family: "glm",
            enabled_models: ["glm-5.1", "bigmodel.cn/glm-5.3", "glm-5.4"],
          }),
          card("international", {
            supplier: "openai_compatible",
            provider_family: "glm",
            enabled_models: ["glm-5.3", "openai/glm-5.3", "openai/glm-5.4"],
          }),
        ],
        catalog,
      ),
    ).toMatchObject([
      {
        model: "glm/glm-5.1",
        cardCount: 1,
        prices: [
          { currency: "CNY", region: "CN", tier: "input <32K" },
          { currency: "CNY", region: "CN", tier: "input ≥32K" },
          { currency: "USD", region: "International", source: "basellm", tier: "" },
        ],
      },
      {
        model: "glm/glm-5.3",
        cardCount: 2,
        prices: [
          { currency: "CNY", region: "CN" },
          { currency: "USD", region: "International" },
        ],
      },
      {
        model: "glm/glm-5.4",
        cardCount: 2,
        prices: [
          { source: "official", currency: "CNY", region: "CN", input: 8, output: 28 },
          { source: "official", currency: "USD", region: "International", input: 1.4, output: 4.4 },
        ],
      },
    ]);
  });

  const published = (
    model: string,
    input: number,
    output: number,
    cache: { read?: number | null; write?: number | null } = {},
  ) => ({
    model,
    input,
    output,
    cache_read: cache.read ?? null,
    cache_write: cache.write ?? null,
  });
  const opencode = (id: string, fields: Partial<Parameters<typeof enabledModelPrices>[0][number]> = {}) => ({
    ...card(id, { supplier: "openai_compatible", catalog_providers: ["opencode"], ...fields }),
  });

  it("prices OpenCode cards from the published prices, matching upstream names behind a prefix", () => {
    const cards = [
      opencode("zen", {
        enabled_models: ["glm-5.3", "glm-5.4"],
        published_prices: [published("glm-5.3", 1, 2, { read: 0.1 })],
      }),
      opencode("go", {
        catalog_providers: ["opencode_go"],
        model_prefix: "go/",
        enabled_models: ["go/glm-5.3"],
        published_prices: [published("glm-5.3", 2, 4)],
      }),
      opencode("off", {
        enabled: false,
        enabled_models: ["legacy-model"],
        published_prices: [published("legacy-model", 9, 9)],
      }),
    ];
    const mergedCatalog = modelPriceCatalog(
      { "opencode/glm-5.3": { litellm_provider: "opencode", input_cost_per_token: 0.00009 } },
      cards,
    );

    expect(
      enabledModelPrices(cards, mergedCatalog).map(({ model, cardCount, prices: rows }) => [
        model,
        cardCount,
        rows.map((p) => [p.source, p.input, p.cache, p.output]),
      ]),
    ).toEqual([
      ["opencode_go/glm-5.3", 1, [["provider", 2, null, 4]]],
      ["opencode/glm-5.3", 1, [["provider", 1, 0.1, 2]]],
      ["opencode/glm-5.4", 1, []],
    ]);
    expect(mergedCatalog.some((row) => row.model === "opencode/legacy-model" && row.input === 9 && row.output === 9)).toBe(
      true,
    );
  });

  it("lists a published price shared by two cards once even when cache_write differs", () => {
    const cards = [
      opencode("zen", { enabled_models: ["glm-5.3"], published_prices: [published("glm-5.3", 1, 2, { read: 0.1, write: 0 })] }),
      opencode("zen-backup", {
        enabled_models: ["glm-5.3"],
        published_prices: [published("glm-5.3", 1, 2, { read: 0.1, write: 0.5 })],
      }),
    ];

    expect(enabledModelPrices(cards, modelPriceCatalog({}, cards))).toMatchObject([
      { model: "opencode/glm-5.3", cardCount: 2, prices: [{ source: "provider", input: 1, output: 2 }] },
    ]);
  });
});
