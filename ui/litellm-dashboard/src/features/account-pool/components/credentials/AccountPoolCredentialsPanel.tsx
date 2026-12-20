/** 本文件展示凭据文件的脱敏状态和所属卡片，不返回任何令牌或完整配置。 */

import { Download, FileKey2, FileUp, Plus, RefreshCw, Trash2 } from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmActionDialog } from "@/components/shared/ConfirmActionDialog";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { extractProxyErrorMessage } from "@/lib/http/client";

import { formatDateTime } from "../../utils/AccountPoolFormatters";
import type { AccountPoolEnvironment } from "../../utils/AccountPoolTypes";
import { accountPoolFamilyKind } from "../../utils/AccountPoolTypes";
import { AccountPoolSupplierLogo } from "../providers/AccountPoolSupplierLogo";
import { useAccountPoolCredentials } from "../../hooks/useAccountPoolCredentials";
import { AccountPoolRefreshIntervalSelect } from "../shared/AccountPoolRefreshIntervalSelect";
import { AccountPoolAuthFileFieldsDialog } from "./AccountPoolAuthFileFieldsDialog";

export const AccountPoolCredentialsPanel = ({
  accessToken,
  environments,
}: {
  accessToken: string | null;
  environments: readonly AccountPoolEnvironment[];
}) => {
  const { t, i18n } = useTranslation();
  const uploadInput = useRef<HTMLInputElement>(null);
  const {
    query,
    credentials,
    refreshStatus,
    refreshMutation,
    intervalMutation,
    uploadOpen,
    uploadCardId,
    setUploadCardId,
    uploadFile,
    pendingLogin,
    setUploadFile,
    replaceCredential,
    uploadTargets,
    uploadMutation,
    openUpload,
    closeUpload,
    toggleMutation,
    downloadCredential,
    deleteAuthFile,
    invalidateCredentials,
    removeCredential,
  } = useAccountPoolCredentials(accessToken, environments);
  const [search, setSearch] = useState("");
  const [stateFilter, setStateFilter] = useState("all");
  const [page, setPage] = useState(1);
  const [selection, setSelection] = useState<{ token: string | null; ids: readonly string[] }>({
    token: accessToken,
    ids: [],
  });
  const selectedIds = selection.token === accessToken ? selection.ids : [];
  const [fieldsDialog, setFieldsDialog] = useState<{
    mode: "template" | "apply";
    targets: readonly { id: string; name: string }[];
  } | null>(null);
  const [pendingRemoval, setPendingRemoval] = useState<{
    kind: "api_key" | "oauth_file";
    credential: (typeof credentials)[number];
  } | null>(null);
  const confirmPendingRemoval = () => {
    if (!pendingRemoval) return;
    const target = pendingRemoval;
    setPendingRemoval(null);
    if (target.kind === "api_key") removeCredential(target.credential);
    else void deleteAuthFile(target.credential);
  };
  const filtered = useMemo(
    () =>
      credentials.filter((credential) => {
        const matchesState =
          stateFilter === "all" || (stateFilter === "enabled" ? credential.enabled : !credential.enabled);
        const text = [
          credential.card_name,
          credential.account_email,
          credential.account_id,
          credential.file_name,
          credential.supplier,
        ]
          .join(" ")
          .toLocaleLowerCase();
        return matchesState && text.includes(search.trim().toLocaleLowerCase());
      }),
    [credentials, search, stateFilter],
  );
  const pageCount = Math.max(1, Math.ceil(filtered.length / 20));
  const currentPage = Math.min(page, pageCount);
  const visible = filtered.slice((currentPage - 1) * 20, currentPage * 20);
  const editable = (credential: (typeof credentials)[number]) =>
    credential.kind === "oauth_file" &&
    environments.some((environment) => environment.id === credential.card_id && environment.status !== "deleting");
  const selected = credentials.filter((credential) => selectedIds.includes(credential.id) && editable(credential));
  const select = (id: string, checked: boolean) =>
    setSelection({
      token: accessToken,
      ids: checked ? [...selectedIds.filter((item) => item !== id), id] : selectedIds.filter((item) => item !== id),
    });
  const visibleEditable = visible.filter(editable);

  return (
    <div className="grid gap-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold">{t("accountPool.credentials.title")}</h2>
          <p className="mt-1 text-sm text-muted-foreground">{t("accountPool.credentials.description")}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={accessToken === null}
            onClick={() => setFieldsDialog({ mode: "template", targets: [] })}
          >
            {t("accountPool.credentialFields.credentialTemplate")}</Button>
          <AccountPoolRefreshIntervalSelect
            value={refreshStatus?.interval_minutes ?? 15}
            onChange={(value) => intervalMutation.mutate(value)}
            disabled={intervalMutation.isPending || accessToken === null}
            label={t("accountPool.credentials.refreshInterval")}
            formatOption={(minutes) => t("accountPool.credentials.everyMinutes", { minutes })}
          />
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => refreshMutation.mutate()}
            disabled={refreshMutation.isPending || accessToken === null}
          >
            <RefreshCw className={refreshMutation.isPending || refreshStatus?.running ? "animate-spin" : undefined} />
            {t("accountPool.credentials.refresh")}
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void query.refetch()}
            disabled={query.isFetching}
          >
            <RefreshCw className={query.isFetching ? "animate-spin" : undefined} />
            {t("accountPool.refresh")}
          </Button>
          {environments.some((environment) => environment.channel === "cliproxyapi") && (
            <Button
              type="button"
              size="sm"
              disabled={uploadMutation.isPending || accessToken === null || query.isPending || query.isError}
              onClick={() => openUpload(null)}
            >
              <Plus />
              {t("accountPool.credentials.upload")}
            </Button>
          )}
        </div>
      </div>
      {refreshStatus && (
        <div className="grid gap-3 rounded-md border bg-muted/20 p-3 text-sm sm:grid-cols-2">
          <div>
            <p className="text-xs text-muted-foreground">{t("accountPool.credentials.lastRefresh")}</p>
            <p className="mt-1 font-medium">{formatDateTime(refreshStatus.last_completed_at, i18n.language)}</p>
          </div>
          <div>
            <p className="text-xs text-muted-foreground">{t("accountPool.credentials.nextRefresh")}</p>
            <p className="mt-1 font-medium">{formatDateTime(refreshStatus.next_refresh_at, i18n.language)}</p>
          </div>
        </div>
      )}
      <div className="flex flex-wrap items-end gap-3">
        <div className="grid min-w-0 flex-1 gap-1 sm:min-w-64">
          <Label htmlFor="credential-search">{t("accountPool.credentialTable.searchCredentialFiles")}</Label>
          <Input
            id="credential-search"
            type="search"
            placeholder={t("accountPool.credentialTable.cardAccountOrFilename")}
            value={search}
            onChange={(event) => {
              setSearch(event.target.value);
              setPage(1);
            }}
          />
        </div>
        <div className="grid gap-1">
          <Label htmlFor="credential-state">{t("accountPool.credentialTable.filterByCredentialStatus")}</Label>
          <Select
            value={stateFilter}
            items={[
              { value: "all", label: t("accountPool.status.all") },
              { value: "enabled", label: t("accountPool.quotas.enabled") },
              { value: "disabled", label: t("accountPool.status.disabled") },
            ]}
            onValueChange={(value) => {
              if (value) {
                setStateFilter(value);
                setPage(1);
              }
            }}
          >
            <SelectTrigger id="credential-state" className="min-w-28 bg-background">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="all">{t("accountPool.status.all")}</SelectItem>
              <SelectItem value="enabled">{t("accountPool.quotas.enabled")}</SelectItem>
              <SelectItem value="disabled">{t("accountPool.status.disabled")}</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <Button
          type="button"
          variant="outline"
          disabled={selected.length === 0 || accessToken === null}
          onClick={() =>
            setFieldsDialog({
              mode: "apply",
              targets: selected.map((credential) => ({ id: credential.card_id, name: credential.card_name })),
            })
          }
        >
          {t("accountPool.credentialTable.bulkEdit", { total: selected.length })}
        </Button>
      </div>
      <div className="min-w-0 overflow-hidden rounded-lg border">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b bg-muted/30 px-4 py-2 text-sm">
          <label className="flex items-center gap-2">
            <Checkbox
              aria-label={t("accountPool.credentialTable.selectAllCredentialFilesOnThis")}
              disabled={visibleEditable.length === 0 || accessToken === null}
              checked={
                visibleEditable.length > 0 && visibleEditable.every((credential) => selectedIds.includes(credential.id))
              }
              onCheckedChange={(checked) =>
                setSelection({
                  token: accessToken,
                  ids:
                    checked === true
                      ? [...new Set([...selectedIds, ...visibleEditable.map((credential) => credential.id)])]
                      : selectedIds.filter((id) => !visibleEditable.some((credential) => credential.id === id)),
                })
              }
            />
            {t("accountPool.credentialTable.selectPage")}</label>
          <span className="text-muted-foreground">
            {t("accountPool.credentialTable.selectionCount", { total: filtered.length, selected: selected.length })}</span>
        </div>
        {query.isError && (
          <p role="alert" className="p-4">
            {t("accountPool.credentials.loadFailed")}
          </p>
        )}
        {query.isPending && <p className="p-4 text-sm text-muted-foreground">{t("accountPool.credentialTable.loadingCredentialFiles")}</p>}
        {!query.isPending && !query.isError && filtered.length === 0 && (
          <p className="p-4 text-sm text-muted-foreground">{t("accountPool.credentialTable.noMatchingCredentialFiles")}</p>
        )}
        <ul className="divide-y">
          {visible.map((credential) => {
            const environment = environments.find((item) => item.id === credential.card_id);
            const family = environment ? accountPoolFamilyKind(environment) : credential.supplier;
            return (
              <li key={credential.id} className="grid min-w-0 gap-3 p-4 lg:grid-cols-[minmax(0,1fr)_auto]">
                <div className="flex min-w-0 items-start gap-3">
                  <Checkbox
                    aria-label={t("accountPool.credentialTable.select", { name: credential.card_name })}
                    className="mt-1"
                    disabled={!editable(credential) || accessToken === null}
                    checked={selectedIds.includes(credential.id)}
                    onCheckedChange={(checked) => select(credential.id, checked === true)}
                  />
                  <div className="grid min-w-0 gap-1 text-sm">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      <AccountPoolSupplierLogo supplier={family} className="size-5 shrink-0" />
                      <FileKey2 className="size-4 shrink-0 text-muted-foreground" />
                      <span className="min-w-0 break-all font-medium">{credential.card_name}</span>
                      <Badge variant={credential.enabled ? "secondary" : "outline"}>{credential.status}</Badge>
                    </div>
                    <span className="break-all">
                      {credential.account_email ||
                        credential.account_id ||
                        t("accountPool.credentials.identityUnknown")}
                    </span>
                    {credential.account_email && credential.account_id && (
                      <span className="break-all text-xs text-muted-foreground">{credential.account_id}</span>
                    )}
                    {credential.file_name && (
                      <span className="break-all text-xs text-muted-foreground">{credential.file_name}</span>
                    )}
                    <span className="text-xs text-muted-foreground">
                      {t(`accountPool.supplier.${family}`)} · {t("accountPool.credentials.models")}{" "}
                      {credential.model_count} · {credential.kind}
                    </span>
                    {credential.last_error && (
                      <p role="alert" className="break-words text-xs text-destructive">
                        {credential.last_error}
                      </p>
                    )}
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-2 self-start">
                  {credential.kind === "api_key" && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => setPendingRemoval({ kind: "api_key", credential })}
                    >
                      <Trash2 />
                      {t("accountPool.credentials.remove")}
                    </Button>
                  )}
                  {credential.kind === "oauth_file" && environment && (
                    <>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={uploadMutation.isPending || accessToken === null || environment.status === "deleting"}
                        onClick={() => openUpload(credential)}
                      >
                        <FileUp />
                        {t("accountPool.credentials.replace")}
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={toggleMutation.isPending || accessToken === null || environment.status === "deleting"}
                        onClick={() => toggleMutation.mutate({ environment, enabled: !credential.enabled })}
                      >
                        {credential.enabled
                          ? t("accountPool.credentials.disable")
                          : t("accountPool.credentials.enable")}
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={accessToken === null}
                        onClick={() => void downloadCredential(credential)}
                      >
                        <Download />
                        {t("accountPool.credentials.download")}
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={!editable(credential) || accessToken === null}
                        onClick={() =>
                          setFieldsDialog({
                            mode: "apply",
                            targets: [{ id: credential.card_id, name: credential.card_name }],
                          })
                        }
                      >
                        {t("accountPool.credentials.editFields")}
                      </Button>
                      <Button
                        type="button"
                        variant="destructive"
                        size="sm"
                        disabled={accessToken === null || environment.status === "deleting"}
                        onClick={() => setPendingRemoval({ kind: "oauth_file", credential })}
                      >
                        <Trash2 />
                        {t("accountPool.credentials.remove")}
                      </Button>
                    </>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
        <div className="flex items-center justify-between gap-3 border-t px-4 py-2 text-sm">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={currentPage <= 1}
            onClick={() => setPage(currentPage - 1)}
          >
            {t("accountPool.credentialTable.previousPage")}</Button>
          <span>
            {t("accountPool.credentialTable.pageNumber", { page: currentPage, pages: pageCount })}</span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={currentPage >= pageCount}
            onClick={() => setPage(currentPage + 1)}
          >
            {t("accountPool.credentialTable.nextPage")}</Button>
        </div>
      </div>
      <Dialog
        open={uploadOpen}
        onOpenChange={(open) => {
          if (!open) closeUpload();
        }}
      >
        <DialogContent
          className="max-h-[calc(100dvh-2rem)] min-w-0 overflow-y-auto sm:max-w-lg"
          showCloseButton={!uploadMutation.isPending}
        >
          <DialogHeader className="min-w-0">
            <DialogTitle>
              {t(replaceCredential ? "accountPool.credentials.replace" : "accountPool.credentials.upload")}
            </DialogTitle>
            <DialogDescription className="break-words">
              {t(
                replaceCredential
                  ? "accountPool.credentials.replaceDescription"
                  : "accountPool.credentials.uploadDescription",
              )}
            </DialogDescription>
          </DialogHeader>
          <div className="grid min-w-0 gap-3">
            <div className="grid min-w-0 gap-1">
              <Label htmlFor="account-pool-auth-target">{t("accountPool.credentials.targetCard")}</Label>
              {replaceCredential ? (
                <p className="min-w-0 break-all rounded-md border bg-muted/20 px-3 py-2 text-sm">
                  {replaceCredential.card_name}
                </p>
              ) : (
                <>
                  <Select
                    value={uploadCardId}
                    disabled={replaceCredential !== null || uploadMutation.isPending}
                    items={[
                      { value: "", label: t("accountPool.credentials.selectTarget") },
                      ...environments
                        .filter((environment) => environment.channel === "cliproxyapi")
                        .map((environment) => ({
                          value: environment.id,
                          label: `${environment.name} · ${t(`accountPool.supplier.${accountPoolFamilyKind(environment)}`)}${
                            credentials.some((credential) => credential.card_id === environment.id)
                              ? ` · ${t("accountPool.credentials.bound")}`
                              : ""
                          }`,
                        })),
                    ]}
                    onValueChange={(value) => setUploadCardId(value ?? "")}
                  >
                    <SelectTrigger id="account-pool-auth-target" className="w-full min-w-0 bg-background">
                      <SelectValue placeholder={t("accountPool.credentials.selectTarget")} />
                    </SelectTrigger>
                    <SelectContent>
                      {environments
                        .filter((environment) => environment.channel === "cliproxyapi")
                        .map((environment) => (
                          <SelectItem
                            key={environment.id}
                            value={environment.id}
                            disabled={
                              replaceCredential === null && !uploadTargets.some((target) => target.id === environment.id)
                            }
                          >
                            {environment.name} · {t(`accountPool.supplier.${accountPoolFamilyKind(environment)}`)}
                            {credentials.some((credential) => credential.card_id === environment.id)
                              ? ` · ${t("accountPool.credentials.bound")}`
                              : ""}
                          </SelectItem>
                        ))}
                    </SelectContent>
                  </Select>
                </>
              )}
              {replaceCredential === null && (
                <p className="text-xs text-muted-foreground">{t("accountPool.credentials.alreadyBound")}</p>
              )}
            </div>
            {replaceCredential && (
              <p className="break-all text-sm text-muted-foreground">
                {t("accountPool.credentials.currentFile", {
                  name: replaceCredential.file_name || t("accountPool.credentials.identityUnknown"),
                })}
              </p>
            )}
            <div className="grid gap-1">
              <Label htmlFor="account-pool-auth-file">{t("accountPool.credentials.file")}</Label>
              <Input
                ref={uploadInput}
                id="account-pool-auth-file"
                type="file"
                className="sr-only"
                accept=".json,.txt,application/json,text/plain"
                disabled={uploadMutation.isPending}
                onChange={(event) => {
                  setUploadFile(event.target.files?.[0] ?? null);
                  uploadMutation.reset();
                }}
              />
              <Button
                type="button"
                variant="outline"
                className="justify-self-start"
                disabled={uploadMutation.isPending}
                onClick={() => uploadInput.current?.click()}
              >
                <FileUp />
                {t("accountPool.credentials.chooseFile")}
              </Button>
              {uploadFile && <p className="min-w-0 break-all text-sm">{uploadFile.name}</p>}
              <p className="text-xs text-muted-foreground">
                {t("accountPool.credentialTable.detectsCpaOpenaiOauthSub2ApiJson")}</p>
            </div>
            {uploadMutation.isError && (
              <p role="alert" className="text-sm text-destructive">
                {extractProxyErrorMessage(uploadMutation.error)}
              </p>
            )}
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={closeUpload} disabled={uploadMutation.isPending}>
              {t("accountPool.cancel")}
            </Button>
            <Button
              type="button"
              onClick={() => uploadMutation.mutate()}
              disabled={
                uploadMutation.isPending ||
                uploadFile === null ||
                !uploadCardId ||
                (replaceCredential === null && !uploadTargets.some((environment) => environment.id === uploadCardId))
              }
            >
              {uploadMutation.isPending
                ? t("accountPool.credentials.uploading")
                : t(replaceCredential ? "accountPool.credentials.confirmReplace" : "accountPool.credentials.upload")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {pendingLogin && (
        <p role="status" className="text-sm">
          {t("accountPool.credentialTable.loginDetailsSavedAuthenticationIsNot")}</p>
      )}
      {fieldsDialog && accessToken && (
        <AccountPoolAuthFileFieldsDialog
          key={`${accessToken}-${fieldsDialog.mode}-${fieldsDialog.targets.map((target) => target.id).join(",")}`}
          accessToken={accessToken}
          mode={fieldsDialog.mode}
          targets={fieldsDialog.targets}
          onClose={() => setFieldsDialog(null)}
          onSaved={(ids) => {
            invalidateCredentials();
            setSelection({
              token: accessToken,
              ids: selectedIds.filter(
                (id) => !credentials.some((credential) => credential.id === id && ids.includes(credential.card_id)),
              ),
            });
          }}
        />
      )}
      <ConfirmActionDialog
        open={pendingRemoval !== null}
        onOpenChange={(open) => !open && setPendingRemoval(null)}
        description={t("accountPool.credentials.removeConfirm")}
        onConfirm={confirmPendingRemoval}
      />
    </div>
  );
};
