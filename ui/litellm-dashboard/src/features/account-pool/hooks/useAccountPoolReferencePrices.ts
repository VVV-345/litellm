/** 读取后端每日定时缓存的 BaseLLM 参考价，并在拉取失败或未就绪时自动回退到本地静态快照。 */

import { useCallback, useMemo } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import {
  getAccountPoolReferencePrices,
  refreshAccountPoolReferencePrices,
} from "@/features/account-pool/api/AccountPoolApi";
import { accountPoolQueryKeys } from "./accountPoolQueryKeys";
import {
  basellmPrices,
  basellmPriceRows,
} from "@/app/(dashboard)/models-and-endpoints/utils/basellmPrices";
import type { PriceRow } from "@/app/(dashboard)/models-and-endpoints/utils/modelPriceCatalog";

const REFERENCE_PRICES_STALE_MS = 60 * 60 * 1000;

export const useAccountPoolReferencePrices = (accessToken: string | null, enabled: boolean) => {
  const queryClient = useQueryClient();
  const queryKey = accountPoolQueryKeys.referencePrices(accessToken);
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => getAccountPoolReferencePrices(accessToken ?? "", signal),
    enabled: enabled && accessToken !== null,
    staleTime: REFERENCE_PRICES_STALE_MS,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });

  const snapshot = query.data?.snapshot;
  const basellmRows: readonly PriceRow[] = useMemo(() => {
    const live = snapshot ? basellmPriceRows(snapshot) : [];
    return live.length > 0 ? live : basellmPrices;
  }, [snapshot]);

  const refresh = useCallback(async () => {
    if (!accessToken) return;
    const updated = await refreshAccountPoolReferencePrices(accessToken);
    queryClient.setQueryData(queryKey, updated);
  }, [accessToken, queryClient, queryKey]);

  return {
    basellmRows,
    fetchedAt: query.data?.fetched_at ?? null,
    isRefreshing: query.isFetching,
    refresh,
  };
};
