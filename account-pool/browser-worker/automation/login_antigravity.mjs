// 面向 Google Antigravity OAuth 的受限自动登录；支持可选 TOTP，遇风控或未知验证立即交回人工。
import { createHmac } from "node:crypto";
import { setTimeout } from "node:timers/promises";

export const AUTOMATION_LOGIN_TIMEOUT_MS = 600_000;
const TRUSTED_ORIGIN = "https://accounts.google.com";

const NEXT_LABELS = {
  en: ["Next"],
  zh: ["下一步", "继续"],
  "zh-TW": ["下一步", "繼續"],
  ja: ["次へ"],
  ko: ["다음"],
  fr: ["Suivant"],
  de: ["Weiter"],
  es: ["Siguiente"],
  pt: ["Avançar", "Próxima"],
  ru: ["Далее"],
  tr: ["İleri"],
  uk: ["Далі"],
};

const CONSENT_LABELS = {
  en: ["Allow", "Continue"],
  zh: ["允许", "继续"],
  "zh-TW": ["允許", "繼續"],
  ja: ["許可", "続行"],
  ko: ["허용", "계속"],
  fr: ["Autoriser", "Continuer"],
  de: ["Zulassen", "Weiter"],
  es: ["Permitir", "Continuar"],
  pt: ["Permitir", "Continuar"],
  ru: ["Разрешить", "Продолжить"],
  tr: ["İzin ver", "Devam et"],
  uk: ["Дозволити", "Продовжити"],
};

const ANOTHER_ACCOUNT_LABELS = {
  en: ["Use another account"],
  zh: ["使用其他账号", "使用其他帐号"],
  "zh-TW": ["使用其他帳戶"],
  ja: ["別のアカウントを使用"],
  ko: ["다른 계정 사용"],
  fr: ["Utiliser un autre compte"],
  de: ["Anderes Konto verwenden"],
  es: ["Usar otra cuenta"],
  pt: ["Usar outra conta"],
  ru: ["Сменить аккаунт"],
  tr: ["Başka bir hesap kullan"],
  uk: ["Використати інший обліковий запис"],
};

const INLINE_AUTH_ERROR_PATTERN = /couldn['’]t find your google account|wrong password|too many failed attempts|account has been disabled|couldn['’]t sign you in|try again later|wrong code|invalid code|找不到您的|找不到你的|密码错误|密碼錯誤|尝试次数过多|验证码无效|驗證碼無效|无法登录|無法登入|アカウントが見つかりません|パスワードが正しくありません/iu;

const HARD_SECURITY_CHALLENGE_PATTERN = /unusual activity|confirm you['’]re not a robot|type the text you hear or see|tap yes on your phone|异常活动|異常活動|在手机上点按|ロボットではない/iu;
const SOFT_SECURITY_CHALLENGE_PATTERN = /verify it['’]s you|confirm it['’]s you|check your phone|验证您的身份|確認是您本人|本人確認/iu;
const URL_CHANGED = Symbol("url_changed");

function escapeCssAttr(value) {
  return String(value).replace(/\\/g, "\\\\").replace(/"/g, '\\"');
}

function localeKey(locale) {
  return /^zh-(?:TW|HK|Hant)(?:-|$)/i.test(locale) ? "zh-TW" : String(locale || "en-US").split("-")[0];
}

function localizedSet(table, locale) {
  return [...new Set([...table.en, ...(table[localeKey(locale)] ?? [])])];
}

function decodeSecret(value) {
  const text = value.toUpperCase().replace(/=+$/, "");
  if (!/^[A-Z2-7]{16,128}$/.test(text)) throw new Error("credential");
  const bits = [...text].map((char) => "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567".indexOf(char).toString(2).padStart(5, "0")).join("");
  return Buffer.from(bits.match(/.{8}/g).map((byte) => parseInt(byte, 2)));
}

export function parseCredential(text) {
  if (typeof text !== "string" || Buffer.byteLength(text) > 8192) throw new Error("credential");
  const records = text.split(/\r?\n/).filter((line) => line.includes("----"));
  if (records.length !== 1) throw new Error("credential");
  const fields = records[0].trim().split("----");
  if (fields.length !== 2 && fields.length !== 3) throw new Error("credential");
  const [email, password, totpSecret = null] = fields;
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email) || !password || password.length > 4096) throw new Error("credential");
  if (totpSecret !== null) decodeSecret(totpSecret);
  return { email, password, totpSecret };
}

export function totp(secret, now = Date.now()) {
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(now / 30_000)));
  const digest = createHmac("sha1", decodeSecret(secret)).update(counter).digest();
  const value = digest.readUInt32BE(digest[19] & 15) & 0x7fffffff;
  return String(value % 1_000_000).padStart(6, "0");
}

function matchExpectedCallback(current, callback) {
  if (!callback) return { matched: false, valid: false };
  const expected = new URL(callback);
  if (current.origin !== expected.origin || current.pathname !== expected.pathname) {
    return { matched: false, valid: false };
  }
  return {
    matched: true,
    valid: current.searchParams.get("state") === expected.searchParams.get("state") &&
      !!current.searchParams.get("code") && !current.searchParams.has("error"),
  };
}

async function pickVisibleLocator(locator) {
  if (!locator) return null;
  if (typeof locator.count === "function") {
    const total = await locator.count();
    if (total === 0) return null;
    if (total > 1) {
      if (typeof locator.nth !== "function") return null;
      let match = null;
      const limit = Math.min(total, 10);
      for (let idx = 0; idx < limit; idx += 1) {
        const candidate = locator.nth(idx);
        if (await candidate.isVisible().catch(() => false)) {
          if (match !== null) return null;
          match = candidate;
        }
      }
      return match;
    }
  }
  return (await locator.isVisible().catch(() => false)) ? locator : null;
}

async function firstVisible(page, selectors) {
  if (typeof page?.locator !== "function") return null;
  for (const selector of selectors) {
    const candidate = await pickVisibleLocator(page.locator(selector));
    if (candidate) return candidate;
  }
  return null;
}

async function visibleButton(page, idSelector, labels) {
  if (idSelector && typeof page?.locator === "function") {
    const byId = await pickVisibleLocator(page.locator(idSelector));
    if (byId) return byId;
  }
  if (typeof page?.getByRole === "function") {
    for (const name of labels) {
      const candidate = await pickVisibleLocator(page.getByRole("button", { name, exact: true }));
      if (candidate) return candidate;
    }
  }
  return null;
}

async function readDisplayedEmail(page) {
  if (typeof page?.evaluate !== "function") return null;
  try {
    return await page.evaluate(() => {
      const attrs = ["data-email", "data-identifier"];
      for (const attr of attrs) {
        const nodes = [...document.querySelectorAll(`[${attr}]`)];
        const values = [...new Set(
          nodes
            .filter((el) => el.offsetParent !== null || el.getClientRects?.().length > 0)
            .map((el) => (el.getAttribute(attr) || "").trim().toLowerCase())
            .filter((val) => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(val)),
        )];
        if (values.length === 1) return values[0];
      }
      const profile = document.querySelector("#profileIdentifier");
      const text = profile?.textContent?.trim().toLowerCase() ?? "";
      return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(text) ? text : null;
    });
  } catch {
    return null;
  }
}

async function emailTextVisible(page, email, timeout = 2500) {
  if (typeof page?.getByText !== "function") return false;
  for (const candidate of new Set([email, email.toLowerCase()])) {
    try {
      await page.getByText(candidate, { exact: true }).waitFor({ state: "visible", timeout });
      return true;
    } catch {
      continue;
    }
  }
  return false;
}

async function displayedAccountMatches(page, credential) {
  const expected = credential.email.toLowerCase();
  const displayed = await readDisplayedEmail(page);
  if (displayed !== null) return displayed === expected;
  if (await emailTextVisible(page, credential.email, 1500)) return true;
  return null;
}

async function hasInlineAuthError(page) {
  if (typeof page?.locator !== "function") return false;
  for (const selector of ['[role="alert"]', '[aria-live="assertive"]', ".o6cuMc", '[jsname="B34EJ"]']) {
    try {
      const locator = page.locator(selector).first();
      if (typeof locator?.isVisible !== "function" || !(await locator.isVisible().catch(() => false))) continue;
      if (typeof locator?.innerText !== "function") continue;
      const text = (await locator.innerText().catch(() => ""))?.trim() ?? "";
      if (text.length > 0 && INLINE_AUTH_ERROR_PATTERN.test(text)) return true;
    } catch {
      continue;
    }
  }
  return false;
}

async function hasSecurityChallenge(page, route = "other") {
  if (typeof page?.evaluate !== "function") return false;
  try {
    return Boolean(await page.evaluate(({ hardSource, softSource, isCredentialStep }) => {
      const hasCaptcha = Boolean(
        document.querySelector('iframe[src*="recaptcha"], iframe[src*="challenges.cloudflare.com"], #captchaimg, input[name="ca"]'),
      );
      if (hasCaptcha) return true;
      const heading = document.querySelector('h1, [role="heading"][aria-level="1"]')?.textContent?.trim() ?? "";
      const text = `${heading}\n${document.body?.innerText ?? ""}`;
      if (new RegExp(hardSource, "iu").test(text)) return true;
      const hasCredentialInput = isCredentialStep || Boolean(
        document.querySelector('input[name="Passwd"], input[type="password"], #totpPin, input[name="totpPin"]'),
      );
      if (hasCredentialInput) return false;
      return new RegExp(softSource, "iu").test(text);
    }, {
      hardSource: HARD_SECURITY_CHALLENGE_PATTERN.source,
      softSource: SOFT_SECURITY_CHALLENGE_PATTERN.source,
      isCredentialStep: route === "password" || route === "authenticator",
    }).catch(() => false));
  } catch {
    return false;
  }
}

async function readEmailInputValue(page) {
  const input = await firstVisible(page, ['#identifierId', 'input[type="email"]', 'input[name="identifier"]']);
  if (!input || typeof input.inputValue !== "function") return null;
  try {
    return (await input.inputValue({ timeout: 2000 })).trim().toLowerCase();
  } catch {
    return null;
  }
}

function classifyGoogleRoute(pathname) {
  if (pathname.includes("/oauthchooseaccount")) return "account_chooser";
  if (pathname.includes("/signin/oauth/consent") || pathname.includes("/o/oauth2/approval")) return "consent";
  if (pathname.includes("/challenge/totp")) return "authenticator";
  if (pathname.includes("/challenge/kpe") || pathname.includes("/challenge/ipe")) return "email_verification";
  if (pathname.includes("/challenge/pwd") || pathname.includes("/signin/v2/sl/pwd")) return "password";
  if (pathname.includes("/challenge/")) return "unsupported_challenge";
  if (pathname.includes("/identifier") || pathname.includes("/o/oauth2/")) return "email";
  return "other";
}

function sleepWithSignal(ms, signal) {
  if (ms <= 0 || signal?.aborted) return Promise.resolve();
  return new Promise((resolve) => {
    const timer = globalThis.setTimeout(() => {
      signal?.removeEventListener?.("abort", onAbort);
      resolve();
    }, ms);
    function onAbort() {
      globalThis.clearTimeout(timer);
      resolve();
    }
    signal?.addEventListener?.("abort", onAbort, { once: true });
  });
}

export async function automateLogin(page, credential, {
  signal, allowConsent = true, callback, locale = "en-US", now = Date.now,
  timeoutMs = AUTOMATION_LOGIN_TIMEOUT_MS, paceMs = now === Date.now ? 500 : 0, submitted = new Set(),
} = {}) {
  const deadline = Date.now() + timeoutMs;
  const nextButtons = localizedSet(NEXT_LABELS, locale);
  const consentButtons = localizedSet(CONSENT_LABELS, locale);
  const anotherAccountButtons = localizedSet(ANOTHER_ACCOUNT_LABELS, locale);
  const stopped = () => signal?.aborted || page.isClosed();
  const result = (status) => ({ status });
  const formAction = async (step, action, run) => {
    try {
      return await run() ?? null;
    } catch (error) {
      return stopped() ? result("stopped") : {
        status: "verification_required",
        diagnostic: {
          step,
          reason: `form_${action}_${error?.name === "TimeoutError" ? "timeout" : "failed"}`,
          http_status: null,
        },
      };
    }
  };

  try {
    while (Date.now() < deadline) {
      if (stopped()) return result("stopped");
      const current = new URL(page.url());
      const cb = matchExpectedCallback(current, callback);
      if (cb.matched) return result(cb.valid ? "callback_received" : "verification_required");
      if (current.origin !== TRUSTED_ORIGIN) return result("verification_required");

      const route = classifyGoogleRoute(current.pathname);
      if (route === "email_verification") {
        return {
          status: "verification_required",
          diagnostic: { step: "email_verification", reason: "email_verification", http_status: null },
        };
      }
      if (route === "unsupported_challenge") {
        return {
          status: "verification_required",
          diagnostic: { step: "login", reason: "browser_security_challenge", http_status: null },
        };
      }
      if (await hasSecurityChallenge(page, route)) {
        return {
          status: "verification_required",
          diagnostic: {
            step: route === "password" || route === "authenticator" || route === "consent" ? route : "login",
            reason: "browser_security_challenge",
            http_status: null,
          },
        };
      }
      if (await hasInlineAuthError(page)) {
        return result("verification_required");
      }

      const checkTransition = () => (stopped() ? result("stopped") : page.url() !== current.href ? URL_CHANGED : null);

      // 1. OAuth 授权同意页
      const consentBtn = route === "consent"
        ? await visibleButton(page, "#submit_approve_access, button#submit_approve_access", consentButtons)
        : null;
      if (route === "consent" && !submitted.has("consent")) {
        const matches = await displayedAccountMatches(page, credential);
        if (matches === false) return result("account_mismatch");
        if (matches !== true) return result("verification_required");
        if (!allowConsent) return result("confirmation_required");
        if (!callback || !consentBtn) return result("verification_required");
        if (paceMs > 0) await sleepWithSignal(paceMs, signal);
        const transition = checkTransition();
        if (transition === URL_CHANGED) continue;
        if (transition) return transition;
        const failure = await formAction("consent", "submit", async () => {
          submitted.add("consent");
          await consentBtn.click({ timeout: 3000, noWaitAfter: true });
        });
        if (failure) return failure;
        continue;
      }

      // 2. Google 账号选择器（仅点击目标账号或“使用其他账号”，不点无关账号）
      if (route === "account_chooser" && !submitted.has("account_chooser")) {
        const escapedEmail = escapeCssAttr(credential.email.toLowerCase());
        const targetItem = await firstVisible(page, [
          `[data-identifier="${escapedEmail}"]`,
          `[data-email="${escapedEmail}"]`,
        ]);
        if (targetItem) {
          if (paceMs > 0) await sleepWithSignal(paceMs, signal);
          const transition = checkTransition();
          if (transition === URL_CHANGED) continue;
          if (transition) return transition;
          const failure = await formAction("email", "submit", async () => {
            submitted.add("account_chooser");
            await targetItem.click({ timeout: 3000, noWaitAfter: true });
          });
          if (failure) return failure;
          continue;
        }
        const another = await visibleButton(page, null, anotherAccountButtons) ??
          await firstVisible(page, ['[data-identifier=""]', 'li[role="link"]:last-child']);
        let anotherTarget = another;
        if (another && typeof page.getByText === "function") {
          for (const label of anotherAccountButtons) {
            const candidate = await pickVisibleLocator(page.getByText(label, { exact: true }));
            if (candidate) { anotherTarget = candidate; break; }
          }
        }
        if (anotherTarget) {
          if (paceMs > 0) await sleepWithSignal(paceMs, signal);
          const transition = checkTransition();
          if (transition === URL_CHANGED) continue;
          if (transition) return transition;
          const failure = await formAction("email", "submit", async () => {
            submitted.add("account_chooser");
            await anotherTarget.click({ timeout: 3000, noWaitAfter: true });
          });
          if (failure) return failure;
          continue;
        }
      }

      // 3. 验证器 TOTP 2FA 步骤
      const totpInput = await firstVisible(page, ['#totpPin', 'input[name="totpPin"]', 'input[type="tel"][autocomplete="one-time-code"]']);
      if ((route === "authenticator" || totpInput) && totpInput && !submitted.has("authenticator")) {
        if (!credential.totpSecret) return result("verification_required");
        if (!submitted.has("password")) {
          const matches = await displayedAccountMatches(page, credential);
          if (matches === false) return result("account_mismatch");
          if (matches !== true) return result("verification_required");
        }
        if (now === Date.now) {
          const remainingMs = 30_000 - (now() % 30_000);
          if (remainingMs < 3_000) {
            await sleepWithSignal(remainingMs + 250, signal);
            if (stopped()) return result("stopped");
          }
        }
        const totpTransition = checkTransition();
        if (totpTransition === URL_CHANGED) continue;
        if (totpTransition) return totpTransition;
        const code = totp(credential.totpSecret, now());
        const fillFailure = await formAction("authenticator", "fill", async () => {
          await totpInput.fill(code, { timeout: 3000 });
        });
        if (fillFailure) return fillFailure;
        if (paceMs > 0) await sleepWithSignal(paceMs, signal);
        const submitFailure = await formAction("authenticator", "submit", async () => {
          const next = await visibleButton(page, "#totpNext button, #totpNext", nextButtons);
          const transition = checkTransition();
          if (transition) return transition;
          submitted.add("authenticator");
          if (next) await next.click({ timeout: 3000, noWaitAfter: true });
          else await totpInput.press("Enter", { timeout: 3000, noWaitAfter: true });
        });
        if (submitFailure === URL_CHANGED) continue;
        if (submitFailure) return submitFailure;
        continue;
      }

      // 4. 密码步骤（必须先核对页面展示账号与目标邮箱一致）
      const passwordInput = await firstVisible(page, ['input[name="Passwd"]', 'input[type="password"]']);
      if (passwordInput && !submitted.has("password")) {
        const matches = await displayedAccountMatches(page, credential);
        if (matches === false) return result("account_mismatch");
        if (matches !== true) return result("verification_required");
        const pwdTransition = checkTransition();
        if (pwdTransition === URL_CHANGED) continue;
        if (pwdTransition) return pwdTransition;
        const fillFailure = await formAction("password", "fill", async () => {
          await passwordInput.fill(credential.password, { timeout: 3000 });
        });
        if (fillFailure) return fillFailure;
        if (paceMs > 0) await sleepWithSignal(paceMs, signal);
        const submitFailure = await formAction("password", "submit", async () => {
          const next = await visibleButton(page, "#passwordNext button, #passwordNext", nextButtons);
          const transition = checkTransition();
          if (transition) return transition;
          submitted.add("password");
          if (next) await next.click({ timeout: 3000, noWaitAfter: true });
          else await passwordInput.press("Enter", { timeout: 3000, noWaitAfter: true });
        });
        if (submitFailure === URL_CHANGED) continue;
        if (submitFailure) return submitFailure;
        continue;
      }

      // 5. 邮箱输入步骤
      const emailInput = await firstVisible(page, ['#identifierId', 'input[type="email"]', 'input[name="identifier"]']);
      if (emailInput && !submitted.has("email")) {
        const emailTransition = checkTransition();
        if (emailTransition === URL_CHANGED) continue;
        if (emailTransition) return emailTransition;
        const fillFailure = await formAction("email", "fill", async () => {
          await emailInput.fill(credential.email, { timeout: 3000 });
        });
        if (fillFailure) return fillFailure;
        if (paceMs > 0) await sleepWithSignal(paceMs, signal);
        const submitFailure = await formAction("email", "submit", async () => {
          const next = await visibleButton(page, "#identifierNext button, #identifierNext", nextButtons);
          const transition = checkTransition();
          if (transition) return transition;
          submitted.add("email");
          if (next) await next.click({ timeout: 3000, noWaitAfter: true });
          else await emailInput.press("Enter", { timeout: 3000, noWaitAfter: true });
        });
        if (submitFailure === URL_CHANGED) continue;
        if (submitFailure) return submitFailure;
        continue;
      }

      if (route === "other" && submitted.size === 0) {
        return result("verification_required");
      }

      await setTimeout(250, undefined, { signal });
    }
    return result("verification_required");
  } catch {
    return result(stopped() ? "stopped" : "verification_required");
  }
}

export async function verifyResumableAccount(page, credential, { callback } = {}) {
  try {
    const current = new URL(page.url());
    const cb = matchExpectedCallback(current, callback);
    if (cb.matched) return cb.valid;
    if (current.origin !== TRUSTED_ORIGIN) return false;
    const route = classifyGoogleRoute(current.pathname);
    if (await hasSecurityChallenge(page, route)) return false;
    if (route === "email") {
      const value = await readEmailInputValue(page);
      return value === "" || value === credential.email.toLowerCase();
    }
    if (route === "account_chooser") {
      const escapedEmail = escapeCssAttr(credential.email.toLowerCase());
      const targetItem = await firstVisible(page, [
        `[data-identifier="${escapedEmail}"]`,
        `[data-email="${escapedEmail}"]`,
      ]);
      if (targetItem) return true;
      return (await displayedAccountMatches(page, credential)) === true;
    }
    if (route === "password" || route === "authenticator" || route === "consent") {
      return (await displayedAccountMatches(page, credential)) === true;
    }
    return false;
  } catch {
    return false;
  }
}
