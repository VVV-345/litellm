/** 本文件封装号池管理请求，页面组件不直接处理 URL、鉴权头或传输细节。 */

import { createUuid } from "@/lib/randomId";

import type { components } from "@/lib/http/schema";

import { apiClient } from "@/components/networking";
import { ApiError } from "@/lib/http/client";

import type {
  AccountPoolAuthorization,
  AccountPoolClashNode,
  AccountPoolCreateRequest,
  AccountPoolEnvironment,
  AccountPoolProxyGatewayConfiguration,
  AccountPoolProxyGateway,
  AccountPoolProxyGatewayDelay,
  AccountPoolProxyGatewayConfigurationRequest,
  AccountPoolISPProxy,
  AccountPoolISPProbe,
  AccountPoolGatewayISPProbe,
  AccountPoolISPSubscription,
  AccountPoolISPProxyUpdateRequest,
  AccountPoolProxyConfigurationProfile,
  AccountPoolProxyConfigurationProfileRequest,
  AccountPoolProxyProfile,
  AccountPoolUpdateRequest,
} from "../utils/AccountPoolTypes";

export interface AccountPoolProviderFamily {
  kind: string;
  display_name: string;
  supplier: string | null;
  authentication: string;
  available: boolean;
  description: string;
  card_count: number;
}

const isRetryableGatewayError = (error: unknown): error is ApiError =>
  error instanceof ApiError && (error.status === 502 || error.status === 504);

const runIdempotentMutation = async <T>(
  request: (idempotencyKey: string) => Promise<T>,
  idempotencyKey = createUuid(),
): Promise<T> => {
  try {
    return await request(idempotencyKey);
  } catch (error) {
    if (!isRetryableGatewayError(error)) throw error;
    return request(idempotencyKey);
  }
};

export const listAccountPoolProviderFamilies = (
  accessToken: string,
  signal?: AbortSignal,
): Promise<AccountPoolProviderFamily[]> =>
  apiClient.get<AccountPoolProviderFamily[]>("/account_pool/provider-families", { accessToken, signal });

export const listAccountPoolEnvironments = (
  accessToken: string,
  signal?: AbortSignal,
): Promise<AccountPoolEnvironment[]> =>
  apiClient.get<AccountPoolEnvironment[]>("/account_pool/environments", { accessToken, signal });

export const discoverAccountPoolModelCatalog = (
  accessToken: string,
  environmentId: string,
  signal?: AbortSignal,
): Promise<string[]> =>
  apiClient.post<string[]>(`/account_pool/environments/${encodeURIComponent(environmentId)}/model-catalog`, {
    accessToken,
    signal,
    invalidateOnSuccess: false,
  });

export const submitAccountPoolOAuthCallback = (
  accessToken: string,
  environmentId: string,
  callback: components["schemas"]["AccountPoolOAuthCallback"],
): Promise<AccountPoolEnvironment> =>
  apiClient.post<AccountPoolEnvironment>(
    `/account_pool/environments/${encodeURIComponent(environmentId)}/oauth-callback`,
    {
      accessToken,
      body: callback,
    },
  );

export const getAccountPoolEnvironment = (
  accessToken: string,
  environmentId: string,
): Promise<AccountPoolEnvironment> =>
  apiClient.get<AccountPoolEnvironment>(`/account_pool/environments/${encodeURIComponent(environmentId)}`, {
    accessToken,
  });

export const createAccountPoolEnvironment = (
  accessToken: string,
  request: AccountPoolCreateRequest,
  operationId?: string,
): Promise<AccountPoolAuthorization> =>
  runIdempotentMutation(
    (idempotencyKey) =>
      apiClient.post<AccountPoolAuthorization>("/account_pool/environments", {
        accessToken,
        body: request,
        headers: { "Idempotency-Key": idempotencyKey },
      }),
    operationId,
  );

interface AccountPoolOpenAICompatibleCreateRequest {
  name: string;
  provider: "openai";
  channel: "openai_compatible";
  supplier: "openai_compatible";
  provider_family: "openai_compatible";
  openai_compatible: {
    base_url: string;
    prefix: string;
    priority: number;
    test_model: string;
    api_keys: Array<{ api_key: string; proxy_profile_id?: string; weight: number }>;
    headers: Array<[string, string]>;
    custom_models: string[];
  };
}

export const createOpenAICompatibleAccountPoolEnvironment = (
  accessToken: string,
  request: AccountPoolOpenAICompatibleCreateRequest,
): Promise<AccountPoolEnvironment> =>
  runIdempotentMutation((idempotencyKey) =>
    apiClient.post<AccountPoolEnvironment>("/account_pool/openai-compatible", {
      accessToken,
      body: request,
      headers: { "Idempotency-Key": idempotencyKey },
    }),
  );

export const discoverOpenAICompatibleAccountPoolModels = (
  accessToken: string,
  request: components["schemas"]["AccountPoolOpenAICompatibleModelDiscovery"],
  signal?: AbortSignal,
): Promise<string[]> => {
  const options = {
    accessToken,
    body: request,
    signal,
    invalidateOnSuccess: false,
  };
  return apiClient.post<string[]>("/account_pool/openai-compatible/models", options);
};

interface AccountPoolDirectCredentialCreateRequest {
  name: string;
  supplier: "gemini" | "gemini_interactions" | "xai";
  credential: {
    api_key: string;
    prefix: string;
    priority: number;
    weight: number;
    base_url?: string;
    headers: Array<[string, string]>;
  };
}

export const createDirectCredentialAccountPoolEnvironment = (
  accessToken: string,
  request: AccountPoolDirectCredentialCreateRequest,
): Promise<AccountPoolEnvironment> =>
  runIdempotentMutation((idempotencyKey) =>
    apiClient.post<AccountPoolEnvironment>("/account_pool/direct-credentials", {
      accessToken,
      body: request,
      headers: { "Idempotency-Key": idempotencyKey },
    }),
  );

export const createVertexAccountPoolEnvironment = (
  accessToken: string,
  name: string,
  location: string,
  file: File,
): Promise<AccountPoolEnvironment> => {
  const form = new FormData();
  form.append("name", name);
  form.append("location", location);
  form.append("file", file, file.name);
  return runIdempotentMutation((idempotencyKey) =>
    apiClient.post<AccountPoolEnvironment>("/account_pool/vertex", {
      accessToken,
      rawBody: form,
      headers: { "Idempotency-Key": idempotencyKey },
    }),
  );
};

export const updateAccountPoolEnvironment = (
  accessToken: string,
  environmentId: string,
  request: AccountPoolUpdateRequest,
): Promise<AccountPoolEnvironment> =>
  runIdempotentMutation((idempotencyKey) =>
    apiClient.put<AccountPoolEnvironment>(`/account_pool/environments/${encodeURIComponent(environmentId)}`, {
      accessToken,
      body: request,
      headers: { "Idempotency-Key": idempotencyKey },
    }),
  );

export const authorizeAccountPoolEnvironment = (
  accessToken: string,
  environmentId: string,
): Promise<AccountPoolAuthorization> =>
  runIdempotentMutation((idempotencyKey) =>
    apiClient.post<AccountPoolAuthorization>(
      `/account_pool/environments/${encodeURIComponent(environmentId)}/authorize`,
      { accessToken, headers: { "Idempotency-Key": idempotencyKey } },
    ),
  );

export const deleteAccountPoolEnvironment = (accessToken: string, environmentId: string): Promise<void> =>
  runIdempotentMutation((idempotencyKey) =>
    apiClient.delete<void>(`/account_pool/environments/${encodeURIComponent(environmentId)}`, {
      accessToken,
      headers: { "Idempotency-Key": idempotencyKey },
    }),
  );

export const listAccountPoolProxyProfiles = (accessToken: string): Promise<AccountPoolProxyProfile[]> =>
  apiClient.get<AccountPoolProxyProfile[]>("/account_pool/proxy-profiles", { accessToken });

export const listAccountPoolProxyGateways = (
  accessToken: string,
  signal?: AbortSignal,
): Promise<AccountPoolProxyGateway[]> =>
  apiClient.get<AccountPoolProxyGateway[]>("/account_pool/proxy-gateways", { accessToken, signal });

export const measureAccountPoolProxyGatewayDelays = (accessToken: string): Promise<AccountPoolProxyGatewayDelay[]> =>
  apiClient.post<AccountPoolProxyGatewayDelay[]>("/account_pool/proxy-gateways/delay", {
    accessToken,
    invalidateOnSuccess: false,
  });

export const getAccountPoolProxyGatewayConfiguration = (
  accessToken: string,
): Promise<AccountPoolProxyGatewayConfiguration> =>
  apiClient.get<AccountPoolProxyGatewayConfiguration>("/account_pool/proxy-gateways/configuration", { accessToken });

export const updateAccountPoolProxyGatewayConfiguration = (
  accessToken: string,
  request: AccountPoolProxyGatewayConfigurationRequest,
): Promise<AccountPoolProxyGatewayConfiguration> =>
  apiClient.put<AccountPoolProxyGatewayConfiguration>("/account_pool/proxy-gateways/configuration", {
    accessToken,
    body: request,
  });

export const listAccountPoolProxyConfigurations = (
  accessToken: string,
): Promise<AccountPoolProxyConfigurationProfile[]> =>
  apiClient.get<AccountPoolProxyConfigurationProfile[]>("/account_pool/proxy-gateways/configurations", { accessToken });

export const saveAccountPoolProxyConfiguration = (
  accessToken: string,
  request: AccountPoolProxyConfigurationProfileRequest,
): Promise<AccountPoolProxyConfigurationProfile> =>
  apiClient.post<AccountPoolProxyConfigurationProfile>("/account_pool/proxy-gateways/configurations", {
    accessToken,
    body: request,
  });

export const activateAccountPoolProxyConfiguration = (
  accessToken: string,
  profileId: string,
): Promise<AccountPoolProxyConfigurationProfile> =>
  apiClient.put<AccountPoolProxyConfigurationProfile>(
    `/account_pool/proxy-gateways/configurations/${encodeURIComponent(profileId)}/activate`,
    { accessToken },
  );

export const deleteAccountPoolProxyConfiguration = (accessToken: string, profileId: string): Promise<void> =>
  apiClient.delete<void>(`/account_pool/proxy-gateways/configurations/${encodeURIComponent(profileId)}`, {
    accessToken,
  });

export const probeAccountPoolISP = (accessToken: string, profileId: string): Promise<AccountPoolISPProbe> =>
  apiClient.post<AccountPoolISPProbe>(`/account_pool/proxy-isps/${encodeURIComponent(profileId)}/probe`, {
    accessToken,
    invalidateOnSuccess: false,
  });

export const listAccountPoolISPProxies = (accessToken: string): Promise<AccountPoolISPProxy[]> =>
  apiClient.get<AccountPoolISPProxy[]>("/account_pool/proxy-isps", { accessToken });

export const importAccountPoolISPProxies = (accessToken: string, content: string): Promise<AccountPoolISPProxy[]> =>
  apiClient.post<AccountPoolISPProxy[]>("/account_pool/proxy-isps/import", {
    accessToken,
    body: { content },
  });

export const updateAccountPoolISPProxy = (
  accessToken: string,
  profileId: string,
  request: AccountPoolISPProxyUpdateRequest,
): Promise<AccountPoolISPProxy> =>
  apiClient.put<AccountPoolISPProxy>(`/account_pool/proxy-isps/${encodeURIComponent(profileId)}`, {
    accessToken,
    body: request,
  });

export const deleteAccountPoolISPProxy = (accessToken: string, profileId: string): Promise<void> =>
  apiClient.delete<void>(`/account_pool/proxy-isps/${encodeURIComponent(profileId)}`, { accessToken });

export const getAccountPoolISPSubscription = (accessToken: string): Promise<AccountPoolISPSubscription> =>
  apiClient.get<AccountPoolISPSubscription>("/account_pool/proxy-isps/subscription", { accessToken });

export const configureAccountPoolISPSubscription = (
  accessToken: string,
  url: string,
): Promise<AccountPoolISPSubscription> =>
  apiClient.put<AccountPoolISPSubscription>("/account_pool/proxy-isps/subscription", {
    accessToken,
    body: { url },
  });

export const refreshAccountPoolISPSubscription = (accessToken: string): Promise<AccountPoolISPSubscription> =>
  apiClient.post<AccountPoolISPSubscription>("/account_pool/proxy-isps/subscription/refresh", { accessToken });

export const listAccountPoolClashNodes = (accessToken: string): Promise<AccountPoolClashNode[]> =>
  apiClient.get<AccountPoolClashNode[]>("/account_pool/proxy-gateways/nodes", { accessToken });

export const switchAccountPoolProxyGateway = (
  accessToken: string,
  port: number,
  nodeName: string,
): Promise<AccountPoolProxyGateway> =>
  apiClient.put<AccountPoolProxyGateway>(`/account_pool/proxy-gateways/${port}`, {
    accessToken,
    body: { node_name: nodeName },
  });

export const bindAccountPoolProxyGatewayISP = (
  accessToken: string,
  port: number,
  profileId: string,
): Promise<AccountPoolProxyGateway> =>
  apiClient.put<AccountPoolProxyGateway>(`/account_pool/proxy-gateways/${port}/isp`, {
    accessToken,
    body: { profile_id: profileId },
  });

export const bindAccountPoolProxyGatewayFront = (
  accessToken: string,
  port: number,
  nodeName: string | null,
): Promise<AccountPoolProxyGateway> =>
  apiClient.put<AccountPoolProxyGateway>(`/account_pool/proxy-gateways/${port}/front`, {
    accessToken,
    body: { node_name: nodeName },
  });

export const probeAccountPoolProxyGatewayISP = (
  accessToken: string,
  port: number,
): Promise<AccountPoolGatewayISPProbe> =>
  apiClient.post<AccountPoolGatewayISPProbe>(`/account_pool/proxy-gateways/${port}/probe`, {
    accessToken,
    invalidateOnSuccess: false,
  });

export const refreshAccountPoolEnvironment = (
  accessToken: string,
  environmentId: string,
): Promise<AccountPoolEnvironment> =>
  apiClient.post<AccountPoolEnvironment>(
    `/account_pool/environments/${encodeURIComponent(environmentId)}/refresh`,
    { accessToken },
  );

export const addAccountPoolProxyGateway = (accessToken: string): Promise<AccountPoolProxyGateway> =>
  apiClient.post<AccountPoolProxyGateway>("/account_pool/proxy-gateways", { accessToken });

export const deleteAccountPoolProxyGateway = (accessToken: string, port: number): Promise<void> =>
  apiClient.delete<void>(`/account_pool/proxy-gateways/${port}`, { accessToken });

export type AccountPoolModelTestResult = components["schemas"]["AccountPoolModelTestResult"];
export const testAccountPoolModel = (
  accessToken: string,
  cardId: string,
  request: components["schemas"]["AccountPoolModelTestRequest"],
): Promise<AccountPoolModelTestResult> =>
  apiClient.post<AccountPoolModelTestResult>(`/account_pool/environments/${encodeURIComponent(cardId)}/test`, {
    accessToken,
    body: request,
  });

export interface AccountPoolReferencePricesView {
  snapshot: unknown | null;
  fetched_at: string | null;
  last_error: string | null;
}

export const getAccountPoolReferencePrices = (
  accessToken: string,
  signal?: AbortSignal,
): Promise<AccountPoolReferencePricesView> =>
  apiClient.get<AccountPoolReferencePricesView>("/account_pool/reference-prices", { accessToken, signal });

export const refreshAccountPoolReferencePrices = (
  accessToken: string,
): Promise<AccountPoolReferencePricesView> =>
  apiClient.post<AccountPoolReferencePricesView>("/account_pool/reference-prices/refresh", { accessToken });
