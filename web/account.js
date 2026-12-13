// 계정 보안 화면: 이메일(비밀번호 찾기용)과 2단계 인증(TOTP) 켜기·끄기.
// 비밀과 복구 코드는 이 화면 안에서만 보여 주고 어디에도 저장하지 않는다.

import { $, api, clear, el, mountChrome, openAccountSheet, toast, whoAmI } from "/static/common.js";

const state = { me: null, setup: null, recovery: null };

function field(id, label, input, hint) {
  return el("div", { class: "login-row" }, el("label", { for: id, text: label }), input, hint ? el("p", { class: "small muted", text: hint }) : null);
}

function input(id, props = {}) {
  return el("input", { id, class: "login-input", autocapitalize: "none", spellcheck: "false", ...props });
}

// 서버가 알려 준 오류 글을 칸 아래에 보인다.
async function submitWith(button, error, action) {
  button.disabled = true;
  error.textContent = "";
  try {
    await action();
  } catch (failure) {
    error.textContent = failure.message;
  } finally {
    button.disabled = false;
  }
}

async function copy(text, label) {
  try {
    await navigator.clipboard.writeText(text);
    toast(`${label}을 복사했습니다.`);
  } catch {
    toast("복사하지 못했습니다. 글을 직접 선택해 복사해 주세요.");
  }
}

// ---- 이메일 -------------------------------------------------------------------------

function emailPanel() {
  const security = state.me.security || {};
  const email = input("acct-email", { type: "email", autocomplete: "email", maxlength: "254" });
  const password = input("acct-email-password", { type: "password", autocomplete: "current-password" });
  const error = el("p", { class: "login-error", id: "acct-email-error", role: "alert" });
  const save = el("button", { class: "btn btn-primary", type: "submit", id: "acct-email-save", text: "저장" });
  const remove = el("button", { class: "btn", type: "button", id: "acct-email-clear", text: "주소 지우기" });
  const form = el("form", { class: "login-form", id: "acct-email-form" }, field("acct-email", "새 이메일 주소", email), field("acct-email-password", "지금 비밀번호", password), error, el("div", { class: "msg-actions" }, save, security.email_hint ? remove : null));

  const send = (value) =>
    submitWith(save, error, async () => {
      state.me = await api("/v1/auth/email", { method: "PUT", body: { email: value, current_password: password.value } });
      toast(value ? "이메일 주소를 저장했습니다." : "이메일 주소를 지웠습니다.");
      render();
    });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!email.value.trim()) {
      error.textContent = "저장할 주소를 넣거나, 지우려면 '주소 지우기'를 누르세요.";
      return;
    }
    send(email.value.trim());
  });
  remove.addEventListener("click", () => send(null));

  return el(
    "section",
    { class: "panel acct-panel", id: "acct-email-panel" },
    el("div", { class: "acct-title" }, el("h2", { text: "이메일" }), security.email_hint ? el("span", { class: "pill pill-ok", id: "acct-email-state", text: `등록됨 · ${security.email_hint}` }) : el("span", { class: "pill", id: "acct-email-state", text: "등록 안 됨" })),
    el("p", { class: "small muted", text: state.me.password_reset_available ? "비밀번호를 잊었을 때 재설정 메일을 받는 데만 씁니다." : "이 서버는 메일을 보내도록 설정되어 있지 않아 지금은 비밀번호 찾기를 쓸 수 없습니다. 주소는 저장해 둘 수 있습니다." }),
    form,
  );
}

// ---- 2단계 인증 ---------------------------------------------------------------------

function totpPanel() {
  const security = state.me.security || {};
  const panel = el("section", { class: "panel acct-panel", id: "acct-totp-panel" });
  panel.append(el("div", { class: "acct-title" }, el("h2", { text: "2단계 인증" }), security.totp_enabled ? el("span", { class: "pill pill-ok", id: "acct-totp-state", text: "켜짐" }) : el("span", { class: "pill", id: "acct-totp-state", text: "꺼짐" })));
  if (state.recovery) panel.append(recoveryBlock());
  else if (security.totp_enabled) panel.append(disableForm());
  else panel.append(state.setup ? confirmForm() : startForm());
  return panel;
}

function startForm() {
  const password = input("acct-totp-password", { type: "password", autocomplete: "current-password" });
  const error = el("p", { class: "login-error", id: "acct-totp-error", role: "alert" });
  const button = el("button", { class: "btn btn-primary", type: "submit", id: "acct-totp-start", text: "설정 시작" });
  const form = el("form", { class: "login-form", id: "acct-totp-start-form" }, el("p", { class: "small muted", text: "로그인할 때 비밀번호에 더해 인증 앱(구글 OTP, 마이크로소프트 인증기, 1Password 등)의 6자리 코드를 받습니다." }), field("acct-totp-password", "지금 비밀번호", password), error, el("div", { class: "msg-actions" }, button));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitWith(button, error, async () => {
      state.setup = await api("/v1/auth/totp/setup", { method: "POST", body: { password: password.value } });
      render();
      $("#acct-totp-code").focus();
    });
  });
  return form;
}

function confirmForm() {
  const { secret, otpauth_uri: uri } = state.setup;
  const code = input("acct-totp-code", { type: "text", inputmode: "numeric", autocomplete: "one-time-code", maxlength: "10" });
  const error = el("p", { class: "login-error", id: "acct-totp-error", role: "alert" });
  const button = el("button", { class: "btn btn-primary", type: "submit", id: "acct-totp-enable", text: "켜기" });
  const form = el(
    "form",
    { class: "login-form", id: "acct-totp-confirm-form" },
    el("p", { class: "small", text: "1. 인증 앱에서 새 계정을 만들고 아래 비밀 키를 넣습니다(시간 기준, 6자리, 30초). 앱이 주소(otpauth)를 받으면 그 주소를 붙여 넣어도 됩니다." }),
    el("div", { class: "secret-row" }, el("span", { class: "small muted", text: "비밀 키" }), el("code", { class: "secret", id: "acct-totp-secret", text: secret }), el("button", { class: "btn btn-s", type: "button", onclick: () => copy(secret, "비밀 키"), text: "복사" })),
    el("div", { class: "secret-row" }, el("span", { class: "small muted", text: "otpauth 주소" }), el("code", { class: "secret", id: "acct-totp-uri", text: uri }), el("button", { class: "btn btn-s", type: "button", onclick: () => copy(uri, "주소"), text: "복사" })),
    el("p", { class: "small", text: "2. 앱에 보이는 6자리 코드를 넣어 확인합니다. 확인하기 전에는 켜지지 않습니다." }),
    field("acct-totp-code", "인증 코드", code),
    error,
    el("div", { class: "msg-actions" }, button, el("button", { class: "btn btn-quiet", type: "button", id: "acct-totp-cancel", onclick: () => { state.setup = null; render(); }, text: "취소" })),
  );
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitWith(button, error, async () => {
      const done = await api("/v1/auth/totp/enable", { method: "POST", body: { code: code.value } });
      state.setup = null;
      state.recovery = done.recovery_codes;
      state.me = await whoAmI();
      render();
    });
  });
  return form;
}

function recoveryBlock() {
  const codes = state.recovery;
  return el(
    "div",
    { class: "login-form", id: "acct-recovery" },
    el("p", { class: "acct-warn", text: "2단계 인증을 켰습니다. 아래 복구 코드는 지금만 보입니다. 인증 앱을 잃어버렸을 때 한 개씩 한 번만 쓸 수 있으니 따로 적어 두세요." }),
    el("ul", { class: "recovery-list", id: "acct-recovery-codes" }, codes.map((code) => el("li", {}, el("code", { text: code })))),
    el("div", { class: "msg-actions" }, el("button", { class: "btn", type: "button", onclick: () => copy(codes.join("\n"), "복구 코드"), text: "모두 복사" }), el("button", { class: "btn btn-primary", type: "button", id: "acct-recovery-done", onclick: () => { state.recovery = null; render(); }, text: "적어 두었습니다" })),
  );
}

function disableForm() {
  const password = input("acct-totp-off-password", { type: "password", autocomplete: "current-password" });
  const code = input("acct-totp-off-code", { type: "text", inputmode: "numeric", autocomplete: "one-time-code", maxlength: "32" });
  const error = el("p", { class: "login-error", id: "acct-totp-error", role: "alert" });
  const button = el("button", { class: "btn btn-coral", type: "submit", id: "acct-totp-disable", text: "2단계 인증 끄기" });
  const form = el("form", { class: "login-form", id: "acct-totp-disable-form" }, el("p", { class: "small muted", text: "끄려면 비밀번호와 인증 앱의 6자리 코드(또는 복구 코드 한 개)가 모두 필요합니다. 끄면 남은 복구 코드는 지워집니다." }), field("acct-totp-off-password", "지금 비밀번호", password), field("acct-totp-off-code", "인증 코드", code), error, el("div", { class: "msg-actions" }, button));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitWith(button, error, async () => {
      await api("/v1/auth/totp/disable", { method: "POST", body: { password: password.value, code: code.value } });
      state.me = await whoAmI();
      toast("2단계 인증을 껐습니다.");
      render();
    });
  });
  return form;
}

// ---- 화면 ---------------------------------------------------------------------------

function render() {
  const body = clear($("#acct-body"));
  const me = state.me;
  if (!me || !me.account) {
    $("#acct-who").textContent = "로그인해야 볼 수 있습니다.";
    body.append(el("div", { class: "msg-actions" }, el("button", { class: "btn btn-primary", type: "button", id: "acct-login", onclick: () => openAccountSheet({ signup: me ? me.signup_available : false, onDone: async (next) => { state.me = next; render(); } }), text: "로그인" })));
    return;
  }
  $("#acct-who").textContent = `${me.role_label} 계정 ${me.account.username}`;
  if (me.security && me.security.totp_setup_needed) {
    body.append(el("p", { class: "acct-warn", id: "acct-needed", text: "이 서버는 상담원·관리자 계정에 2단계 인증을 요구합니다. 아래에서 설정해 주세요." }));
  }
  body.append(totpPanel(), emailPanel());
}

async function init() {
  await mountChrome("account");
  state.me = await whoAmI();
  render();
}

init();
