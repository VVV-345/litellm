"use client";

import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useQuery } from "@tanstack/react-query";
import useAuthorized from "@/app/(dashboard)/hooks/useAuthorized";
import { canManageAccountPool } from "@/features/account-pool/utils/AccountPoolPermissions";
import { useAccountPoolQuery } from "@/features/account-pool/hooks/useAccountPoolQuery";
import { accountPoolPolicyOptions } from "@/features/account-pool/hooks/accountPoolOptions";
import { Button } from "@/components/ui/button";
import { RuntimeConfigDialog } from "./RuntimeConfigDialog";
import { RuntimePolicyDialog } from "./RuntimePolicyDialog";

export default function ModelRuntimeConfiguration({ accountId }: { accountId: string }) {
  const { t } = useTranslation();
  const { accessToken, userRole, isViewOnly } = useAuthorized();
  const allowed = canManageAccountPool(userRole, isViewOnly);
  const accounts = useAccountPoolQuery(accessToken, allowed, false);
  const policies = useQuery({
    ...accountPoolPolicyOptions(accessToken),
    enabled: allowed && Boolean(accessToken),
  });
  const [editing, setEditing] = useState<"runtime" | "policy" | null>(null);
  if (!allowed || !accessToken) return null;
  if (accounts.isPending || policies.isPending) return <p>{t("ui.Reading card configuration")}</p>;
  if (accounts.isError || policies.isError) return <p role="alert">{t("ui.Failed to read card configuration")}</p>;
  const account = accounts.data?.find((item) => item.id === accountId);
  if (!account) return <p role="alert">{t("ui.Card not found or deleted")}</p>;
  return (
    <div className="my-4 space-y-3 rounded-lg border p-4">
      <p className="font-medium">{account.name} · {t("ui.Card configuration")}</p>
      <p className="text-sm text-muted-foreground">
        {t("ui.Card shared scope hint")}
      </p>
      <div className="flex gap-2">
        <Button variant="outline" onClick={() => setEditing("runtime")}>
          {t("ui.Runtime configuration")}
        </Button>
        <Button variant="outline" onClick={() => setEditing("policy")}>
          {t("ui.Account policy")}
        </Button>
      </div>
      {editing === "runtime" && (
        <RuntimeConfigDialog
          key={account.id}
          accessToken={accessToken}
          environment={account}
          open
          onOpenChange={(open) => !open && setEditing(null)}
          onOpenPolicy={() => setEditing("policy")}
          onRefresh={() => void accounts.refetch()}
          onSaved={() => {
            setEditing(null);
            void accounts.refetch();
          }}
        />
      )}
      {editing === "policy" && (
        <RuntimePolicyDialog
          accessToken={accessToken}
          environment={account}
          environments={accounts.data ?? []}
          policies={policies.data ?? []}
          onOpenRuntimeConfig={() => setEditing("runtime")}
          onClose={() => {
            setEditing(null);
            void policies.refetch();
          }}
        />
      )}
    </div>
  );
}
