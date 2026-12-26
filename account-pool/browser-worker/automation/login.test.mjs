// 复用 PR #4 的登录、账号归属、RFC 6238 与人工验证边界测试。
import test from 'node:test';
import assert from 'node:assert/strict';
import { parseCredential, totp, automateLogin, verifyResumableAccount } from './login.mjs';
const secret = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ';
const credential = { email: 'account@example.test', password: 'test-password', totpSecret: secret };

test('parses one credential record without executing or interpreting the export header', () => {
  assert.deepEqual(parseCredential('Export\naccount@example.test----test-password----'+secret), credential);
  assert.throws(() => parseCredential('a@example.test----p----'+secret+'\nb@example.test----p----'+secret));
  assert.throws(() => parseCredential('account@example.test----p----invalid secret'));
});
test('generates six digit SHA1 TOTP from RFC 6238 vectors', () => {
  assert.equal(totp(secret, 59_000), '287082');
  assert.equal(totp(secret, 1111111109_000), '081804');
  assert.equal(totp(secret, 1111111111_000), '050471');
});
test('hands a persistent Cloudflare challenge back to manual takeover instead of retrying forever', async () => {
  const page = {
    url: () => 'https://auth.openai.com/log-in',
    isClosed: () => false,
    title: async () => 'Just a moment...',
    evaluate: async () => true,
    getByRole: () => ({ isVisible: async () => false }),
    getByLabel: () => ({ isVisible: async () => false }),
    locator: () => ({ isVisible: async () => false }),
    getByText: () => ({ waitFor: async () => { throw new Error('absent'); } }),
  };
  const started = Date.now();
  assert.deepEqual(await automateLogin(page, credential, { timeoutMs: 30_000, challengeMs: 500 }), { status: 'verification_required' });
  assert.ok(Date.now() - started < 5_000);
});
function pageFixture(stages) {
  let position = 0;
  const filled = [];
  const clicked = [];
  const stage = () => stages[position];
  const locator = (role, name) => ({
    count: async () => role === 'textbox' && (name === stage().field ||
      (stage().path.endsWith('/log-in/password') && stage().emailInput !== false && name === (stage().emailLabel ?? 'Email address'))) ? 1 : 0,
    isVisible: async () => role === 'textbox' ? (name === stage().field || (stage().path.endsWith('/log-in/password') && name === (stage().emailLabel ?? 'Email address'))) : role === 'heading' ? (name instanceof RegExp ? name.test(stage().heading ?? '') : name === stage().heading) : role === 'button' && name === stage().buttonName,
    inputValue: async () => {
      if (stage().path.endsWith('/log-in/password') && name !== (stage().emailLabel ?? 'Email address')) throw new Error('no matching account field');
      return stage().email ?? credential.email;
    },
    fill: async (value) => filled.push({ name, value }),
    click: async () => {
      if (role === 'button' && stage().buttonName) {
        assert.ok(name instanceof RegExp ? name.test(stage().buttonName) : name === stage().buttonName);
      }
      clicked.push(stage().path); position = Math.min(position + 1, stages.length - 1);
    },
    press: async (key) => { assert.equal(key, 'Enter'); if (stage().requiresClick) return; clicked.push(stage().path); position = Math.min(position + 1, stages.length - 1); },
    first() { return this; },
  });
  const page = {
    url: () => (stage().origin ?? 'https://auth.openai.com') + stage().path,
    isClosed: () => false,
    title: async () => stage().title ?? 'Sign in to Codex with ChatGPT - OpenAI',
    getByRole: (role, options) => locator(role, options.name),
    getByLabel: (name) => locator('textbox', name instanceof RegExp ? name.test(stage().field) ? stage().field : name.test(stage().emailLabel ?? 'Email address') ? (stage().emailLabel ?? 'Email address') : name : name),
    locator: (selector) => locator('textbox', stage().emailInputType === 'email' && selector.includes('email') ? 'email-type' : stage().inputSelector === selector ? stage().field : 'absent'),
    getByText: (text) => ({ waitFor: async () => {
      if (stage().ambiguousEmail || stage().hideEmail || text !== (stage().email ?? credential.email)) throw new Error("not visible");
    } }),
  };
  return { page, filled, clicked };
}
test('fills email, password and authenticator code then stops before consent', async () => {
  const { page, filled, clicked } = pageFixture([
    { path: '/log-in', field: 'Email address' },
    { path: '/log-in/password', field: 'Password' },
    { path: '/mfa-challenge/test', field: 'One-time code', heading: 'Check your authenticator app' },
    { path: '/sign-in-with-chatgpt/codex/consent' },
  ]);
  assert.deepEqual(await automateLogin(page, credential, { now: () => 59_000, allowConsent: false }), { status: 'confirmation_required' });
  assert.deepEqual(filled, [{ name: 'Email address', value: credential.email }, { name: 'Password', value: credential.password }, { name: 'One-time code', value: '287082' }]);
  assert.equal(clicked.length, 3);
});
test('never sends credentials to another origin or a different account', async () => {
  for (const stage of [
    { origin: 'https://evil.example', path: '/log-in', field: 'Email address' },
    { path: '/log-in/password', field: 'Password', email: 'other@example.test' },
  ]) {
    const { page, filled, clicked } = pageFixture([stage]);
    const result = await automateLogin(page, credential);
    assert.ok(['verification_required', 'account_mismatch'].includes(result.status));
    assert.equal(filled.length, 0); assert.equal(clicked.length, 0);
  }
});

test('recognizes a typed email form when the provider label is not associated with the input', async () => {
  const { page, filled } = pageFixture([
    { path: '/log-in', field: 'email-type', emailInputType: 'email' },
    { path: '/email-verification' },
  ]);
  assert.equal((await automateLogin(page, credential)).status, 'verification_required');
  assert.deepEqual(filled, [{ name: 'email-type', value: credential.email }]);
});
test('does not treat emailed verification or CAPTCHA as an authenticator challenge', async () => {
  const { page, filled } = pageFixture([{ path: '/email-verification', field: 'One-time code', heading: 'Check your inbox' }]);
  assert.deepEqual(await automateLogin(page, credential), { status: 'verification_required' });
  assert.equal(filled.length, 0);
});
test('honors cancellation before filling any field', async () => {
  const { page, filled } = pageFixture([{ path: '/log-in', field: 'Email address' }]);
  const controller = new AbortController(); controller.abort();
  assert.deepEqual(await automateLogin(page, credential, { signal: controller.signal }), { status: 'stopped' });
  assert.equal(filled.length, 0);
});
test('authorizes by default after verifying the account and follows only the expected callback', async () => {
  const callback = 'http://127.0.0.1:1456/auth/callback?state=expected&code=test';
  const { page, clicked } = pageFixture([
    { path: '/sign-in-with-chatgpt/codex/consent' },
    { origin: 'http://127.0.0.1:1456', path: '/auth/callback?state=expected&code=test' },
  ]);
  assert.deepEqual(await automateLogin(page, credential, { callback }), { status: 'callback_received' });
  assert.equal(clicked.length, 1);
  const wrong = pageFixture([{ path: '/sign-in-with-chatgpt/codex/consent', email: 'other@example.test' }]);
  assert.equal((await automateLogin(wrong.page, credential, { callback })).status, 'account_mismatch');
  assert.equal(wrong.clicked.length, 0);
});
test('never reports callback success for a foreign state or an OAuth error', async () => {
  for (const path of ['/auth/callback?state=wrong&code=test', '/auth/callback?state=expected&error=access_denied']) {
    const { page } = pageFixture([{ origin: 'http://127.0.0.1:1456', path }]);
    assert.equal((await automateLogin(page, credential, { callback: 'http://127.0.0.1:1456/auth/callback?state=expected' })).status, 'verification_required');
  }
});

test('slow redirects and pause/resume cannot repeat a submitted form', async () => {
  const { page, clicked } = pageFixture([{ path: '/log-in', field: 'Email address', buttonName: 'Continue', requiresClick: true }]);
  const submitted = new Set();
  await automateLogin(page, credential, { submitted, timeoutMs: 20 });
  await automateLogin(page, credential, { submitted, timeoutMs: 20 });
  assert.equal(clicked.length, 1);
});

test('resume verifies the visible account again and never guesses an unknown challenge', async () => {
  const matching = pageFixture([{ path: '/sign-in-with-chatgpt/codex/consent' }]);
  assert.equal(await verifyResumableAccount(matching.page, credential), true);
  for (const stage of [
    { path: '/sign-in-with-chatgpt/codex/consent', email: 'other@example.test' },
    { path: '/log-in', field: 'Email address', email: 'other@example.test' },
    { path: '/captcha' },
    { origin: 'https://evil.example', path: '/log-in/password', field: 'Password' },
  ]) {
    assert.equal(await verifyResumableAccount(pageFixture([stage]).page, credential), false);
  }
});


test('submits the known email form with the observed Japanese continue button', async () => {
  const { page, filled, clicked } = pageFixture([
    { path: '/log-in', field: 'Email address', requiresClick: true, buttonName: '続行' },
    { origin: 'http://127.0.0.1:1456', path: '/auth/callback?state=expected&code=test' },
  ]);
  assert.equal((await automateLogin(page, credential, { locale: 'ja-JP', timeoutMs: 30, callback: 'http://127.0.0.1:1456/auth/callback?state=expected' })).status, 'callback_received');
  assert.deepEqual(filled, [{ name: 'Email address', value: credential.email }]);
  assert.deepEqual(clicked, ['/log-in']);
});


test('fills the observed Japanese password field and checks the account before submitting', async () => {
  const { page, filled, clicked } = pageFixture([
    { path: '/log-in/password', field: 'パスワード', emailLabel: 'メールアドレス', inputSelector: 'input[type="password"]', buttonName: '続行' },
    { path: '/email-verification' },
  ]);
  assert.equal((await automateLogin(page, credential, { locale: 'ja-JP', timeoutMs: 20 })).status, 'verification_required');
  assert.deepEqual(filled, [{ name: 'パスワード', value: credential.password }]);
  assert.deepEqual(clicked, ['/log-in/password']);
  const wrong = pageFixture([
    { path: '/log-in/password', field: 'パスワード', emailLabel: 'メールアドレス', inputSelector: 'input[type="password"]', email: 'other@example.test', buttonName: '続行' },
  ]);
  assert.equal((await automateLogin(wrong.page, credential, { locale: 'ja-JP', timeoutMs: 20 })).status, 'account_mismatch');
  assert.equal(wrong.filled.length, 0);
});


for (const [locale, emailLabel, passwordLabel, otpHeading, continueLabel] of [
  ['zh-CN', '电子邮件地址', '密码', '检查你的身份验证器应用', '继续'],
  ['zh-TW', '電子郵件地址', '密碼', '檢查您的驗證器應用程式', '繼續'],
  ['ja-JP', 'メールアドレス', 'パスワード', '認証アプリを確認してください', '続行'],
  ['ko-KR', '이메일 주소', '비밀번호', '인증 앱을 확인하세요', '계속'],
  ['fr-FR', 'Adresse e-mail', 'Mot de passe', 'Vérifiez votre application d’authentification', 'Continuer'],
  ['de-DE', 'E-Mail-Adresse', 'Passwort', 'Überprüfe deine Authentifizierungs-App', 'Weiter'],
  ['es-ES', 'Correo electrónico', 'Contraseña', 'Revisa tu aplicación de autenticación', 'Continuar'],
  ['pt-BR', 'Endereço de e-mail', 'Senha', 'Confira seu aplicativo autenticador', 'Continuar'],
]) {
  test(`stable form fields complete ${locale} login using the correct localized form`, async () => {
    const { page, filled, clicked } = pageFixture([
      { path: '/log-in', field: 'email-type', emailInputType: 'email', buttonName: continueLabel },
      { path: '/log-in/password', field: passwordLabel, emailLabel, inputSelector: 'input[type="password"]', buttonName: continueLabel },
      { path: '/mfa-challenge/test', field: 'otp-type', inputSelector: 'input[autocomplete="one-time-code"]', heading: otpHeading, buttonName: continueLabel },
      { path: '/sign-in-with-chatgpt/codex/consent' },
    ]);
    assert.equal((await automateLogin(page, credential, { locale, now: () => 59_000, allowConsent: false, timeoutMs: 30 })).status, 'confirmation_required');
    assert.deepEqual(filled.map(x => x.value), [credential.email, credential.password, '287082']);
    assert.equal(clicked.length, 3);
  });
}

test('an MFA email challenge is never mistaken for an authenticator form', async () => {
  const { page, filled } = pageFixture([{ path: '/mfa-challenge/test', field: 'otp-type', inputSelector: 'input[autocomplete="one-time-code"]', heading: 'Check your inbox' }]);
  assert.equal((await automateLogin(page, credential, { timeoutMs: 20 })).status, 'verification_required');
  assert.equal(filled.length, 0);
});


test('localized consent retains the bound account, Codex app and one-time callback checks', async () => {
  const callback = 'http://127.0.0.1:1456/auth/callback?state=expected';
  const { page, clicked } = pageFixture([
    { path: '/sign-in-with-chatgpt/codex/consent', title: 'Se connecter à Codex avec ChatGPT - OpenAI', buttonName: 'Continuer' },
    { origin: 'http://127.0.0.1:1456', path: '/auth/callback?state=expected&code=test' },
  ]);
  assert.equal((await automateLogin(page, credential, { locale: 'fr-FR', callback })).status, 'callback_received');
  assert.equal(clicked.length, 1);
  const wrongApp = pageFixture([{ path: '/sign-in-with-chatgpt/codex/consent', title: 'Other app - OpenAI' }]);
  assert.equal((await automateLogin(wrongApp.page, credential, { callback })).status, 'verification_required');
  assert.equal(wrongApp.clicked.length, 0);
});


test('Japanese MFA without an account label requires the preceding password account proof', async () => {
  const mfa = { path: '/mfa-challenge/test', field: 'ワンタイムコード', heading: '認証アプリを確認してください', hideEmail: true };
  const { page, filled } = pageFixture([
    { path: '/log-in/password', field: 'パスワード', emailLabel: 'メールアドレス', inputSelector: 'input[type="password"]' },
    mfa, { path: '/email-verification' },
  ]);
  assert.equal((await automateLogin(page, credential, { locale: 'ja-JP', now: () => 59_000, timeoutMs: 30 })).status, 'verification_required');
  assert.deepEqual(filled.map(x => x.value), [credential.password, '287082']);
  const unbound = pageFixture([mfa]);
  assert.equal((await automateLogin(unbound.page, credential, { locale: 'ja-JP', timeoutMs: 30 })).status, 'verification_required');
  assert.equal(unbound.filled.length, 0);
});


for (const prefix of ['ja-JP', 'pt-BR', 'zh-Hant-TW', 'ru-RU', 'tr-TR', 'uk-UA']) {
  test(`normalizes ${prefix} login and password routes without relaxing callback validation`, async () => {
    const callback = 'http://127.0.0.1:1456/auth/callback?state=expected';
    const { page, filled } = pageFixture([
      { path: `/${prefix}/log-in`, field: 'Email address' },
      { path: `/${prefix}/log-in/password`, field: 'Password' },
      { origin: 'http://127.0.0.1:1456', path: '/auth/callback?state=expected&code=fixture' },
    ]);
    assert.equal((await automateLogin(page, credential, { callback, locale: prefix })).status, 'callback_received');
    assert.equal(filled.length, 2);
  });
}

test('password-page account text supports login and resume only when identity is unambiguous', async () => {
  const callback = 'http://127.0.0.1:1456/auth/callback?state=expected';
  for (const flags of [{}, { hideEmail: true }, { ambiguousEmail: true }, { email: 'other@example.test' }]) {
    const { page, filled } = pageFixture([
      { path: '/ja-JP/log-in/password', field: 'Password', emailInput: false, ...flags },
      { origin: 'http://127.0.0.1:1456', path: '/auth/callback?state=expected&code=fixture' },
    ]);
    const expected = Object.keys(flags).length === 0;
    assert.equal(await verifyResumableAccount(page, credential, { locale: 'ja-JP' }), expected);
    const result = await automateLogin(page, credential, { callback, locale: 'ja-JP' });
    assert.equal(result.status === 'callback_received', expected);
    assert.equal(filled.length, expected ? 1 : 0);
  }
});

test('a conflicting email field cannot be overridden by a matching label elsewhere', async () => {
  const { page, filled } = pageFixture([{ path: '/log-in/password', field: 'Password', email: 'other@example.test' }]);
  page.getByText = () => ({ waitFor: async () => {} });
  assert.equal((await automateLogin(page, credential)).status, 'account_mismatch');
  assert.equal(await verifyResumableAccount(page, credential), false);
  assert.equal(filled.length, 0);
});

test('changing language on the same email step does not replay an already submitted form', async () => {
  const submitted = new Set();
  const first = pageFixture([{ path: '/ja-JP/log-in', field: 'Email address', buttonName: 'Continue' },
    { path: '/email-verification' }]);
  await automateLogin(first.page, credential, { submitted });
  const second = pageFixture([{ path: '/en-US/log-in', field: 'Email address' }]);
  await automateLogin(second.page, credential, { submitted, timeoutMs: 1 });
  assert.equal(first.clicked.length, 1);
  assert.equal(second.clicked.length, 0);
});

test('localized external origins and localized callback paths are never accepted', async () => {
  for (const stage of [
    { origin: 'https://auth.openai.com.evil.test', path: '/ja-JP/log-in', field: 'Email address' },
    { origin: 'http://127.0.0.1:1456', path: '/ja-JP/auth/callback?state=expected&code=fixture' },
  ]) {
    const { page, filled } = pageFixture([stage]);
    const result = await automateLogin(page, credential, { callback: 'http://127.0.0.1:1456/auth/callback?state=expected' });
    assert.equal(result.status, 'verification_required');
    assert.equal(filled.length, 0);
  }
});


for (const [locale, email, code, heading, button, inbox] of [
  ['ru-RU', 'Адрес электронной почты', 'Одноразовый код', 'Откройте приложение-аутентификатор', 'Продолжить', 'Проверьте свою электронную почту'],
  ['tr-TR', 'E-posta adresi', 'Tek kullanımlık kod', 'Kimlik doğrulama uygulamanızı kontrol edin', 'Devam et', 'E-postanızı kontrol edin'],
  ['uk-UA', 'Електронна адреса', 'Одноразовий код', 'Перевірте застосунок-автентифікатор', 'Продовжити', 'Перевірте свою електронну пошту'],
]) {
  test(`${locale} completes localized MFA and consent without changing account or callback checks`, async () => {
    const callback = 'http://127.0.0.1:1456/auth/callback?state=expected';
    const { page, filled, clicked } = pageFixture([
      { path: `/${locale}/log-in`, field: email, buttonName: button, requiresClick: true },
      { path: `/${locale}/log-in/password`, field: 'password-type', inputSelector: 'input[type="password"]', emailLabel: email, buttonName: button, requiresClick: true },
      { path: `/${locale}/mfa-challenge/test`, field: code, heading, buttonName: button, requiresClick: true },
      { path: `/${locale}/sign-in-with-chatgpt/codex/consent`, buttonName: button },
      { origin: 'http://127.0.0.1:1456', path: '/auth/callback?state=expected&code=fixture' },
    ]);
    assert.equal((await automateLogin(page, credential, { callback, locale, now: () => 59_000, timeoutMs: 500 })).status, 'callback_received');
    assert.deepEqual(filled.map(item => item.value), [credential.email, credential.password, '287082']);
    assert.equal(clicked.length, 4);
  });
  test(`${locale} never supplies TOTP to email verification or an unbound MFA account`, async () => {
    for (const stage of [{ heading: inbox }, { heading, hideEmail: true }]) {
      const { page, filled, clicked } = pageFixture([{ path: `/${locale}/mfa-challenge/test`, field: code, buttonName: button, ...stage }]);
      assert.equal((await automateLogin(page, credential, { locale, timeoutMs: 500 })).status, 'verification_required');
      assert.equal(filled.length, 0);
      assert.equal(clicked.length, 0);
    }
  });
}

for (const action of ['fill', 'click', 'press']) {
  for (const name of ['TimeoutError', 'Error']) {
    test(`${action} ${name} is reported safely without repeating a failed submission`, async () => {
      let calls = 0;
      const submitted = new Set();
      const locator = {
        isVisible: async () => true,
        fill: async () => {
          if (action === 'fill') { calls++; throw Object.assign(new Error('PRIVATE credential selector URL'), { name }); }
        },
        press: async () => { calls++; throw Object.assign(new Error('PRIVATE credential selector URL'), { name }); },
      };
      const page = {
        url: () => 'https://auth.openai.com/log-in', isClosed: () => false, evaluate: async () => false,
        getByLabel: () => locator,
        getByRole: () => ({ isVisible: async () => action !== 'press', click: async () => {
          calls++; throw Object.assign(new Error('PRIVATE credential selector URL'), { name });
        } }),
      };
      const result = await automateLogin(page, credential, { submitted });
      assert.deepEqual(result, { status: 'verification_required', diagnostic: { step: 'email',
        reason: `form_${action === 'fill' ? 'fill' : 'submit'}_${name === 'TimeoutError' ? 'timeout' : 'failed'}`, http_status: null } });
      assert.equal(calls, 1);
      assert.equal(submitted.has('/log-in'), action !== 'fill');
      assert.equal(JSON.stringify(result).includes('PRIVATE'), false);
    });
  }
}

test('a failed consent click keeps its stage and cannot be automatically replayed', async () => {
  let calls = 0;
  const submitted = new Set();
  const page = {
    url: () => 'https://auth.openai.com/ja-JP/sign-in-with-chatgpt/codex/consent', isClosed: () => false,
    title: async () => 'Codex ChatGPT - OpenAI', evaluate: async () => false,
    getByText: () => ({ waitFor: async () => {} }),
    getByRole: () => ({ isVisible: async () => true, click: async () => {
      calls++; throw Object.assign(new Error('PRIVATE'), { name: 'TimeoutError' });
    } }),
  };
  const result = await automateLogin(page, credential, { callback: 'http://localhost:1456/auth/callback?state=fixture', submitted });
  assert.deepEqual(result, { status: 'verification_required', diagnostic: { step: 'consent', reason: 'form_submit_timeout', http_status: null } });
  assert.equal(calls, 1);
  assert.equal(submitted.has('/sign-in-with-chatgpt/codex/consent'), true);
});


for (const selection of ["input", "button"]) {
  for (const name of ["Error", "TimeoutError"]) {
    test(`${selection} selector ${name} keeps a safe reason without marking an unattempted submission`, async () => {
      const submitted = new Set();
      let fills = 0;
      const fail = async () => { throw Object.assign(new Error("PRIVATE selector strict mode violation"), { name }); };
      const page = {
        url: () => 'https://auth.openai.com/log-in', isClosed: () => false, evaluate: async () => false,
        getByLabel: () => ({ isVisible: selection === "input" ? fail : async () => true, fill: async () => { fills++; } }),
        getByRole: () => ({ isVisible: fail }),
      };
      const result = await automateLogin(page, credential, { submitted });
      assert.deepEqual(result, { status: "verification_required", diagnostic: { step: "email",
        reason: `form_${selection === "input" ? "fill" : "submit"}_${name === "TimeoutError" ? "timeout" : "failed"}`, http_status: null } });
      assert.equal(fills, selection === "input" ? 0 : 1);
      assert.equal(submitted.size, 0);
      assert.equal(JSON.stringify(result).includes("PRIVATE"), false);
    });
  }
}

test('inline alert errors stop automation promptly and /log-in allows resume only when email input is blank', async () => {
  const alertPage = {
    url: () => 'https://auth.openai.com/log-in/password',
    isClosed: () => false,
    evaluate: async () => false,
    locator: (sel) => ({
      first: () => ({
        isVisible: async () => sel === '[role="alert"]',
        innerText: async () => 'Incorrect password or too many attempts',
      }),
    }),
  };
  const started = Date.now();
  const alertResult = await automateLogin(alertPage, credential, { timeoutMs: 30_000 });
  assert.equal(alertResult.status, 'verification_required');
  assert.ok(Date.now() - started < 2_000);

  const loginEmpty = {
    url: () => 'https://auth.openai.com/log-in',
    evaluate: async () => false,
    locator: (sel) => ({
      first: () => ({
        isVisible: async () => sel.includes('email'),
        inputValue: async () => '',
      }),
    }),
    getByLabel: () => ({ first: () => ({ isVisible: async () => false }) }),
  };
  assert.equal(await verifyResumableAccount(loginEmpty, credential), true);

  const loginOther = {
    url: () => 'https://auth.openai.com/log-in',
    evaluate: async () => false,
    locator: (sel) => ({
      first: () => ({
        isVisible: async () => sel.includes('email'),
        inputValue: async () => 'other@example.test',
      }),
    }),
    getByLabel: () => ({ first: () => ({ isVisible: async () => false }) }),
  };
  assert.equal(await verifyResumableAccount(loginOther, credential), false);
});

test('supports unified /log-in-or-create-account and /u/login/* routes with canonical dedupe', async () => {
  const callback = 'http://127.0.0.1:1456/auth/callback?state=expected';
  const { page, filled, clicked } = pageFixture([
    { path: '/log-in-or-create-account', field: 'email-type', emailInputType: 'email' },
    { path: '/u/login/password', field: 'Password' },
    { origin: 'http://127.0.0.1:1456', path: '/auth/callback?state=expected&code=ok' },
  ]);
  const submitted = new Set();
  assert.equal((await automateLogin(page, credential, { callback, submitted })).status, 'callback_received');
  assert.deepEqual(filled.map((item) => item.value), [credential.email, credential.password]);
  assert.equal(clicked.length, 2);
  assert.equal(submitted.has('/log-in'), true);
  assert.equal(submitted.has('/log-in/password'), true);
});

test('skips hidden duplicate inputs and falls back to unique submit button only on form steps', async () => {
  const filled = [];
  const clicked = [];
  let stage = 'email';
  const makeHiddenVisible = (valSetter) => ({
    count: async () => 2,
    nth: (idx) => ({
      isVisible: async () => idx === 1,
      fill: async (val) => valSetter(val, idx),
    }),
  });
  const empty = () => ({ count: async () => 0, isVisible: async () => false });
  const absentPage = {
    url: () => stage === 'email'
      ? 'https://auth.openai.com/u/login/identifier'
      : 'http://127.0.0.1:1456/auth/callback?state=expected&code=yes',
    isClosed: () => false,
    evaluate: async () => false,
    getByLabel: () => empty(),
    getByRole: () => empty(),
    getByText: () => ({ waitFor: async () => { throw new Error('absent'); } }),
    locator: (sel) => {
      if (stage === 'email' && sel === 'input[autocomplete="username"]') {
        return makeHiddenVisible((value, idx) => filled.push({ value, idx }));
      }
      if (stage === 'email' && sel === 'button[type="submit"], input[type="submit"]') {
        return {
          count: async () => 1,
          isVisible: async () => true,
          click: async () => { clicked.push('submit'); stage = 'done'; },
        };
      }
      return empty();
    },
  };
  const result = await automateLogin(absentPage, credential, { callback: 'http://127.0.0.1:1456/auth/callback?state=expected' });
  assert.equal(result.status, 'callback_received');
  assert.deepEqual(filled, [{ value: credential.email, idx: 1 }]);
  assert.deepEqual(clicked, ['submit']);
});

test('matches lowercase page text when credential email uses mixed case', async () => {
  const mixed = { ...credential, email: 'Account@Example.test' };
  const lowerOnlyPage = {
    url: () => 'https://auth.openai.com/log-in/password',
    isClosed: () => false,
    evaluate: async () => false,
    getByLabel: (name) => ({
      count: async () => name === 'Password' ? 1 : 0,
      isVisible: async () => name === 'Password',
      fill: async () => {},
    }),
    getByRole: () => ({ count: async () => 0, isVisible: async () => false }),
    locator: (sel) => ({
      count: async () => sel.includes('password') ? 1 : 0,
      isVisible: async () => sel.includes('password'),
      fill: async () => {},
      press: async () => {},
    }),
    getByText: (txt) => ({
      waitFor: async () => {
        if (txt !== 'account@example.test') throw new Error('case mismatch');
      },
    }),
  };
  assert.equal(await verifyResumableAccount(lowerOnlyPage, mixed), true);
});

test('verifyResumableAccount allows same-account /log-in input, rejects challenges, and accepts valid callbacks', async () => {
  const callback = 'http://127.0.0.1:1456/auth/callback?state=expected';
  const chinesePrefilled = {
    url: () => 'https://auth.openai.com/zh-CN/log-in',
    evaluate: async () => false,
    locator: () => ({ count: async () => 0, isVisible: async () => false }),
    getByLabel: (label) => ({
      count: async () => label === '邮箱地址' ? 1 : 0,
      isVisible: async () => label === '邮箱地址',
      inputValue: async () => 'ACCOUNT@example.test',
    }),
  };
  assert.equal(await verifyResumableAccount(chinesePrefilled, credential, { locale: 'zh-CN', callback }), true);

  const challenged = {
    url: () => 'https://auth.openai.com/log-in-or-create-account',
    evaluate: async () => true,
    locator: () => ({ count: async () => 0, isVisible: async () => false }),
    getByLabel: () => ({ count: async () => 0, isVisible: async () => false }),
  };
  assert.equal(await verifyResumableAccount(challenged, credential, { callback }), false);

  const completedCallback = { url: () => 'http://127.0.0.1:1456/auth/callback?state=expected&code=abc' };
  assert.equal(await verifyResumableAccount(completedCallback, credential, { callback }), true);

  const wrongCallback = { url: () => 'http://127.0.0.1:1456/auth/callback?state=wrong&code=abc' };
  assert.equal(await verifyResumableAccount(wrongCallback, credential, { callback }), false);
});

test('fills single and 6-box email verification code once and continues to callback', async () => {
  const callback = 'http://127.0.0.1:1456/auth/callback?state=expected&code=ok';
  const single = pageFixture([
    { path: '/email-verification', field: 'One-time code', heading: 'Check your inbox' },
    { path: '/sign-in-with-chatgpt/codex/consent' },
    { origin: 'http://127.0.0.1:1456', path: '/auth/callback?state=expected&code=ok' },
  ]);
  const submitted = new Set();
  const singleResult = await automateLogin(single.page, credential, { callback, submitted, emailCode: '654321' });
  assert.deepEqual(singleResult, { status: 'callback_received' });
  assert.deepEqual(single.filled, [{ name: 'One-time code', value: '654321' }]);
  assert.equal(submitted.has('email_verification'), true);

  // Re-entering /email-verification after submitting must stop after grace timeout without re-filling.
  const repeated = pageFixture([
    { path: '/email-verification', field: 'One-time code', heading: 'Check your inbox' },
  ]);
  const repeatResult = await automateLogin(repeated.page, credential, {
    callback, submitted, emailCode: '654321', emailSubmitGraceMs: 0,
  });
  assert.deepEqual(repeatResult, { status: 'verification_required' });
  assert.equal(repeated.filled.length, 0);

  // 6 separate single-character OTP inputs.
  let stageIndex = 0;
  const splitFilled = [];
  const box = (idx) => ({
    isVisible: async () => true,
    fill: async (val) => splitFilled.push({ idx, val }),
    press: async (key) => { assert.equal(key, 'Enter'); stageIndex = 1; },
  });
  const splitPage = {
    url: () => stageIndex === 0 ? 'https://auth.openai.com/email-verification' : callback,
    isClosed: () => false,
    title: async () => 'Sign in to Codex with ChatGPT - OpenAI',
    evaluate: async () => false,
    getByRole: () => ({ count: async () => 0, isVisible: async () => false }),
    getByLabel: () => ({ count: async () => 0, isVisible: async () => false }),
    locator: (selector) => selector === 'input[autocomplete="one-time-code"]'
      ? { count: async () => 6, nth: (idx) => box(idx) }
      : { count: async () => 0, isVisible: async () => false },
    getByText: () => ({ waitFor: async () => {} }),
  };
  assert.deepEqual(
    await automateLogin(splitPage, credential, { callback, emailCode: '123456' }),
    { status: 'callback_received' },
  );
  assert.deepEqual(splitFilled, [
    { idx: 0, val: '1' }, { idx: 1, val: '2' }, { idx: 2, val: '3' },
    { idx: 3, val: '4' }, { idx: 4, val: '5' }, { idx: 5, val: '6' },
  ]);
});

test('never fills emailCode outside email verification or when inline auth error is present', async () => {
  const login = pageFixture([{ path: '/log-in', field: 'Email address' }, { path: '/email-verification' }]);
  await automateLogin(login.page, credential, { emailCode: '123456' });
  assert.deepEqual(login.filled, [{ name: 'Email address', value: credential.email }]);

  const errored = pageFixture([{ path: '/email-verification', field: 'One-time code', heading: 'Check your inbox' }]);
  errored.page.evaluate = async () => true;
  assert.deepEqual(await automateLogin(errored.page, credential, { emailCode: '123456' }), { status: 'verification_required' });
  assert.equal(errored.filled.length, 0);
});
