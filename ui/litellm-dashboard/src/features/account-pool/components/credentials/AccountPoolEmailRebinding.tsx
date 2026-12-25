/** 独立换绑入口：只在明确确认后修改账号，任务失败保留原卡和目标邮箱占用。 */
"use client";

import type { TFunction } from "i18next";
import { AlertCircle, CheckCircle2, Circle, Loader2, XCircle } from "lucide-react";
import { useTranslation } from "react-i18next";
import dynamic from "next/dynamic";
import { useId, useRef, useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { extractProxyErrorMessage } from "@/lib/http/client";
import {
  actOnEmailBinding,
  confirmEmailBinding,
  exportEmailBindingStatus,
  getEmailBindings,
  openEmailBindingScreen,
  proposeEmailBinding,
  provideEmailBindingCode,
  uploadEmailPool,
  type BindingView,
} from "../../api/AccountPoolEmailRebindingApi";
import { createAccountPoolJobId, getAccountPoolOAuthBrowserUrl } from "../../api/AccountPoolManagementApi";
import { getAutomation, type AutomationView } from "../../api/AccountPoolAutomationApi";
import { accountPoolQueryKeys } from "../../hooks/accountPoolQueryKeys";
import type { AccountPoolEnvironment } from "../../utils/AccountPoolTypes";

const REBINDING_SUPPLIER_OPTIONS = [
  { value: "openai_codex", labelKey: "accountPool.supplier.openai_codex", enabled: true },
  { value: "anthropic_claude", labelKey: "accountPool.supplier.anthropic_claude", enabled: false },
  { value: "google_antigravity", labelKey: "accountPool.supplier.google_antigravity", enabled: false },
] as const;

const REBINDING_STEPS = [
  { step: 1, key: "confirm" },
  { step: 2, key: "drain" },
  { step: 3, key: "start" },
  { step: 4, key: "change" },
  { step: 5, key: "code" },
  { step: 6, key: "reauthorize" },
  { step: 7, key: "complete" },
] as const;

type PreconditionState = "met" | "missing" | "loading" | "unknown";
type StepVisualState = "completed" | "active" | "pending" | "terminated";

interface PreconditionItem {
  id: string;
  state: PreconditionState;
  labelKey: string;
  missingKey: string;
}

function buildPreconditions(
  environment: AccountPoolEnvironment,
  automationData: AutomationView | undefined,
  automationLoading: boolean,
  automationError: boolean,
): readonly PreconditionItem[] {
  const oauthBound = Boolean(environment.auth_file_bound);
  const hasActiveOAuthJob = Boolean(
    automationData?.jobs.some(
      (item) =>
        item.environment_id === environment.id &&
        (item.cleanup_pending ||
          !["completed", "cancelled", "failed", "expired", "verification_failed"].includes(item.stage)),
    ),
  );
  const cardReady =
    environment.status === "ready" &&
    Boolean(environment.enabled) &&
    !environment.manual_cooldown &&
    !environment.configuration_pending &&
    !environment.oauth_verification_pending &&
    !environment.operation_id &&
    !hasActiveOAuthJob;
  const proxyConfigured = Boolean(environment.proxy_profile_id);
  const resolveAutomationState = (check: (data: AutomationView) => boolean): PreconditionState => {
    if (automationError) return "unknown";
    if (!automationData) return automationLoading ? "loading" : "unknown";
    return check(automationData) ? "met" : "missing";
  };
  return [
    {
      id: "oauth",
      state: oauthBound ? "met" : "missing",
      labelKey: "accountPool.mailboxChange.checkOauthBound",
      missingKey: "accountPool.mailboxChange.checkOauthBoundMissing",
    },
    {
      id: "ready",
      state: cardReady ? "met" : "missing",
      labelKey: "accountPool.mailboxChange.checkCardReady",
      missingKey: "accountPool.mailboxChange.checkCardReadyMissing",
    },
    {
      id: "proxy",
      state: proxyConfigured ? "met" : "missing",
      labelKey: "accountPool.mailboxChange.checkProxyConfigured",
      missingKey: "accountPool.mailboxChange.checkProxyConfiguredMissing",
    },
    {
      id: "profile",
      state: resolveAutomationState((data) =>
        data.profiles.some(
          (profile) => profile.bound_environment_id === environment.id && profile.enabled && profile.login_saved,
        ),
      ),
      labelKey: "accountPool.mailboxChange.checkProfileSaved",
      missingKey: "accountPool.mailboxChange.checkProfileSavedMissing",
    },
    {
      id: "browser",
      state: resolveAutomationState((data) => Boolean(data.settings.enabled && data.image_checked)),
      labelKey: "accountPool.mailboxChange.checkBrowserReady",
      missingKey: "accountPool.mailboxChange.checkBrowserReadyMissing",
    },
  ];
}

function inferFailureStep(job: BindingView): number {
  if (job.email_changed || job.oauth_job_id || job.stage === "verification_failed") return 6;
  if (job.irreversible_started) return 5;
  if (job.message.includes("步骤 2") || job.message.includes("排空")) return 2;
  if (job.message.includes("步骤 4") || job.message.includes("修改邮箱") || job.message.includes("账号设置")) return 4;
  if (job.message.includes("步骤 3") || job.message.includes("启动") || job.message.includes("登录")) return 3;
  if (job.stage === "cancelled" && !job.confirmed_at) return 1;
  return 3;
}

function preconditionBadgeText(t: TFunction, automationError: boolean, missingCount: number): string {
  if (automationError) return t("accountPool.mailboxChange.automationCheckUnavailable");
  if (missingCount === 0) return t("accountPool.mailboxChange.preconditionsAllMet");
  return t("accountPool.mailboxChange.preconditionsMissingCount", { count: missingCount });
}

function stepBadgeVariant(terminated: boolean, completed: boolean): "destructive" | "secondary" | "outline" {
  if (terminated) return "destructive";
  if (completed) return "secondary";
  return "outline";
}

function stepToneClass(state: StepVisualState): string {
  if (state === "completed") {
    return "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400";
  }
  if (state === "active") return "border-primary/60 bg-primary/10 text-primary";
  if (state === "terminated") return "border-destructive/60 bg-destructive/10 text-destructive";
  return "border-border bg-muted/30 text-muted-foreground";
}

function resolveStepperState(job: BindingView) {
  const stageToStep: Partial<Record<BindingView["stage"], number>> = {
    awaiting_confirmation: 1,
    draining: 2,
    starting: 3,
    changing: 4,
    manual: job.irreversible_started ? 5 : 4,
    waiting_code: 5,
    email_changed: 6,
    reauthorizing: 6,
    verification_failed: 6,
    completed: 7,
  };
  const terminated = ["failed", "cancelled", "uncertain", "verification_failed"].includes(job.stage);
  const currentStep = stageToStep[job.stage] ?? inferFailureStep(job);
  const stepState = (step: number): StepVisualState => {
    if (job.stage === "completed") return "completed";
    if (step < currentStep) return "completed";
    if (step === currentStep) return terminated ? "terminated" : "active";
    return "pending";
  };
  return { currentStep, terminated, stepState };
}

function mailboxLabel(t: TFunction, status: string) {
  if (status === "bound") return t("accountPool.automation.bound");
  if (status === "reserved") return t("accountPool.mailboxChange.inProgressUnavailableForReassignment");
  return t("accountPool.mailboxChange.unused");
}
function retryLabel(t: TFunction, changed: boolean, stage: string) {
  if (changed) return t("accountPool.mailboxChange.retryAuthorizationAndVerificationOnly");
  return stage === "waiting_code" ? t("accountPool.mailboxChange.retryReceivingEmail") : t("accountPool.mailboxChange.retryBrowserSetup");
}

const Scripts = dynamic(() =>
  import("../onboarding/AccountPoolLoginScriptSettings").then((m) => m.AccountPoolLoginScriptSettings),
);
const Authorization = dynamic(() =>
  import("../onboarding/AccountPoolAutomationPanel").then((m) => m.AccountPoolAutomationPanel),
);

export function AccountPoolEmailRebinding({
  accessToken,
  environment,
}: {
  accessToken: string | null;
  environment: AccountPoolEnvironment;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={!accessToken}
        onClick={() => setOpen(true)}
        aria-label={t("accountPool.mailboxChange.changeEmailFor", { name: environment.name })}
      >
        {t("accountPool.mailboxChange.changeEmail")}</Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle>{t("accountPool.mailboxChange.changeEmailDetail")} {environment.name}</DialogTitle>
            <DialogDescription>
              {t("accountPool.mailboxChange.completeOauthBeforePreparingAnEmail")}</DialogDescription>
          </DialogHeader>
          {open && accessToken && <BindingPanel accessToken={accessToken} environment={environment} />}
        </DialogContent>
      </Dialog>
    </>
  );
}

export function BindingPanel({
  accessToken,
  environment,
}: {
  accessToken: string;
  environment: AccountPoolEnvironment;
}) {
  const { t } = useTranslation();
  const id = useId();
  const file = useRef<HTMLInputElement>(null);
  const client = useQueryClient();
  const key = accountPoolQueryKeys.emailRebinding(accessToken);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [supplier, setSupplier] = useState("openai_codex");
  const [target, setTarget] = useState("");
  const [scripts, setScripts] = useState(false);
  const [screen, setScreen] = useState<string | null>(null);
  const query = useQuery({
    queryKey: key,
    queryFn: () => getEmailBindings(accessToken),
    retry: false,
    refetchInterval: (q) =>
      q.state.data?.jobs.some((j) => !["completed", "cancelled", "failed", "uncertain"].includes(j.stage))
        ? 2000
        : false,
  });
  const automationQuery = useQuery({
    queryKey: accountPoolQueryKeys.automation(accessToken),
    queryFn: () => getAutomation(accessToken),
    retry: false,
  });
  const jobs = query.data?.jobs.filter((j) => j.environment_id === environment.id) ?? [];
  const job = jobs.at(-1);
  const jobMailbox = job ? query.data?.mailboxes.find((m) => m.id === job.mailbox_id) : undefined;
  const isAutoAborted = Boolean(
    job &&
      job.stage === "failed" &&
      !job.irreversible_started &&
      !job.email_changed &&
      !(jobMailbox && jobMailbox.job_id === job.id && jobMailbox.status === "reserved"),
  );
  const pending = Boolean(job && !["completed", "cancelled"].includes(job.stage) && !isAutoAborted);
  const available = query.data?.mailboxes.filter((m) => m.status === "available") ?? [];
  const preconditions = buildPreconditions(
    environment,
    automationQuery.data,
    automationQuery.isLoading,
    automationQuery.isError,
  );
  const missingCount = preconditions.filter((item) => item.state === "missing").length;
  const handleSupplierChange = (value: string | null) => {
    if (value) setSupplier(value);
  };
  const handleTargetChange = (value: string | null) => {
    setTarget(value ?? "");
  };
  const supplierItems = REBINDING_SUPPLIER_OPTIONS.map((option) => ({
    value: option.value,
    label: option.enabled
      ? t(option.labelKey)
      : `${t(option.labelKey)} (${t("accountPool.mailboxChange.supplierComingSoon")})`,
  }));
  const run = async (action: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await action();
      await client.invalidateQueries({ queryKey: key });
      await client.invalidateQueries({ queryKey: accountPoolQueryKeys.environments(accessToken) });
    } catch (failure) {
      setError(extractProxyErrorMessage(failure));
    } finally {
      setBusy(false);
    }
  };
  const importFile = async () => {
    const selected = file.current?.files?.[0];
    if (!selected) return;
    if (selected.size > 1048576) {
      setError(t("accountPool.mailboxChange.theFileMustBe1Mib"));
      return;
    }
    await run(async () => {
      const result = await uploadEmailPool(accessToken, await selected.text(), selected.name);
      setNotice(t("accountPool.mailboxChange.addedAlreadyExistedExistingAssignmentsAnd", { added: result.added, existing: result.existing }));
      if (file.current) file.current.value = "";
    });
  };
  return (
    <div className="space-y-4">
      <section className="space-y-2 rounded-lg border p-3">
        <Label htmlFor={`${id}-file`}>{t("accountPool.mailboxChange.uploadTargetMailboxesCsvTxt")}</Label>
        <Input id={`${id}-file`} ref={file} type="file" accept=".csv,.txt,text/plain,text/csv" disabled={busy} />
        <p className="text-xs text-muted-foreground">
          {t("accountPool.mailboxChange.useEmailPasswordClientIdRefresh")}</p>
        <div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" disabled={busy} onClick={() => void importFile()}>
            {t("accountPool.mailboxChange.importMailboxes")}</Button>
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={() =>
              void run(async () => {
                const blob = await exportEmailBindingStatus(accessToken);
                const url = URL.createObjectURL(blob);
                const anchor = document.createElement("a");
                anchor.href = url;
                anchor.download = "mailbox-binding-status.csv";
                anchor.click();
                window.setTimeout(() => URL.revokeObjectURL(url), 1000);
              })
            }
          >
            {t("accountPool.mailboxChange.downloadBindingStatusCsv")}</Button>
        </div>
        {notice && (
          <p role="status" className="text-sm">
            {notice}
          </p>
        )}
        <p className="text-xs text-muted-foreground">
          {t("accountPool.mailboxChange.yourOriginalFileIsNotModified")}</p>
      </section>
      {query.isError && <p role="alert">{t("accountPool.mailboxChange.couldNotLoadMailboxesCheckYour")}</p>}
      <section
        aria-label={t("accountPool.mailboxChange.preconditionsTitle")}
        className="space-y-2 rounded-lg border p-3"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-medium">{t("accountPool.mailboxChange.preconditionsTitle")}</h3>
          <Badge variant={missingCount === 0 && !automationQuery.isError ? "secondary" : "outline"}>
            {preconditionBadgeText(t, automationQuery.isError, missingCount)}
          </Badge>
        </div>
        <ul className="space-y-1.5 text-xs">
          {preconditions.map((item) => (
            <li key={item.id} className="flex items-start gap-2">
              {item.state === "met" && (
                <CheckCircle2 aria-hidden="true" className="mt-0.5 size-3.5 shrink-0 text-emerald-600" />
              )}
              {item.state === "missing" && (
                <AlertCircle aria-hidden="true" className="mt-0.5 size-3.5 shrink-0 text-amber-600" />
              )}
              {item.state === "loading" && (
                <Loader2 aria-hidden="true" className="mt-0.5 size-3.5 shrink-0 animate-spin text-muted-foreground" />
              )}
              {item.state === "unknown" && (
                <Circle aria-hidden="true" className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
              )}
              <div className="min-w-0">
                <span className={item.state === "missing" ? "font-medium text-amber-700 dark:text-amber-400" : ""}>
                  {t(item.labelKey)}
                </span>
                {item.state === "missing" && (
                  <p className="text-muted-foreground">{t(item.missingKey)}</p>
                )}
              </div>
            </li>
          ))}
        </ul>
      </section>
      <section className="space-y-2">
        <Label htmlFor={`${id}-supplier`}>{t("accountPool.mailboxChange.supplierLabel")}</Label>
        <Select value={supplier} disabled={busy || pending} items={supplierItems} onValueChange={handleSupplierChange}>
          <SelectTrigger id={`${id}-supplier`} className="w-full bg-background">
            <SelectValue placeholder={t("accountPool.supplier.openai_codex")} />
          </SelectTrigger>
          <SelectContent>
            {REBINDING_SUPPLIER_OPTIONS.map((option) => (
              <SelectItem key={option.value} value={option.value} disabled={!option.enabled}>
                {option.enabled
                  ? t(option.labelKey)
                  : `${t(option.labelKey)} (${t("accountPool.mailboxChange.supplierComingSoon")})`}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Label htmlFor={`${id}-target`}>{t("accountPool.mailboxChange.availableMailboxes", { total: available.length })}</Label>
        <Select
          value={target}
          disabled={busy || pending}
          items={[
            { value: "", label: t("accountPool.mailboxChange.allocateAnUnusedMailbox") },
            ...available.map((m) => ({ value: m.id, label: m.email })),
          ]}
          onValueChange={handleTargetChange}
        >
          <SelectTrigger id={`${id}-target`} className="w-full bg-background">
            <SelectValue placeholder={t("accountPool.mailboxChange.allocateAnUnusedMailbox")} />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="">{t("accountPool.mailboxChange.allocateAnUnusedMailbox")}</SelectItem>
            {available.map((m) => (
              <SelectItem key={m.id} value={m.id}>
                {m.email}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Button
          type="button"
          disabled={busy || pending || !available.length || environment.status !== "ready"}
          onClick={() =>
            void run(async () => {
              await proposeEmailBinding(accessToken, createAccountPoolJobId(), environment.id, target || undefined);
            })
          }
        >
          {t("accountPool.mailboxChange.reviewDetailsBeforeChangingEmail")}</Button>
      </section>
      {job && (
        <BindingProgress
          key={job.id}
          accessToken={accessToken}
          job={job}
          busy={busy}
          run={run}
          setScreen={setScreen}
          isAutoAborted={isAutoAborted}
          mailboxStatus={jobMailbox?.status}
        />
      )}
      <details>
        <summary>{t("accountPool.mailboxChange.mailboxAssignments")}</summary>
        <ul className="max-h-48 overflow-auto text-sm">
          {query.data?.mailboxes.map((m) => (
            <li key={m.id}>
              {m.email} · {mailboxLabel(t, m.status)}
            </li>
          ))}
        </ul>
      </details>
      <Button type="button" variant="ghost" onClick={() => setScripts(!scripts)}>
        {t("accountPool.mailboxChange.emailChangeScriptSettings")}</Button>
      {scripts && <Scripts accessToken={accessToken} kind="rebinding" />}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <Dialog open={screen !== null} onOpenChange={(value) => !value && setScreen(null)}>
        <DialogContent className="h-[85vh] w-[95vw] max-w-6xl">
          <DialogHeader>
            <DialogTitle>{t("accountPool.mailboxChange.emailChangeBrowser")}</DialogTitle>
            <DialogDescription>{t("accountPool.mailboxChange.viewingDoesNotEnableInputAfter")}</DialogDescription>
          </DialogHeader>
          {screen && (
            <iframe
              title={t("accountPool.mailboxChange.emailChangeBrowserView")}
              src={getAccountPoolOAuthBrowserUrl(screen)}
              className="h-full w-full border-0"
            />
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
}

function BindingProgress({
  accessToken,
  job,
  busy,
  run,
  setScreen,
  isAutoAborted,
  mailboxStatus,
}: {
  accessToken: string;
  job: BindingView;
  busy: boolean;
  run: (action: () => Promise<unknown>) => Promise<void>;
  setScreen: (id: string) => void;
  isAutoAborted: boolean;
  mailboxStatus?: string;
}) {
  const { t } = useTranslation();
  const id = useId();
  const code = useRef<HTMLInputElement>(null);
  const [ack, setAck] = useState(false);
  const stepper = resolveStepperState(job);
  const authorized = useQuery({
    queryKey: accountPoolQueryKeys.automation(accessToken),
    queryFn: () => getAutomation(accessToken),
    enabled: Boolean(job?.oauth_job_id),
    refetchInterval:
      job?.oauth_job_id && !["completed", "cancelled", "failed", "uncertain"].includes(job.stage) ? 2000 : false,
  });
  const oauthJob = authorized.data?.jobs.find((j) => j.id === job?.oauth_job_id);
  const submitCode = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const value = code.current?.value ?? "";
    if (code.current) code.current.value = "";
    if (job) void run(() => provideEmailBindingCode(accessToken, job.id, value));
  };
  const mailboxStatusText = (() => {
    if (mailboxStatus === "bound") return t("accountPool.automation.bound");
    if (mailboxStatus === "available") return t("accountPool.mailboxChange.released");
    return t("accountPool.mailboxChange.reserved");
  })();
  return (
    <section className="space-y-3 rounded-lg border p-3" aria-label={t("accountPool.mailboxChange.emailChangeProgress")}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-sm font-medium">{t("accountPool.mailboxChange.stepperTitle")}</span>
        <Badge variant={stepBadgeVariant(stepper.terminated, job.stage === "completed")}>
          {t("accountPool.mailboxChange.stepCounter", { current: stepper.currentStep, total: REBINDING_STEPS.length })}
        </Badge>
      </div>
      <ol className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-7" aria-label={t("accountPool.mailboxChange.stepperTitle")}>
        {REBINDING_STEPS.map((item) => {
          const state = stepper.stepState(item.step);
          const tone = stepToneClass(state);
          return (
            <li
              key={item.key}
              aria-current={state === "active" || state === "terminated" ? "step" : undefined}
              className={`rounded-md border px-2 py-1.5 text-xs ${tone}`}
            >
              <div className="flex items-center gap-1 font-medium">
                {state === "completed" && <CheckCircle2 aria-hidden="true" className="size-3.5 shrink-0" />}
                {state === "active" && <Loader2 aria-hidden="true" className="size-3.5 shrink-0 animate-spin" />}
                {state === "terminated" && <XCircle aria-hidden="true" className="size-3.5 shrink-0" />}
                {state === "pending" && <Circle aria-hidden="true" className="size-3.5 shrink-0" />}
                <span>{item.step}</span>
              </div>
              <p className="mt-0.5 leading-snug">{t(`accountPool.mailboxChange.steps.${item.key}`)}</p>
            </li>
          );
        })}
      </ol>
      <p className="break-all text-sm">
        {t("accountPool.mailboxChange.originalEmail")}{job.old_email}
        <br />
        {t("accountPool.mailboxChange.targetEmail")}{job.target_email}
      </p>
      <p role="status" className={stepper.terminated ? "text-sm font-medium text-destructive" : "text-sm"}>
        {job.message}
      </p>
      {isAutoAborted && (
        <p className="text-xs text-muted-foreground">{t("accountPool.mailboxChange.autoAbortedHint")}</p>
      )}
      <p className="text-xs text-muted-foreground">
        {t("accountPool.mailboxChange.targetMailboxStatus")}{mailboxStatusText}{t("accountPool.mailboxChange.submittedChangesAreNotRepeatedAnd")}</p>
      {job.stage === "awaiting_confirmation" && (
        <>
          <p className="text-sm">
            {t("accountPool.mailboxChange.confirmingPausesNewRequestsOnThis")}</p>
          <div className="flex items-center gap-2">
            <Checkbox id={`${id}-ack`} checked={ack} onCheckedChange={(v) => setAck(v === true)} />
            <Label htmlFor={`${id}-ack`}>
              {t("accountPool.mailboxChange.confirmAddresses", { old: job.old_email, target: job.target_email })}
            </Label>
          </div>
          <Button
            type="button"
            disabled={busy || !ack}
            onClick={() => void run(() => confirmEmailBinding(accessToken, job))}
          >
            {t("accountPool.mailboxChange.confirmAndChangeEmail")}</Button>
        </>
      )}
      <div className="flex flex-wrap gap-2">
        {!isAutoAborted && !job.irreversible_started && !["completed", "cancelled"].includes(job.stage) && (
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={() => void run(() => actOnEmailBinding(accessToken, job.id, "cancel"))}
          >
            {t("accountPool.mailboxChange.cancelAndReleaseUnusedMailbox")}</Button>
        )}
        {!isAutoAborted && ["failed", "verification_failed", "waiting_code"].includes(job.stage) && (
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={() => void run(() => actOnEmailBinding(accessToken, job.id, "retry"))}
          >
            {retryLabel(t, job.email_changed, job.stage)}
          </Button>
        )}
        {job.irreversible_started && !job.email_changed && (
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={() => void run(() => actOnEmailBinding(accessToken, job.id, "reconcile"))}
          >
            {t("accountPool.mailboxChange.checkTheOutcomeWithoutRepeatingThe")}</Button>
        )}
        {job.irreversible_started && ["uncertain", "failed", "verification_failed"].includes(job.stage) && (
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={() => void run(() => actOnEmailBinding(accessToken, job.id, "abort"))}
          >
            {t("accountPool.mailboxChange.forceReleaseTheCard")}</Button>
        )}
        {job.browser_session_id && !job.email_changed && (
          <>
            <Button
              type="button"
              variant="outline"
              disabled={busy}
              onClick={() =>
                void run(async () => {
                  setScreen((await openEmailBindingScreen(accessToken, job.id)).id);
                })
              }
            >
              {t("accountPool.mailboxChange.viewBrowser")}</Button>
            <Button
              type="button"
              variant="outline"
              disabled={busy}
              onClick={() => void run(() => actOnEmailBinding(accessToken, job.id, "takeover"))}
            >
              {t("accountPool.automation.takeover")}</Button>
            <Button
              type="button"
              variant="outline"
              disabled={busy}
              onClick={() => void run(() => actOnEmailBinding(accessToken, job.id, "resume"))}
            >
              {t("accountPool.mailboxChange.returnControlToAutomation")}</Button>
          </>
        )}
      </div>
      {job.stage === "waiting_code" && (
        <form className="flex items-end gap-2" onSubmit={submitCode}>
          <div>
            <Label htmlFor={`${id}-code`}>{t("accountPool.mailboxChange.targetMailboxVerificationCode")}</Label>
            <Input id={`${id}-code`} ref={code} autoComplete="off" pattern="[0-9]{6}" maxLength={6} required />
          </div>
          <Button type="submit" disabled={busy}>
            {t("accountPool.mailboxChange.submitVerificationCode")}</Button>
        </form>
      )}
      {oauthJob && <Authorization accessToken={accessToken} reauthorizingJob={oauthJob} />}
    </section>
  );
}
