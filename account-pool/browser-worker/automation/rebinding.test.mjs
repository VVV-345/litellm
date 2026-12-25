// 验证官网账号证明、显式提交、防重放、只读核实和可替换脚本契约。
import assert from "node:assert/strict";
import { test } from "node:test";
import { setTimeout } from "node:timers/promises";
import { createRebindingControl, rebindEmail, webIdentity } from "./rebinding.mjs";
import { loadLoginScript } from "./login_script.mjs";
import { createControlServer } from "./control.mjs";

const old = { subject: "user-1", email: "old@example.test" };
const target = { email: "new@example.test", verify_only: false, subject: null };
function fixture(script, extra = {}) {
  const session = { value: old };
  const page = { url: () => "https://chatgpt.com/", evaluate: async () => session.value };
  const control = createRebindingControl({ page, account: { email: old.email, password: "fixture-pwd" },
    input: async () => {}, close: async () => {}, script, locale: "ja-JP", deadline: Date.now()+30000,
    humanMs: 10000, target: { ...target, ...extra } });
  return { control, session, page };
}
async function waitFor(control, predicate) {
  for (let i=0;i<100;i++) {
    const view = await control.command("status");
    if (predicate(view)) return view;
    await setTimeout(1);
  }
  assert.fail("control did not reach expected state");
}

test("checkpoint waits for Manager commit, accepts code, then proves same user with new email", async () => {
  let changed = 0;
  let session;
  const script = { rebindEmail: async (page, account, options) => {
    assert.equal(options.targetEmail, target.email);
    if (!await options.checkpoint(old)) return { status: "stopped" };
    changed++;
    assert.equal(await options.receiveCode(), "123456");
    session.value = { ...old, email: target.email };
    return { status: "done" };
  } };
  const f = fixture(script); session = f.session;
  await f.control.command("start");
  await waitFor(f.control, v => v.step === "awaiting_commit");
  assert.equal(changed, 0);
  await f.control.command("commit");
  await waitFor(f.control, v => v.step === "waiting_code");
  await assert.rejects(f.control.command("code", { code: "invalid" }), /unexpected_code/);
  await f.control.command("code", { code: "123456" });
  const done = await waitFor(f.control, v => v.status === "callback_received");
  assert.equal(done.subject, old.subject); assert.equal(done.source_email, old.email);
  await f.control.command("resume"); assert.equal(changed, 1);
});

test("plugin cannot fabricate the logged-in identity or claim success without observed email", async () => {
  let allowed;
  const f = fixture({ rebindEmail: async (_, __, o) => {
    allowed = await o.checkpoint({ ...old, subject: "different-user" });
    return { status: "done" };
  } });
  await f.control.command("start");
  const result = await waitFor(f.control, v => v.status === "waiting");
  assert.equal(allowed, false); assert.notEqual(result.step, "changed");
});

test("takeover after commit and resume never calls the email-changing script twice", async () => {
  let invocations = 0;
  const f = fixture({ rebindEmail: async (_, __, o) => {
    invocations++;
    await o.checkpoint(old);
    await o.receiveCode();
    return { status: "verification_required" };
  } });
  await f.control.command("start");
  await waitFor(f.control, v => v.step === "awaiting_commit");
  await f.control.command("commit");
  await waitFor(f.control, v => v.step === "waiting_code");
  await f.control.command("takeover");
  await f.control.command("resume");
  await waitFor(f.control, v => v.status === "waiting");
  assert.equal(invocations, 1);
  f.session.value = { ...old, email: target.email };
  await f.control.command("resume");
  await waitFor(f.control, v => v.status === "callback_received");
  assert.equal(invocations, 1);
});

test("verify-only restart never executes uploaded email-changing script and rejects another subject", async () => {
  for (const subject of [old.subject, "other-user"]) {
    const f = fixture({ rebindEmail: () => assert.fail("verify-only must not mutate email") },
      { verify_only: true, subject: old.subject });
    f.session.value = { subject, email: target.email };
    await f.control.command("start");
    const result = await waitFor(f.control, v => ["waiting", "callback_received"].includes(v.status));
    assert.equal(result.status, subject === old.subject ? "callback_received" : "waiting");
  }
});

test("only trusted web origin can supply account proof", async () => {
  let evaluated = false;
  assert.equal(await webIdentity({ url: () => "https://evil.test/", evaluate: () => { evaluated=true; } }), null);
  assert.equal(evaluated, false);
});

test("binding script accepts helper files but requires its own export", async () => {
  const file = (path, text) => ({ path, data: Buffer.from(text).toString("base64") });
  const bundle = JSON.stringify({ entrypoint: "rebind.mjs", files: [
    file("rebind.mjs", "import {value} from './added.mjs'; export async function rebindEmail(){return value}"),
    file("added.mjs", "export const value='verification_required'"), file("data.json", "{}") ] });
  const script = await loadLoginScript(bundle, { rebindEmail: () => {} });
  try { assert.equal(await script.rebindEmail(), "verification_required"); }
  finally { await script.cleanup(); }
  await assert.rejects(loadLoginScript(JSON.stringify({ entrypoint: "wrong.mjs", files: [
    file("wrong.mjs", "export async function automateLogin(){}; export function verifyResumableAccount(){}")
  ] }), { rebindEmail: () => {} }), /login_script_exports/);
});

test("old OAuth worker purpose refuses binding attestation before controller receives credentials", async () => {
  let started = 0;
  const token = "fixture-only-token-".repeat(3);
  const server = createControlServer({ token, createController: () => { started++; } });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    const response = await fetch(`http://127.0.0.1:${server.address().port}/control`, { method: "POST",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ action: "script_check", purpose: "email_rebind", sha256: null }) });
    assert.equal(response.status, 409); assert.equal(started, 0);
  } finally { await new Promise(resolve => server.close(resolve)); }
});

function fakeLocator({ count = 0, visible = false, onClick = async () => {}, onFill = async () => {} } = {}) {
  const self = {
    count: async () => count,
    isVisible: async () => visible,
    waitFor: async () => {},
    first: () => self,
    or: () => self,
    click: onClick,
    fill: onFill,
    press: async () => {},
  };
  return self;
}

function fakeRebindPage(config = {}) {
  let currentUrl = config.initialUrl ?? "https://chatgpt.com/";
  const events = [];
  const challengeCount = config.challenge ? 1 : 0;
  const emailVisible = config.emailEntryVisible ?? true;
  const otpVisible = config.otpVisible ?? false;
  const emailInputVisible = config.emailInputVisible ?? true;
  const sendVisible = config.sendVisible ?? true;
  const page = {
    url: () => currentUrl,
    goto: async url => {
      events.push("goto");
      currentUrl = config.redirectUrl ?? url;
    },
    evaluate: async fn => {
      const source = String(fn);
      if (source.includes("innerText")) return config.bodyText ?? "";
      return config.session ?? old;
    },
    locator: selector => {
      if (selector.includes("challenges.cloudflare.com")) return fakeLocator({ count: challengeCount, visible: challengeCount > 0 });
      if (selector === '[role="dialog"]') return { getByText: () => fakeLocator({ count: 0, visible: false }) };
      if (selector === 'input[autocomplete="one-time-code"]') return fakeLocator({ count: otpVisible ? 1 : 0, visible: otpVisible });
      if (selector === 'input[type="email"]') {
        return fakeLocator({
          count: emailInputVisible ? 1 : 0,
          visible: emailInputVisible,
          onFill: async () => { events.push("fillTarget"); },
        });
      }
      return fakeLocator();
    },
    getByText: () => fakeLocator({
      count: emailVisible ? 1 : 0,
      visible: emailVisible,
      onClick: async () => { events.push("clickEmail"); },
    }),
    getByRole: (_role, options = {}) => {
      if (["Send verification email", "確認メールを送信", "发送验证邮件"].includes(options.name)) {
        return fakeLocator({
          count: sendVisible ? 1 : 0,
          visible: sendVisible,
          onClick: async () => { events.push("clickSend"); },
        });
      }
      return fakeLocator();
    },
  };
  return { page, events };
}

test("checkpoint runs immediately before send click and never before form validation", async () => {
  const { page, events } = fakeRebindPage();
  const state = { step: "login", submitted: false };
  const result = await rebindEmail(page, { email: old.email, password: "fixture-password" }, {
    signal: new AbortController().signal,
    locale: "en-US",
    targetEmail: target.email,
    state,
    submitted: new Set(),
    checkpoint: async () => {
      events.push("checkpoint");
      return false;
    },
    receiveCode: async () => null,
  });
  assert.deepEqual(events, ["goto", "clickEmail", "fillTarget", "checkpoint"]);
  assert.equal(state.submitted, false);
  assert.deepEqual(result, { status: "stopped" });
});

test("pre-submit abnormal flows close browser with failed status and exact reason without committing", async () => {
  const cases = [
    { name: "old email verification", config: { emailInputVisible: false, otpVisible: true }, expected: "old_email_verification_required" },
    { name: "challenge detected", config: { challenge: true }, expected: "challenge_detected" },
    { name: "unexpected redirect", config: { redirectUrl: "https://evil.example/login" }, expected: "unexpected_page" },
    { name: "missing account entry", config: { emailEntryVisible: false }, expected: "account_settings_unavailable" },
    { name: "missing email input", config: { emailInputVisible: false }, expected: "email_input_missing" },
    { name: "missing send button", config: { sendVisible: false }, expected: "send_button_missing" },
  ];
  for (const item of cases) {
    let closed = false;
    let committed = false;
    const { page } = fakeRebindPage(item.config);
    const control = createRebindingControl({
      page,
      account: { email: old.email, password: "fixture-password" },
      input: async () => {},
      close: async () => { closed = true; },
      script: {
        rebindEmail: async (p, a, o) => rebindEmail(p, a, {
          ...o,
          checkpoint: async identity => {
            committed = true;
            return o.checkpoint(identity);
          },
        }),
      },
      locale: "en-US",
      deadline: Date.now() + 30000,
      humanMs: 10000,
      target,
    });
    await control.command("start");
    const view = await waitFor(control, v => v.status === "failed");
    assert.equal(view.reason, item.expected, item.name);
    assert.equal(closed, true, item.name);
    assert.equal(committed, false, item.name);
    assert.equal(view.step, "login", item.name);
  }
});

test("post-submit abnormal_abort from script is ignored and stays in manual verification", async () => {
  let closed = false;
  const f = createRebindingControl({
    page: { url: () => "https://chatgpt.com/", evaluate: async () => old },
    account: { email: old.email, password: "fixture-password" },
    input: async () => {},
    close: async () => { closed = true; },
    script: {
      rebindEmail: async (_, __, o) => {
        await o.checkpoint(old);
        return { status: "abnormal_abort", reason: "old_email_verification_required" };
      },
    },
    locale: "en-US",
    deadline: Date.now() + 30000,
    humanMs: 10000,
    target,
  });
  await f.command("start");
  await waitFor(f, v => v.step === "awaiting_commit");
  await f.command("commit");
  const view = await waitFor(f, v => v.status === "waiting");
  assert.equal(closed, false);
  assert.equal(view.reason, "verification_required");
});
