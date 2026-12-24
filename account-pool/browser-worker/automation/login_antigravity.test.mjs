// 验证 Google Antigravity 受限自动登录、可选 TOTP、账号核对与风控交回人工逻辑。
import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { parseCredential, totp, automateLogin, verifyResumableAccount } from "./login_antigravity.mjs";
import { loadLoginScript } from "./login_script.mjs";

const secret = "JBSWY3DPEHPK3PXP";
const callback = "http://127.0.0.1:51121/oauth-callback?state=antigravity-state-0123456789";

function mockGoogleFlow({
  email = "tester@gmail.com",
  password = "test-only-password",
  totpSecret = secret,
  displayedEmail = email,
  includeTotp = true,
  securityChallenge = false,
  challengePath = null,
} = {}) {
  const filled = [];
  const clicked = [];
  let url = "https://accounts.google.com/o/oauth2/v2/auth/identifier?state=antigravity-state-0123456789";
  let step = "email";

  const makeLocator = (visibleFn, { onFill, onClick, valueFn, textFn } = {}) => ({
    count: async () => (visibleFn() ? 1 : 0),
    isVisible: async () => visibleFn(),
    first: () => makeLocator(visibleFn, { onFill, onClick, valueFn, textFn }),
    nth: () => makeLocator(visibleFn, { onFill, onClick, valueFn, textFn }),
    fill: async (val) => { onFill?.(val); },
    click: async () => { onClick?.(); },
    press: async () => { onClick?.(); },
    inputValue: async () => (valueFn ? valueFn() : ""),
    innerText: async () => (textFn ? textFn() : ""),
    waitFor: async () => { if (!visibleFn()) throw new Error("hidden"); },
  });

  const advanceAfterEmail = () => {
    clicked.push("email-next");
    step = "password";
    url = "https://accounts.google.com/v3/signin/challenge/pwd?TL=token";
  };
  const advanceAfterPassword = () => {
    clicked.push("password-next");
    if (challengePath) {
      step = "challenge";
      url = `https://accounts.google.com/v3/signin${challengePath}`;
    } else if (includeTotp) {
      step = "totp";
      url = "https://accounts.google.com/v3/signin/challenge/totp?TL=token";
    } else {
      step = "consent";
      url = "https://accounts.google.com/signin/oauth/consent?authuser=0";
    }
  };
  const advanceAfterTotp = () => {
    clicked.push("totp-next");
    step = "consent";
    url = "https://accounts.google.com/signin/oauth/consent?authuser=0";
  };
  const advanceAfterConsent = () => {
    clicked.push("consent-allow");
    step = "callback";
    url = `${callback}&code=google-auth-code-123`;
  };

  let emailValue = "";
  const page = {
    url: () => url,
    isClosed: () => false,
    evaluate: async (fn, arg) => {
      if (typeof arg === "string" || (arg && typeof arg === "object" && "hardSource" in arg)) {
        return securityChallenge;
      }
      return step === "email" ? null : displayedEmail.toLowerCase();
    },
    getByText: (text) => makeLocator(() => step !== "email" && text.toLowerCase() === displayedEmail.toLowerCase()),
    getByRole: (_role, { name }) => {
      if (name === "Next") {
        return makeLocator(
          () => ["email", "password", "totp"].includes(step),
          {
            onClick: () => {
              if (step === "email") advanceAfterEmail();
              else if (step === "password") advanceAfterPassword();
              else if (step === "totp") advanceAfterTotp();
            },
          },
        );
      }
      if (name === "Allow" || name === "Continue") {
        return makeLocator(() => step === "consent", { onClick: advanceAfterConsent });
      }
      return makeLocator(() => false);
    },
    locator: (selector) => {
      if (selector === "#identifierId") {
        return makeLocator(() => step === "email", {
          onFill: (v) => { emailValue = v; filled.push(["email", v]); },
          valueFn: () => emailValue,
        });
      }
      if (selector.includes("#identifierNext")) {
        return makeLocator(() => step === "email", { onClick: advanceAfterEmail });
      }
      if (selector === 'input[name="Passwd"]') {
        return makeLocator(() => step === "password", {
          onFill: (v) => filled.push(["password", v]),
        });
      }
      if (selector.includes("#passwordNext")) {
        return makeLocator(() => step === "password", { onClick: advanceAfterPassword });
      }
      if (selector === "#totpPin") {
        return makeLocator(() => step === "totp", {
          onFill: (v) => filled.push(["totp", v]),
        });
      }
      if (selector.includes("#totpNext")) {
        return makeLocator(() => step === "totp", { onClick: advanceAfterTotp });
      }
      if (selector.includes("#submit_approve_access")) {
        return makeLocator(() => step === "consent", { onClick: advanceAfterConsent });
      }
      return makeLocator(() => false);
    },
    setState: (nextStep, nextUrl) => { step = nextStep; url = nextUrl; },
  };
  return { page, filled, clicked, credential: { email, password, totpSecret } };
}

test("parseCredential accepts 2-part and 3-part credentials for Antigravity and rejects malformed inputs", () => {
  assert.deepEqual(
    parseCredential(`tester@gmail.com----test-only-password----${secret}`),
    { email: "tester@gmail.com", password: "test-only-password", totpSecret: secret },
  );
  assert.deepEqual(
    parseCredential("tester@gmail.com----test-only-password"),
    { email: "tester@gmail.com", password: "test-only-password", totpSecret: null },
  );
  assert.throws(() => parseCredential("tester@gmail.com----test-only-password----"), /credential/);
  assert.throws(() => parseCredential("tester@gmail.com----test-only-password----INVALID_SECRET"), /credential/);
  assert.throws(() => parseCredential("a@gmail.com----p1\nb@gmail.com----p2"), /credential/);
});

test("automateLogin completes full Google OAuth flow with TOTP and consent", async () => {
  const { page, filled, clicked, credential } = mockGoogleFlow();
  const fixedNow = () => 1_700_000_000_000;
  const result = await automateLogin(page, credential, { callback, now: fixedNow, paceMs: 0 });
  assert.deepEqual(result, { status: "callback_received" });
  assert.deepEqual(filled, [
    ["email", "tester@gmail.com"],
    ["password", "test-only-password"],
    ["totp", totp(secret, fixedNow())],
  ]);
  assert.deepEqual(clicked, ["email-next", "password-next", "totp-next", "consent-allow"]);
});

test("automateLogin stops for manual takeover when TOTP prompt appears without totpSecret", async () => {
  const { page, filled, credential } = mockGoogleFlow({ totpSecret: null, includeTotp: true });
  const result = await automateLogin(page, credential, { callback, now: () => 1_700_000_000_000, paceMs: 0 });
  assert.equal(result.status, "verification_required");
  assert.deepEqual(filled, [["email", "tester@gmail.com"], ["password", "test-only-password"]]);
});

test("automateLogin detects account mismatch on password step and stops before entering password", async () => {
  const { page, filled, credential } = mockGoogleFlow({ displayedEmail: "wrong@gmail.com" });
  const result = await automateLogin(page, credential, { callback, now: () => 1_700_000_000_000, paceMs: 0 });
  assert.deepEqual(result, { status: "account_mismatch" });
  assert.deepEqual(filled, [["email", "tester@gmail.com"]]);
});

test("automateLogin hands off phone prompt, email verification, and security challenge to manual control", async () => {
  const phone = mockGoogleFlow({ challengePath: "/challenge/dp" });
  const phoneResult = await automateLogin(phone.page, phone.credential, { callback, now: () => 1_700_000_000_000, paceMs: 0 });
  assert.equal(phoneResult.status, "verification_required");
  assert.equal(phoneResult.diagnostic?.reason, "browser_security_challenge");

  const recovery = mockGoogleFlow({ challengePath: "/challenge/kpe" });
  const recoveryResult = await automateLogin(recovery.page, recovery.credential, { callback, now: () => 1_700_000_000_000, paceMs: 0 });
  assert.equal(recoveryResult.status, "verification_required");
  assert.equal(recoveryResult.diagnostic?.step, "email_verification");
  assert.equal(recoveryResult.diagnostic?.reason, "email_verification");

  const captcha = mockGoogleFlow({ securityChallenge: true });
  const captchaResult = await automateLogin(captcha.page, captcha.credential, { callback, now: () => 1_700_000_000_000, paceMs: 0 });
  assert.equal(captchaResult.status, "verification_required");
  assert.equal(captchaResult.diagnostic?.reason, "browser_security_challenge");
  assert.deepEqual(captcha.filled, []);
});

test("verifyResumableAccount checks origin, challenge state, and matching Google account", async () => {
  const { page, credential } = mockGoogleFlow();
  assert.equal(await verifyResumableAccount(page, credential, { callback }), true);
  page.setState("password", "https://accounts.google.com/v3/signin/challenge/pwd");
  assert.equal(await verifyResumableAccount(page, credential, { callback }), true);
  page.setState("other", "https://evil.example/signin");
  assert.equal(await verifyResumableAccount(page, credential, { callback }), false);
  page.setState("callback", `${callback}&code=ok`);
  assert.equal(await verifyResumableAccount(page, credential, { callback }), true);

  const mismatch = mockGoogleFlow({ displayedEmail: "other@gmail.com" });
  mismatch.page.setState("password", "https://accounts.google.com/v3/signin/challenge/pwd");
  assert.equal(await verifyResumableAccount(mismatch.page, mismatch.credential, { callback }), false);
});

test("login_antigravity.mjs is self-contained and uploadable as a single-file script package", async () => {
  const content = await readFile(new URL("./login_antigravity.mjs", import.meta.url));
  const payload = JSON.stringify({
    entrypoint: "login_antigravity.mjs",
    files: [{ path: "login_antigravity.mjs", data: content.toString("base64") }],
  });
  const loaded = await loadLoginScript(payload, null, "google_antigravity");
  try {
    assert.equal(typeof loaded.automateLogin, "function");
    assert.equal(typeof loaded.verifyResumableAccount, "function");
  } finally {
    await loaded.cleanup();
  }
});

test("automateLogin continues instead of returning stopped when URL changes during paceMs", async () => {
  const { page, credential } = mockGoogleFlow();
  let calls = 0;
  const origUrl = page.url;
  let switched = false;
  page.url = () => {
    calls += 1;
    // Simulate redirect happening while sleeping in paceMs on the initial email step
    if (!switched && calls >= 4) {
      switched = true;
      page.setState("password", "https://accounts.google.com/v3/signin/challenge/pwd?TL=redirected");
    }
    return origUrl();
  };
  const result = await automateLogin(page, credential, {
    callback,
    now: () => 1_700_000_000_000,
    paceMs: 5,
  });
  assert.notEqual(result.status, "stopped");
  assert.equal(result.status, "callback_received");
});

test("automateLogin does not false-positive soft verify-its-you text on password/totp steps", async () => {
  const makeDomPage = (initialUrl, headingText, hasInput) => {
    let url = initialUrl;
    let step = "password";
    const filled = [];
    const makeLoc = (vis, opts = {}) => ({
      count: async () => (vis() ? 1 : 0),
      isVisible: async () => vis(),
      first: () => makeLoc(vis, opts),
      nth: () => makeLoc(vis, opts),
      fill: async (v) => opts.onFill?.(v),
      click: async () => opts.onClick?.(),
      press: async () => opts.onClick?.(),
      inputValue: async () => "",
      innerText: async () => headingText,
      waitFor: async () => { if (!vis()) throw new Error("hidden"); },
    });
    return {
      filled,
      url: () => url,
      isClosed: () => false,
      evaluate: async (fn, arg) => {
        if (arg && typeof arg === "object" && "hardSource" in arg) {
          const prevDoc = globalThis.document;
          globalThis.document = {
            querySelector: (sel) => {
              if (sel.includes("recaptcha") || sel.includes("captcha")) return null;
              if (sel.includes("Passwd") || sel.includes("totpPin")) return hasInput ? {} : null;
              if (sel.includes("h1")) return { textContent: headingText };
              return null;
            },
            body: { innerText: headingText },
          };
          try {
            return fn(arg);
          } finally {
            globalThis.document = prevDoc;
          }
        }
        return "tester@gmail.com";
      },
      getByText: () => makeLoc(() => true),
      getByRole: (_r, { name }) => makeLoc(() => name === "Next" && step === "password", {
        onClick: () => { step = "done"; url = `${callback}&code=ok`; },
      }),
      locator: (sel) => {
        if (sel === 'input[name="Passwd"]') return makeLoc(() => step === "password", { onFill: (v) => filled.push(v) });
        if (sel.includes("#passwordNext")) return makeLoc(() => step === "password", { onClick: () => { step = "done"; url = `${callback}&code=ok`; } });
        return makeLoc(() => false);
      },
    };
  };
  const page = makeDomPage(
    "https://accounts.google.com/v3/signin/challenge/pwd?TL=1",
    "Verify it's you",
    true,
  );
  const result = await automateLogin(page, { email: "tester@gmail.com", password: "pw", totpSecret: null }, {
    callback,
    now: () => 1_700_000_000_000,
    paceMs: 0,
  });
  assert.equal(result.status, "callback_received");
  assert.deepEqual(page.filled, ["pw"]);
});

test("automateLogin escapes quotes in account_chooser selectors and clicks fallback another button", async () => {
  const clicked = [];
  let url = "https://accounts.google.com/o/oauth2/v2/auth/oauthchooseaccount?state=s";
  const makeLoc = (vis, label) => ({
    count: async () => (vis() ? 1 : 0),
    isVisible: async () => vis(),
    first: () => makeLoc(vis, label),
    nth: () => makeLoc(vis, label),
    click: async () => { clicked.push(label); url = `${callback}&code=ok`; },
    press: async () => {},
    inputValue: async () => "",
    innerText: async () => "",
    waitFor: async () => { if (!vis()) throw new Error("hidden"); },
  });
  const seenSelectors = [];
  const page = {
    url: () => url,
    isClosed: () => false,
    evaluate: async (_fn, arg) => (arg && typeof arg === "object" ? false : null),
    getByText: () => makeLoc(() => false, "text"),
    getByRole: (_r, { name }) => makeLoc(() => name === "Use another account", "another-btn"),
    locator: (sel) => {
      seenSelectors.push(sel);
      return makeLoc(() => false, sel);
    },
  };
  const oddEmail = 'user"test\\x@gmail.com';
  const result = await automateLogin(page, { email: oddEmail, password: "pw", totpSecret: null }, {
    callback,
    now: () => 1_700_000_000_000,
    paceMs: 0,
  });
  assert.equal(result.status, "callback_received");
  assert.ok(seenSelectors.some((s) => s.includes('[data-identifier="user\\"test\\\\x@gmail.com"]')));
  assert.deepEqual(clicked, ["another-btn"]);
});
