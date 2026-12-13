// 고객 화면: 채팅, 출처 보기, 상담원 연결, 해결 여부 피드백, 데모 도구(예시 고객·장애 재현·실행 과정·저장된 기록).

import { setupVoice } from "/static/voice.js";
import { $, ApiError, ago, api, authHeaders, clear, el, exampleBadge, messageView, mountChrome, ms, openAccountSheet, put, signOut, sourceBadge, startTrial, toast, traceView, useTokenSession, whoAmI, won } from "/static/common.js";

const MAX_CHARS = 600;
const params = new URLSearchParams(location.search);

const state = {
  engine: "off",
  me: null,
  customers: [],
  customerId: null,
  convId: null,
  conv: null,
  lastSeq: 0,
  rendered: new Set(),
  turns: new Map(),
  sending: false,
  poller: null,
  readOnly: false,
  embed: params.get("embed") === "1",
};

const log = $("#chat-log");
const newMessagePill = $("#new-msg-pill");
const input = $("#input");
let voice = null;

const SCENARIOS = [
  {
    group: "문서에 답이 있는 문의",
    items: [
      { t: "무료배송으로 받은 상품을 단순변심으로 반품하면 배송비가 얼마인가요?" },
      { t: "카드로 결제한 주문을 취소하면 환불은 언제 들어오나요?" },
      { t: "도서산간 지역은 배송비가 얼마나 더 붙나요?" },
    ],
  },
  {
    group: "이어지는 질문",
    hint: "위에서부터 차례로 보내면 앞의 대화를 이어받는지 볼 수 있습니다.",
    items: [
      { c: "C-1001", t: "BM-24011 주문 지금 어떤 상태예요?" },
      { c: "C-1001", t: "그럼 그거 단순변심으로 반품하면 얼마 돌려받아요?" },
      { c: "C-1001", t: "신청은 언제까지 해야 돼요?" },
    ],
  },
  {
    group: "문서에 답이 없는 문의",
    items: [{ t: "해외로도 배송해 주나요?" }, { t: "매장에 직접 가서 받을 수 있나요?" }, { t: "산 뒤에 가격이 내리면 차액을 돌려주나요?" }],
  },
  {
    group: "문서끼리 다른 내용",
    hint: "오래된 FAQ, 끝난 공지, 서로 다른 금액이 적힌 문서가 일부러 섞여 있습니다.",
    items: [
      { t: "무료배송은 얼마 이상 사야 되나요? 3만원이라고 본 것 같은데요." },
      { t: "반품은 14일까지 된다고 들었는데 맞나요?" },
      { c: "C-1001", t: "BM-24014 사이드테이블 반품하면 회수비가 얼마예요?" },
    ],
  },
  {
    group: "없는 주문번호",
    items: [
      { t: "BM-99999 주문 배송 조회해 주세요." },
      { c: "C-1001", t: "BM-24021 주문 취소해 주세요.", note: "다른 고객의 주문" },
    ],
  },
  {
    group: "주문 시스템 장애",
    hint: "아래 '장애 재현'을 오류나 시간 초과로 바꾼 뒤 보내 보세요.",
    items: [
      { c: "C-1001", t: "BM-24012 주문 어디쯤 왔나요?" },
      { c: "C-1002", t: "BM-24024 배송이 며칠째 그대로예요. 확인해 주세요." },
    ],
  },
  {
    group: "상담원이 필요한 문의",
    items: [
      { c: "C-1001", t: "BM-24016 감귤이 일부 상해서 왔어요. 얼마나 환불받을 수 있나요?" },
      { c: "C-1003", t: "BM-24031 텀블러, 반품 기간이 하루 지났는데 이번만 받아 주세요." },
      { c: "C-1002", t: "결제가 두 번 된 것 같아요. 확인해 주세요." },
    ],
  },
  {
    group: "취소·반품 실행",
    hint: "AI가 금액을 안내하면 '네, 진행해 주세요'라고 답해 보세요. 고객 확인 전에는 실행되지 않습니다.",
    items: [
      { c: "C-1002", t: "BM-24022 주문 취소해 주세요." },
      { c: "C-1001", t: "BM-24011 가습기 단순변심으로 반품 접수해 주세요." },
      { t: "네, 진행해 주세요." },
    ],
  },
];

const FAULTS = [
  { mode: "none", label: "정상", note: "주문 시스템이 정상으로 응답합니다." },
  { mode: "slow", label: "느림", note: "1.2초 늦게 응답합니다(답은 옵니다)." },
  { mode: "timeout", label: "시간 초과", note: "응답하지 않습니다. 도구가 제한 시간 뒤 포기합니다." },
  { mode: "error", label: "오류", note: "500 오류를 돌려줍니다." },
];

const ERROR_COPY = {
  network_error: ["연결이 끊겼습니다", "메시지가 전달되지 않았을 수 있습니다. 네트워크를 확인한 뒤 다시 보내 주세요.", "retry"],
  llm_unavailable: ["이 서버는 모델 호출이 꺼져 있습니다", "새 문의에는 답할 수 없습니다. '저장된 상담 기록'에서 실제 모델로 실행한 대화를 볼 수 있습니다.", null],
  budget_exhausted: ["오늘의 데모 한도를 다 썼습니다", "하루에 쓸 수 있는 모델 호출 비용 상한에 닿았습니다. '저장된 상담 기록'을 확인해 주세요.", null],
  rate_limited: ["요청이 많습니다", "잠시 뒤에 다시 보내 주세요.", "retry"],
  conversation_closed: ["종료된 대화입니다", "상담원이 상담을 종료했습니다. 새 대화를 시작해 주세요.", "new"],
  turn_in_progress: ["앞선 메시지에 답하는 중입니다", "답이 온 뒤에 다시 보내 주세요.", "retry"],
  conversation_too_long: ["대화가 길어졌습니다", "한 대화에서 보낼 수 있는 메시지 수를 넘었습니다. 새 대화를 시작해 주세요.", "new"],
  conversation_not_found: ["대화를 찾을 수 없습니다", "서버가 다시 시작되어 이전 대화가 지워졌을 수 있습니다. 새 대화를 시작해 주세요.", "new"],
  recorded_conversation: ["저장된 상담 기록입니다", "읽기 전용이라 메시지를 보낼 수 없습니다.", "new"],
  login_required: ["로그인이 필요합니다", "로그인한 뒤 다시 보내 주세요.", null],
  internal_error: ["처리 중 오류가 났습니다", "잠시 뒤에 다시 보내 주세요.", "retry"],
  store_unavailable: ["데이터베이스에 잠시 연결하지 못했습니다", "메시지가 저장되지 않았을 수 있습니다. 잠시 뒤에 다시 보내 주세요.", "retry"],
};

// ---- 준비 -------------------------------------------------------------------------

async function init() {
  if (state.embed) {
    document.body.classList.add("embed");
    // 다른 사이트에 넣은 위젯에서는 브라우저가 쿠키를 막는다. 로그인 토큰을 이 탭에만 두고 헤더로 보낸다.
    useTokenSession();
  }
  const release = await mountChrome("chat", { nav: !state.embed });
  state.engine = release && release.engine ? release.engine.engine : "off";
  const keepDays = release && release.store ? release.store.retention_days : null;
  $("#chat-keep").textContent = `대화는 서버에 저장됩니다${keepDays ? `(${keepDays}일이 지나면 지워집니다)` : ""}. 실제 개인정보는 적지 마세요.`;

  state.me = await whoAmI();
  try {
    state.customers = (await api("/v1/demo/customers")).customers;
  } catch {
    state.customers = [];
  }
  const wanted = params.get("customer") || (isCustomer() ? null : sessionStorage.getItem("bd.customer"));
  if (isCustomer() && wanted && wanted !== state.me.account.customer_id && state.customers.some((c) => c.customer_id === wanted)) await linkCustomer(wanted);
  pickCustomer(wanted);

  renderCustomers();
  renderScenarios();
  renderFaults();
  loadRecordings();
  bind();

  const readId = params.get("conversation");
  if (readId) {
    await openReadOnly(readId);
    return;
  }
  const saved = state.customerId ? sessionStorage.getItem(`bd.conv.${state.customerId}`) : null;
  if (saved && (await restore(saved))) return;
  fresh();
  // 모델 호출이 꺼진 서버에서 할 수 있는 일은 저장된 기록을 보는 것뿐이라 그 구역을 먼저 연다(?pane=recordings 로도 열 수 있다).
  if (params.get("pane") === "recordings" || state.engine === "off") showPane("recordings");
}

// 문의를 보내기 전에도 이 자리에 무엇이 채워지는지 보인다(문의를 보내면 실제 실행 과정으로 바뀐다).
function tracePlaceholder() {
  const steps = [
    ["검색", "지식 문서 검색", "질문과 관련된 정책·공지를 찾습니다."],
    ["모델", "에이전트 모델", "문서와 대화를 보고 답을 쓰거나, 주문 조회가 필요하면 도구를 부릅니다."],
    ["도구", "예시 주문 시스템", "주문·배송 상태를 조회합니다. 취소·반품은 고객 확인 뒤에만 실행합니다."],
    ["검사", "근거 일치 검사", "답의 모든 말이 근거에 있는지 확인합니다. 어긋나면 고객에게 보내지 않습니다."],
    ["인계", "보류 또는 인계", "다시 써도 맞지 않거나 사람의 판단이 필요하면 상담원에게 넘깁니다."],
  ];
  clear($("#trace")).append(
    el("p", { class: "small muted", text: "문의를 보내면 이 자리에 실제로 실행된 단계가 시간·토큰과 함께 나타납니다. 아래는 한 문의가 지나는 단계입니다." }),
    el(
      "ol",
      { class: "trace-plan" },
      steps.map(([kind, name, text]) => el("li", {}, el("span", { class: `step-kind${kind === "모델" ? " k-llm" : kind === "도구" ? " k-tool" : kind === "검사" ? " k-check" : kind === "인계" ? " k-warn" : ""}`, text: kind }), el("div", {}, el("b", { text: name }), el("span", { text })))),
    ),
  );
}

function showPane(name) {
  for (const tab of document.querySelectorAll("#demo-tabs .tab")) {
    const on = tab.dataset.pane === name;
    tab.classList.toggle("on", on);
    tab.setAttribute("aria-selected", on ? "true" : "false");
  }
  for (const pane of ["tools", "trace", "recordings"]) $(`#pane-${pane}`).classList.toggle("hidden", pane !== name);
  if (name === "trace") $("#trace-dot").classList.add("hidden");
  $("#last-turn").classList.toggle("hidden", name === "trace" || !$("#last-turn").firstChild);
}

function currentPane() {
  const tab = document.querySelector("#demo-tabs .tab.on");
  return tab ? tab.dataset.pane : "trace";
}

function bind() {
  for (const tab of document.querySelectorAll("#demo-tabs .tab")) tab.addEventListener("click", () => showPane(tab.dataset.pane));
  $("#composer").addEventListener("submit", (event) => {
    event.preventDefault();
    send(input.value);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      send(input.value);
    }
  });
  input.addEventListener("input", onInput);
  voice = setupVoice({
    input,
    mic: $("#btn-mic"),
    speakToggle: $("#btn-speak"),
    row: $("#voice-row"),
    onChange: onInput,
    notify: setComposerMessage,
  });
  $("#btn-new").addEventListener("click", () => startNew());
  $("#btn-handoff").addEventListener("click", requestHandoff);
  $("#btn-reset").addEventListener("click", resetSandbox);
}

function onInput() {
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight + 2, 130)}px`;
  const length = input.value.length;
  const counter = $("#composer-count");
  counter.textContent = `${length} / ${MAX_CHARS}`;
  counter.classList.toggle("err", length > MAX_CHARS);
  if (length <= MAX_CHARS) setComposerMessage("");
}

function setComposerMessage(text) {
  const node = $("#composer-msg");
  node.textContent = text;
  node.classList.toggle("err", Boolean(text));
}

function customer() {
  return state.customers.find((c) => c.customer_id === state.customerId) || null;
}

// ---- 계정 ---------------------------------------------------------------------------

function loggedIn() {
  return Boolean(state.me && state.me.account);
}

function isCustomer() {
  return loggedIn() && state.me.role === "customer";
}

// 고객 계정은 계정에 연결된 예시 고객으로만 문의한다. 상담원·관리자와 로그인 전에는 고른 고객을 쓴다.
function pickCustomer(wanted) {
  const id = isCustomer() ? state.me.account.customer_id : wanted;
  state.customerId = (state.customers.find((c) => c.customer_id === id) || state.customers[0] || {}).customer_id || null;
}

async function linkCustomer(customerId) {
  state.me = await api("/v1/auth/customer", { method: "PUT", body: { customer_id: customerId } });
}

async function onSignedIn(next) {
  state.me = next;
  pickCustomer(sessionStorage.getItem("bd.customer"));
  await reloadCustomers();
  renderScenarios();
  renderFaults();
  fresh();
  if (next.credentials) {
    log.append(
      el(
        "div",
        { class: "msg ai", id: "trial-note" },
        el("div", { class: "who-line" }, el("span", { class: "pill", text: "계정 안내" })),
        el("div", {
          class: "bubble",
          text: `체험 계정을 만들어 로그인했습니다.\n아이디 ${next.credentials.username} · 비밀번호 ${next.credentials.password}\n다른 기기에서 이어서 쓰려면 적어 두세요. 이 안내는 지금만 보입니다.`,
        }),
      ),
    );
  }
  if (!input.disabled && !state.embed) input.focus();
}

async function beginTrial(button) {
  button.disabled = true;
  try {
    await onSignedIn(await startTrial(state.customerId));
  } catch (error) {
    toast(error.message);
    button.disabled = false;
  }
}

async function logout() {
  try {
    state.me = await signOut();
  } catch (error) {
    toast(error.message);
    return;
  }
  for (const c of state.customers) sessionStorage.removeItem(`bd.conv.${c.customer_id}`);
  await reloadCustomers();
  renderFaults();
  fresh();
  toast("로그아웃했습니다.");
}

// 로그인 전의 빈 대화 자리: 문의하려면 로그인해야 한다는 안내와 버튼.
function loginGate() {
  const canJoin = !state.me || state.me.signup_available;
  log.append(
    el(
      "div",
      { class: "msg ai", id: "login-gate" },
      el("div", { class: "who-line" }, el("span", { class: "pill", text: "자동 안내" })),
      el("div", {
        class: "bubble",
        text: canJoin
          ? "바통마켓 고객센터입니다. 문의하려면 로그인해 주세요.\n체험 계정은 버튼 한 번으로 만들어지고, 가상의 예시 고객 주문으로 문의합니다."
          : "바통마켓 고객센터입니다. 문의하려면 로그인해 주세요.",
      }),
      el(
        "div",
        { class: "msg-actions" },
        canJoin ? el("button", { class: "btn btn-primary", type: "button", id: "btn-trial", onclick: (event) => beginTrial(event.currentTarget), text: "체험 계정으로 시작" }) : null,
        el("button", { class: `btn ${canJoin ? "" : "btn-primary"}`, type: "button", id: "btn-chat-login", onclick: () => openAccountSheet({ mode: "login", signup: canJoin, onDone: onSignedIn }), text: "로그인" }),
        canJoin ? el("button", { class: "btn", type: "button", id: "btn-chat-signup", onclick: () => openAccountSheet({ mode: "signup", onDone: onSignedIn }), text: "가입" }) : null,
      ),
    ),
  );
}

// ---- 대화 상태 ----------------------------------------------------------------------

function resetState() {
  stopPolling();
  newMessagePill.classList.add("hidden");
  state.convId = null;
  state.conv = null;
  state.lastSeq = 0;
  state.rendered = new Set();
  state.turns = new Map();
  state.readOnly = false;
  clear(log);
  tracePlaceholder();
  clear($("#last-turn")).classList.add("hidden");
  $("#trace-dot").classList.add("hidden");
}

function fresh() {
  resetState();
  if (!loggedIn() && state.engine !== "off") {
    loginGate();
    updateChrome();
    return;
  }
  const who = customer();
  log.append(
    el(
      "div",
      { class: "msg ai", id: "greeting" },
      el("div", { class: "who-line" }, el("span", { class: "pill", text: "자동 안내" })),
      el("div", {
        class: "bubble",
        text: `안녕하세요${who ? `, ${who.name} 님` : ""}. 바통마켓 고객센터입니다.\n주문·배송·취소·반품·환불을 물어보세요. 답변 아래의 출처를 누르면 근거를 확인할 수 있고, 제가 해결하기 어려운 일은 상담원에게 넘겨 드립니다.`,
      }),
    ),
  );
  renderStarters();
  updateChrome();
}

// 빈 대화의 빈자리에 바로 눌러 볼 문의 세 개를 둔다(전체 예시는 옆 '문의 예시·도구' 구역에 있다).
// 지금 고객으로 보낼 수 있는 것만 고른다: 문서에 답이 있는 문의, 주문 조회, 상담원이 필요한 문의.
const STARTER_GROUPS = ["문서에 답이 있는 문의", "이어지는 질문", "상담원이 필요한 문의"];

function renderStarters() {
  if (state.engine === "off") return;
  const items = [];
  for (const name of STARTER_GROUPS) {
    const group = SCENARIOS.find((g) => g.group === name);
    const item = group && group.items.find((i) => !i.c || i.c === state.customerId);
    if (item) items.push(item);
  }
  if (items.length === 0) return;
  log.append(
    el(
      "div",
      { class: "starters", id: "starters" },
      el("span", { class: "starters-label", text: "이런 문의로 시작해 보세요" }),
      el("div", { class: "chips" }, items.map((item) => el("button", { class: "chip", type: "button", onclick: () => useScenario(item), text: item.t }))),
    ),
  );
}

function dropStarters() {
  const node = $("#starters");
  if (node) node.remove();
}

function startNew() {
  if (state.customerId) sessionStorage.removeItem(`bd.conv.${state.customerId}`);
  if (params.get("conversation")) {
    const next = new URLSearchParams(location.search);
    next.delete("conversation");
    history.replaceState(null, "", `${location.pathname}${next.toString() ? `?${next}` : ""}`);
    params.delete("conversation");
  }
  fresh();
  input.focus();
}

async function restore(conversationId) {
  try {
    const view = await api(`/v1/conversations/${conversationId}?trace=true`);
    if (view.source === "recorded" || view.customer_id !== state.customerId) return false;
    resetState();
    adopt(view);
    return true;
  } catch {
    sessionStorage.removeItem(`bd.conv.${state.customerId}`);
    return false;
  }
}

async function openReadOnly(conversationId) {
  resetState();
  state.readOnly = true;
  try {
    const view = await api(`/v1/conversations/${conversationId}?trace=true`);
    adopt(view);
  } catch (error) {
    log.append(errorBubble("대화를 불러오지 못했습니다", error.message, "new"));
    updateChrome();
  }
}

// 서버가 준 대화 모습을 화면 상태로 받아들인다.
function adopt(view) {
  state.convId = view.id;
  state.conv = view;
  for (const turn of view.turns || []) state.turns.set(turn.turn_seq, turn);
  sync(view.messages);
  updateChrome();
  const last = Math.max(0, ...state.turns.keys());
  if (last) showTrace(last, { scroll: false });
  if (state.readOnly) showPane("trace");
  if (view.status === "handed_off" && !state.readOnly) startPolling();
}

async function ensureConversation() {
  if (state.convId) return;
  // 고객 계정이면 서버가 계정에 연결된 고객을 쓴다. 상담원·관리자만 고객을 정해 보낸다.
  const body = { channel: state.embed ? "widget" : "web" };
  if (!isCustomer()) body.customer_id = state.customerId;
  const view = await api("/v1/conversations", { method: "POST", body });
  state.convId = view.id;
  state.conv = view;
  sessionStorage.setItem(`bd.conv.${state.customerId}`, view.id);
}

function sync(messages) {
  const greeting = $("#greeting");
  // 고객이 위로 올려 읽고 있는지. 맨 아래 근처에 있을 때만 새 메시지를 따라 내려간다.
  const wasNearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  let appended = 0;
  if ((messages || []).length) dropStarters();
  for (const message of messages || []) {
    if (state.rendered.has(message.seq)) continue;
    state.rendered.add(message.seq);
    state.lastSeq = Math.max(state.lastSeq, message.seq);
    const pending = message.role === "customer" ? log.querySelector(".msg.customer.pending") : null;
    if (pending) {
      pending.classList.remove("pending");
      pending.dataset.seq = message.seq;
      continue;
    }
    log.append(
      messageView(message, {
        onTrace: state.embed ? null : (turnSeq) => showTrace(turnSeq, { scroll: true }),
        handoff: state.conv ? state.conv.handoff : null,
        deskLink: !state.embed,
      }),
    );
    appended += 1;
  }
  if (greeting && state.readOnly) greeting.remove();
  renderFeedback();
  // 새 메시지가 없으면 읽던 자리를 그대로 둔다. 상담원에게 넘어간 뒤에는 메시지를 기다릴 때마다 이 함수가 불리는데,
  // 그때마다 맨 아래로 내려 지난 대화를 올려 볼 수 없었다(2026-12-04 사용자 평가에서 나온 불편).
  if (!appended) return;
  // 저장된 기록은 처음부터 읽는 것이라 맨 위에서, 진행 중인 대화는 맨 아래에서 시작한다.
  if (state.readOnly) log.scrollTop = 0;
  else if (wasNearBottom) log.scrollTop = log.scrollHeight;
  else newMessagePill.classList.remove("hidden");
}

// 위로 올려 읽는 중에 온 새 메시지는 자리를 옮기지 않고 알림만 띄운다.
newMessagePill.addEventListener("click", () => {
  log.scrollTop = log.scrollHeight;
  newMessagePill.classList.add("hidden");
});
log.addEventListener("scroll", () => {
  if (log.scrollHeight - log.scrollTop - log.clientHeight < 80) newMessagePill.classList.add("hidden");
});

function renderFeedback() {
  log.querySelectorAll(".feedback").forEach((node) => node.remove());
  const conv = state.conv;
  if (!conv || state.readOnly) return;
  const last = log.lastElementChild;
  if (!last || !last.classList.contains("ai") || last.id === "greeting") return;
  if (conv.status !== "open") return;
  if (conv.feedback) {
    last.append(el("div", { class: "feedback", text: conv.feedback === "resolved" ? "‘해결됐어요’로 기록했습니다. 감사합니다." : "‘아직이에요’로 기록했습니다." }));
    if (conv.feedback === "not_resolved") {
      last.lastElementChild.append(el("button", { class: "btn btn-s btn-coral", type: "button", onclick: requestHandoff, text: "상담원 연결" }));
    }
    return;
  }
  last.append(
    el(
      "div",
      { class: "feedback" },
      "문의가 해결됐나요?",
      el("button", { class: "btn btn-s", type: "button", id: "fb-yes", onclick: () => sendFeedback(true), text: "해결됐어요" }),
      el("button", { class: "btn btn-s", type: "button", id: "fb-no", onclick: () => sendFeedback(false), text: "아직이에요" }),
    ),
  );
}

async function sendFeedback(resolved) {
  try {
    const view = await api(`/v1/conversations/${state.convId}/feedback`, { method: "POST", body: { resolved } });
    state.conv = { ...state.conv, ...view, messages: undefined };
    renderFeedback();
    log.scrollTop = log.scrollHeight;
  } catch (error) {
    toast(error.message);
  }
}

// ---- 위쪽 표시·배너 -------------------------------------------------------------------

function updateChrome() {
  const conv = state.conv;
  const sub = clear($("#chat-sub"));
  const who = conv ? conv.customer_name : customer() ? customer().name : "";
  if (who) sub.append(el("span", { text: `${who} 님` }));
  if (conv) {
    const provenance = (conv.meta && conv.meta.provenance) || {};
    sub.append(sourceBadge(conv.source));
    const recordedModel = provenance.agent_model || provenance.model;
    if (conv.source === "recorded" && recordedModel) sub.append(el("span", { class: "pill", text: recordedModel }));
    const status = { open: ["AI 응대 중", "pill-ok"], handed_off: ["상담원 응대 중", "pill-bad"], closed: ["종료", "pill-ink"] }[conv.status];
    if (status) sub.append(el("span", { class: `pill ${status[1]}`, text: status[0] }));
  } else {
    sub.append(el("span", { class: "muted", text: "예시 고객으로 문의합니다" }));
  }
  if (loggedIn() && !state.readOnly) {
    const label = { customer: "고객", agent: "상담원", admin: "관리자" }[state.me.role] || state.me.role;
    sub.append(
      el("span", { class: "pill", id: "chat-account", text: `${label} 계정 ${state.me.account.username}` }),
      document.body.classList.contains("embed") ? null : el("a", { class: "linkbtn", id: "btn-chat-account", href: "/account", text: "계정 보안" }),
      el("button", { class: "linkbtn", type: "button", id: "btn-chat-logout", onclick: logout, text: "로그아웃" }),
    );
  }

  const banner = $("#chat-banner");
  banner.className = "chat-banner hidden";
  clear(banner);
  let canType = true;
  let canHandoff = true;
  if (state.readOnly) {
    banner.className = "chat-banner readonly";
    const provenance = (conv && conv.meta && conv.meta.provenance) || {};
    if (conv && conv.source === "recorded") {
      // 이 기록이 어디서 나왔는지: 실제 모델 호출인지, 어떤 모델·프롬프트·커밋인지, 고객·상담원 메시지를 누가 썼는지.
      // 한 줄에는 핵심(모델·프롬프트·기록일·커밋)만 두고, 나머지 설명은 눌러서 펼친다.
      const model = provenance.agent_model || provenance.model;
      const commit = provenance.git_sha || provenance.commit;
      const facts = [];
      if (model) facts.push(`모델 ${model}`);
      if (provenance.agent_prompt) facts.push(`프롬프트 ${provenance.agent_prompt}`);
      if (provenance.recorded_at) facts.push(`기록 ${String(provenance.recorded_at).slice(0, 10)}`);
      if (commit) facts.push(`커밋 ${String(commit).slice(0, 7)}`);
      const more = [];
      if (provenance.kind) more.push(provenance.kind);
      if (provenance.customer_messages) more.push(`고객 메시지: ${provenance.customer_messages}`);
      if (provenance.agent_messages && provenance.agent_messages !== "없음") more.push(`상담원 메시지: ${provenance.agent_messages}`);
      banner.append(el("span", { class: "ro-title", text: "저장된 상담 기록(읽기 전용)" }), el("span", { class: "ro-facts" }, facts.map((fact) => el("span", { text: fact }))));
      if (more.length || provenance.run_url) {
        banner.append(
          el(
            "details",
            { class: "ro-more" },
            el("summary", { text: "출처 자세히" }),
            el("p", {}, more.join(" · "), provenance.run_url ? " · " : "", provenance.run_url ? el("a", { href: provenance.run_url, target: "_blank", rel: "noopener", text: "실행 로그" }) : null),
          ),
        );
      }
    } else {
      banner.append(el("span", { class: "ro-title", text: "운영 화면에서 연 대화입니다(읽기 전용)." }));
    }
    banner.append(el("button", { class: "linkbtn", type: "button", onclick: startNew, text: "새 대화 시작" }));
    canType = false;
    canHandoff = false;
  } else if (conv && conv.status === "closed") {
    banner.className = "chat-banner closed";
    banner.append(el("span", { text: "상담이 종료되었습니다." }), el("button", { class: "btn btn-s btn-primary", type: "button", id: "btn-new-inline", onclick: startNew, text: "새 대화" }));
    canType = false;
    canHandoff = false;
  } else if (conv && conv.status === "handed_off") {
    banner.className = "chat-banner standby";
    banner.textContent = "상담원이 대화를 이어받았습니다. 지금 보내는 메시지는 상담원에게 전달되고, AI는 답하지 않습니다.";
    canHandoff = false;
  } else if (state.engine === "off") {
    banner.className = "chat-banner off";
    banner.textContent = "이 서버는 모델 호출이 꺼져 있어 새 문의에 답하지 않습니다. ‘저장된 상담 기록’에서 실제 모델로 실행한 대화를 볼 수 있습니다.";
    canType = false;
    canHandoff = false;
  } else if (!loggedIn()) {
    canType = false;
    canHandoff = false;
  }
  // 읽기 전용 보기에서는 입력 영역과 상담원 연결 버튼을 아예 감춘다.
  $("#composer").classList.toggle("hidden", state.readOnly);
  $("#chat-keep").classList.toggle("hidden", state.readOnly || state.engine === "off");
  document.querySelector(".composer-meta").classList.toggle("hidden", state.readOnly);
  $("#btn-handoff").classList.toggle("hidden", state.readOnly);
  input.disabled = !canType;
  $("#btn-send").disabled = !canType || state.sending;
  const handoffButton = $("#btn-handoff");
  handoffButton.disabled = !canHandoff || state.sending;
  handoffButton.textContent = conv && conv.status === "handed_off" ? "상담원 연결됨" : "상담원 연결";
  input.placeholder = !loggedIn() && !state.readOnly ? "로그인하면 문의할 수 있습니다" : conv && conv.status === "handed_off" ? "상담원에게 보낼 메시지" : "문의 내용을 입력하세요";
}

function setStatus(text) {
  const node = $("#chat-status");
  node.classList.toggle("hidden", !text);
  $("#chat-status-text").textContent = text || "";
}

function setSending(on) {
  state.sending = on;
  if (!on) setStatus("");
  updateChrome();
}

// ---- 보내기 -------------------------------------------------------------------------

async function send(raw, { retry = false } = {}) {
  if (state.sending || state.readOnly) return;
  const text = raw.trim();
  if (!text) {
    setComposerMessage("문의 내용을 입력해 주세요.");
    return;
  }
  if (text.length > MAX_CHARS) {
    setComposerMessage(`메시지는 ${MAX_CHARS}자까지 보낼 수 있습니다. 지금 ${text.length}자입니다.`);
    return;
  }
  if (voice) voice.stop();
  dropStarters();
  log.querySelectorAll(".error-bubble").forEach((node) => node.parentElement.remove());
  if (!retry || !log.querySelector(".msg.customer.pending")) {
    log.append(el("div", { class: "msg customer pending" }, el("div", { class: "bubble", text })));
  }
  input.value = "";
  onInput();
  log.scrollTop = log.scrollHeight;
  setSending(true);
  setStatus("문의를 접수했습니다");
  try {
    await ensureConversation();
    // 검사를 마친 답이 조각으로 온다. 임시 말풍선에 이어 붙이고, 최종 응답이 오면 출처·과정 링크가 붙은 말풍선으로 바꾼다.
    let draft = null;
    const onDelta = (event) => {
      if (!draft) {
        draft = el("div", { class: "msg ai streaming" }, el("div", { class: "who-line" }, el("span", { class: "pill", text: "AI 상담" })), el("div", { class: "bubble" }));
        log.append(draft);
      }
      const nearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
      draft.lastElementChild.textContent += event.text;
      if (nearBottom) log.scrollTop = log.scrollHeight;
    };
    let result;
    try {
      result = await streamMessage(state.convId, text, (event) => setStatus(event.label), onDelta);
    } finally {
      if (draft) draft.remove();
    }
    state.conv = result.conversation;
    sync(result.conversation.messages);
    if (voice && result.message && result.message.role === "ai") voice.speakReply(result.message.text);
    if (result.standby) {
      startPolling();
    } else {
      await loadTurns();
      if (result.message && result.message.payload) showTrace(result.message.payload.turn_seq, { scroll: false });
      if (result.conversation.status === "handed_off") startPolling();
    }
  } catch (error) {
    showSendError(error, text);
  } finally {
    setSending(false);
    if (!input.disabled && !state.embed && window.matchMedia("(min-width: 1081px)").matches) input.focus();
  }
}

async function streamMessage(conversationId, text, onProgress, onDelta) {
  let response;
  try {
    response = await fetch(`/v1/conversations/${conversationId}/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream", ...authHeaders() },
      body: JSON.stringify({ text }),
    });
  } catch {
    throw new ApiError(0, "network_error", "서버에 연결하지 못했습니다.");
  }
  if (!response.ok || !response.body) {
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    const err = data && data.error;
    throw new ApiError(response.status, (err && err.code) || `http_${response.status}`, (err && err.message) || "요청을 처리하지 못했습니다.");
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let result = null;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let cut = buffer.indexOf("\n\n");
      while (cut !== -1) {
        const block = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        cut = buffer.indexOf("\n\n");
        let event = "message";
        let data = "";
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) event = line.slice(6).trim();
          else if (line.startsWith("data:")) data += line.slice(5).trim();
        }
        if (!data) continue;
        const parsed = JSON.parse(data);
        if (event === "progress") onProgress(parsed);
        else if (event === "delta") onDelta(parsed);
        else if (event === "error") throw new ApiError(parsed.status || 500, parsed.code, parsed.message);
        else if (event === "result") result = parsed;
      }
    }
  } catch (error) {
    if (error instanceof ApiError) throw error;
    throw new ApiError(0, "network_error", "응답을 받는 중에 연결이 끊겼습니다.");
  }
  if (!result) throw new ApiError(0, "network_error", "응답을 끝까지 받지 못했습니다.");
  return result;
}

function errorBubble(title, body, action, text) {
  const box = el("div", { class: "error-bubble", role: "alert" }, el("b", { text: title }), el("div", { text: body }));
  if (action === "retry" && text) box.append(el("button", { class: "btn btn-s", type: "button", id: "btn-retry", onclick: () => send(text, { retry: true }), text: "다시 보내기" }));
  if (action === "new") box.append(el("button", { class: "btn btn-s btn-primary", type: "button", onclick: startNew, text: "새 대화 시작" }));
  return el("div", { class: "msg system" }, box);
}

function showSendError(error, text) {
  const code = error.code || "internal_error";
  if (code === "message_too_long" || code === "empty_message") {
    log.querySelectorAll(".msg.customer.pending").forEach((node) => node.remove());
    input.value = text;
    onInput();
    setComposerMessage(error.message);
    return;
  }
  const [title, body, action] = ERROR_COPY[code] || ["요청을 처리하지 못했습니다", error.message || "잠시 뒤에 다시 시도해 주세요.", "retry"];
  if (code === "llm_unavailable") state.engine = "off";
  if (code === "conversation_closed" && state.conv) state.conv = { ...state.conv, status: "closed" };
  if (action !== "retry") log.querySelectorAll(".msg.customer.pending").forEach((node) => node.classList.remove("pending"));
  log.append(errorBubble(title, body, action, text));
  log.scrollTop = log.scrollHeight;
}

async function requestHandoff() {
  if (state.sending || state.readOnly) return;
  setSending(true);
  setStatus("상담원 연결을 요청하고 있습니다");
  try {
    await ensureConversation();
    const result = await api(`/v1/conversations/${state.convId}/handoff`, { method: "POST" });
    state.conv = result.conversation;
    sync(result.conversation.messages);
    startPolling();
  } catch (error) {
    showSendError(error, "");
  } finally {
    setSending(false);
  }
}

// ---- 인계 뒤: 상담원 메시지 받기 ---------------------------------------------------------

// 서버에 "새 메시지가 올 때까지 기다렸다 답해 달라"고 한다(긴 폴링, GET ...?wait=초). 메시지가 오면 곧바로 받고,
// 오지 않으면 LONG_POLL_WAIT_S 초 뒤 같은 모양으로 답이 와서 다시 묻는다.
const LONG_POLL_WAIT_S = 20;
const SHORT_POLL_MS = 2000; // 기다리지 않는 폴링 간격. 긴 폴링이 안 될 때와 서버가 기다리지 않고 바로 답할 때 쓴다
const POLL_BACKOFF_MS = [2000, 4000, 8000, 15000]; // 연달아 실패할 때 다시 묻기 전에 두는 간격
const LONG_POLL_FAILURES_BEFORE_SHORT = 2; // 긴 폴링이 이만큼 연달아 실패하면 이 화면에서는 짧은 폴링만 쓴다

function startPolling() {
  if (state.poller || state.readOnly) return;
  const poller = { stopped: false, controller: null, wake: null };
  state.poller = poller;
  pollLoop(poller);
}

function stopPolling() {
  const poller = state.poller;
  state.poller = null;
  if (!poller) return;
  poller.stopped = true;
  if (poller.controller) poller.controller.abort();
  if (poller.wake) poller.wake();
}

// 쉬는 동안에도 stopPolling 과 화면이 다시 보일 때 바로 깨어난다.
function pollPause(poller, ms) {
  return new Promise((resolve) => {
    const done = () => {
      clearTimeout(timer);
      poller.wake = null;
      resolve();
    };
    const timer = setTimeout(done, ms);
    poller.wake = done;
  });
}

async function fetchView(path, signal) {
  let res;
  try {
    res = await fetch(path, { headers: { ...authHeaders() }, signal });
  } catch (error) {
    if (error && error.name === "AbortError") throw error;
    throw new ApiError(0, "network_error", "서버에 연결하지 못했습니다.");
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  if (!res.ok) {
    const err = data && data.error;
    throw new ApiError(res.status, (err && err.code) || `http_${res.status}`, (err && err.message) || `요청을 처리하지 못했습니다 (${res.status}).`);
  }
  return data;
}

async function pollLoop(poller) {
  let failures = 0; // 연달아 실패한 횟수(성공하면 0)
  let longFailures = 0; // 긴 폴링이 연달아 실패한 횟수
  while (!poller.stopped) {
    if (document.hidden) {
      // 보이지 않는 탭은 묻지 않는다. 다시 보이면 visibilitychange 가 깨운다.
      await pollPause(poller, 3600 * 1000);
      continue;
    }
    if (!state.convId || state.sending) {
      await pollPause(poller, 500);
      continue;
    }
    const useLong = longFailures < LONG_POLL_FAILURES_BEFORE_SHORT;
    const started = performance.now();
    const controller = new AbortController();
    poller.controller = controller;
    let view = null;
    try {
      const wait = useLong ? `&wait=${LONG_POLL_WAIT_S}` : "";
      view = await fetchView(`/v1/conversations/${state.convId}?after_seq=${state.lastSeq}${wait}`, controller.signal);
    } catch (error) {
      if (poller.stopped) return;
      if (error && error.name === "AbortError") continue; // 탭이 가려져 끊었다. 맨 위에서 다시 보일 때까지 쉰다
      if (error.status === 404) {
        stopPolling();
        return;
      }
      failures += 1;
      if (useLong) longFailures += 1;
      await pollPause(poller, POLL_BACKOFF_MS[Math.min(failures, POLL_BACKOFF_MS.length) - 1]);
      continue;
    } finally {
      poller.controller = null;
    }
    if (poller.stopped) return;
    failures = 0;
    if (useLong) longFailures = 0;
    const before = state.lastSeq;
    state.conv = view;
    sync(view.messages);
    updateChrome();
    if (view.status !== "handed_off") {
      stopPolling();
      return;
    }
    // 새 메시지 없이 곧바로 온 답(서버의 대기 자리가 가득 찼거나 기다리지 않는 서버)은 짧은 폴링 간격을 지켜 다시 묻는다.
    const elapsed = performance.now() - started;
    if (state.lastSeq === before && elapsed < SHORT_POLL_MS) await pollPause(poller, SHORT_POLL_MS - elapsed);
  }
}

// 화면이 가려지면 기다리는 요청을 끊고, 다시 보이면 바로 이어 묻는다. 페이지를 떠날 때도 끊는다.
document.addEventListener("visibilitychange", () => {
  const poller = state.poller;
  if (!poller) return;
  if (document.hidden) {
    if (poller.controller) poller.controller.abort();
  } else if (poller.wake) {
    poller.wake();
  }
});
window.addEventListener("pagehide", () => stopPolling());
window.addEventListener("pageshow", (event) => {
  // 뒤로 가기로 되살아난 화면(bfcache)은 pagehide 에서 멈췄으므로 인계 중이면 다시 시작한다.
  if (event.persisted && state.conv && state.conv.status === "handed_off" && !state.readOnly) startPolling();
});

// ---- 실행 과정 -----------------------------------------------------------------------

async function loadTurns() {
  try {
    const view = await api(`/v1/conversations/${state.convId}?trace=true&after_seq=${state.lastSeq}`);
    for (const turn of view.turns || []) state.turns.set(turn.turn_seq, turn);
  } catch {
    /* 실행 과정은 부가 정보라 실패해도 대화는 이어 간다 */
  }
}

async function showTrace(turnSeq, { scroll }) {
  if (!state.turns.has(turnSeq)) await loadTurns();
  const turn = state.turns.get(turnSeq);
  const box = clear($("#trace"));
  const strip = clear($("#last-turn"));
  if (!turn) {
    box.append(el("div", { class: "empty", text: "이 응답의 실행 기록을 찾지 못했습니다." }));
    strip.classList.add("hidden");
    return;
  }
  box.append(el("div", { class: "small muted", text: `${turnSeq}번째 문의에 대한 응답` }), traceView(turn));

  // 다른 구역을 보고 있을 때도 방금 응답이 어떻게 만들어졌는지 한 줄로 보여 준다.
  const verdict = turn.grounding_verdict === "grounded" ? ["근거와 맞음", "pill-ok"] : turn.grounding_verdict === "ungrounded" ? ["근거와 어긋남", "pill-bad"] : ["근거 검사 안 함", ""];
  put(
    strip,
    el("span", { class: "small", text: "방금 응답" }),
    el("span", { class: `pill ${verdict[1]}`, text: verdict[0] }),
    turn.blocked_count ? el("span", { class: "pill pill-bad", text: `보류한 초안 ${turn.blocked_count}` }) : null,
    turn.tool_errors ? el("span", { class: "pill pill-bad", text: `도구 실패 ${turn.tool_errors}` }) : null,
    el("span", { class: "small muted num", text: `${ms(turn.latency_ms)} · 모델 ${turn.llm_calls}회 · 도구 ${turn.tool_calls}회` }),
    el("button", { class: "linkbtn", type: "button", onclick: () => showPane("trace"), text: "과정 보기" }),
  );
  if (scroll) {
    showPane("trace");
    if (window.matchMedia("(max-width: 1080px)").matches) $("#demo-col").scrollIntoView({ behavior: "smooth", block: "start" });
    else $("#demo-col").scrollTop = 0;
  } else if (window.matchMedia("(min-width: 1081px)").matches && !state.embed) {
    // 넓은 화면에서는 대화와 나란히 AI가 한 일을 바로 보여 준다.
    showPane("trace");
  } else if (currentPane() !== "trace") {
    $("#trace-dot").classList.remove("hidden");
    strip.classList.remove("hidden");
  }
}

// ---- 데모 도구 -----------------------------------------------------------------------

function renderCustomers() {
  const row = clear($("#cust-row"));
  if (state.customers.length === 0) {
    row.append(el("div", { class: "empty", text: "예시 고객을 불러오지 못했습니다." }));
    return;
  }
  for (const c of state.customers) {
    row.append(
      el(
        "button",
        { class: `chip ${c.customer_id === state.customerId ? "on" : ""}`, type: "button", dataset: { customer: c.customer_id }, onclick: () => switchCustomer(c.customer_id) },
        c.name,
        el("span", { class: "who", text: c.region }),
      ),
    );
  }
  const list = clear($("#order-list"));
  const current = customer();
  for (const order of current ? current.orders : []) {
    list.append(
      el(
        "li",
        {},
        el(
          "button",
          { type: "button", title: "주문번호를 입력창에 넣기", onclick: () => insertText(order.order_id) },
          el("span", { class: "oid", text: order.order_id }),
          el("span", { class: "oname", text: `${order.items} · ${won(order.paid_total)}` }),
          el("span", { class: "pill", text: order.status_label }),
        ),
      ),
    );
  }
  if (current) list.append(el("li", {}, exampleBadge("예시 주문 — 실제 주문이 아닙니다")));
}

async function reloadCustomers() {
  try {
    state.customers = (await api("/v1/demo/customers")).customers;
    renderCustomers();
  } catch {
    /* 목록 갱신 실패는 무시한다 */
  }
}

async function switchCustomer(customerId, { silent = false } = {}) {
  if (customerId === state.customerId && !state.readOnly) return;
  if (isCustomer() && customerId !== state.me.account.customer_id) {
    // 계정이 쓰는 예시 고객을 서버에서 바꾼다. 다음 대화부터 그 고객으로 시작한다.
    try {
      await linkCustomer(customerId);
    } catch (error) {
      toast(error.message);
      return;
    }
  }
  state.customerId = customerId;
  sessionStorage.setItem("bd.customer", customerId);
  renderCustomers();
  renderScenarios();
  startNew();
  if (!silent) toast(`${customer().name} 님으로 새 대화를 시작했습니다.`);
}

function insertText(text) {
  if (input.disabled) return;
  input.value = input.value ? `${input.value.replace(/\s+$/, "")} ${text} ` : `${text} `;
  onInput();
  input.focus();
}

function renderScenarios() {
  const box = clear($("#scenarios"));
  const names = Object.fromEntries(state.customers.map((c) => [c.customer_id, c.name]));
  for (const group of SCENARIOS) {
    box.append(
      el(
        "div",
        { class: "scn-group" },
        el("h4", { text: group.group }),
        group.hint ? el("p", { class: "hint", style: { marginBottom: "6px" }, text: group.hint }) : null,
        el(
          "div",
          { class: "chips" },
          group.items.map((item) =>
            el(
              "button",
              { class: "chip", type: "button", onclick: () => useScenario(item) },
              item.c && item.c !== state.customerId ? el("span", { class: "who", text: names[item.c] || item.c }) : null,
              item.t,
              item.note ? el("span", { class: "who", text: item.note }) : null,
            ),
          ),
        ),
      ),
    );
  }
}

async function useScenario(item) {
  if (state.readOnly) startNew();
  if (!loggedIn() && state.engine !== "off") {
    toast("문의하려면 먼저 로그인해 주세요.");
    return;
  }
  if (item.c && item.c !== state.customerId) await switchCustomer(item.c);
  else if (state.conv && state.conv.status !== "open") startNew();
  if (input.disabled) {
    toast("지금은 메시지를 보낼 수 없는 상태입니다.");
    return;
  }
  input.value = item.t;
  onInput();
  input.focus();
  if (window.matchMedia("(max-width: 1080px)").matches) $(".chat-card").scrollIntoView({ behavior: "smooth", block: "start" });
}

async function renderFaults(current) {
  let mode = current;
  if (!mode) {
    try {
      mode = (await api("/v1/demo/sandbox")).fault;
    } catch {
      mode = "none";
    }
  }
  const seg = clear($("#fault-seg"));
  for (const fault of FAULTS) {
    seg.append(
      el("button", {
        type: "button",
        class: `${fault.mode === mode ? "on" : ""} ${fault.mode === mode && fault.mode !== "none" ? "bad" : ""}`,
        dataset: { fault: fault.mode },
        "aria-pressed": fault.mode === mode ? "true" : "false",
        onclick: () => setFault(fault.mode),
        text: fault.label,
      }),
    );
  }
  $("#fault-note").textContent = (FAULTS.find((fault) => fault.mode === mode) || FAULTS[0]).note;
}

async function setFault(mode) {
  try {
    const result = await api("/v1/demo/fault", { method: "PUT", body: { mode } });
    renderFaults(result.fault);
  } catch (error) {
    toast(error.message);
  }
}

async function resetSandbox() {
  try {
    await api("/v1/demo/reset", { method: "POST" });
    await Promise.all([renderFaults(), reloadCustomers()]);
    toast("예시 주문 데이터를 처음 상태로 되돌렸습니다.");
  } catch (error) {
    toast(error.message);
  }
}

async function loadRecordings() {
  const list = clear($("#rec-list"));
  try {
    const { conversations } = await api("/v1/conversations?source=recorded&limit=50");
    if (conversations.length === 0) {
      list.append(el("li", { class: "empty", text: "이 서버에는 저장된 상담 기록이 아직 없습니다." }));
      return;
    }
    const count = $("#rec-count");
    count.textContent = String(conversations.length);
    count.classList.remove("hidden");
    for (const conv of conversations) {
      list.append(
        el(
          "li",
          {},
          el(
            "a",
            { href: `/chat?conversation=${encodeURIComponent(conv.id)}` },
            el("b", { text: conv.title || conv.first_message || "제목 없는 기록" }),
            el("span", { class: "small muted", text: `${conv.customer_name} · 문의 ${conv.turn_count}번${conv.handoff ? " · 상담원 인계" : ""} · ${ago(conv.created_at)}` }),
          ),
        ),
      );
    }
  } catch {
    list.append(el("li", { class: "empty", text: "저장된 상담 기록을 불러오지 못했습니다." }));
  }
}

init();
