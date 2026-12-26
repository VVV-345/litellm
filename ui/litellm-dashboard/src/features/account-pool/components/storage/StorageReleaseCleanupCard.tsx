/** 本文件将 release-worker 版本备份、本机业务镜像与悬空镜像安全清理整合至存储空间页面。 */
"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, Archive, Box, Loader2, ScanSearch, Trash2 } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { toast } from "@/lib/toast";
import { pageHref } from "@/utils/migratedPages";
import {
  executeRelease,
  prepareRelease,
  scanReleaseImages,
  type ReleaseAction,
  type ReleaseConfirmation,
  type ReleaseVersion,
  type ReleaseView,
} from "../../api/AccountPoolReleasesApi";
import { accountPoolQueryKeys } from "../../hooks/accountPoolQueryKeys";
import { formatDateTime } from "../../utils/AccountPoolFormatters";
import { formatStorageBytes } from "../dashboard/AccountPoolStorageCard";
import { AccountPoolReleaseConfirmation } from "../releases/AccountPoolReleaseConfirmation";

export const releaseBackupBytes = (version: ReleaseVersion): number => {
  if (!version.backup) return 0;
  const dbBytes = (version.backup.database_snapshot?.files ?? []).reduce((sum, file) => sum + file.size, 0);
  return version.backup.archive_bytes + dbBytes;
};

const releasePairBytes = (images: readonly { size: number }[]): number =>
  images.reduce((sum, image) => sum + Math.max(0, image.size), 0);

const toggleId = (values: string[], id: string, checked: boolean): string[] => {
  if (!checked) return values.filter((item) => item !== id);
  return values.includes(id) ? values : [...values, id];
};

export interface StorageReleaseCleanupCardProps {
  accessToken: string;
  locale: string;
  releasesView: ReleaseView | undefined;
  releasesLoading: boolean;
  releasesError: unknown;
  onReleasesChanged: () => Promise<void>;
  onFeedback: (feedback: { kind: "success" | "error"; message: string }) => void;
}

export const StorageReleaseCleanupCard = ({
  accessToken,
  locale,
  releasesView,
  releasesLoading,
  releasesError,
  onReleasesChanged,
  onFeedback,
}: StorageReleaseCleanupCardProps) => {
  const { t } = useTranslation();
  const [selectedBackups, setSelectedBackups] = useState<string[]>([]);
  const [selectedImages, setSelectedImages] = useState<string[]>([]);
  const [confirmation, setConfirmation] = useState<{
    data: ReleaseConfirmation;
    title: string;
    description: string;
  } | null>(null);
  const [preparing, setPreparing] = useState(false);
  const [executing, setExecuting] = useState(false);
  const trackedJobId = useRef<string | null>(null);

  const imageQuery = useQuery({
    queryKey: accountPoolQueryKeys.releaseImages(accessToken),
    queryFn: () => scanReleaseImages(accessToken),
    enabled: false,
    retry: false,
    staleTime: Infinity,
  });

  const job = releasesView?.job ?? null;
  const jobRunning = job !== null && (job.status === "queued" || job.status === "running");
  const busy = preparing || executing || jobRunning;

  useEffect(() => {
    if (!jobRunning) return;
    trackedJobId.current = job.id;
    const timer = setInterval(() => {
      void onReleasesChanged();
    }, 2000);
    return () => clearInterval(timer);
  }, [job?.id, jobRunning, onReleasesChanged]);

  useEffect(() => {
    if (!job || jobRunning || trackedJobId.current !== job.id) return;
    trackedJobId.current = null;
    const isSuccess = job.status === "succeeded";
    const message = job.message || (isSuccess ? t("storageSettings.releaseJobDone") : t("storageSettings.releaseJobFailed"));
    onFeedback({ kind: isSuccess ? "success" : "error", message });
    if (isSuccess) {
      toast.success(message);
    } else {
      toast.error(message);
    }
    setSelectedBackups([]);
    setSelectedImages([]);
    if (imageQuery.data) {
      void imageQuery.refetch();
    }
    void onReleasesChanged();
  }, [imageQuery, job, jobRunning, onFeedback, onReleasesChanged, t]);

  const backedVersions = (releasesView?.versions ?? []).filter((item) => item.backup !== null && item.backup !== undefined);
  const totalBackupBytes = backedVersions.reduce((sum, item) => sum + releaseBackupBytes(item), 0);
  const localImages = imageQuery.data?.versions ?? [];
  const imagesStale = imageQuery.data !== undefined && releasesView !== undefined && imageQuery.data.revision !== releasesView.revision;
  const danglingCount = imageQuery.data?.dangling_image_count ?? 0;
  const danglingBytes = imageQuery.data?.dangling_image_bytes ?? 0;
  const supportsUnbackedDelete = imageQuery.data?.supports_unbacked_delete === true;
  const supportsDanglingPrune = imageQuery.data?.supports_dangling_prune === true;

  const chosenBackups = backedVersions.filter((item) => selectedBackups.includes(item.pair.id) && !item.current);
  const chosenImages = localImages.filter(
    (item) =>
      selectedImages.includes(item.pair.id) &&
      !item.current &&
      item.image_users.length === 0 &&
      !item.protected_reason &&
      (item.backed_up || supportsUnbackedDelete),
  );
  const separator = t("accountPool.credentialFields.listSeparator");

  const startPrepare = async (action: Omit<ReleaseAction, "revision">, title: string, description: string) => {
    if (!releasesView || busy) return;
    setPreparing(true);
    try {
      const prepared = await prepareRelease(accessToken, { ...action, revision: releasesView.revision });
      setConfirmation({ data: prepared, title, description });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      onFeedback({ kind: "error", message: t("storageSettings.actionFailed", { message }) });
      toast.error(message);
    } finally {
      setPreparing(false);
    }
  };

  const confirmExecute = async (acknowledgement = "") => {
    if (!confirmation || executing) return;
    setExecuting(true);
    try {
      const started = await executeRelease(accessToken, confirmation.data.token, acknowledgement);
      trackedJobId.current = started.id;
      setConfirmation(null);
      await onReleasesChanged();
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      onFeedback({ kind: "error", message: t("storageSettings.actionFailed", { message }) });
      toast.error(message);
    } finally {
      setExecuting(false);
    }
  };

  const handleDeleteSelectedImages = () => {
    const versions = chosenImages.map((item) => item.pair.commit.slice(0, 10)).join(separator);
    const unbackedCount = chosenImages.filter((item) => !item.backed_up).length;
    void startPrepare(
      {
        action: "delete_images",
        version_ids: chosenImages.map((item) => item.pair.id),
        ...(unbackedCount > 0 ? { allow_unbacked: true } : {}),
      },
      t("storageSettings.confirmDeleteImagesTitle"),
      unbackedCount > 0
        ? t("storageSettings.confirmDeleteImagesUnbackedDesc", { versions, count: unbackedCount })
        : t("storageSettings.confirmDeleteImagesDesc", { versions }),
    );
  };

  return (
    <Card data-testid="storage-release-cleanup-card">
      <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-2">
        <div className="space-y-1">
          <CardTitle className="flex items-center gap-2 text-lg">
            <Archive className="size-4 text-blue-600 dark:text-blue-400" aria-hidden="true" />
            {t("storageSettings.releaseCleanupTitle")}
          </CardTitle>
          <CardDescription>{t("storageSettings.releaseCleanupDesc")}</CardDescription>
        </div>
        <Link
          href={`${pageHref("account-pool")}?tab=releases`}
          className="text-xs font-medium text-blue-600 underline underline-offset-2 hover:text-blue-700 dark:text-blue-400"
        >
          {t("storageSettings.openReleases")}
        </Link>
      </CardHeader>
      <CardContent className="space-y-5">
        {releasesLoading && !releasesView && (
          <p className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="size-4 animate-spin" aria-hidden="true" />
            {t("storageSettings.releaseLoading")}
          </p>
        )}

        {Boolean(releasesError) && !releasesView && (
          <Alert>
            <AlertTriangle className="size-4" aria-hidden="true" />
            <AlertDescription>{t("storageSettings.releasesUnavailable")}</AlertDescription>
          </Alert>
        )}

        {releasesView && (
          <>
            {jobRunning && job && (
              <Alert role="status">
                <Loader2 className="size-4 animate-spin" aria-hidden="true" />
                <AlertDescription>{t("storageSettings.releaseJobRunning", { phase: job.phase })}</AlertDescription>
              </Alert>
            )}

            <section className="space-y-3 rounded-lg border p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="text-sm font-semibold text-foreground">{t("storageSettings.backupsSectionTitle")}</h3>
                    <Badge variant="secondary" className="font-mono tabular-nums">
                      {formatStorageBytes(totalBackupBytes)} · {t("storageSettings.versionCount", { count: backedVersions.length })}
                    </Badge>
                  </div>
                  <p className="break-all text-xs text-muted-foreground">
                    {t("storageSettings.backupsLocation", {
                      location: releasesView.location,
                      free: formatStorageBytes(releasesView.free_bytes),
                    })}
                  </p>
                </div>
                <Button
                  type="button"
                  variant="destructive"
                  size="sm"
                  disabled={busy || chosenBackups.length === 0}
                  onClick={() => {
                    const versions = chosenBackups.map((item) => item.pair.commit.slice(0, 10)).join(separator);
                    void startPrepare(
                      { action: "delete_backups", version_ids: chosenBackups.map((item) => item.pair.id) },
                      t("storageSettings.confirmDeleteBackupsTitle"),
                      t("storageSettings.confirmDeleteBackupsDesc", { versions }),
                    );
                  }}
                >
                  <Trash2 className="size-3.5" aria-hidden="true" />
                  {t("storageSettings.deleteSelectedBackups", { count: chosenBackups.length })}
                </Button>
              </div>
              {backedVersions.length === 0 ? (
                <p className="text-xs text-muted-foreground">{t("storageSettings.noBackups")}</p>
              ) : (
                <div className="max-h-64 divide-y overflow-auto rounded-md border">
                  {backedVersions.map((item) => {
                    const dbBytes = (item.backup?.database_snapshot?.files ?? []).reduce((sum, file) => sum + file.size, 0);
                    return (
                      <div key={item.pair.id} className="flex flex-wrap items-center justify-between gap-3 px-3 py-2 text-xs">
                        <div className="flex min-w-0 flex-1 items-center gap-2.5">
                          <Checkbox
                            aria-label={t("storageSettings.selectBackupVersion", { version: item.pair.commit.slice(0, 10) })}
                            checked={selectedBackups.includes(item.pair.id)}
                            disabled={busy || item.current}
                            onCheckedChange={(checked) => setSelectedBackups((prev) => toggleId(prev, item.pair.id, checked === true))}
                          />
                          <div className="min-w-0 space-y-0.5">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <code className="font-mono text-foreground">{item.pair.commit.slice(0, 10)}</code>
                              {item.current && <Badge variant="default">{t("storageSettings.currentRunning")}</Badge>}
                              {!item.available && <Badge variant="destructive">{t("storageSettings.backupDamaged")}</Badge>}
                              {item.note && <span className="truncate text-muted-foreground">{item.note}</span>}
                            </div>
                            {item.backup && (
                              <p className="text-muted-foreground">
                                {formatDateTime(new Date(item.backup.created_at * 1000).toISOString(), locale)}
                                {dbBytes > 0 ? ` · ${t("storageSettings.dbSnapshotSize", { size: formatStorageBytes(dbBytes) })}` : ""}
                              </p>
                            )}
                          </div>
                        </div>
                        <span className="font-mono tabular-nums text-foreground">
                          {formatStorageBytes(releaseBackupBytes(item))}
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>

            <section className="space-y-3 rounded-lg border p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="space-y-0.5">
                  <h3 className="flex items-center gap-2 text-sm font-semibold text-foreground">
                    <Box className="size-4 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
                    {t("storageSettings.localImagesSectionTitle")}
                  </h3>
                  <p className="text-xs text-muted-foreground">{t("storageSettings.localImagesSectionDesc")}</p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={busy || imageQuery.isFetching}
                    onClick={() => {
                      setSelectedImages([]);
                      void imageQuery.refetch();
                    }}
                  >
                    <ScanSearch className="size-3.5" aria-hidden="true" />
                    {t("storageSettings.scanLocalImages")}
                  </Button>
                  <Button
                    type="button"
                    variant="destructive"
                    size="sm"
                    disabled={busy || imageQuery.isFetching || imagesStale || chosenImages.length === 0}
                    onClick={handleDeleteSelectedImages}
                  >
                    <Trash2 className="size-3.5" aria-hidden="true" />
                    {t("storageSettings.deleteSelectedImages", { count: chosenImages.length })}
                  </Button>
                </div>
              </div>

              {imageQuery.isError && (
                <p role="alert" className="text-xs text-destructive">
                  {imageQuery.error instanceof Error ? imageQuery.error.message : String(imageQuery.error)}
                </p>
              )}

              {imageQuery.data && (
                <div className="space-y-3">
                  {imagesStale && <p role="status" className="text-xs text-amber-700 dark:text-amber-400">{t("storageSettings.imagesStale")}</p>}
                  {(!supportsUnbackedDelete || !supportsDanglingPrune) && (
                    <Alert role="status">
                      <AlertTriangle className="size-4" aria-hidden="true" />
                      <AlertDescription>{t("storageSettings.workerUpgradeRequired")}</AlertDescription>
                    </Alert>
                  )}

                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-muted/30 px-3 py-2 text-xs">
                    <div className="space-y-0.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium text-foreground">{t("storageSettings.danglingTitle")}</span>
                        <Badge variant="secondary" className="font-mono tabular-nums">
                          {t("storageSettings.danglingSummary", { count: danglingCount, size: formatStorageBytes(danglingBytes) })}
                        </Badge>
                      </div>
                      <p className="text-muted-foreground">{t("storageSettings.danglingDesc")}</p>
                    </div>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={busy || imageQuery.isFetching || imagesStale || !supportsDanglingPrune || danglingCount === 0}
                      onClick={() =>
                        void startPrepare(
                          { action: "prune_dangling_images" },
                          t("storageSettings.confirmPruneDanglingTitle"),
                          t("storageSettings.confirmPruneDanglingDesc", { count: danglingCount, size: formatStorageBytes(danglingBytes) }),
                        )
                      }
                    >
                      <Trash2 className="size-3.5" aria-hidden="true" />
                      {t("storageSettings.pruneDangling")}
                    </Button>
                  </div>

                  {localImages.length === 0 ? (
                    <p className="text-xs text-muted-foreground">{t("storageSettings.noLocalImages")}</p>
                  ) : (
                    <div className="max-h-64 divide-y overflow-auto rounded-md border">
                      {localImages.map((item) => {
                        const locked =
                          item.current ||
                          item.image_users.length > 0 ||
                          Boolean(item.protected_reason) ||
                          (!item.backed_up && !supportsUnbackedDelete);
                        return (
                          <div key={item.pair.id} className="flex flex-wrap items-center justify-between gap-3 px-3 py-2 text-xs">
                            <div className="flex min-w-0 flex-1 items-center gap-2.5">
                              <Checkbox
                                aria-label={t("storageSettings.selectImageVersion", { version: item.pair.commit.slice(0, 10) })}
                                checked={selectedImages.includes(item.pair.id)}
                                disabled={busy || imagesStale || locked}
                                onCheckedChange={(checked) => setSelectedImages((prev) => toggleId(prev, item.pair.id, checked === true))}
                              />
                              <div className="min-w-0 space-y-0.5">
                                <div className="flex flex-wrap items-center gap-1.5">
                                  <code className="font-mono text-foreground">{item.pair.commit.slice(0, 10)}</code>
                                  {item.current && <Badge variant="default">{t("storageSettings.currentRunning")}</Badge>}
                                  <Badge variant={item.backed_up ? "secondary" : "outline"}>
                                    {t(item.backed_up ? "storageSettings.imageBackedUp" : "storageSettings.imageUnbacked")}
                                  </Badge>
                                </div>
                                {item.image_users.length > 0 && (
                                  <p className="text-muted-foreground">
                                    {t("storageSettings.imageReferencedBy", { users: item.image_users.join(separator) })}
                                  </p>
                                )}
                                {item.protected_reason && (
                                  <p className="text-muted-foreground">
                                    {t("storageSettings.imageProtectedReason", { reason: item.protected_reason })}
                                  </p>
                                )}
                              </div>
                            </div>
                            <span className="font-mono tabular-nums text-foreground">
                              {formatStorageBytes(releasePairBytes(item.pair.images))}
                            </span>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}
            </section>
          </>
        )}
      </CardContent>

      {confirmation && (
        <AccountPoolReleaseConfirmation
          confirmation={confirmation.data}
          title={confirmation.title}
          description={confirmation.description}
          busy={executing}
          stale={releasesView !== undefined && confirmation.data.action.revision !== releasesView.revision}
          onConfirm={(ack) => void confirmExecute(ack)}
          onClose={() => setConfirmation(null)}
        />
      )}
    </Card>
  );
};
