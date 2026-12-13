// 운영 화면: 개요(지표) / 검토 대기 / 프롬프트·평가 / 로그 / 계정·감사 기록(관리자).

import { $, api, clear, dateTime, el, int, mountChrome, mountViewerBar, ms, pct, toast, usd } from "/static/common.js";

const TABS = [
  { key: "overview", label: "개요" },
  { key: "review", label: "검토 대기" },
  { key: "prompts", label: "프롬프트·평가" },
  { key: "logs", label: "로그" },
  { key: "accounts", label: "계정·감사 기록", adminOnly: true },
];
const ROLE_LABEL = { customer: "고객", agent: "상담원", admin: "관리자" };
const AUDIT_LABEL = {
  "auth.login": "로그인",
  "conversation.viewed": "대화 열람",
  "auth.login_failed": "로그인 실패",
  "auth.logout": "로그아웃",
  "account.created": "계정 만들기",
  "account.updated": "계정 고치기",
  "account.password_changed": "비밀번호 바꾸기",
  "account.customer_linked": "예시 고객 바꾸기",
  "account.email_changed": "이메일 바꾸기",
  "account.password_reset_requested": "비밀번호 재설정 메일",
  "account.password_reset_mail_failed": "재설정 메일 보내기 실패",
  "account.password_reset": "비밀번호 재설정",
  "auth.totp_enabled": "2단계 인증 켜기",
  "auth.totp_disabled": "2단계 인증 끄기",
  "auth.recovery_code_used": "복구 코드 사용",
  "handoff.claimed": "인계 건 맡기",
  "handoff.replied": "인계 건에 답하기",
  "handoff.resolved": "인계 건 종료",
  "review.marked": "검토 표시",
  "demo.fault_set": "장애 재현 설정",
  "demo.reset": "예시 주문 초기화",
};
const STAGE_LABEL = { retrieval: "지식 검색", llm_agent: "에이전트 모델", llm_checks: "판정 모델(근거·해결)", tools: "주문 시스템 호출" };
const STAGE_COLOR = { retrieval: "butter", llm_agent: "", llm_checks: "lilac", tools: "coral" };
const TOOL_STATUS_LABEL = { ok: "성공", not_found: "찾지 못함", timeout: "시간 초과", unavailable: "시스템 오류", rejected: "거부", invalid: "잘못된 인자", denied: "실행 거부" };
const OUTCOME_LABEL = { answered: "답변", asked: "되묻기", handoff: "인계" };
const KIND_LABEL = { agent: "에이전트", grounding: "근거 판정", resolution: "해결 판정" };
const EVENT_TYPES = ["", "turn.completed", "llm.call", "tool.call", "kb.search", "grounding.blocked", "kb.issue", "handoff.created", "handoff.assigned", "handoff.agent_reply", "handoff.resolved", "feedback", "error", "conversation.created", "demo.fault_set"];

const state = { tab: "overview", source: "", liveSource: "live", metrics: null, release: null, logType: "", autoLogs: false, logTimer: null, me: null };

function visibleTabs() {
  const admin = Boolean(state.me && state.me.can && state.me.can.manage_accounts);
  return TABS.filter((tab) => !tab.adminOnly || admin);
}

async function init() {
  state.release = await mountChrome("ops");
  const engine = state.release && state.release.engine ? state.release.engine.engine : "off";
  state.liveSource = engine === "off" ? "live" : engine;
  const wanted = new URLSearchParams(location.search).get("tab");
  if (TABS.some((tab) => tab.key === wanted)) state.tab = wanted;
  renderTabs();
  renderFilters();
  $("#btn-refresh").addEventListener("click", () => load(true));
  // 계정·감사 기록 구역은 관리자에게만 보인다. 로그인·로그아웃하면 구역 목록부터 다시 그린다.
  state.me = await mountViewerBar($(".ops-head"), (me) => {
    state.me = me;
    renderTabs();
    return load(false);
  });
  renderTabs();
  await load(false);
  setInterval(() => {
    if (state.tab === "overview" || state.tab === "review") load(false);
  }, 10000);
}

function renderTabs() {
  const tabs = clear($("#tabs"));
  const flagged = state.metrics ? state.metrics.flagged.filter((f) => !f.review).length : 0;
  const shown = visibleTabs();
  if (!shown.some((tab) => tab.key === state.tab)) state.tab = "overview";
  for (const tab of shown) {
    tabs.append(
      el(
        "button",
        { class: `tab ${state.tab === tab.key ? "on" : ""}`, type: "button", role: "tab", dataset: { tab: tab.key }, "aria-selected": state.tab === tab.key ? "true" : "false", onclick: () => setTab(tab.key) },
        tab.label,
        tab.key === "review" && flagged ? el("span", { class: "cnt", text: String(flagged) }) : null,
      ),
    );
  }
  for (const tab of TABS) $(`#tab-${tab.key}`).classList.toggle("hidden", tab.key !== state.tab);
  $("#filters").classList.toggle("hidden", !(state.tab === "overview" || state.tab === "review"));
}

async function setTab(key) {
  state.tab = key;
  renderTabs();
  clearInterval(state.logTimer);
  state.logTimer = null;
  await load(false);
}

function renderFilters() {
  const live = state.liveSource;
  const chips = [
    { value: "", label: "전체" },
    { value: live, label: live === "live" ? "실시간 (실제 모델 호출)" : "실시간 (규칙 엔진, LLM 아님)" },
    { value: "recorded", label: "저장된 상담 기록" },
  ];
  const box = clear($("#filters"));
  box.append(el("span", { class: "small muted", text: "집계 대상" }));
  for (const chip of chips) {
    box.append(el("button", { class: `chip ${state.source === chip.value ? "on" : ""}`, type: "button", dataset: { source: chip.value || "all" }, onclick: () => setSource(chip.value), text: chip.label }));
  }
}

async function setSource(value) {
  state.source = value;
  renderFilters();
  await load(false);
}

async function load(announce) {
  try {
    if (state.tab === "overview" || state.tab === "review") {
      state.metrics = await api(`/v1/metrics/summary${state.source ? `?source=${encodeURIComponent(state.source)}` : ""}`);
      renderTabs();
      if (state.tab === "overview") renderOverview();
      else renderReview();
    } else if (state.tab === "prompts") {
      await renderPrompts();
    } else if (state.tab === "accounts") {
      await renderAccounts();
    } else {
      await renderLogs();
    }
    if (announce) toast("새로 불러왔습니다.");
  } catch (error) {
    toast(error.message);
  }
}

// ---- 개요 --------------------------------------------------------------------------

function kpi(cls, label, value, unit, sub, def, extra) {
  return el(
    "div",
    { class: `card kpi ${cls}` },
    el("div", { class: "k-label", text: label }),
    el("div", { class: "k-value" }, value, unit ? el("small", { text: unit }) : null),
    el("div", { class: "k-sub", text: sub }),
    extra || null,
    el("div", { class: "k-def", text: def }),
  );
}

// 화면 맨 위의 한 문장: 숫자를 읽기 전에 결론을 먼저 말한다.
function outcomeSentence(m) {
  const r = m.resolution;
  const resolved = r.resolved_confirmed + r.resolved_assumed;
  if (r.denominator === 0) return el("p", { class: "ops-sentence", text: "이 조건에 해당하는 집계 대상 대화가 아직 없습니다." });
  const latency = m.turns.latency_ms.p50;
  return el(
    "p",
    { class: "ops-sentence" },
    `집계 대상 ${int(r.denominator)}건 중 `,
    el("b", { text: `${int(resolved)}건이 해결로 끝났고` }),
    `(그중 고객이 해결됐다고 한 대화 ${int(r.resolved_confirmed)}건), ${int(r.handed_off)}건은 상담원에게 넘어갔습니다.`,
    latency === null ? "" : ` AI 응답은 중앙값 ${ms(latency)}에 나갔습니다.`,
  );
}

// 해결 내역: 한 줄 누적 막대. 막대의 색 뜻은 아래 범례에 숫자와 함께 적는다.
function outcomeBar(r) {
  const parts = [
    ["확인된 해결", r.resolved_confirmed, "seg-confirmed"],
    ["가정된 해결", r.resolved_assumed, "seg-assumed"],
    ["미해결", r.unresolved, "seg-unresolved"],
    ["상담원 인계", r.handed_off, "seg-handoff"],
  ];
  const total = parts.reduce((sum, [, n]) => sum + n, 0);
  const box = el("section", { class: "panel box outcome-box" }, el("h3", { text: "해결 내역" }));
  if (total === 0) {
    box.append(el("div", { class: "empty", text: "집계할 대화가 없습니다." }));
    return box;
  }
  box.append(
    el("div", { class: "outcome-bar", role: "img", "aria-label": parts.map(([label, n]) => `${label} ${n}건`).join(", ") }, parts.filter(([, n]) => n > 0).map(([label, n, cls]) => el("i", { class: cls, style: { flexGrow: String(n) }, title: `${label} ${n}건` }))),
    el("ul", { class: "outcome-legend" }, parts.map(([label, n, cls]) => el("li", {}, el("i", { class: cls }), el("span", { text: label }), el("b", { class: "num", text: `${int(n)}건` })))),
    el("p", { class: "small muted", text: `분모 제외 ${int(r.excluded)}건(인사뿐인 대화, 고객의 답을 기다리는 대화, 판정하지 못한 대화)은 막대에 넣지 않았습니다.` }),
    el("p", { class: "small muted", text: `판정기가 확신이 낮다고 한 대화(사람 확인 필요) ${int(r.needs_review || 0)}건 · 해결로 본 뒤 24시간 안에 같은 고객이 다시 문의 ${int(r.resolved_then_returned || 0)}건. 두 수는 판정 값을 바꾸지 않고 따로 셉니다.` }),
    qualityLine(r),
  );
  return box;
}

// 해결 판정 위에 얹는 사후 지표: 재문의율(방문자를 아는 대화만)과 검증된 해결(근거 통과 + 24시간 동안 다시 안 옴).
function qualityLine(r) {
  const rc = r.recontact || { trackable: 0, returned: 0, untracked: 0, rate: null };
  const recontact = rc.rate == null ? (rc.untracked ? `재문의율: 해결 ${int(rc.untracked)}건 모두 방문자를 몰라 셀 수 없음` : "재문의율: 볼 수 있는 해결 대화 없음") : `재문의율 ${pct(rc.rate)} (해결 ${int(rc.trackable)}건 중 ${int(rc.returned)}건 다시 문의${rc.untracked ? `, 방문자를 몰라 못 본 ${int(rc.untracked)}건 제외` : ""})`;
  const verified = r.verified_rate == null ? "검증된 해결: 집계할 대화 없음" : `검증된 해결 ${pct(r.verified_rate)} (${int(r.verified || 0)}건, 24시간 지켜보는 중 ${int(r.watching || 0)}건)`;
  return el("p", { class: "small muted quality-line", text: `${recontact} · ${verified}. 검증된 해결은 나간 답이 모두 근거 검사를 통과했고, 24시간 안에 같은 고객이 다시 문의하지 않은 해결입니다.` });
}

function firstPassText(fp) {
  if (!fp || fp.rate == null) return "";
  return ` · 첫 초안 통과 ${pct(fp.rate)} (${int(fp.passed)}/${int(fp.checked)}턴)`;
}

function barRow(label, value, max, text, color) {
  const width = max > 0 ? Math.max(2, (value / max) * 100) : 0;
  return el("div", { class: "bar-row" }, el("span", { text: label }), el("div", { class: "bar-track" }, el("span", { class: `bar-fill ${color || ""}`, style: { width: `${width}%` } })), el("span", { class: "val", text }));
}

function statTable(rows) {
  return el("div", { class: "table-wrap" }, el("table", { class: "data kv" }, el("tbody", {}, rows.map(([label, value]) => el("tr", {}, el("td", { text: label }), el("td", { class: "r", text: value }))))));
}

function renderOverview() {
  const m = state.metrics;
  const box = clear($("#tab-overview"));
  const r = m.resolution;
  const t = m.turns;
  const noData = m.conversations.ai_involved === 0;

  const resolvedCount = r.resolved_confirmed + r.resolved_assumed;
  const grid = el(
    "div",
    { class: "kpi-grid" },
    kpi(
      "kpi-a",
      "고객 확인 해결률",
      r.confirmed_rate == null ? "—" : pct(r.confirmed_rate).replace("%", ""),
      r.confirmed_rate == null ? null : "%",
      r.confirmed_rate == null ? "집계할 대화 없음" : `고객이 해결됐다고 한 ${int(r.resolved_confirmed)}건 ÷ 집계 대상 ${int(r.denominator)}건 · 말없이 끝난 대화까지 넣은 해결률 ${pct(r.rate)} (해결 ${int(resolvedCount)}건)`,
      "확인된 해결 ÷ (해결 + 미해결 + 상담원 인계). 고객이 해결됐다고 말하거나 버튼을 누른 대화만 해결로 셉니다. 답을 받고 말없이 끝난 '가정된 해결'은 아래 해결률에만 넣습니다. 인사뿐인 대화, 고객의 답을 기다리는 대화, 판정하지 못한 대화는 분모에서 뺍니다.",
    ),
    kpi(
      "kpi-b",
      "인계율",
      m.handoff.rate === null ? "—" : pct(m.handoff.rate).replace("%", ""),
      m.handoff.rate === null ? null : "%",
      m.handoff.rate === null ? "집계할 대화 없음" : `인계 ${int(m.handoff.conversations)}건 ÷ AI 관여 ${int(m.conversations.ai_involved)}건 · 지금 대기 ${int(m.handoff.waiting)}건`,
      "상담원에게 넘어간 대화 ÷ AI 관여 대화. AI 처리 턴이 1회 이상이거나 인계 기록이 있는 대화가 분모이며, AI 응답 없이 바로 인계된 대화도 포함합니다.",
    ),
    kpi(
      "kpi-c",
      "근거 보류",
      int(m.grounding.blocked_drafts),
      "건",
      `다시 쓴 턴 ${int(m.grounding.turns_with_revision)} · 끝내 맞추지 못해 인계 ${int(m.grounding.ungrounded_handoffs)} · 그중 지킬 수 없는 약속 ${int(m.grounding.blocked_false_promises || 0)}${firstPassText(m.grounding.first_pass)}`,
      "AI 초안이 근거 검사에 걸려 고객에게 나가지 않은 횟수. 걸린 초안은 한 번 다시 쓰게 하고, 그래도 맞지 않으면 상담원에게 넘깁니다. '지킬 수 없는 약속'은 실행 도구 없이 처리했다고 하거나, 인계하지 않으면서 넘겼다고 하거나, 할 수 없는 후속 연락이나 권한 밖의 보상을 약속해 막힌 초안입니다. 첫 초안 통과는 근거 검사를 받은 턴 중 다시 쓰지 않고 통과한 비율입니다.",
    ),
    kpi(
      "kpi-d",
      "응답 시간 (중앙값)",
      t.latency_ms.p50 === null ? "—" : ms(t.latency_ms.p50).replace(/(ms|초)$/, ""),
      t.latency_ms.p50 === null ? null : ms(t.latency_ms.p50).match(/(ms|초)$/)[0],
      t.latency_ms.p50 === null ? "집계할 응답 없음" : `p95 ${ms(t.latency_ms.p95)} · 최대 ${ms(t.latency_ms.max)} · 응답 ${int(t.total)}건`,
      "고객 메시지를 받은 때부터 AI 응답을 저장할 때까지, 서버 안에서 잰 시간입니다(네트워크 왕복 제외).",
    ),
  );
  box.append(outcomeSentence(m), grid, outcomeBar(r));
  if (noData) {
    box.append(el("div", { class: "empty", style: { marginTop: "18px" } }, "이 조건에 해당하는 대화가 아직 없습니다. ", el("a", { href: "/chat", text: "고객 화면" }), "에서 문의를 보내면 여기에 집계됩니다."));
  }

  const stageMax = Math.max(1, ...Object.values(t.stage_latency_ms).map((s) => s.p95 || 0));
  const stageBox = el(
    "section",
    { class: "panel box" },
    el("h3", { text: "어디에서 시간이 걸리나" }),
    el(
      "div",
      { class: "bars" },
      Object.entries(t.stage_latency_ms).map(([key, s]) => barRow(STAGE_LABEL[key] || key, s.p50 || 0, stageMax, s.n ? `${ms(s.p50)} / ${ms(s.p95)}` : "—", STAGE_COLOR[key])),
    ),
    el("p", { class: "small muted", style: { marginTop: "10px" }, text: "값은 턴마다 그 단계에 쓴 시간의 중앙값 / p95 입니다. 막대는 중앙값." }),
  );

  const llm = m.llm;
  const realCalls = llm.by_engine.anthropic || 0;
  const llmBox = el(
    "section",
    { class: "panel box" },
    el("h3", {}, "모델 호출", el("span", { class: `pill ${realCalls ? "pill-ok" : "pill-warn"}`, text: realCalls ? "실제 모델 호출 포함" : "실제 모델 호출 없음" })),
    statTable([
      ["호출 수", int(llm.calls)],
      ["입력 토큰", int(llm.input_tokens)],
      ["출력 토큰", int(llm.output_tokens)],
      ["캐시에서 읽은 토큰", int(llm.cache_read_tokens)],
      ["추정 비용", llm.cost_usd === null ? "—" : usd(llm.cost_usd)],
    ]),
    el("p", { class: "small muted", style: { marginTop: "10px" }, text: "비용은 응답의 토큰 수에 공개 단가를 곱한 추정치이며 청구서가 아닙니다. 규칙 엔진 응답은 토큰·비용이 0으로 기록됩니다." }),
    el(
      "div",
      { class: "mini-stats", style: { marginTop: "8px" } },
      Object.entries(llm.by_engine).map(([k, v]) => el("span", { class: `pill ${k === "anthropic" ? "pill-ok" : ""}`, text: `${k === "anthropic" ? "실제 모델" : "규칙 엔진(LLM 아님)"} ${v}턴` })),
      // 규칙 엔진만 돈 서버에서는 모델 이름을 보여 주지 않는다(그 이름의 모델이 답한 것이 아니므로).
      realCalls ? Object.entries(llm.by_model).map(([k, v]) => el("span", { class: "pill", text: `${k} ${v}턴` })) : null,
      Object.entries(llm.by_prompt).map(([k, v]) => el("span", { class: "pill pill-warn", text: `프롬프트 ${k} ${v}턴` })),
    ),
  );

  const tools = m.tools;
  const toolMax = Math.max(1, ...Object.values(tools.by_name));
  const toolBox = el(
    "section",
    { class: "panel box" },
    el("h3", {}, "도구 호출", el("span", { class: `pill ${tools.failures ? "pill-bad" : "pill-ok"}`, text: `실패 ${int(tools.failures)}건` })),
    tools.calls === 0 ? el("div", { class: "empty", text: "도구 호출 기록이 없습니다." }) : el("div", { class: "bars" }, Object.entries(tools.by_name).sort((a, b) => b[1] - a[1]).map(([name, count]) => barRow(name, count, toolMax, `${int(count)}회`, "butter"))),
    el("div", { class: "mini-stats", style: { marginTop: "10px" } }, Object.entries(tools.by_status).map(([status, count]) => el("span", { class: `pill ${status === "ok" ? "pill-ok" : status === "not_found" ? "pill-warn" : "pill-bad"}`, text: `${TOOL_STATUS_LABEL[status] || status} ${count}` }))),
    el("p", { class: "small muted", style: { marginTop: "10px" }, text: "실패 = 시간 초과 + 시스템 오류(재시도까지 실패). ‘찾지 못함’은 실패가 아니라 정상 응답입니다." }),
  );

  const reasons = m.handoff.by_reason;
  const reasonMax = Math.max(1, ...reasons.map((x) => x.count));
  const sourceLabel = { model: "AI 판단", system: "시스템 자동", customer: "고객 요청" };
  const reasonBox = el(
    "section",
    { class: "panel box" },
    el("h3", { text: "왜 상담원에게 넘어갔나" }),
    reasons.length === 0 ? el("div", { class: "empty", text: "인계된 대화가 없습니다." }) : el("div", { class: "bars" }, reasons.map((x) => barRow(x.label, x.count, reasonMax, `${int(x.count)}건`, "coral"))),
    el("div", { class: "mini-stats", style: { marginTop: "10px" } }, Object.entries(m.handoff.by_source).map(([k, v]) => el("span", { class: "pill", text: `${sourceLabel[k] || k} ${v}` }))),
  );

  const c = m.conversations;
  const responses = m.responses || {};
  const responseMean = responses.per_conversation;
  const convBox = el(
    "section",
    { class: "panel box" },
    el("h3", { text: "대화와 응답" }),
    statTable([
      ["대화 수 (AI 관여)", `${int(c.total)} (${int(c.ai_involved)})`],
      ["진행 중 / 상담원 응대 중 / 종료", `${int(c.open)} / ${int(c.handed_off)} / ${int(c.closed)}`],
      ["AI 응답", Object.entries(t.by_outcome).map(([k, v]) => `${OUTCOME_LABEL[k] || k} ${v}`).join(" · ") || "—"],
      ["대화당 응답 수", responseMean === null || responseMean === undefined ? "—" : `${Number(responseMean).toFixed(2)}회 (${int(responses.total)}건 ÷ ${int(responses.conversations)}건)`],
      ["처리 오류가 난 턴", int(t.errors)],
      ["검색 결과가 0건이었던 턴", int(m.retrieval.zero_hit_turns)],
      ["답변에 인용된 근거 (문서 / 주문 조회)", `${int(m.retrieval.cited_kb)} / ${int(m.retrieval.cited_tool)}`],
    ]),
    el("p", { class: "small muted", style: { marginTop: "10px" }, text: "대화당 응답 수 = 저장된 AI 응답 수 ÷ AI 관여 대화 수. AI 처리 턴이 1회 이상이거나 인계 기록이 있는 대화를 한 번씩 세며, AI 응답 없이 바로 인계된 대화도 포함합니다. 위 집계 대상 필터를 분자와 분모에 똑같이 적용합니다. 분모가 0이면 —로 표시합니다." }),
  );

  const budget = m.engine.budget;
  const budgetBox = el(
    "section",
    { class: "panel box" },
    el("h3", { text: "공개 데모 보호" }),
    statTable([
      ["지금 엔진", m.engine.label],
      ["하루 모델 비용 상한(추정)", usd(budget.daily_usd_cap)],
      ["오늘 쓴 금액(추정)", usd(budget.spent_usd_today)],
      ["오늘 모델 호출 수", int(budget.llm_calls_today)],
    ]),
    el("p", { class: "small muted", style: { marginTop: "10px" }, text: budget.exhausted ? "오늘 상한에 닿아 새 문의를 받지 않습니다." : "상한에 닿으면 새 문의를 받지 않고 저장된 상담 기록만 보여 줍니다." }),
  );

  box.append(el("div", { class: "ops-grid" }, stageBox, reasonBox, llmBox, toolBox, convBox, budgetBox));
}

// ---- 검토 대기 -----------------------------------------------------------------------

function renderReview() {
  const box = clear($("#tab-review"));
  const flagged = state.metrics.flagged;
  box.append(el("p", { class: "muted", style: { marginTop: "16px" }, text: "근거 검사에 걸린 초안, 처리 오류, 주문 시스템 호출 실패, 지식 문서 점검 요청이 있었던 턴입니다. 최근 50건까지 보여 줍니다." }));
  if (flagged.length === 0) {
    box.append(el("div", { class: "empty", style: { marginTop: "12px" }, text: "검토할 턴이 없습니다." }));
    return;
  }
  const FAILURE_LABEL = { no_evidence: "근거를 받지 못함", contradicted: "근거와 어긋남", insufficient: "근거가 모자람", rule: "코드 규칙에 걸림" };
  const kinds = [...new Set(flagged.map((f) => f.failure).filter(Boolean))];
  const list = el("div", { class: "list-gap", style: { marginTop: "12px" }, id: "flag-list" });
  const draw = (only) => {
    list.replaceChildren(
      ...flagged.filter((f) => !only || f.failure === only).map((flag) => flagCard(flag, FAILURE_LABEL)),
    );
  };
  if (kinds.length) {
    const chips = el("div", { class: "filters", id: "failure-filter" }, el("span", { class: "small muted", text: "막힌 이유" }));
    const redraw = (value) => {
      for (const b of chips.querySelectorAll("button")) b.classList.toggle("on", b.dataset.failure === value);
      draw(value);
    };
    for (const [value, label] of [["", "전체"], ...kinds.map((k) => [k, FAILURE_LABEL[k] || k])]) {
      chips.append(el("button", { class: `chip ${value === "" ? "on" : ""}`, type: "button", dataset: { failure: value }, text: label, onclick: () => redraw(value) }));
    }
    box.append(chips);
  }
  box.append(list);
  draw("");
}

function flagCard(flag, FAILURE_LABEL) {
  return (
    (
        el(
          "div",
          { class: "panel flag" },
          el(
            "div",
            { class: "flag-top" },
            flag.reasons.map((reason) => el("span", { class: "pill pill-bad", text: reason })),
            flag.failure ? el("span", { class: "pill", text: `막힌 이유: ${FAILURE_LABEL[flag.failure] || flag.failure}` }) : null,
            el("span", { class: "pill", text: `응답: ${OUTCOME_LABEL[flag.outcome] || flag.outcome}` }),
            el("span", { class: "small muted", text: `${dateTime(flag.started_at)} · ${flag.turn_seq}번째 문의` }),
          ),
          flag.blocked.map((draft) => el("div", { class: "draft" }, el("b", { text: "고객에게 보내지 않은 초안" }), el("div", { class: "d-text", text: draft.message }), (draft.problems || []).length ? el("ul", {}, draft.problems.map((p) => el("li", { text: p }))) : null)),
          flag.kb_issue ? el("div", { class: "ev-item cited" }, el("b", { text: "지식 문서 점검 요청: " }), flag.kb_issue) : null,
          el("div", {}, el("a", { class: "btn btn-s", href: `/chat?conversation=${encodeURIComponent(flag.conversation_id)}`, target: "_blank", rel: "noopener", text: "대화와 실행 과정 열기" }), " ", el("span", { class: "mono muted", text: flag.conversation_id })),
          reviewRow(flag),
        )
    )
  );
}

const REVIEW_LABEL = { checked: "확인함", fixed: "고침", no_action: "손볼 것 없음" };

// 처리 상태. 누구나 볼 수 있고, 남기는 것은 관리자만 한다.
function reviewRow(flag) {
  const row = el("div", { class: "review-row", dataset: { review: flag.review ? flag.review.status : "none" } });
  const draw = () => {
    const mark = flag.review;
    const isAdmin = state.metrics && state.metrics.viewer === "admin";
    const children = [
      el("span", { class: `pill ${mark ? "pill-ok" : ""}`, text: mark ? `처리 상태: ${REVIEW_LABEL[mark.status] || mark.status}` : "처리 상태: 미확인" }),
      mark && mark.note ? el("span", { class: "small", text: mark.note }) : null,
      mark ? el("span", { class: "small muted", text: dateTime(mark.updated_at) }) : null,
    ];
    if (isAdmin) {
      const select = el("select", { class: "sel", "aria-label": "처리 상태" }, ...Object.entries(REVIEW_LABEL).map(([value, label]) => el("option", { value, text: label })));
      select.value = mark ? mark.status : "checked";
      const note = el("input", { type: "text", maxlength: "500", placeholder: "무엇을 보고 무엇을 했는지(선택)", "aria-label": "메모", value: mark ? mark.note : "" });
      const save = async (status) => {
        try {
          const saved = await api(`/v1/review/${encodeURIComponent(flag.conversation_id)}/${flag.turn_seq}`, { method: "PUT", body: { status, note: status ? note.value : "" } });
          flag.review = saved.review;
          draw();
        } catch (e) {
          toast(e.message);
        }
      };
      children.push(select, note, el("button", { class: "btn btn-s", type: "button", text: "저장", onclick: () => save(select.value) }));
      if (mark) children.push(el("button", { class: "btn btn-s", type: "button", text: "미확인으로", onclick: () => save(null) }));
    }
    row.replaceChildren(...children);
  };
  draw();
  return row;
}

// ---- 프롬프트·평가 ----------------------------------------------------------------------

async function renderPrompts() {
  const box = clear($("#tab-prompts"));
  const data = await api("/v1/prompts");
  const section = el("section", { class: "ops-section" }, el("h2", { text: "프롬프트 버전" }), el("p", { class: "muted", text: "프롬프트는 버전 파일로 관리합니다. 평가에 쓰인 버전은 잠겨서 내용을 바꿀 수 없고, 바꾸려면 새 버전을 만듭니다." }));
  const list = el("div", { class: "prompt-list", id: "prompt-list" });
  for (const version of data.versions) {
    const active = data.active[version.kind] === version.id;
    const viewer = el("div", { class: "hidden viewer" });
    const toggle = el("button", {
      class: "btn btn-s",
      type: "button",
      dataset: { prompt: version.id },
      text: "본문 보기",
      onclick: async () => {
        if (!viewer.classList.contains("hidden")) {
          viewer.classList.add("hidden");
          toggle.textContent = "본문 보기";
          return;
        }
        if (!viewer.firstChild) {
          try {
            const full = await api(`/v1/prompts/${encodeURIComponent(version.id)}`);
            viewer.append(el("pre", { class: "code", text: full.system }));
            const overrides = Object.entries(full.tool_descriptions || {});
            if (overrides.length) viewer.append(el("p", { class: "small muted", style: { margin: "8px 0 4px" }, text: "이 버전이 바꾼 도구 설명" }), el("pre", { class: "code", text: overrides.map(([k, v]) => `${k}: ${v}`).join("\n\n") }));
          } catch (error) {
            viewer.append(el("div", { class: "empty", text: error.message }));
          }
        }
        viewer.classList.remove("hidden");
        toggle.textContent = "본문 접기";
      },
    });
    list.append(
      el(
        "div",
        { class: "panel prompt-item" },
        el(
          "div",
          { class: "p-top" },
          el("b", { class: "mono", text: version.id }),
          el("span", { class: "pill", text: KIND_LABEL[version.kind] || version.kind }),
          active ? el("span", { class: "pill pill-ok", text: "사용 중" }) : null,
          version.locked ? el("span", { class: "pill pill-ink", text: "잠김" }) : el("span", { class: "pill pill-warn", text: "잠기지 않음" }),
          el("span", { class: "small muted mono", text: `sha256 ${version.sha256.slice(0, 12)} · ${version.created} · ${int(version.system_chars)}자` }),
        ),
        el("div", { text: version.summary }),
        version.changes ? el("div", { class: "small muted" }, el("b", { text: "이전 버전에서 바꾼 점: " }), version.changes) : null,
        el("div", {}, toggle),
        viewer,
      ),
    );
  }
  section.append(list);
  box.append(section);

  const evalSection = el("section", { class: "ops-section", id: "eval-section" }, el("h2", { text: "평가 결과" }));
  let evals = null;
  try {
    evals = await api("/v1/evals");
  } catch {
    evals = { available: false, note: "이 서버에는 평가 결과가 실려 있지 않습니다. 저장소의 평가 문서(docs/)에서 문항 수, 판정 기준, 반복 실행 결과를 확인할 수 있습니다.", sections: [] };
  }
  if (evals.note) evalSection.append(el("p", { class: "muted", text: evals.note }));
  if (!evals.available) {
    if (!evals.note) evalSection.append(el("div", { class: "empty", text: "평가 결과가 없습니다." }));
  } else {
    for (const section of evals.sections || []) evalSection.append(evalTable(section));
  }
  box.append(evalSection);
  markScrollable(evalSection);
}

function formatCell(value, format) {
  if (value === null || value === undefined || value === "") return "—";
  if (format === "pct") return pct(value);
  if (format === "int") return int(value);
  if (format === "ms") return ms(value);
  if (format === "usd") return usd(value);
  if (format === "ci") {
    if (Array.isArray(value) && value.length === 2) return `${pct(value[0])} ~ ${pct(value[1])}`;
    return String(value);
  }
  return String(value);
}

function evalTable(section) {
  const columns = section.columns || [];
  const numeric = (format) => ["pct", "int", "ms", "usd", "ci"].includes(format);
  return el(
    "div",
    { class: "eval-block" },
    el("h3", { text: section.title }),
    section.description ? el("p", { class: "small muted", text: section.description }) : null,
    el(
      "div",
      { class: "table-wrap" },
      el(
        "table",
        { class: "data wide" },
        el("thead", {}, el("tr", {}, columns.map((col) => el("th", { class: numeric(col.format) ? "r" : null, text: col.label })))),
        el("tbody", {}, (section.rows || []).map((row) => el("tr", {}, columns.map((col) => el("td", { class: numeric(col.format) ? "r" : null, text: formatCell(row[col.key], col.format) }))))),
      ),
    ),
    el("p", { class: "scroll-hint hidden", text: "표가 넓어 옆으로 밀면 나머지 열이 보입니다. 맨 왼쪽 열(실행 이름)은 고정됩니다." }),
    section.footnote ? el("p", { class: "small muted", style: { marginTop: "6px" }, text: section.footnote }) : null,
  );
}

// 표가 보이는 폭보다 넓으면 오른쪽 끝을 어둡게 하고 안내 글을 보인다(밀어서 더 볼 수 있다는 표시).
function markScrollable(root) {
  for (const wrap of root.querySelectorAll(".table-wrap")) {
    const update = () => {
      const more = wrap.scrollWidth - wrap.clientWidth - wrap.scrollLeft > 4;
      if (more) wrap.setAttribute("data-more", "");
      else wrap.removeAttribute("data-more");
      const hint = wrap.parentElement.querySelector(".scroll-hint");
      if (hint) hint.classList.toggle("hidden", wrap.scrollWidth <= wrap.clientWidth + 4);
    };
    wrap.addEventListener("scroll", update, { passive: true });
    window.addEventListener("resize", update);
    update();
  }
}

// ---- 로그 --------------------------------------------------------------------------

async function renderLogs() {
  const box = $("#tab-logs");
  if (!box.firstChild) {
    box.append(
      el(
        "div",
        { class: "filters" },
        el("label", { class: "small muted", for: "log-type", text: "이벤트 종류" }),
        el(
          "select",
          {
            class: "sel",
            id: "log-type",
            onchange: (event) => {
              state.logType = event.target.value;
              loadLogs();
            },
          },
          EVENT_TYPES.map((type) => el("option", { value: type, text: type || "전체" })),
        ),
        el(
          "label",
          { class: "toggle" },
          el("input", {
            type: "checkbox",
            id: "log-auto",
            onchange: (event) => {
              clearInterval(state.logTimer);
              state.logTimer = event.target.checked ? setInterval(loadLogs, 4000) : null;
            },
          }),
          "4초마다 새로 불러오기",
        ),
      ),
      el("p", { class: "small muted", style: { margin: "10px 0" }, text: "같은 이벤트가 서버의 표준 출력에 한 줄 JSON으로도 남습니다. 고객 메시지 본문은 이벤트에 싣지 않습니다." }),
      el("div", { class: "panel", id: "log-list" }),
    );
  }
  await loadLogs();
}

function hms(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return [date.getHours(), date.getMinutes(), date.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":");
}

// 오늘 일은 시각만, 지난 날의 일은 날짜도 적는다.
function logStamp(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return hms(iso);
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay ? hms(iso) : `${date.getMonth() + 1}.${date.getDate()}. ${hms(iso)}`;
}

async function loadLogs() {
  const list = $("#log-list");
  if (!list) return;
  try {
    const { events } = await api(`/v1/events?limit=120${state.logType ? `&type=${encodeURIComponent(state.logType)}` : ""}`);
    clear(list);
    if (events.length === 0) {
      list.append(el("div", { class: "empty", style: { border: "0" }, text: "기록된 이벤트가 없습니다." }));
      return;
    }
    for (const event of events) {
      const data = { ...(event.data || {}) };
      list.append(
        el(
          "div",
          { class: "log-row" },
          el("span", { class: "num muted", text: logStamp(event.ts) }),
          el("span", { class: "l-type", text: event.type }),
          // 대화 번호를 누르면 그 대화를 읽기 전용으로 연다(관리자가 지난 대화를 찾아 확인하는 길).
          el(
            "span",
            { class: "l-data" },
            event.conversation_id ? el("a", { href: `/chat?conversation=${encodeURIComponent(event.conversation_id)}`, target: "_blank", rel: "noopener", text: event.conversation_id }) : null,
            `${event.conversation_id ? " " : ""}${JSON.stringify(data)}`,
          ),
        ),
      );
    }
  } catch (error) {
    clear(list).append(el("div", { class: "empty", style: { border: "0" }, text: error.message }));
  }
}


// ---- 계정·감사 기록(관리자) -----------------------------------------------------------

async function renderAccounts() {
  const box = $("#tab-accounts");
  const [{ accounts, counts }, { entries }] = await Promise.all([api("/v1/accounts"), api("/v1/audit?limit=100")]);
  clear(box);

  const rows = accounts.map((account) => {
    const own = state.me && state.me.account && state.me.account.id === account.id;
    const toggle = own
      ? el("span", { class: "small muted", text: "내 계정" })
      : el("button", {
          class: "btn btn-s btn-quiet",
          type: "button",
          dataset: { account: account.username },
          onclick: async () => {
            try {
              await api(`/v1/accounts/${account.id}`, { method: "PATCH", body: { disabled: !account.disabled } });
              toast(account.disabled ? `${account.username} 계정을 다시 켰습니다.` : `${account.username} 계정을 껐습니다. 그 계정의 로그인은 모두 풀렸습니다.`);
              await renderAccounts();
            } catch (error) {
              toast(error.message);
            }
          },
          text: account.disabled ? "켜기" : "끄기",
        });
    return el(
      "tr",
      { dataset: { username: account.username } },
      el("td", { class: "mono", text: account.username }),
      el("td", {}, el("span", { class: `pill ${account.role === "customer" ? "" : "pill-ink"}`, text: ROLE_LABEL[account.role] || account.role })),
      el("td", { text: account.display_name }),
      el("td", { text: dateTime(account.created_at) }),
      el("td", { text: account.last_login_at ? dateTime(account.last_login_at) : "—" }),
      el("td", { text: account.disabled ? "꺼짐" : "사용 중" }),
      el("td", { class: "r" }, toggle),
    );
  });

  const username = el("input", { type: "text", id: "acct-username", class: "login-input", autocomplete: "off", autocapitalize: "none", placeholder: "아이디", "aria-label": "아이디", required: true });
  const password = el("input", { type: "password", id: "acct-password", class: "login-input", autocomplete: "new-password", placeholder: "비밀번호(8자 이상)", "aria-label": "비밀번호", required: true });
  const name = el("input", { type: "text", id: "acct-name", class: "login-input", maxlength: "40", autocomplete: "off", placeholder: "이름(기록에 남는 이름)", "aria-label": "이름" });
  const role = el("select", { class: "sel", id: "acct-role", "aria-label": "역할" }, ["agent", "admin", "customer"].map((value) => el("option", { value, text: ROLE_LABEL[value] })));
  const form = el(
    "form",
    {
      class: "acct-form",
      id: "acct-form",
      onsubmit: async (event) => {
        event.preventDefault();
        try {
          await api("/v1/accounts", { method: "POST", body: { username: username.value, password: password.value, role: role.value, display_name: name.value } });
          toast("계정을 만들었습니다.");
          await renderAccounts();
        } catch (error) {
          toast(error.message);
        }
      },
    },
    username,
    password,
    name,
    role,
    el("button", { class: "btn btn-primary", type: "submit", id: "acct-create", text: "계정 만들기" }),
  );

  box.append(
    el(
      "section",
      { class: "panel box", id: "accounts-panel" },
      el("h3", { text: "계정" }),
      el("p", { class: "small muted", text: `고객 ${counts.customer}개 · 상담원 ${counts.agent}개 · 관리자 ${counts.admin}개 · 체험 계정 ${counts.trial}개(목록에는 싣지 않습니다). 상담원·관리자 계정은 여기서만 만듭니다.` }),
      el(
        "div",
        { class: "table-scroll" },
        el("table", { class: "data wide", id: "accounts-table" }, el("thead", {}, el("tr", {}, ["아이디", "역할", "이름", "만든 때", "마지막 로그인", "상태", ""].map((h) => el("th", { text: h })))), el("tbody", {}, rows)),
      ),
      form,
    ),
    el(
      "section",
      { class: "panel box", id: "audit-panel" },
      el("h3", { text: "감사 기록" }),
      el("p", { class: "small muted", text: "누가 무엇을 했는지 최근 100건입니다. 고치거나 지우는 기능은 없고, 1년이 지난 기록은 서버가 지웁니다." }),
      entries.length === 0
        ? el("div", { class: "empty", text: "아직 기록이 없습니다." })
        : el(
            "div",
            { class: "table-scroll" },
            el(
              "table",
              { class: "data wide", id: "audit-table" },
              el("thead", {}, el("tr", {}, ["때", "누가", "역할", "한 일", "대상", "내용"].map((h) => el("th", { text: h })))),
              el(
                "tbody",
                {},
                entries.map((entry) =>
                  el(
                    "tr",
                    { dataset: { action: entry.action } },
                    el("td", { text: logStamp(entry.ts) }),
                    el("td", { class: "mono", text: entry.actor }),
                    el("td", { text: ROLE_LABEL[entry.role] || entry.role }),
                    el("td", { text: AUDIT_LABEL[entry.action] || entry.action }),
                    el("td", { class: "mono", text: entry.target || "" }),
                    el("td", { class: "small", text: Object.keys(entry.data || {}).length ? JSON.stringify(entry.data) : "" }),
                  ),
                ),
              ),
            ),
          ),
    ),
  );
}

init();
