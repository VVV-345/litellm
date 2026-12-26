/** 等待上游邮箱验证码时提供网页直填 6 位验证码兜底，避免必须打开远程画面。 */
"use client";

import { useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { submitAutomationEmailCode, type AutomationJob } from "../../api/AccountPoolAutomationApi";
import type { AutomationOperation } from "./AccountPoolAutomationProfileRow";

const EMAIL_CODE_PATTERN = /^[0-9]{6}$/;

export function AutomationEmailCodeForm({
  job,
  disabled,
  run,
  accessToken,
}: {
  job: AutomationJob;
  disabled: boolean;
  run: AutomationOperation;
  accessToken: string;
}) {
  const { t } = useTranslation(undefined, { keyPrefix: "accountPool.automation" });
  const [code, setCode] = useState("");
  if (job.stage !== "waiting" || !job.awaiting_email_code) return null;
  const normalized = code.trim();
  const inputId = `automation-email-code-${job.id}`;
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!EMAIL_CODE_PATTERN.test(normalized) || disabled) return;
    void run(async () => {
      await submitAutomationEmailCode(accessToken, job.id, normalized);
      setCode("");
    });
  };
  return (
    <form className="flex flex-wrap items-end gap-2" onSubmit={submit}>
      <div className="space-y-1">
        <Label htmlFor={inputId} className="text-xs">
          {t("emailCodeLabel")}
        </Label>
        <Input
          id={inputId}
          inputMode="numeric"
          autoComplete="one-time-code"
          maxLength={6}
          className="h-8 w-40 tabular-nums"
          value={code}
          disabled={disabled}
          placeholder={t("emailCodePlaceholder")}
          onChange={(event) => setCode(event.target.value)}
        />
      </div>
      <Button type="submit" size="sm" variant="outline" disabled={disabled || !EMAIL_CODE_PATTERN.test(normalized)}>
        {t("submitEmailCode")}
      </Button>
    </form>
  );
}
