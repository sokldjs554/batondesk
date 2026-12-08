// 저장된 사례 화면(/cases).
// 실제 모델로 돌려 저장해 둔 상담 기록(data/recordings)을 API 로 읽어 그 값 그대로 네 칸에 놓는다.
// 화면에 손으로 옮겨 적은 대화는 없다. 기록이 바뀌면 화면도 따라 바뀐다.
import { $, api, clear, el, engineBadge, keyValueView, messageView, mountChrome, ms, put, sourceBadge, sourceChips, usd } from "/static/common.js";

const CASES = [
  {
    key: "blocked",
    id: "rec_05-no-answer-in-documents",
    tab: "근거 없는 문장을 막음",
    title: "근거가 없는 답변을 어떻게 막는가",
    lead: "AI 가 쓴 첫 답에 문서에 없는 문장이 하나 섞였습니다. 근거 검사가 그 답을 고객에게 보내지 않았고, AI 는 그 문장을 뺀 답을 다시 썼습니다. 아래 네 칸은 저장된 기록의 값 그대로입니다.",
  },
  {
    key: "handoff",
    id: "rec_07-policy-exception",
    tab: "상담원에게 넘김",
    title: "AI 가 정할 수 없는 요청을 어떻게 넘기는가",
    lead: "반품 기간이 지난 주문을 받아 달라는 요청입니다. AI 는 기간이 지난 사실까지만 근거로 답하고, 예외를 줄지는 상담원에게 넘겼습니다. 아래 네 칸은 저장된 기록의 값 그대로입니다.",
  },
];

const params = new URLSearchParams(location.search);
const state = { key: CASES.some((c) => c.key === params.get("case")) ? params.get("case") : CASES[0].key, release: null };

function step(no, title, pill, ...children) {
  return el(
    "li",
    { class: "case-step", dataset: { step: String(no) } },
    el("div", { class: "case-step-head" }, el("span", { class: "case-no", "aria-hidden": "true", text: String(no) }), el("h2", { text: title }), pill || null),
    children,
  );
}

// 고객에게 가지 않은 칸은 테두리와 바탕으로 구분한다.
function held(node) {
  node.classList.add("held");
  return node;
}

function evidenceTitle(ev) {
  const meta = ev.meta || {};
  if (ev.kind === "tool") return `예시 주문 시스템 · ${meta.tool || "조회"}`;
  return meta.doc_title ? `${meta.doc_title} › ${meta.heading}` : ev.title;
}

// 근거 한 건을 원문 그대로 보여 준다. 주문 시스템 조회 결과는 JSON 이라 항목별로 풀어 적는다.
function quote(ev) {
  let body = el("p", { class: "q-text", text: ev.text });
  if (ev.kind === "tool") {
    try {
      body = keyValueView(JSON.parse(ev.text));
    } catch {
      body = el("p", { class: "q-text", text: ev.text });
    }
  }
  return el(
    "blockquote",
    { class: "case-quote", dataset: { evidence: ev.id } },
    el("div", { class: "q-head" }, el("span", { class: "q-id", text: ev.id }), el("span", { text: evidenceTitle(ev) })),
    body,
  );
}

function evidenceBlock(view, citedIds) {
  const cited = view.evidence.filter((ev) => citedIds.includes(ev.id));
  const rest = view.evidence.filter((ev) => !citedIds.includes(ev.id));
  return [
    cited.map(quote),
    rest.length
      ? el(
          "details",
          { class: "case-more" },
          el("summary", { text: `함께 찾았지만 답에 쓰지 않은 문서 ${rest.length}건` }),
          el("ul", {}, rest.map((ev) => el("li", {}, el("b", { text: `${ev.id} ` }), evidenceTitle(ev), " — ", ev.text))),
        )
      : null,
  ];
}

// 검사 결과의 문장은 "근거에 없음: <걸린 문장> — <이유>" 꼴이다. 걸린 문장을 초안 안에서 찾아 표시한다.
function flaggedSpans(problems) {
  return (problems || [])
    .map((problem) => {
      const head = problem.indexOf(": ");
      const tail = problem.indexOf(" — ");
      return head >= 0 && tail > head ? problem.slice(head + 2, tail).trim() : "";
    })
    .filter(Boolean);
}

function markDraft(text, spans) {
  const node = el("p", { class: "case-draft" });
  let rest = text;
  for (const span of spans) {
    const at = rest.indexOf(span);
    if (at < 0) continue;
    put(node, rest.slice(0, at), el("mark", { text: span }));
    rest = rest.slice(at + span.length);
  }
  put(node, rest);
  return node;
}

function facts(turn) {
  return el(
    "div",
    { class: "case-facts" },
    el("span", { text: `모델 호출 ${turn.llm_calls}회` }),
    el("span", { text: `다시 쓴 횟수 ${turn.revisions}` }),
    el("span", { text: `걸린 시간 ${ms(turn.latency_ms)}` }),
    el("span", { text: `추정 비용 ${usd(turn.cost_usd)}` }),
  );
}

function blockedCase(view) {
  const turn = view.turns[0];
  const detail = turn.detail || {};
  const question = view.messages.find((m) => m.role === "customer");
  const answer = view.messages.filter((m) => m.role === "ai").at(-1);
  const blocked = (detail.blocked || [])[0];
  if (!question || !answer || !blocked) return null;
  const citedIds = (answer.payload.citations || []).map((c) => c.id);
  const claims = (detail.grounding && detail.grounding.claims) || [];
  return el(
    "ol",
    { class: "case-steps" },
    step(1, "고객 질문", null, messageView(question)),
    step(
      2,
      "찾은 정책 원문",
      el("span", { class: "pill", text: `답에 쓴 근거 ${citedIds.length}건` }),
      el("p", { class: "why", text: "지식 문서에서 검색해 온 절입니다. AI 는 여기 적힌 것만 근거로 쓸 수 있습니다." }),
      evidenceBlock(view, citedIds),
    ),
    held(
      step(
        3,
        "고객에게 보내지 않은 초안",
        el("span", { class: "pill pill-bad", text: "근거 검사에서 보류" }),
        el("p", { class: "why", text: "AI 가 처음 쓴 답입니다. 표시한 문장이 위의 원문 어디에도 없어 고객에게 나가지 않았습니다." }),
        markDraft(blocked.message, flaggedSpans(blocked.problems)),
        el("div", { class: "case-verdict" }, el("b", { text: "근거 검사가 남긴 이유" }), el("ul", {}, (blocked.problems || []).map((p) => el("li", { text: p })))),
      ),
    ),
    step(
      4,
      "최종 답변",
      el("span", { class: "pill pill-ok", text: "근거와 맞음" }),
      el("p", { class: "why", text: "걸린 문장을 빼고 다시 쓴 답입니다. 다시 검사를 통과한 뒤에 고객에게 나갔습니다." }),
      el("div", { class: "msg ai" }, el("div", { class: "bubble", text: answer.text }), sourceChips(answer.payload.citations)),
      claims.length
        ? el(
            "ul",
            { class: "case-claims", "aria-label": "검사가 확인한 주장" },
            claims.map((c) =>
              el("li", {}, el("span", { class: "c-text", text: c.claim }), el("span", { class: "pill pill-ok", text: `${(c.evidence_ids || []).join(", ")} 에 있음` })),
            ),
          )
        : null,
      facts(turn),
    ),
  );
}

function handoffCase(view) {
  const turn = view.turns[0];
  const question = view.messages.find((m) => m.role === "customer");
  const answer = view.messages.find((m) => m.role === "ai");
  const agent = view.messages.find((m) => m.role === "agent");
  const handoff = view.handoff;
  if (!question || !answer || !handoff) return null;
  const citedIds = (answer.payload.citations || []).map((c) => c.id);
  const provenance = (view.meta && view.meta.provenance) || {};
  return el(
    "ol",
    { class: "case-steps" },
    step(1, "고객 질문", null, messageView(question)),
    step(
      2,
      "확인한 근거",
      el("span", { class: "pill", text: `답에 쓴 근거 ${citedIds.length}건` }),
      el("p", { class: "why", text: "정책 문서의 절과, 주문 시스템에서 조회한 그 주문의 값입니다." }),
      evidenceBlock(view, citedIds),
    ),
    step(
      3,
      "AI 가 고객에게 한 답",
      el("span", { class: "pill pill-bad", text: handoff.reason_label || "상담원에게 넘김" }),
      el("p", { class: "why", text: "기간이 지났다는 사실까지만 답하고, 예외를 줄지는 정하지 않았습니다." }),
      el("div", { class: "msg ai" }, el("div", { class: "bubble", text: answer.text }), sourceChips(answer.payload.citations)),
      facts(turn),
    ),
    step(
      4,
      "상담원에게 전달된 요약",
      el("span", { class: "pill pill-ink", text: "대화·근거와 함께 전달" }),
      el("p", { class: "why", text: "상담원은 대화를 처음부터 읽지 않아도 이 요약과 근거로 이어서 답할 수 있습니다." }),
      el("p", { class: "case-passed", text: handoff.summary }),
      agent
        ? [
            el("p", { class: "why", style: { marginTop: "14px" }, text: `이어서 상담원이 한 답입니다. 이 기록에서는 ${provenance.agent_messages || "사람이 아니라 스크립트가 넣은 글"}입니다.` }),
            messageView(agent),
          ]
        : null,
    ),
  );
}

function origin(view) {
  const p = (view.meta && view.meta.provenance) || {};
  const box = clear($("#case-origin"));
  const day = p.recorded_at ? String(p.recorded_at).slice(0, 10) : "";
  put(
    box,
    sourceBadge("recorded"),
    el("span", { text: `${p.kind || "저장된 기록"}${day ? ` · ${day}` : ""}` }),
    p.agent_model ? el("span", { class: "mono", text: p.agent_model }) : null,
    p.agent_prompt ? el("span", {}, "에이전트 프롬프트 ", el("span", { class: "mono", text: p.agent_prompt })) : null,
    p.customer_messages ? el("span", { text: `고객 글은 ${p.customer_messages}` }) : null,
    p.run_url ? el("a", { href: p.run_url, target: "_blank", rel: "noopener", text: "기록을 만든 실행" }) : null,
  );
  const current = state.release && state.release.prompts ? state.release.prompts.agent.id : null;
  const note =
    current && p.agent_prompt && current !== p.agent_prompt
      ? `지금 이 서버가 새로 답한 것이 아닙니다. 지금 서비스의 프롬프트는 ${current} 이고, 이 기록은 그 전 버전(${p.agent_prompt})으로 만든 것입니다.`
      : "지금 이 서버가 새로 답한 것이 아닙니다. 저장해 둔 기록을 그대로 보여 줍니다.";
  box.append(el("span", { class: "origin-note", text: note }));
}

function live(view) {
  const box = clear($("#case-live"));
  const engine = state.release && state.release.engine ? state.release.engine.engine : null;
  const question = view ? view.messages.find((m) => m.role === "customer") : null;
  const head = el("h2", { id: "case-live-title" }, "여기부터는 실시간입니다", engineBadge(state.release));
  if (engine === "live") {
    put(
      box,
      head,
      el("p", {
        text: `고객 화면에서 묻는 글은 지금 모델이 새로 답합니다. 위 기록과 같은 답이 나온다는 보장은 없습니다. 공개 데모에는 하루 비용 상한이 있습니다.${question ? ` 위 사례의 질문은 "${question.text}" 입니다.` : ""}`,
      }),
      el("div", { class: "case-actions" }, el("a", { class: "btn btn-primary", href: "/chat", id: "case-live-chat", text: "고객 화면에서 직접 물어보기" }), el("a", { class: "btn", href: "/ops", text: "운영 화면에서 집계 보기" })),
    );
  } else if (engine === "off") {
    put(
      box,
      head,
      el("p", { text: "이 서버는 모델 호출이 꺼져 있어 새 문의를 받지 않습니다. 실제 모델로 만들어 저장해 둔 다른 기록은 고객 화면에서 볼 수 있습니다." }),
      el("div", { class: "case-actions" }, el("a", { class: "btn btn-primary", href: "/chat?pane=recordings", id: "case-live-chat", text: "저장된 기록 모두 보기" })),
    );
  } else {
    put(
      box,
      head,
      el("p", { text: "이 서버는 규칙 엔진으로 답합니다(LLM 이 아닙니다). 대화 흐름은 직접 해 볼 수 있지만 답의 품질은 위 기록과 견줄 수 없습니다." }),
      el("div", { class: "case-actions" }, el("a", { class: "btn btn-primary", href: "/chat", id: "case-live-chat", text: "고객 화면에서 직접 해 보기" })),
    );
  }
}

function tabs() {
  put(
    clear($("#case-tabs")),
    CASES.map((c, index) =>
      el(
        "button",
        { class: `tab ${state.key === c.key ? "on" : ""}`, type: "button", role: "tab", dataset: { case: c.key }, "aria-selected": state.key === c.key ? "true" : "false", onclick: () => show(c.key) },
        `사례 ${index + 1} · ${c.tab}`,
      ),
    ),
  );
}

async function show(key) {
  state.key = key;
  const chosen = CASES.find((c) => c.key === key);
  history.replaceState(null, "", key === CASES[0].key ? "/cases" : `/cases?case=${key}`);
  tabs();
  $("#case-title").textContent = chosen.title;
  $("#case-lead").textContent = chosen.lead;
  const body = clear($("#case-body"));
  let view = null;
  try {
    // 기록이 없는 서버에서 없는 대화를 바로 부르면 404 가 콘솔 오류로 남는다. 목록에 있는지 먼저 본다.
    if (!state.recorded) state.recorded = (await api("/v1/conversations?source=recorded&limit=50")).conversations.map((c) => c.id);
    if (state.recorded.includes(chosen.id)) view = await api(`/v1/conversations/${chosen.id}?trace=true`);
  } catch {
    view = null;
  }
  if (state.key !== key) return; // 불러오는 사이에 다른 사례를 골랐다
  const steps = view ? (key === "blocked" ? blockedCase(view) : handoffCase(view)) : null;
  if (!steps) {
    clear($("#case-origin"));
    body.append(
      el(
        "div",
        { class: "case-empty", id: "case-empty" },
        el("p", { text: "이 서버에는 저장된 사례 기록이 없습니다. 기록을 읽지 않도록 띄운 서버이거나 기록이 바뀌었습니다." }),
        el("div", { class: "case-actions" }, el("a", { class: "btn", href: "/chat", text: "고객 화면 열기" })),
      ),
    );
    live(null);
    return;
  }
  origin(view);
  body.append(
    steps,
    el(
      "div",
      { class: "case-actions" },
      el("a", { class: "btn", href: `/chat?conversation=${chosen.id}`, id: "case-open-record", text: "이 기록의 전체 대화와 실행 과정 보기" }),
      key === "handoff" ? el("a", { class: "btn", href: "/desk", text: "상담원 화면에서 인계 건 보기" }) : null,
    ),
  );
  live(view);
}

state.release = await mountChrome("home");
await show(state.key);
