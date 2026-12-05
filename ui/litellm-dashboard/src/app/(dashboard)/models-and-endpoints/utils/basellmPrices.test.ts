import { describe, expect, it } from "vitest";
import snapshot from "./basellmReferencePrices.json";
import { basellmPriceRows, basellmPrices } from "./basellmPrices";

type Price = {
  input: number;
  output: number;
  cache_read: number | null;
  cache_write: number | null;
  currency: string;
  tiers: readonly Record<string, unknown>[];
};
const price = (
  [input, cache, output]: readonly [number, number | null, number],
  { currency = "CNY", tiers = [] }: { currency?: string; tiers?: readonly Record<string, unknown>[] } = {},
): Price => ({ input, output, cache_read: cache, cache_write: null, currency, tiers });
const tier = (input: number, output: number, size: number, cache: number | null = null) => ({
  input,
  output,
  cache_read: cache,
  cache_write: null,
  tier: { size, type: "context" },
});
const document = {
  source: "https://basellm.github.io/llm-metadata/api/all.json",
  license: "Apache-2.0",
  source_generated_at: "2026-12-05T06:04:52.262Z",
  source_sha256: "abc",
  catalogs: { "bigmodel.cn": { provider: "zhipuai", cny: true }, zai: { provider: "zai", cny: false } },
  providers: {
    zhipuai: {
      models: {
        "glm-5": price([4, 1, 18], { tiers: [tier(6, 22, 32000, 1.5)] }),
        "glm-5.3": price([8, 2, 28], { currency: "USD" }),
        "glm-4.7": price([2, 0.4, 8], { tiers: [tier(4, 16, 32000), tier(5, 20, 128000, 0.8)] }),
      },
    },
    zai: { models: { "glm-5.3": price([1.4, 0.26, 4.4], { currency: "USD" }) } },
  },
};
const rates = (model: string) =>
  basellmPriceRows(document)
    .filter((row) => row.model === model)
    .map((row) => [row.tier, row.input, row.cache, row.output]);

describe("basellmPriceRows", () => {
  it("splits a tiered model into a row below the threshold and one per tier", () => {
    expect(rates("bigmodel.cn/glm-5")).toEqual([
      ["input <32K", 4, 1, 18],
      ["input ≥32K", 6, 1.5, 22],
    ]);
  });

  it("labels the middle tiers with both bounds and lets a tier without a cache price use the base one", () => {
    expect(rates("bigmodel.cn/glm-4.7")).toEqual([
      ["input <32K", 2, 0.4, 8],
      ["32K ≤ input <128K", 4, 0.4, 16],
      ["input ≥128K", 5, 0.8, 20],
    ]);
  });

  it("keeps only the currency of each catalog", () => {
    const rows = basellmPriceRows(document);

    expect(rows.map((row) => row.model + " " + row.currency).sort()).toEqual([
      "bigmodel.cn/glm-4.7 CNY",
      "bigmodel.cn/glm-4.7 CNY",
      "bigmodel.cn/glm-4.7 CNY",
      "bigmodel.cn/glm-5 CNY",
      "bigmodel.cn/glm-5 CNY",
      "zai/glm-5.3 USD",
    ]);
    expect(rows.every((row) => row.source === "basellm" && row.names.length === 0 && row.details === "")).toBe(true);
  });

  it("marks only zai as the international region", () => {
    const regions = new Map(basellmPriceRows(document).map((row) => [row.model, row.region]));

    expect(regions.get("zai/glm-5.3")).toBe("International");
    expect(regions.get("bigmodel.cn/glm-5")).toBe("");
  });

  it("rejects a snapshot that does not match the generated structure", () => {
    const broken: readonly unknown[] = [
      null,
      [],
      { ...document, providers: {} },
      { ...document, catalogs: {} },
      { ...document, catalogs: { "bigmodel.cn": { provider: "zhipuai", cny: "yes" } } },
      {
        ...document,
        providers: { zhipuai: { models: { "glm-5": { ...price([4, 1, 18]), input: "4" } } } },
      },
      {
        ...document,
        providers: {
          zhipuai: {
            models: {
              "glm-5": price([4, 1, 18], {
                tiers: [{ ...tier(6, 22, 32000), tier: { size: 32000, type: "request" } }],
              }),
            },
          },
          zai: { models: {} },
        },
      },
    ];

    expect(broken.map(basellmPriceRows)).toEqual(broken.map(() => []));
  });

  it("returns nothing for a catalog whose vendor is absent from the snapshot", () => {
    expect(basellmPriceRows({ ...document, providers: {} })).toEqual([]);
  });
});

describe("the bundled snapshot", () => {
  it("carries the verified bigmodel.cn prices with a base price of 8, 2 and 28 for glm-5.3", () => {
    const base = basellmPrices.find((row) => row.model === "bigmodel.cn/glm-5.3" && row.tier === "");

    expect([base?.input, base?.cache, base?.output]).toEqual([8, 2, 28]);
    expect(basellmPrices.length).toBeGreaterThan(50);
  });

  it("has no USD row in a domestic catalog and no CNY row in an international one", () => {
    const expected = new Map(
      Object.entries(snapshot.catalogs).map(([catalog, entry]) => [catalog, entry.cny ? "CNY" : "USD"]),
    );

    const currencies = basellmPrices.map((row) => [expected.get(row.model.split("/", 1)[0]), row.currency] as const);

    expect(new Set(currencies.map(([catalog]) => catalog))).toEqual(new Set(["CNY", "USD"]));
    expect(currencies.every(([catalog, row]) => catalog === row)).toBe(true);
  });
});
