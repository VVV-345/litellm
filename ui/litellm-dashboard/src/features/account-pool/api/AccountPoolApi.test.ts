import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/http/client";

import {
  createAccountPoolEnvironment,
  discoverAccountPoolModelCatalog,
  bindAccountPoolProxyGatewayFront,
  configureAccountPoolISPSubscription,
  deleteAccountPoolEnvironment,
  getAccountPoolISPSubscription,
  probeAccountPoolProxyGatewayISP,
  refreshAccountPoolISPSubscription,
  updateAccountPoolProxyGatewayConfiguration,
} from "./AccountPoolApi";
import type { AccountPoolCreateRequest } from "../utils/AccountPoolTypes";

const postMock = vi.fn();
const deleteMock = vi.fn();
const putMock = vi.fn();
const getMock = vi.fn();

vi.mock("@/lib/randomId", () => ({ createUuid: () => "operation-123" }));

vi.mock("@/components/networking", () => ({
  apiClient: {
    delete: (...args: unknown[]) => deleteMock(...args),
    get: (...args: unknown[]) => getMock(...args),
    post: (...args: unknown[]) => postMock(...args),
    put: (...args: unknown[]) => putMock(...args),
  },
}));

describe("createAccountPoolEnvironment", () => {
  beforeEach(() => {
    deleteMock.mockReset();
    postMock.mockReset();
    putMock.mockReset();
    getMock.mockReset();
    postMock.mockResolvedValue({});
    putMock.mockResolvedValue({ config_path: "/opt/litellm/mihomo/config.yaml" });
  });

  it("discovers models without marking unrelated dashboard queries stale", async () => {
    postMock.mockResolvedValue(["model-a"]);
    const { signal } = new AbortController();
    await expect(discoverAccountPoolModelCatalog("token-123", "card/id", signal)).resolves.toEqual(["model-a"]);
    expect(postMock).toHaveBeenCalledExactlyOnceWith("/account_pool/environments/card%2Fid/model-catalog", {
      accessToken: "token-123",
      signal,
      invalidateOnSuccess: false,
    });
  });

  it("sends the selected channel and supplier with no extra fields", async () => {
    const requestBody: AccountPoolCreateRequest = {
      name: "Claude account",
      provider: "openai",
      channel: "cliproxyapi",
      supplier: "anthropic_claude",
    };
    await createAccountPoolEnvironment("token-123", requestBody);

    expect(postMock).toHaveBeenCalledTimes(1);
    const [path, options] = postMock.mock.calls[0] as [
      string,
      { accessToken: string; body: object; headers: Record<string, string> },
    ];
    expect(path).toBe("/account_pool/environments");
    expect(options.accessToken).toBe("token-123");
    expect(options.body).toEqual(requestBody);
    expect(options.headers).toEqual({ "Idempotency-Key": "operation-123" });
    expect(JSON.stringify(options.body)).not.toMatch(/image|command|callback|api_base|api_key|secret/i);
  });

  it("retries a gateway failure once with the same idempotency key", async () => {
    const requestBody: AccountPoolCreateRequest = {
      name: "Claude account",
      provider: "openai",
      channel: "cliproxyapi",
      supplier: "anthropic_claude",
    };
    postMock
      .mockRejectedValueOnce(new ApiError("Bad Gateway", 502, undefined))
      .mockResolvedValueOnce({ id: "created" });

    await expect(createAccountPoolEnvironment("token-123", requestBody)).resolves.toEqual({ id: "created" });

    expect(postMock).toHaveBeenCalledTimes(2);
    expect(postMock.mock.calls[0][1]).toMatchObject({ headers: { "Idempotency-Key": "operation-123" } });
    expect(postMock.mock.calls[1][1]).toMatchObject({ headers: { "Idempotency-Key": "operation-123" } });
  });

  it("retries deletion safely after a gateway failure", async () => {
    deleteMock.mockRejectedValueOnce(new ApiError("Gateway Timeout", 504, undefined)).mockResolvedValueOnce(undefined);

    await expect(deleteAccountPoolEnvironment("token-123", "environment-1")).resolves.toBeUndefined();

    expect(deleteMock).toHaveBeenCalledTimes(2);
    expect(deleteMock.mock.calls[0][1]).toMatchObject({ headers: { "Idempotency-Key": "operation-123" } });
    expect(deleteMock.mock.calls[1][1]).toMatchObject({ headers: { "Idempotency-Key": "operation-123" } });
  });

  it("sends a subscription URL to the proxy configuration endpoint", async () => {
    const requestBody = { content: undefined, url: "https://example.test/config.yaml" };

    await updateAccountPoolProxyGatewayConfiguration("token-123", requestBody);

    expect(putMock).toHaveBeenCalledWith("/account_pool/proxy-gateways/configuration", {
      accessToken: "token-123",
      body: requestBody,
    });
  });

  it("exposes the ISP subscription and per-gateway chain API operations", async () => {
    const api = await import("./AccountPoolApi");

    expect(Object.keys(api)).toEqual(
      expect.arrayContaining([
        "getAccountPoolISPSubscription",
        "configureAccountPoolISPSubscription",
        "refreshAccountPoolISPSubscription",
        "bindAccountPoolProxyGatewayFront",
        "probeAccountPoolProxyGatewayISP",
      ]),
    );
  });

  it("sends ISP subscription and gateway chain requests to their typed routes", async () => {
    getMock.mockResolvedValue({ configured: false });
    putMock.mockResolvedValue({});
    postMock.mockResolvedValue({});

    await getAccountPoolISPSubscription("token-123");
    await configureAccountPoolISPSubscription("token-123", "https://isp.example/sub.yaml");
    await refreshAccountPoolISPSubscription("token-123");
    await bindAccountPoolProxyGatewayFront("token-123", 7891, "airport-a");
    await probeAccountPoolProxyGatewayISP("token-123", 7891);

    expect(getMock).toHaveBeenCalledWith("/account_pool/proxy-isps/subscription", { accessToken: "token-123" });
    expect(putMock).toHaveBeenCalledWith("/account_pool/proxy-isps/subscription", {
      accessToken: "token-123",
      body: { url: "https://isp.example/sub.yaml" },
    });
    expect(postMock).toHaveBeenCalledWith("/account_pool/proxy-isps/subscription/refresh", {
      accessToken: "token-123",
    });
    expect(putMock).toHaveBeenCalledWith("/account_pool/proxy-gateways/7891/front", {
      accessToken: "token-123",
      body: { node_name: "airport-a" },
    });
    expect(postMock).toHaveBeenCalledWith("/account_pool/proxy-gateways/7891/probe", {
      accessToken: "token-123",
      invalidateOnSuccess: false,
    });
  });
});
