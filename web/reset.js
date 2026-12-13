// 비밀번호 찾기: 메일 요청 폼, 그리고 메일 링크(/reset#token=…)로 열면 새 비밀번호 폼.
// 토큰은 주소의 # 뒤에 있어 서버 접속 기록에 남지 않는다. 읽은 뒤 주소창에서도 지운다.

import { $, api, clear, el, mountChrome, whoAmI } from "/static/common.js";

function readToken() {
  const token = new URLSearchParams(location.hash.slice(1)).get("token") || "";
  if (token) history.replaceState(null, "", location.pathname);
  return token;
}

function field(id, label, input, hint) {
  return el("div", { class: "login-row" }, el("label", { for: id, text: label }), input, hint ? el("p", { class: "small muted", text: hint }) : null);
}

function requestForm(body) {
  const email = el("input", { id: "reset-email", class: "login-input", type: "email", autocomplete: "email", autocapitalize: "none", spellcheck: "false", maxlength: "254", required: true });
  const error = el("p", { class: "login-error", id: "reset-error", role: "alert" });
  const done = el("p", { class: "acct-ok hidden", id: "reset-done", role: "status" });
  const button = el("button", { class: "btn btn-primary", type: "submit", id: "reset-send", text: "재설정 메일 보내기" });
  const form = el(
    "form",
    { class: "login-form", id: "reset-request-form" },
    el("p", { class: "muted", text: "가입할 때 적은 이메일 주소를 넣으면 재설정 링크를 보냅니다. 링크는 30분 안에 한 번만 쓸 수 있습니다." }),
    field("reset-email", "이메일 주소", email),
    error,
    done,
    el("div", { class: "msg-actions" }, button, el("a", { class: "btn btn-quiet", href: "/", text: "처음으로" })),
  );
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    error.textContent = "";
    try {
      const result = await api("/v1/auth/password-reset/request", { method: "POST", body: { email: email.value } });
      done.textContent = result.message;
      done.classList.remove("hidden");
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      button.disabled = false;
    }
  });
  body.append(form);
}

function confirmForm(body, token) {
  const first = el("input", { id: "reset-password", class: "login-input", type: "password", autocomplete: "new-password", required: true, maxlength: "256" });
  const second = el("input", { id: "reset-password2", class: "login-input", type: "password", autocomplete: "new-password", required: true, maxlength: "256" });
  const error = el("p", { class: "login-error", id: "reset-error", role: "alert" });
  const button = el("button", { class: "btn btn-primary", type: "submit", id: "reset-save", text: "비밀번호 바꾸기" });
  const form = el(
    "form",
    { class: "login-form", id: "reset-confirm-form" },
    el("p", { class: "muted", text: "새 비밀번호를 정합니다. 바꾸면 이 계정의 모든 로그인이 끊깁니다. 2단계 인증을 켜 둔 계정은 그대로 켜져 있습니다." }),
    field("reset-password", "새 비밀번호", first, "8자 이상입니다. 실제로 쓰는 비밀번호는 넣지 마세요."),
    field("reset-password2", "새 비밀번호 확인", second),
    error,
    el("div", { class: "msg-actions" }, button),
  );
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.textContent = "";
    if (first.value !== second.value) {
      error.textContent = "두 비밀번호가 같지 않습니다.";
      return;
    }
    button.disabled = true;
    try {
      await api("/v1/auth/password-reset/confirm", { method: "POST", body: { token, new_password: first.value } });
      clear(body).append(el("p", { class: "acct-ok", id: "reset-changed", role: "status", text: "비밀번호를 바꿨습니다. 새 비밀번호로 로그인해 주세요." }), el("div", { class: "msg-actions" }, el("a", { class: "btn btn-primary", href: "/chat", id: "reset-to-chat", text: "로그인하러 가기" })));
    } catch (failure) {
      error.textContent = failure.message;
      button.disabled = false;
    }
  });
  body.append(form);
}

async function init() {
  const token = readToken();
  await mountChrome("reset");
  const body = $("#reset-body");
  const me = await whoAmI();
  if (token) {
    $("#reset-title").textContent = "새 비밀번호 정하기";
    confirmForm(body, token);
  } else if (me && !me.password_reset_available) {
    body.append(el("p", { class: "acct-warn", id: "reset-off", text: "이 서버는 메일을 보내도록 설정되어 있지 않아 비밀번호 찾기를 쓸 수 없습니다. 관리자에게 새 비밀번호를 요청하세요." }), el("div", { class: "msg-actions" }, el("a", { class: "btn", href: "/", text: "처음으로" })));
  } else {
    requestForm(body);
  }
}

// 이미 열려 있는 이 화면에서 메일 링크를 새로 열면(주소의 # 뒤만 달라짐) 화면을 다시 그린다.
window.addEventListener("hashchange", () => location.reload());

init();
