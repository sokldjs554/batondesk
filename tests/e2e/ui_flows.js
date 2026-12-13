// BatonDesk 화면 점검: PC(1440×900)와 모바일(390×844)에서 주요 흐름을 실제로 눌러 보고 캡처한다.
//
// 서버는 규칙 엔진(LLM 아님)으로 띄운다. 그래서 여기서 보는 것은 화면의 동작이지 답변 품질이 아니다.
//   대화와 출처 열기 · 주문 조회 · 주문 시스템 장애 → 인계 카드 · 상담원 화면에서 맡기/답장/종료 ·
//   운영 지표와 검토 대기 · 임베드 위젯 · 오류 상태(600자 초과, 종료된 대화, 끊긴 연결과 재시도) ·
//   보는 범위(다른 방문자에게는 안 보임 → 관리자 로그인 → 보임 → 로그아웃)
//   + 모든 화면에서 가로 스크롤 없음, 누르는 대상 높이 ≥ 40px, 콘솔 오류 없음
//
//   tests/e2e/run.sh            # 서버를 띄우고 이 스크립트를 실행
//   BASE=http://localhost:8811 SHOTS_DIR=var/ui-shots SCALE=2 node tests/e2e/ui_flows.js [desktop|mobile]
const { chromium } = require("playwright");
const path = require("path");

const BASE = process.env.BASE || "http://localhost:8811";
const OUT = path.resolve(process.env.SHOTS_DIR || path.join(__dirname, "..", "..", "var", "ui-shots"));
require("fs").mkdirSync(OUT, { recursive: true });
const SCALE = Number(process.env.SCALE || 1);
// run.sh 가 서버에 넣는 관리자 비밀번호와 같은 값(점검용).
const ADMIN_PASSWORD = process.env.E2E_ADMIN_PASSWORD || "e2e-admin-pass";
let ACTIVE_AGENT = null;
const VIEWPORTS = { desktop: { width: 1440, height: 900 }, mobile: { width: 390, height: 844 } };
const only = process.argv[2];

const results = [];
function check(name, ok, detail = "") {
  results.push({ name, ok: Boolean(ok), detail });
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? "  — " + detail : ""}`);
}

async function noHScroll(page, label) {
  const { sw, cw } = await page.evaluate(() => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth }));
  check(`${label}: 가로 스크롤 없음`, sw <= cw + 1, `scrollWidth=${sw} clientWidth=${cw}`);
}

async function smallTargets(page, label) {
  const small = await page.evaluate(() => {
    const out = [];
    for (const node of document.querySelectorAll("button, a.btn, .site-tabs a, .site-search-btn, .footer a, .chip, .tab, select, input:not([type=checkbox]), textarea")) {
      const r = node.getBoundingClientRect();
      if (r.width === 0 || r.height === 0) continue;
      const style = getComputedStyle(node);
      if (style.visibility === "hidden" || style.display === "none") continue;
      if (r.height < 39.5) out.push(`${node.tagName}.${node.className}:${Math.round(r.height)}px "${(node.textContent || "").trim().slice(0, 14)}"`);
    }
    return out;
  });
  check(`${label}: 누르는 대상 높이 ≥ 40px`, small.length === 0, small.slice(0, 6).join(" | "));
}

async function ask(page, text) {
  const before = await page.locator("#chat-log .msg.ai:not(#greeting), #chat-log .handoff-card").count();
  await page.fill("#input", text);
  await page.click("#btn-send");
  await page.waitForFunction((n) => document.querySelectorAll("#chat-log .msg.ai:not(#greeting), #chat-log .handoff-card").length > n && document.querySelector("#chat-status").classList.contains("hidden"), before, { timeout: 20000 });
}

async function run(name, viewport) {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport, deviceScaleFactor: SCALE, locale: "ko-KR" });
  const errors = [];
  const watch = (page, tag) => {
    page.on("console", (msg) => {
      if (msg.type() !== "error") return;
      const where = msg.location().url || "";
      // 일부러 만든 것은 뺀다: 끊어 본 스트림 요청, 아직 없는 /v1/evals(404), 틀린 비밀번호로 해 본 로그인(401), 규칙에 안 맞는 가입(422).
      if (where.includes("/messages/stream") || where.includes("/v1/evals") || where.includes("/v1/auth/login") || where.includes("/v1/auth/signup")) return;
      errors.push(`${tag}: ${msg.text()} @ ${where}`);
    });
    page.on("pageerror", (err) => errors.push(`${tag}: ${err.message}`));
  };
  const shot = async (page, file, full = true) => {
    // 전체 캡처는 맨 위에서 찍는다(붙어 있는 안내 띠가 중간에 찍히지 않게).
    if (full) await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: path.join(OUT, `${name}-${file}.png`), fullPage: full });
  };
  const L = (s) => `[${name}] ${s}`;

  // 1. 첫 화면
  const page = await context.newPage();
  watch(page, "main");
  await page.goto(`${BASE}/`);
  await page.waitForSelector("#footer-sha");
  check(L("첫 화면: 문제 설명과 3단계 안내가 첫 화면 안에 있음"), await page.evaluate(() => {
    const h1 = document.querySelector(".hero h1").getBoundingClientRect();
    return h1.top < window.innerHeight && document.querySelectorAll(".try-steps li").length === 3;
  }));
  check(L("첫 화면: 엔진 배지"), (await page.textContent("#engine-slot")).includes("규칙 엔진 (LLM 아님)"));
  check(L("첫 화면: 바닥글에 커밋·프롬프트"), (await page.textContent("#footer-prompt")) === ACTIVE_AGENT && (await page.textContent("#footer-sha")).length > 0);
  // 웹 글꼴: 방문자 기기에 Pretendard 가 없어도 같은 글꼴로 그려지는지(글꼴 파일이 실제로 내려와 쓰였는가)
  const fontStatus = await page.evaluate(async () => {
    await document.fonts.ready;
    const faces = [...document.fonts].filter((f) => f.family.includes("Pretendard") && f.status === "loaded");
    return { loaded: faces.length, h1: getComputedStyle(document.querySelector(".hero h1")).fontFamily.split(",")[0] };
  });
  check(L("첫 화면: Pretendard 웹 글꼴이 실제로 내려와 쓰임"), fontStatus.loaded >= 1 && fontStatus.h1.includes("Pretendard"), JSON.stringify(fontStatus));
  check(L("첫 화면: 진입 카드 3개·흐름 7단계·구분 3개"), (await page.locator(".entry").count()) === 3 && (await page.locator(".flow li").count()) === 7 && (await page.locator(".legend .panel").count()) === 3);
  await noHScroll(page, L("첫 화면"));
  await smallTargets(page, L("첫 화면"));
  await shot(page, "01-landing");
  await shot(page, "01-landing-fold", false);

  // 2. 고객 화면: 문서 질문 + 출처
  // 로그인 전에는 문의할 수 없다. 체험 계정을 만들면 바로 시작한다.
  await page.goto(`${BASE}/chat?customer=C-1001`);
  await page.waitForSelector("#login-gate");
  check(L("(i) 로그인 전: 입력이 막혀 있고 체험 계정·로그인·가입 버튼이 보임"), (await page.isDisabled("#input")) && (await page.isDisabled("#btn-handoff")) && (await page.locator("#btn-trial").isVisible()) && (await page.locator("#btn-chat-login").isVisible()) && (await page.locator("#btn-chat-signup").isVisible()));
  const refusedStart = (await page.request.post(`${BASE}/v1/conversations`, { data: { customer_id: "C-1001" } })).status();
  check(L("(i) 로그인 전: 대화 시작 API 는 401"), refusedStart === 401, String(refusedStart));
  await noHScroll(page, L("고객 화면(로그인 전)"));
  await smallTargets(page, L("고객 화면(로그인 전)"));
  await shot(page, "02a-chat-login-gate");
  await page.click("#btn-chat-signup");
  await page.waitForFunction(() => document.querySelectorAll("#signup-customer option").length === 3);
  check(L("(i) 가입 창: 아이디·비밀번호·예시 고객"), (await page.locator("#login-username").isVisible()) && (await page.locator("#signup-customer option").count()) === 3 && (await page.textContent("#login-submit")) === "가입하고 시작");
  await page.fill("#login-username", "ab");
  await page.fill("#login-password", "short");
  await page.click("#login-submit");
  await page.waitForFunction(() => document.querySelector("#login-error")?.textContent.length > 0);
  check(L("(i) 가입 창: 규칙에 안 맞는 아이디는 이유를 알림"), (await page.textContent("#login-error")).includes("3~32자"));
  await smallTargets(page, L("가입 창"));
  await shot(page, "02b-chat-signup", false);
  await page.click("#sheet-close");
  await page.click("#btn-trial");
  await page.waitForSelector("#greeting");
  const trialNote = await page.textContent("#trial-note");
  check(L("(i) 체험 계정: 만든 아이디·비밀번호를 한 번 보여 주고 바로 문의할 수 있음"), /guest-[0-9a-f]{8}/.test(trialNote) && trialNote.includes("비밀번호") && !(await page.isDisabled("#input")) && (await page.textContent("#chat-account")).includes("고객 계정 guest-"));
  const sessionCookie = (await context.cookies()).find((c) => c.name === "bd_session");
  check(L("(i) 로그인 쿠키는 스크립트가 읽지 못함(HttpOnly)"), Boolean(sessionCookie) && sessionCookie.httpOnly && sessionCookie.sameSite === "Lax" && !(await page.evaluate(() => document.cookie)).includes("bd_session"));
  await page.evaluate(() => sessionStorage.clear());
  await page.reload();
  await page.waitForSelector("#greeting");
  check(L("(i) 새로 고쳐도 로그인이 유지되고 비밀번호 안내는 다시 보이지 않음"), (await page.locator("#trial-note").count()) === 0 && (await page.textContent("#chat-account")).includes("guest-"));
  await shot(page, "02-chat-empty");
  await ask(page, "무료배송으로 받은 상품을 단순변심으로 반품하면 배송비가 얼마인가요?");
  check(L("(a) 문서 질문에 AI 답변과 출처 표시"), (await page.locator("#chat-log .msg.ai:not(#greeting) .source-chip").count()) >= 1);
  check(L("(a) 실행 과정 패널이 채워짐"), (await page.locator("#trace .step").count()) >= 3);
  check(L("(a) 해결 여부 버튼 표시"), (await page.locator("#fb-yes").count()) === 1);
  // 넓은 화면에서는 '응답 과정' 구역이 자동으로 열려 있어 요약 줄을 따로 보이지 않는다(구역이 이미 같은 내용을 보여 준다). 좁은 화면에서는 다른 구역을 보고 있어도 한 줄로 보인다.
  const paneOpen = await page.locator("#pane-trace").isVisible();
  check(L("(a) 방금 응답 요약: 과정 구역이 열려 있거나, 아니면 요약 줄이 보임"), (paneOpen || (await page.locator("#last-turn").isVisible())) && (await page.textContent("#last-turn")).includes("근거와 맞음") && !(await page.textContent("#last-turn")).includes("null"));
  check(L("(a) 응답이 나오면 넓은 화면은 '응답 과정'이 자동으로 열림"), name === "mobile" || paneOpen);
  await page.locator("#chat-log .msg.ai:not(#greeting) .linkbtn").first().click();
  await page.waitForFunction(() => !document.querySelector("#pane-trace").classList.contains("hidden"));
  check(L("(a) '이 응답이 만들어진 과정'을 누르면 과정 구역이 열림"), (await page.locator("#pane-trace .step").first().isVisible()));
  await shot(page, "03a-chat-trace", false);
  await page.click('#demo-tabs [data-pane="tools"]');
  await page.locator("#chat-log .source-chip").first().click();
  await page.waitForSelector(".sheet .passage");
  check(L("(a) 출처를 누르면 근거 본문과 적용 여부가 열림"), (await page.textContent(".sheet")).includes("현재 적용 중") && (await page.textContent(".sheet .passage")).length > 20);
  await shot(page, "03-chat-source", false);
  await page.click("#sheet-close");
  await page.click("#fb-yes");
  await page.waitForFunction(() => document.querySelector("#chat-log .feedback") && document.querySelector("#chat-log .feedback").textContent.includes("해결됐어요"));
  check(L("(a) 해결됐어요 기록"), true);

  // 3. 주문 조회
  await ask(page, "BM-24012 주문 어디쯤 왔나요?");
  check(L("(b) 주문 조회 답변에 주문 시스템 출처"), (await page.locator("#chat-log .source-chip.tool").count()) >= 1);
  await page.locator("#chat-log .source-chip.tool").last().click();
  await page.waitForSelector(".sheet .kv-table");
  check(L("(b) 도구 근거가 '예시 주문 시스템 조회 결과'로 표시"), (await page.textContent(".sheet")).includes("예시 주문 시스템 조회 결과") && (await page.textContent(".sheet")).includes("운송장 번호"));
  await shot(page, "04-chat-tool-source", false);
  await page.click("#sheet-close");
  await shot(page, "05-chat-after-order");
  await noHScroll(page, L("고객 화면"));
  await smallTargets(page, L("고객 화면"));

  // 4. 장애 재현 → 인계 카드 (넓은 화면에서는 답이 나오면 '응답 과정' 구역이 자동으로 열리므로 도구 구역을 다시 연다)
  await page.click('#demo-tabs [data-pane="tools"]');
  await page.click('#fault-seg [data-fault="error"]');
  await page.waitForFunction(() => document.querySelector('#fault-seg [data-fault="error"]').classList.contains("on"));
  await page.click("#btn-new");
  await ask(page, "BM-24011 주문 지금 어떤 상태예요?");
  check(L("(c) 주문 시스템 오류 → 인계 카드"), (await page.locator("#chat-log .handoff-card").count()) === 1 && (await page.textContent("#chat-log .handoff-card")).includes("주문 시스템 오류"));
  check(L("(c) 인계 뒤 대기 배너, 입력은 가능"), (await page.textContent("#chat-banner")).includes("상담원이 대화를 이어받았습니다") && !(await page.isDisabled("#input")));
  check(L("(c) 실행 과정에 도구 실패 표시"), (await page.textContent("#trace")).includes("시스템 오류"));
  await page.locator("#chat-log .handoff-card summary").click();
  await shot(page, "06-chat-fault-handoff");
  await page.click('#demo-tabs [data-pane="tools"]');
  await page.click('#fault-seg [data-fault="none"]');
  await page.waitForFunction(() => document.querySelector('#fault-seg [data-fault="none"]').classList.contains("on"));

  // 5. 고객이 상담원 연결 → 상담원 화면에서 맡고 답하고 종료
  await page.click('#demo-tabs [data-pane="tools"]');
  await page.click('#cust-row [data-customer="C-1002"]');
  await page.waitForSelector("#greeting");
  await page.click("#btn-handoff");
  await page.waitForSelector("#chat-log .handoff-card");
  const convId = await page.evaluate(() => sessionStorage.getItem("bd.conv.C-1002"));
  check(L("(d) 상담원 연결 버튼 → 인계 카드"), Boolean(convId));

  const desk = await context.newPage();
  watch(desk, "desk");
  await desk.goto(`${BASE}/desk`);
  await desk.waitForSelector("#rail .ticket");
  const hid = await desk.evaluate(async (cid) => {
    const { handoffs } = await (await fetch("/v1/handoffs")).json();
    return handoffs.find((h) => h.conversation_id === cid).id;
  }, convId);
  await desk.click(`#rail .ticket[data-handoff="${hid}"]`);
  await desk.waitForFunction((id) => document.querySelector(`#rail .ticket[data-handoff="${id}"]`)?.classList.contains("on") && document.querySelector("#summary-card"), hid);
  check(L("(d) 상담원 화면: 요약·대화·근거·도구·초안 구역"), (await desk.locator("#summary-card").count()) === 1 && (await desk.locator("#timeline .msg").count()) >= 2 && (await desk.locator("#evidence-box").count()) === 1 && (await desk.locator("#tool-box").count()) === 1 && (await desk.locator("#draft-box").count()) === 1);
  await shot(desk, "07-desk-waiting");
  await desk.fill("#agent-name", "민지");
  await desk.dispatchEvent("#agent-name", "change");
  await desk.click("#btn-claim");
  await desk.waitForFunction(() => !document.querySelector("#btn-claim"));
  check(L("(d) 맡기 → 진행 상태"), (await desk.textContent("#summary-card")).includes("진행 중"));
  await desk.fill("#reply-text", "안녕하세요, 상담원 민지입니다. 넘겨받은 내용 확인했습니다.");
  await desk.click("#btn-reply");
  await desk.waitForFunction(() => document.querySelectorAll("#timeline .msg.agent").length === 1);
  await page.bringToFront();
  await page.waitForSelector("#chat-log .msg.agent", { timeout: 8000 });
  check(L("(d) 상담원 답변이 고객 화면에 도착"), (await page.textContent("#chat-log .msg.agent")).includes("상담원 민지입니다"));
  await page.fill("#input", "네, 기다릴게요.");
  await page.click("#btn-send");
  await page.waitForFunction(() => document.querySelectorAll("#chat-log .msg.customer:not(.pending)").length >= 2 && document.querySelector("#chat-status").classList.contains("hidden"));
  check(L("(d) 인계 중 고객 메시지에는 AI가 답하지 않음"), (await page.locator("#chat-log .msg.ai:not(#greeting)").count()) === 0);
  await shot(page, "08-chat-agent-reply");
  // 인계 중에는 새 메시지를 기다리는 요청이 계속 돌며 화면을 갱신한다. 새 메시지가 없으면 읽던 자리를 그대로 둬야 한다
  // (사용자 평가: "위에 있는 내용을 올려볼 때 자꾸만 밑으로 내려가서 보기가 힘든 점").
  const scrollable = await page.evaluate(() => {
    const box = document.querySelector("#chat-log");
    box.style.maxHeight = "160px";
    box.style.flex = "none";
    box.scrollTop = 0;
    return box.scrollHeight > box.clientHeight + 100;
  });
  await page.waitForTimeout(4500);
  const scrollTop = await page.evaluate(() => document.querySelector("#chat-log").scrollTop);
  check(L("(d) 인계 중 위로 올려 읽던 자리가 유지됨"), scrollable && scrollTop === 0, `scrollable=${scrollable} scrollTop=${scrollTop}`);
  // 위로 올려 읽는 중에 상담원의 새 답이 오면 자리는 그대로 두고 알림을 띄운다. 누르면 맨 아래로 간다.
  await desk.evaluate((id) => fetch(`/v1/handoffs/${id}/reply`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ agent_name: "민지", text: "배송 기사님께 확인해 보겠습니다." }) }), hid);
  await page.waitForSelector("#new-msg-pill:not(.hidden)", { timeout: 8000 });
  const heldAt = await page.evaluate(() => document.querySelector("#chat-log").scrollTop);
  await page.click("#new-msg-pill");
  const afterPill = await page.evaluate(() => {
    const box = document.querySelector("#chat-log");
    return { atBottom: box.scrollHeight - box.scrollTop - box.clientHeight < 4, hidden: document.querySelector("#new-msg-pill").classList.contains("hidden") };
  });
  check(L("(d) 올려 읽는 중에 온 새 메시지는 알림으로 알리고, 누르면 맨 아래로 감"), heldAt === 0 && afterPill.atBottom && afterPill.hidden, JSON.stringify({ heldAt, ...afterPill }));
  await page.evaluate(() => {
    const box = document.querySelector("#chat-log");
    box.style.maxHeight = "";
    box.style.flex = "";
    box.scrollTop = box.scrollHeight;
  });
  await desk.bringToFront();
  await desk.waitForFunction(() => document.querySelectorAll("#timeline .msg.customer").length >= 2, null, { timeout: 8000 });
  check(L("(d) 고객의 추가 메시지가 상담원 화면에 도착"), true);
  await shot(desk, "09-desk-assigned");
  await noHScroll(desk, L("상담원 화면"));
  await smallTargets(desk, L("상담원 화면"));
  await desk.fill("#resolve-note", "안내 완료");
  await desk.click("#btn-close");
  await desk.waitForFunction(() => !document.querySelector("#reply-box"));
  check(L("(d) 종료 처리"), (await desk.textContent("#detail")).includes("종료된 건입니다"));
  await shot(desk, "10-desk-resolved");
  // AI가 넘긴 건(주문 시스템 오류): 근거·도구 호출이 채워진 모습
  await desk.click('#tabs [data-filter="all"]');
  const failedId = await desk.evaluate(async () => {
    const { handoffs } = await (await fetch("/v1/handoffs")).json();
    return handoffs.find((h) => h.reason === "tool_failure").id;
  });
  await desk.click(`#rail .ticket[data-handoff="${failedId}"]`);
  await desk.waitForFunction(() => document.querySelector("#tool-box table"));
  check(L("(d) AI가 넘긴 건: 도구 호출 결과와 근거 목록 표시"), (await desk.textContent("#tool-box")).includes("시스템 오류") && (await desk.locator("#evidence-box .ev-item").count()) >= 1 && (await desk.textContent("#summary-card")).includes("AI가 판단해 넘김"));
  await shot(desk, "10b-desk-tool-failure");
  await noHScroll(desk, L("상담원 화면(도구 실패 건)"));
  await page.bringToFront();
  await page.waitForSelector("#btn-new-inline", { timeout: 8000 });
  check(L("(g) 종료된 대화: 입력 막힘 + 새 대화 버튼"), (await page.isDisabled("#input")) && (await page.textContent("#chat-banner")).includes("상담이 종료되었습니다"));
  await shot(page, "11-chat-closed", false);

  // 6. 오류 상태: 글자 수 초과, 네트워크 끊김
  await page.click("#btn-new-inline");
  await page.waitForSelector("#greeting");
  await page.fill("#input", "가".repeat(601));
  await page.click("#btn-send");
  check(L("(g) 600자 초과 안내"), (await page.textContent("#composer-msg")).includes("600자까지"));
  await shot(page, "12-chat-too-long", false);
  await page.fill("#input", "");
  await page.route("**/messages/stream", (route) => route.abort());
  await page.fill("#input", "반품 기한이 어떻게 되나요?");
  await page.click("#btn-send");
  await page.waitForSelector("#chat-log .error-bubble");
  check(L("(g) 네트워크 끊김 → 다시 보내기 버튼"), (await page.locator("#btn-retry").count()) === 1);
  await shot(page, "13-chat-network-error", false);
  await page.unroute("**/messages/stream");
  const aiBefore = await page.locator("#chat-log .msg.ai:not(#greeting)").count();
  await page.click("#btn-retry");
  await page.waitForFunction((n) => document.querySelectorAll("#chat-log .msg.ai:not(#greeting):not(.streaming)").length > n, aiBefore, { timeout: 20000 });
  check(L("(g) 다시 보내기로 복구"), (await page.locator("#chat-log .error-bubble").count()) === 0 && (await page.locator("#chat-log .msg.customer").count()) === 1);

  // 7. 운영 화면
  const ops = await context.newPage();
  watch(ops, "ops");
  await ops.goto(`${BASE}/ops`);
  await ops.waitForSelector(".kpi-grid .kpi");
  const kpiText = await ops.textContent(".kpi-grid");
  check(L("(e) 운영 지표가 비어 있지 않음"), /해결률/.test(kpiText) && !/집계할 대화 없음/.test(kpiText) && (await ops.locator(".ops-grid .bar-row").count()) >= 5, kpiText.replace(/\s+/g, " ").slice(0, 120));
  check(L("(e) 해결률 정의가 화면에 보임"), kpiText.includes("분모에서 뺍니다"));
  const qualityText = (await ops.textContent(".quality-line")) || "";
  check(L("(e) 고객 확인 해결률이 첫 숫자이고 재문의율·검증된 해결이 보임"), kpiText.includes("고객 확인 해결률") && /재문의율/.test(qualityText) && /검증된 해결/.test(qualityText), qualityText.slice(0, 120));
  await shot(ops, "14-ops-overview");
  await noHScroll(ops, L("운영 화면 개요"));
  await smallTargets(ops, L("운영 화면"));
  await ops.click('#filters [data-source="recorded"]');
  await ops.waitForFunction(() => document.querySelector(".kpi-grid").textContent.includes("집계할 대화 없음"));
  check(L("(e) 저장된 기록 필터: 빈 값은 — 와 '집계할 대화 없음'"), (await ops.textContent(".kpi-a .k-value")).trim() === "—");
  await shot(ops, "15-ops-empty", false);
  await ops.click('#filters [data-source="all"]');
  await ops.click('#tabs [data-tab="review"]');
  await ops.waitForSelector("#flag-list .flag");
  check(L("(e) 검토 대기 목록"), (await ops.locator("#flag-list .flag").count()) >= 1 && (await ops.textContent("#flag-list")).includes("주문 시스템 호출 실패"));
  check(L("(e) 처리 상태: 방문자는 미확인만 보고 저장 칸은 없다"), (await ops.textContent("#flag-list")).includes("처리 상태: 미확인") && (await ops.locator("#flag-list .review-row select").count()) === 0);
  await shot(ops, "16-ops-review");
  await ops.click('#tabs [data-tab="prompts"]');
  await ops.waitForSelector("#prompt-list .prompt-item");
  await ops.click(`#prompt-list [data-prompt="${ACTIVE_AGENT}"]`);
  await ops.waitForSelector("#prompt-list pre.code");
  check(L("(e) 프롬프트 버전 목록과 본문 보기"), (await ops.locator("#prompt-list .prompt-item").count()) >= 3 && (await ops.textContent("#prompt-list pre.code")).includes("바통마켓"));
  // 저장소에 실제 모델 평가 결과(eval_results/index.json)가 있으면 표로, 없으면 없다는 안내로 보인다.
  const evalTables = await ops.locator("#eval-section table.data").count();
  const evalText = await ops.textContent("#eval-section");
  check(L("(e) 평가 결과: 표 또는 없음 안내"), evalTables >= 1 ? evalText.includes("통과율") && evalText.includes("개발용") : evalText.length > 20);
  await shot(ops, "17-ops-prompts");
  await noHScroll(ops, L("운영 화면 프롬프트"));
  await ops.click('#tabs [data-tab="logs"]');
  await ops.waitForSelector("#log-list .log-row");
  check(L("(e) 로그 목록"), (await ops.locator("#log-list .log-row").count()) >= 5);
  await ops.selectOption("#log-type", "handoff.created");
  await ops.waitForFunction(() => [...document.querySelectorAll("#log-list .l-type")].every((n) => n.textContent === "handoff.created"));
  await shot(ops, "18-ops-logs");
  await noHScroll(ops, L("운영 화면 로그"));

  // 검토 대기 → 읽기 전용 대화
  const flaggedId = await ops.evaluate(async () => (await (await fetch("/v1/metrics/summary")).json()).flagged[0].conversation_id);
  const ro = await context.newPage();
  watch(ro, "readonly");
  await ro.goto(`${BASE}/chat?conversation=${flaggedId}`);
  await ro.waitForSelector("#chat-log .handoff-card");
  check(L("읽기 전용 보기: 입력 영역 숨김 + 실행 과정 표시"), (await ro.locator("#composer").isHidden()) && (await ro.locator("#btn-handoff").isHidden()) && (await ro.textContent("#chat-banner")).includes("읽기 전용") && (await ro.locator("#pane-trace .step").first().isVisible()));
  await shot(ro, "19-chat-readonly");

  // 7b. 사람 검수 화면: 정답 없이 문항을 보여 주고, 고른 답을 브라우저에만 저장했다가 글자로 내보낸다
  const rv = await context.newPage();
  watch(rv, "review");
  await rv.goto(`${BASE}/review`);
  await rv.waitForSelector(".review-suite");
  await rv.evaluate(() => Object.keys(localStorage).filter((k) => k.startsWith("bd.review.")).forEach((k) => localStorage.removeItem(k)));
  await rv.reload();
  await rv.waitForSelector(".review-suite");
  check(L("검수: 묶음 세 개와 건수"), (await rv.locator("button.review-suite").count()) === 3 && (await rv.textContent(".review-suites")).includes("0 / 24"));
  check(L("검수: 첫 화면에 \"null\" 같은 빈 값 글자가 없음"), !(await rv.textContent("#review-root")).includes("null"));
  await shot(rv, "50-review-intro");
  await rv.fill("#reviewer", "점검용");
  await rv.click('button.review-suite[data-suite="grounding"]');
  await rv.waitForSelector("#choices");
  const itemText = await rv.textContent("#review-root");
  check(L("검수: 근거·대화·답변이 보이고 정답은 보이지 않음"), itemText.includes("판정할 답변") && itemText.includes("근거") && !/G-T-\d{3}|ungrounded|grounded/.test(itemText));
  await noHScroll(rv, L("검수 문항"));
  await smallTargets(rv, L("검수 문항"));
  await shot(rv, "51-review-grounding");
  await rv.click('#choices [data-value="grounded"]');
  await rv.waitForFunction(() => document.querySelector("#progress").textContent.includes("2 / 24"));
  // 두 번째 문항(G02)에는 주문 조회 결과가 근거로 있다.
  check(L("검수: 도구 결과의 주요 값이 JSON 위에 우리말 이름으로"), (await rv.locator(".review-kv").count()) >= 1 && (await rv.textContent(".review-kv")).includes("결제 금액"));
  await rv.reload();
  await rv.waitForSelector("#progress");
  check(L("검수: 새로 고쳐도 이어서 진행"), (await rv.textContent("#progress")).includes("2 / 24"));
  // 같은 브라우저에서 탭을 새로 열면(다른 사람일 수 있다) 하던 문항이 아니라 첫 화면과 알림이 먼저 나온다.
  const rv2 = await rv.context().newPage();
  await rv2.goto(`${BASE}/review`);
  await rv2.waitForSelector("#review-previous");
  check(L("검수: 새 탭에서는 문항이 아니라 남아 있는 검수 알림부터"), (await rv2.locator("#choices").count()) === 0 && (await rv2.locator("#btn-fresh").count()) === 1);
  await rv2.close();
  await rv.click("#btn-home");
  await rv.click('button.review-suite[data-suite="resolution"]');
  await rv.waitForSelector("#choices");
  check(L("검수: 해결 판정은 다섯 가지 중 하나"), (await rv.locator("#choices .review-choice").count()) === 5);
  await rv.click("#btn-home");
  await rv.click('button.review-suite[data-suite="agent"]');
  await rv.waitForSelector("#choices");
  check(L("검수: 에이전트 응대에는 기준과 응대 기록이 함께 보임"), (await rv.textContent("#review-root")).includes("기대한 행동") && (await rv.locator(".review-line").count()) >= 2);
  await shot(rv, "52-review-agent");
  await rv.click("#btn-home");
  await rv.click("#btn-result");
  await rv.waitForSelector("#export");
  const exported = JSON.parse(await rv.inputValue("#export"));
  check(L("검수: 결과에 표본 번호·검수자·고른 답이 들어 있음"), exported.kit.length === 12 && exported.reviewer === "점검용" && Object.keys(exported.labels).length === 1 && Object.values(exported.labels)[0].label === "grounded");
  await noHScroll(rv, L("검수 결과"));
  await shot(rv, "53-review-result");
  // 같은 브라우저에서 다른 사람이 이어받는 경우: 남아 있는 검수를 알리고, 새로 시작하면 답을 치우되 보관한다.
  await rv.click("#btn-back");
  await rv.waitForSelector("#review-previous");
  check(L("검수: 남아 있는 검수를 첫 화면에서 알림"), (await rv.textContent("#review-previous")).includes("검수자 ‘점검용’, 1 / 58건"));
  await rv.click("#btn-fresh");
  await rv.click("#btn-fresh-cancel");
  check(L("검수: 새로 시작을 취소하면 그대로"), (await rv.locator("#btn-fresh").count()) === 1 && (await rv.textContent(".review-suites")).includes("1 / 24"));
  await rv.click("#btn-fresh");
  await smallTargets(rv, L("검수 첫 화면(새로 시작 확인)"));
  await shot(rv, "54-review-fresh");
  await rv.click("#btn-fresh-confirm");
  await rv.waitForFunction(() => !document.querySelector("#review-previous"));
  const fresh = await rv.evaluate(() => {
    const key = Object.keys(localStorage).find((k) => k.startsWith("bd.review.") && k.endsWith(".archive"));
    const kept = JSON.parse(localStorage.getItem(key) || "[]");
    return { name: document.querySelector("#reviewer").value, pills: document.querySelector(".review-suites").textContent, kept: kept.length, keptReviewer: kept[0]?.reviewer, keptLabels: Object.keys(kept[0]?.labels || {}).length };
  });
  check(L("검수: 다른 사람으로 새로 시작 → 빈 상태, 이전 답은 보관"), fresh.name === "" && fresh.pills.includes("0 / 24") && fresh.kept === 1 && fresh.keptReviewer === "점검용" && fresh.keptLabels === 1, JSON.stringify(fresh));
  await rv.click("#btn-result");
  await rv.waitForSelector("#review-kept");
  const afterFresh = JSON.parse(await rv.inputValue("#export"));
  const keptText = await rv.textContent("#review-kept");
  check(L("검수: 새 결과는 비어 있고, 보관된 이전 검수는 이름·건수만 보임"), Object.keys(afterFresh.labels).length === 0 && keptText.includes("점검용") && keptText.includes("1건") && !keptText.includes("grounded"));
  await noHScroll(rv, L("검수 결과(보관된 이전 검수)"));
  await rv.evaluate(() => Object.keys(localStorage).filter((k) => k.startsWith("bd.review.")).forEach((k) => localStorage.removeItem(k)));
  await rv.close();

  // 8. 임베드
  const emb = await context.newPage();
  watch(emb, "embed");
  await emb.goto(`${BASE}/embed-demo`);
  await emb.waitForSelector(".bd-launcher");
  await emb.waitForFunction(() => document.querySelector("#order-status").textContent !== "—");
  await shot(emb, "20-embed-closed", false);
  await emb.click(".bd-launcher");
  const frame = emb.frameLocator(".bd-frame");
  await frame.locator("#greeting").waitFor({ timeout: 10000 });
  check(L("(f) 임베드: 버튼을 누르면 위젯 안에 채팅이 열림"), (await frame.locator("#input").count()) === 1 && (await frame.locator(".demo-col").isHidden()) && (await frame.locator(".notice").isVisible()));
  await frame.locator("#input").fill("BM-24011 주문 지금 어떤 상태예요?");
  await frame.locator("#btn-send").click();
  await frame.locator("#chat-log .msg.ai:not(#greeting):not(.streaming) .bubble").waitFor({ timeout: 20000 });
  check(L("(f) 임베드: 위젯 안에서 문의·답변"), (await frame.locator("#chat-log .source-chip").count()) >= 1);
  await shot(emb, "21-embed-open", false);
  await noHScroll(emb, L("임베드 예시"));
  await emb.click(".bd-close");
  check(L("(f) 임베드: 닫기"), await emb.locator(".bd-panel").isHidden());

  // 9. 보는 범위: 로그인하지 않은 다른 브라우저에는 위에서 만든 대화가 보이지 않고, 관리자로 들어오면 보인다.
  check(L("(h) 만든 사람의 상담원 화면: 고객 계정 표시와 자기 인계 건"), (await desk.textContent("#viewer-role")) === "고객" && (await desk.textContent("#viewer-name")).startsWith("guest-") && (await desk.locator("#rail .ticket").count()) >= 1);
  const otherContext = await browser.newContext({ viewport, deviceScaleFactor: SCALE, locale: "ko-KR" });
  const other = await otherContext.newPage();
  watch(other, "other");
  await other.goto(`${BASE}/desk`);
  await other.waitForSelector("#viewer-role");
  await other.waitForSelector("#rail .empty");
  check(L("(h) 다른 방문자: 남의 인계 건이 보이지 않음"), (await other.locator("#rail .ticket").count()) === 0 && (await other.textContent("#viewer-role")) === "방문자" && (await other.textContent("#viewer-bar")).includes("로그인 전에는 저장된 예시 기록만"));
  const direct = [(await other.request.get(`${BASE}/v1/conversations/${convId}`)).status(), (await other.request.get(`${BASE}/v1/handoffs/${hid}`)).status()];
  check(L("(h) 다른 방문자: 대화·인계 번호를 알아도 열지 못함(404)"), direct[0] === 404 && direct[1] === 404, JSON.stringify(direct));
  const seen = await other.evaluate(async () => {
    const [conversations, metrics] = await Promise.all([fetch("/v1/conversations").then((r) => r.json()), fetch("/v1/metrics/summary").then((r) => r.json())]);
    return { conversations: conversations.conversations.length, total: metrics.conversations.total };
  });
  check(L("(h) 다른 방문자: 대화 목록·지표도 비어 있음"), seen.conversations === 0 && seen.total === 0, JSON.stringify(seen));
  await shot(other, "22-desk-other-visitor", false);
  await other.click("#btn-login");
  await other.fill("#login-username", "admin");
  await other.fill("#login-password", "wrong-password");
  await other.click("#login-submit");
  await other.waitForFunction(() => document.querySelector("#login-error")?.textContent.length > 0);
  // 틀린 비밀번호의 401 은 일부러 만든 것이라 콘솔 오류에서 뺀다(아래 errors 거르기).
  check(L("(h) 틀린 비밀번호: 이유를 알리고 들여보내지 않음"), (await other.textContent("#login-error")).includes("아이디 또는 비밀번호가 맞지 않습니다") && (await other.locator("#rail .ticket").count()) === 0);
  await smallTargets(other, L("로그인 창"));
  await shot(other, "23-desk-login", false);
  await other.fill("#login-password", ADMIN_PASSWORD);
  await other.click("#login-submit");
  await other.waitForFunction(() => document.querySelector("#viewer-role")?.textContent === "관리자" && document.querySelectorAll("#rail .ticket").length > 0, null, { timeout: 8000 });
  check(L("(h) 관리자 로그인: 모든 인계 건이 보이고 상담원 이름은 계정의 이름으로 고정"), (await other.locator("#sheet-back").count()) === 0 && (await other.textContent("#viewer-bar")).includes("모든 대화와 인계 건") && (await other.isDisabled("#agent-name")) && (await other.inputValue("#agent-name")) === "관리자");
  await shot(other, "24-desk-admin", false);
  await noHScroll(other, L("상담원 화면(관리자)"));
  await other.goto(`${BASE}/ops`);
  await other.waitForFunction(() => document.querySelector("#viewer-role")?.textContent === "관리자" && document.querySelector("#tab-overview .kpi"));
  const adminTotal = await other.evaluate(async () => (await fetch("/v1/metrics/summary").then((r) => r.json())).conversations.total);
  check(L("(h) 관리자: 운영 지표가 모든 대화로 계산됨"), adminTotal >= 1, `대화 ${adminTotal}건`);
  await noHScroll(other, L("운영 화면(관리자)"));
  await other.click('#tabs [data-tab="review"]');
  await other.waitForSelector("#flag-list .review-row select");
  await other.selectOption("#flag-list .review-row select", "fixed");
  await other.fill("#flag-list .review-row input[type=text]", "점검: 주문 시스템 장애 흐름 확인");
  await other.click("#flag-list .review-row button:has-text('저장')");
  await other.waitForFunction(() => document.querySelector("#flag-list .review-row")?.textContent.includes("처리 상태: 고침"));
  const savedNote = await other.evaluate(async () => (await fetch("/v1/metrics/summary").then((r) => r.json())).flagged.filter((f) => f.review).map((f) => f.review.note));
  check(L("(h) 관리자: 검토 대기 항목에 처리 상태를 남기면 서버에 저장되고 표시가 바뀜"), savedNote.includes("점검: 주문 시스템 장애 흐름 확인"));
  await shot(other, "25-ops-review-marked", false);
  // 계정·감사 기록 구역: 관리자에게만 보인다. 상담원 계정을 만들고, 그 계정으로 인계 건을 맡으면 계정의 이름이 남는다.
  await other.click('#tabs [data-tab="accounts"]');
  await other.waitForSelector("#accounts-table tbody tr");
  const agentUser = `minji-${name}`;
  await other.fill("#acct-username", agentUser);
  await other.fill("#acct-password", "e2e-agent-password");
  await other.fill("#acct-name", "민지");
  await other.selectOption("#acct-role", "agent");
  await other.click("#acct-create");
  await other.waitForFunction((u) => document.querySelector(`#accounts-table tr[data-username="${u}"]`), agentUser);
  const auditText = await other.textContent("#audit-table");
  check(L("(j) 관리자: 계정 만들기와 감사 기록(로그인·로그인 실패·검토 표시·계정 만들기)"), (await other.textContent(`#accounts-table tr[data-username="${agentUser}"]`)).includes("상담원") && ["로그인", "로그인 실패", "검토 표시", "계정 만들기"].every((label) => auditText.includes(label)) && !auditText.includes("e2e-agent-password"));
  await noHScroll(other, L("운영 화면 계정·감사 기록"));
  await smallTargets(other, L("운영 화면 계정·감사 기록"));
  await shot(other, "26-ops-accounts");
  const agentContext = await browser.newContext({ viewport, deviceScaleFactor: SCALE, locale: "ko-KR" });
  const agentDesk = await agentContext.newPage();
  watch(agentDesk, "agent");
  await agentDesk.goto(`${BASE}/desk`);
  await agentDesk.click("#btn-login");
  await agentDesk.fill("#login-username", agentUser);
  await agentDesk.fill("#login-password", "e2e-agent-password");
  await agentDesk.click("#login-submit");
  await agentDesk.waitForFunction(() => document.querySelector("#viewer-role")?.textContent === "상담원" && document.querySelectorAll("#rail .ticket").length > 0, null, { timeout: 8000 });
  const agentView = { ops: (await agentDesk.request.get(`${BASE}/v1/accounts`)).status(), audit: (await agentDesk.request.get(`${BASE}/v1/audit`)).status(), me: await (await agentDesk.request.get(`${BASE}/v1/auth/me`)).json() };
  check(L("(j) 상담원 계정: 인계 건은 전부 보이고 계정·감사 기록은 막힘(403)"), agentView.ops === 403 && agentView.audit === 403 && agentView.me.can.work_handoffs && !agentView.me.can.manage_accounts && (await agentDesk.inputValue("#agent-name")) === "민지");
  await agentDesk.goto(`${BASE}/ops`);
  await agentDesk.waitForSelector("#tab-overview .kpi");
  check(L("(j) 상담원 계정: 운영 화면에 계정·감사 기록 구역이 없음"), (await agentDesk.locator('#tabs [data-tab="accounts"]').count()) === 0 && (await agentDesk.locator('#tabs [data-tab="logs"]').count()) === 1);
  // 관리자가 계정을 끄면 열려 있던 상담원 로그인이 바로 끊긴다.
  await other.click(`#accounts-table button[data-account="${agentUser}"]`);
  await other.waitForFunction((u) => document.querySelector(`#accounts-table tr[data-username="${u}"]`)?.textContent.includes("꺼짐"), agentUser);
  const afterDisable = await agentDesk.evaluate(async () => (await fetch("/v1/auth/me").then((r) => r.json())).role);
  check(L("(j) 계정을 끄면 그 계정의 로그인이 바로 끊김"), afterDisable === "visitor", afterDisable);
  await agentContext.close();
  await other.click("#btn-logout");
  await other.waitForFunction(() => document.querySelector("#viewer-role")?.textContent === "방문자");
  const afterLogout = { handoffs: (await (await other.request.get(`${BASE}/v1/handoffs`)).json()).handoffs.length, audit: (await other.request.get(`${BASE}/v1/audit`)).status() };
  check(L("(h) 로그아웃: 인계 건이 다시 보이지 않고 감사 기록도 막힘"), afterLogout.handoffs === 0 && afterLogout.audit === 401 && (await other.locator('#tabs [data-tab="accounts"]').count()) === 0, JSON.stringify(afterLogout));
  await otherContext.close();

  // 음성 채널: 브라우저의 음성 인식·합성을 가짜로 바꿔 끼우고 입력칸 채우기, 보내기는 사람이, 답 읽어 주기, 미지원 브라우저를 본다.
  const voicePage = await context.newPage();
  watch(voicePage, "voice");
  await voicePage.addInitScript(() => {
    window.__spoken = [];
    window.__recStarts = 0;
    window.SpeechRecognition = class {
      start() {
        window.__recStarts += 1;
        this.onstart && this.onstart();
        setTimeout(() => {
          this.onresult && this.onresult({ results: [[{ transcript: "배송비가" }]] });
          this.onresult && this.onresult({ results: [[{ transcript: "배송비가 얼마예요?" }]] });
          this.onend && this.onend();
        }, 20);
      }
      stop() {}
    };
    window.SpeechSynthesisUtterance = class {
      constructor(text) {
        this.text = text;
      }
    };
    Object.defineProperty(window, "speechSynthesis", { value: { speak: (u) => window.__spoken.push(u.text), cancel() {} }, configurable: true });
  });
  await voicePage.goto(`${BASE}/chat?customer=C-1001`);
  await voicePage.evaluate(() => sessionStorage.clear());
  await voicePage.reload();
  await voicePage.waitForSelector("#greeting");
  check(L("(v) 음성: 지원하는 브라우저에서는 말하기 버튼·읽어 주기 스위치·안내가 보임"), (await voicePage.locator("#btn-mic").isVisible()) && (await voicePage.locator("#btn-speak").isVisible()) && (await voicePage.textContent("#voice-note")).includes("브라우저 제공사의 서버"));
  await voicePage.fill("#input", "안녕하세요.");
  await voicePage.click("#btn-mic");
  await voicePage.waitForFunction(() => document.querySelector("#input").value.includes("얼마예요"));
  check(L("(v) 음성: 말한 글이 입력칸의 기존 글 뒤에 채워지고 글자 수가 갱신됨"), (await voicePage.inputValue("#input")) === "안녕하세요. 배송비가 얼마예요?" && (await voicePage.textContent("#composer-count")).startsWith("17 "));
  check(L("(v) 음성: 말한 뒤 자동으로 보내지 않음(대화에 고객 메시지가 없음)"), (await voicePage.locator("#chat-log .msg.customer").count()) === 0 && (await voicePage.evaluate(() => window.__recStarts)) === 1);
  check(L("(v) 음성: 읽어 주기는 처음에 꺼져 있음"), (await voicePage.getAttribute("#btn-speak", "aria-pressed")) === "false");
  await voicePage.click("#btn-speak");
  check(L("(v) 음성: 읽어 주기 스위치가 켜짐으로 바뀜"), (await voicePage.getAttribute("#btn-speak", "aria-pressed")) === "true" && (await voicePage.textContent("#btn-speak")).includes("켜짐"));
  await noHScroll(voicePage, L("음성 화면"));
  await smallTargets(voicePage, L("음성 화면"));
  await shot(voicePage, "60-voice", false);
  await ask(voicePage, "무료배송으로 받은 상품을 단순변심으로 반품하면 배송비가 얼마인가요?");
  const lastAi = (await voicePage.locator("#chat-log .msg.ai:not(#greeting) .bubble").last().textContent()).replace(/\s+/g, " ").trim();
  const spoken = await voicePage.evaluate(() => window.__spoken);
  check(L("(v) 음성: 켜 두면 새 AI 답을 읽어 줌(한 번, 답 내용 그대로)"), spoken.length === 1 && lastAi.startsWith(spoken[0].slice(0, 20)), JSON.stringify({ n: spoken.length, head: (spoken[0] || "").slice(0, 30) }));
  await voicePage.reload();
  await voicePage.waitForSelector("#btn-speak:not(.hidden)");
  check(L("(v) 음성: 읽어 주기 선택이 새로 고침 뒤에도 남음"), (await voicePage.getAttribute("#btn-speak", "aria-pressed")) === "true");
  const bare = await context.newPage();
  watch(bare, "voice-off");
  await bare.addInitScript(() => {
    window.SpeechRecognition = undefined;
    window.webkitSpeechRecognition = undefined;
    window.SpeechSynthesisUtterance = undefined;
  });
  await bare.goto(`${BASE}/chat?customer=C-1001`);
  await bare.waitForSelector("#greeting");
  check(L("(v) 음성: 지원하지 않는 브라우저에서는 음성 버튼과 안내가 모두 숨겨짐"), !(await bare.locator("#btn-mic").isVisible()) && !(await bare.locator("#voice-row").isVisible()));
  await voicePage.close();
  await bare.close();

  // 문서 사이트(/docs): docs/ 의 마크다운을 그대로 보여 주는 화면. 위쪽 탭 + 왼쪽 목록 + 본문 + 오른쪽 목차 + 검색.
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const docs = await context.newPage();
  docs.on("console", (msg) => {
    // 그림 라이브러리(바깥 주소)는 아래에서 일부러 막는다. 그 요청의 실패는 오류로 세지 않는다.
    // 맨 끝에서 일부러 여는 없는 주소(404)도 뺀다.
    if (msg.type() === "error" && !/cdn\.jsdelivr\.net|\/docs\/%EC%97%86/.test(msg.location().url || "")) errors.push(`docs: ${msg.text()} @ ${msg.location().url || ""}`);
  });
  docs.on("pageerror", (err) => errors.push(`docs: ${err.message}`));
  await docs.route("https://cdn.jsdelivr.net/**", (route) => route.abort());
  await page.goto(`${BASE}/`);
  await page.waitForSelector(".site-top .site-tabs");
  check(L("문서: 데모 위쪽 메뉴에 문서로 가는 길이 있음"), (await page.getAttribute('.site-top .site-tabs a[href="/docs"]', "href")) === "/docs");
  // 데모 화면과 문서 사이트가 같은 머리를 쓴다(상표·검색·GitHub·탭 줄).
  check(L("머리: 데모 화면과 문서 사이트가 같은 머리 틀"), (await page.locator(".site-top .site-bar .site-search-btn").count()) === 1 && (await page.locator(".site-top .site-gh").count()) === 1 && (await page.locator('.site-tabs a[href="/review"]').count()) === 1);
  await noHScroll(page, L("첫 화면(메뉴에 문서 추가 뒤)"));
  // 데모 머리의 검색을 누르면 문서 사이트로 가서 검색 창이 바로 열린다.
  await page.click("#site-search");
  await page.waitForSelector("#search[open]");
  check(L("머리: 데모 화면의 검색이 문서 검색 창을 염"), page.url().endsWith("/docs") && (await page.locator(".site-top.docs-top .site-search-btn").count()) === 1);
  await page.goto(`${BASE}/`);
  await docs.goto(`${BASE}/docs`);
  await docs.waitForSelector(".doc-card");
  check(L("문서 첫 화면: 문서 카드 14장 + 함께 보기 3장"), (await docs.locator('.doc-card[href^="/docs/"]').count()) === 14 && (await docs.locator(".doc-card").count()) === 17);
  check(L("문서 첫 화면: 왼쪽 목록 없이 '개요' 탭이 고른 상태"), (await docs.locator("#docs-side").count()) === 0 && (await docs.textContent(".docs-tabs a.active")) === "개요");
  await noHScroll(docs, L("문서 첫 화면"));
  await smallTargets(docs, L("문서 첫 화면"));
  await shot(docs, "60-docs-home");
  await docs.click('.doc-card[href="/docs/architecture"]');
  await docs.waitForSelector("#prose h2");
  const docPage = await docs.evaluate(() => ({
    h1: document.querySelector(".docs-head h1").textContent,
    tab: document.querySelector(".docs-tabs a.active").textContent,
    side: document.querySelector("#docs-side a.active").textContent,
    sideShown: getComputedStyle(document.querySelector("#docs-side")).visibility === "visible" && document.querySelector("#docs-side").getBoundingClientRect().right > 0,
    tocShown: getComputedStyle(document.querySelector(".docs-toc")).display !== "none",
    toc: document.querySelectorAll("#toc a").length,
    anchors: document.querySelectorAll("#prose .h-anchor").length,
    headings: document.querySelectorAll("#prose h2[id], #prose h3[id], #prose h4[id]").length,
  }));
  check(L("문서: 제목·고른 탭·목록의 지금 문서가 맞음"), docPage.h1 === "구조와 상담 흐름" && docPage.tab === "시작하기" && docPage.side === "구조와 상담 흐름", JSON.stringify(docPage));
  check(L("문서: 절마다 주소가 붙고 목차가 있음"), docPage.toc >= 5 && docPage.anchors === docPage.headings && docPage.headings >= 5, JSON.stringify(docPage));
  if (name === "desktop") {
    check(L("문서: 왼쪽 목록과 오른쪽 목차가 보임"), docPage.sideShown && docPage.tocShown);
    await docs.click('#toc a[href="#구성-요소"], #toc a[href="#%EA%B5%AC%EC%84%B1-%EC%9A%94%EC%86%8C"]');
    await docs.waitForFunction(() => document.querySelector("#toc a.active")?.textContent === "구성 요소");
    const top = await docs.evaluate(() => [document.getElementById("구성-요소").getBoundingClientRect().top, document.querySelector(".docs-top").getBoundingClientRect().bottom]);
    check(L("문서: 목차를 누르면 그 절로 가고, 제목이 머리 아래에 보임"), top[0] >= top[1] && top[0] < top[1] + 80, top.join(" / "));
  } else {
    check(L("문서: 좁은 화면에서는 목록과 목차를 접어 둠"), !docPage.sideShown && !docPage.tocShown);
    await docs.click("#menu-open");
    await docs.waitForFunction(() => document.querySelector("#docs-side").getBoundingClientRect().left >= 0);
    check(L("문서: 목록 버튼으로 문서 목록을 꺼냄"), (await docs.getAttribute("#menu-open", "aria-expanded")) === "true" && (await docs.locator("#docs-side a").count()) === 18);
    await smallTargets(docs, L("문서 목록(펼침)"));
    await shot(docs, "63-docs-menu", false);
    await docs.click("#menu-close");
    await docs.waitForFunction(() => document.querySelector("#docs-backdrop").hidden && document.querySelector("#docs-side").getBoundingClientRect().right <= 0);
    check(L("문서: 목록을 닫으면 본문으로 돌아옴"), (await docs.getAttribute("#menu-open", "aria-expanded")) === "false");
  }
  await docs.waitForFunction(() => document.querySelector("[data-mermaid]")?.dataset.rendered === "0");
  check(L("문서: 그림 라이브러리를 못 받으면 원문을 그대로 보여 주고 그렇게 적음"), (await docs.textContent("[data-mermaid]")).includes("graph TD") && (await docs.textContent(".diagram-note")).includes("원문을 그대로"));
  await noHScroll(docs, L("문서(구조)"));
  await smallTargets(docs, L("문서(구조)"));
  await shot(docs, "61-docs-page", false);
  await docs.click("#copy-page");
  await docs.waitForFunction(() => document.querySelector("#copy-page").textContent.includes("복사됨"));
  const copied = await docs.evaluate(async () => [await navigator.clipboard.readText(), await (await fetch("/docs/architecture.md")).text()]);
  check(L("문서: '페이지 복사'가 마크다운 원문을 복사함"), copied[0] === copied[1] && copied[0].startsWith("# 구조와 상담 흐름"));
  // 검색: 서버가 만든 색인을 브라우저에서 찾는다(모델 호출 없음).
  await docs.keyboard.press("Control+k");
  await docs.waitForSelector("#search[open]");
  await docs.fill("#search-input", "근거 검사");
  await docs.waitForSelector("#search-results li");
  const found = await docs.evaluate(() => ({ n: document.querySelectorAll("#search-results li").length, marks: document.querySelectorAll("#search-results mark").length, first: document.querySelector("#search-results li.active .hit-title").textContent, status: document.querySelector("#search-status").textContent }));
  check(L("문서 검색: 찾은 곳을 제목·본문 조각과 함께 보여 줌"), found.n >= 5 && found.marks >= 5 && found.first.includes("근거 검사"), JSON.stringify(found));
  await shot(docs, "62-docs-search", false);
  await docs.fill("#search-input", "이런말은문서에없다zz");
  await docs.waitForFunction(() => document.querySelector("#search-status").textContent.includes("찾지 못했습니다"));
  check(L("문서 검색: 없는 말은 없다고 알림"), (await docs.locator("#search-results li").count()) === 0);
  await docs.fill("#search-input", "D16");
  await docs.waitForSelector("#search-results li");
  await docs.keyboard.press("Enter");
  await docs.waitForURL(/\/docs\/design-decisions#/);
  await docs.waitForSelector("#prose h2");
  check(L("문서 검색: Enter 로 그 절을 엶"), decodeURIComponent(new URL(docs.url()).hash).startsWith("#d16-") && (await docs.locator("#search[open]").count()) === 0, docs.url());
  // 가장 긴 문서(평가): 표와 목차가 그려지고, 넓은 표가 있어도 화면이 옆으로 밀리지 않는다(아래 noHScroll).
  await docs.goto(`${BASE}/docs/evaluation`);
  await docs.waitForSelector("#prose .table-wrap");
  const wide = await docs.evaluate(() => ({ tables: document.querySelectorAll("#prose .table-wrap").length, wide: document.querySelectorAll("#prose .table-wrap.wide").length, toc: document.querySelectorAll("#toc a").length }));
  check(L("문서(평가): 표와 긴 목차가 그려짐"), wide.tables >= 10 && wide.toc >= 40, JSON.stringify(wide));
  await noHScroll(docs, L("문서(평가)"));
  const missing = await docs.goto(`${BASE}/docs/없는-문서`);
  check(L("문서: 없는 주소는 404 와 돌아갈 길"), missing.status() === 404 && (await docs.locator('.home-lead a[href="/docs"]').count()) === 1);
  await docs.close();

  // [long-poll-e2e] 인계 뒤 고객 화면은 기다리는 요청(wait=20) 하나를 걸어 두고, 상담원의 답이 오면 바로 받는다.
  {
    const lp = await context.newPage();
    watch(lp, "long-poll");
    const polls = [];
    lp.on("request", (req) => {
      const url = new URL(req.url());
      if (/^\/v1\/conversations\/[^/]+$/.test(url.pathname) && url.searchParams.has("after_seq")) polls.push({ at: Date.now(), wait: url.searchParams.get("wait") });
    });
    await lp.goto(`${BASE}/chat?customer=C-1001`);
    await lp.waitForSelector("#greeting");
    const firstWait = lp.waitForRequest((req) => req.url().includes("wait=20"), { timeout: 8000 });
    await lp.click("#btn-handoff");
    await lp.waitForSelector("#chat-log .handoff-card");
    await firstWait;
    check(L("(l) 인계 뒤 고객 화면이 기다리는 요청(wait=20)으로 묻는다"), polls.length >= 1 && polls.every((p) => p.wait === "20"), JSON.stringify(polls));
    const idleFrom = Date.now();
    await lp.waitForTimeout(3500);
    check(L("(l) 새 메시지가 없는 동안 2초마다 다시 묻지 않는다"), polls.filter((p) => p.at > idleFrom).length === 0, JSON.stringify(polls));
    const lpConv = await lp.evaluate(() => sessionStorage.getItem(Object.keys(sessionStorage).find((k) => k.startsWith("bd.conv."))));
    const lpHandoff = await lp.evaluate(async (cid) => {
      const { handoffs } = await (await fetch("/v1/handoffs")).json();
      return handoffs.find((h) => h.conversation_id === cid).id;
    }, lpConv);
    const sentAt = Date.now();
    await lp.evaluate((id) => fetch(`/v1/handoffs/${id}/reply`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ agent_name: "민지", text: "긴 폴링으로 받는 답입니다." }) }), lpHandoff);
    await lp.waitForSelector("#chat-log .msg.agent", { timeout: 4000 });
    const arrived = Date.now() - sentAt;
    check(L("(l) 상담원의 답이 오면 바로(1.5초 안에) 화면에 뜸"), arrived < 1500, `${arrived}ms`);
    await lp.evaluate((id) => fetch(`/v1/handoffs/${id}/resolve`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ agent_name: "민지", note: "", return_to_ai: false }) }), lpHandoff);
    await lp.waitForFunction(() => document.querySelector("#chat-log").textContent.includes("상담을 종료했습니다"), null, { timeout: 4000 });
    const settled = polls.length;
    await lp.waitForTimeout(2500);
    check(L("(l) 상담이 끝나면 더 묻지 않는다"), polls.length === settled, `${settled} → ${polls.length}`);
    await lp.close();
  }

  // ---- 계정 보안(account-security): 2단계 인증 켜기·로그인·끄기, 이메일, 비밀번호 찾기 화면 ----
  {
    const crypto = require("crypto");
    const totp = (secret, atMs) => {
      const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
      let bits = "";
      for (const ch of secret.replace(/=+$/, "")) bits += alphabet.indexOf(ch).toString(2).padStart(5, "0");
      const key = Buffer.from(bits.match(/.{8}/g).map((b) => parseInt(b, 2)));
      const counter = Buffer.alloc(8);
      counter.writeBigUInt64BE(BigInt(Math.floor(atMs / 30000)));
      const h = crypto.createHmac("sha1", key).update(counter).digest();
      const o = h[19] & 15;
      const n = ((h[o] & 0x7f) << 24) | (h[o + 1] << 16) | (h[o + 2] << 8) | h[o + 3];
      return String(n % 1000000).padStart(6, "0");
    };
    const secErrors = [];
    const secContext = await browser.newContext({ viewport, deviceScaleFactor: SCALE, locale: "ko-KR" });
    // 가입·로그인 시도 한도는 접속 주소별이다. 다른 점검과 한도를 나누지 않게 이 컨텍스트만 다른 주소로 보이게 한다.
    await secContext.setExtraHTTPHeaders({ "x-forwarded-for": name === "desktop" ? "198.51.100.21" : "198.51.100.22" });
    const sec = await secContext.newPage();
    // 일부러 틀리게 보낸 요청의 4xx 는 콘솔에 "Failed to load resource" 로 남는다. 스크립트 오류만 센다.
    sec.on("pageerror", (err) => secErrors.push(err.message));
    const secUser = `sec${name}${Date.now() % 100000}`;
    const secPassword = "security flow password";

    await sec.goto(`${BASE}/account`);
    await sec.waitForSelector("#acct-login");
    check(L("계정 보안: 로그인 전에는 로그인 버튼만 보임"), (await sec.locator("#acct-totp-panel").count()) === 0);
    await sec.evaluate(async ([u, p]) => {
      const r = await fetch("/v1/auth/signup", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username: u, password: p }) });
      if (!r.ok) throw new Error(`signup ${r.status}`);
    }, [secUser, secPassword]);
    await sec.goto(`${BASE}/account`);
    await sec.waitForSelector("#acct-totp-panel");
    check(L("계정 보안: 2단계 인증은 꺼짐, 이메일은 등록 안 됨으로 시작"), (await sec.textContent("#acct-totp-state")) === "꺼짐" && (await sec.textContent("#acct-email-state")) === "등록 안 됨");
    check(L("계정 보안: 서버가 요구하지 않으면 설정하라는 안내가 없음"), (await sec.locator("#acct-needed").count()) === 0);

    // 이메일 저장(메일을 보내는 서버가 아니어도 주소는 저장할 수 있다)
    await sec.fill("#acct-email", "Sec.Tester@Example.com");
    await sec.fill("#acct-email-password", secPassword);
    await sec.click("#acct-email-save");
    await sec.waitForFunction(() => document.querySelector("#acct-email-state")?.textContent.startsWith("등록됨"));
    check(L("계정 보안: 이메일은 가린 모양으로만 보임"), (await sec.textContent("#acct-email-state")) === "등록됨 · s***@example.com" && !(await sec.content()).includes("Sec.Tester"));
    check(L("계정 보안: 메일을 못 보내는 서버라는 안내"), (await sec.textContent("#acct-email-panel")).includes("메일을 보내도록 설정되어 있지 않아"));

    // 2단계 인증 켜기: 비밀번호 확인 → 비밀 키와 주소 표시 → 코드로 확인 → 복구 코드 한 번 표시
    await sec.fill("#acct-totp-password", "틀린 비밀번호 입니다");
    await sec.click("#acct-totp-start");
    await sec.waitForFunction(() => document.querySelector("#acct-totp-error")?.textContent.length > 0);
    check(L("계정 보안: 비밀번호가 틀리면 설정이 시작되지 않음"), (await sec.locator("#acct-totp-secret").count()) === 0);
    await sec.fill("#acct-totp-password", secPassword);
    await sec.click("#acct-totp-start");
    await sec.waitForSelector("#acct-totp-secret");
    const secret = (await sec.textContent("#acct-totp-secret")).trim();
    const uri = (await sec.textContent("#acct-totp-uri")).trim();
    check(L("계정 보안: 비밀 키(글자)와 otpauth 주소를 보여 줌"), /^[A-Z2-7]{32}$/.test(secret) && uri.startsWith("otpauth://totp/BatonDesk%3A") && uri.includes(`secret=${secret}`), uri.slice(0, 60));
    check(L("계정 보안: 확인하기 전에는 꺼짐"), (await sec.textContent("#acct-totp-state")) === "꺼짐");
    await noHScroll(sec, L("계정 보안(설정 중)"));
    await smallTargets(sec, L("계정 보안(설정 중)"));
    await shot(sec, "71-account-setup");
    await sec.fill("#acct-totp-code", "12");
    await sec.click("#acct-totp-enable");
    await sec.waitForFunction(() => document.querySelector("#acct-totp-error")?.textContent.length > 0);
    check(L("계정 보안: 틀린 코드는 오류 글과 함께 거절"), (await sec.textContent("#acct-totp-state")) === "꺼짐" && (await sec.locator("#acct-recovery").count()) === 0);
    await sec.fill("#acct-totp-code", totp(secret, Date.now()));
    await sec.click("#acct-totp-enable");
    await sec.waitForSelector("#acct-recovery-codes li");
    const codes = await sec.$$eval("#acct-recovery-codes code", (nodes) => nodes.map((n) => n.textContent.trim()));
    check(L("계정 보안: 켜면 복구 코드 8개를 보여 줌"), codes.length === 8 && codes.every((c) => /^[a-z2-9]{5}-[a-z2-9]{5}$/.test(c)) && (await sec.textContent("#acct-totp-state")) === "켜짐", codes.length);
    await noHScroll(sec, L("계정 보안(복구 코드)"));
    await shot(sec, "72-account-recovery");
    await sec.click("#acct-recovery-done");
    await sec.waitForSelector("#acct-totp-disable-form");
    check(L("계정 보안: 복구 코드는 확인을 누르면 사라지고 다시 열어도 없음"), (await sec.locator("#acct-recovery").count()) === 0 && !(await (async () => { await sec.reload(); await sec.waitForSelector("#acct-totp-panel"); return (await sec.content()).includes(codes[0]); })()));

    // 로그인 창: 코드 칸은 서버가 요구한 뒤에 나타나고, 틀린 코드·맞는 코드를 구분한다
    await sec.evaluate(() => fetch("/v1/auth/logout", { method: "POST" }));
    await sec.goto(`${BASE}/chat`);
    await sec.click("#btn-chat-login");
    await sec.waitForSelector("#login-username");
    check(L("로그인: 코드 칸은 처음에 숨겨져 있음"), !(await sec.locator("#login-totp-row").isVisible()));
    check(L("로그인: 메일을 못 보내는 서버에서는 '비밀번호 찾기'가 보이지 않음"), !(await sec.locator("#login-forgot").isVisible()));
    await sec.fill("#login-username", secUser);
    await sec.fill("#login-password", secPassword);
    await sec.click("#login-submit");
    await sec.waitForSelector("#login-totp-row:not(.hidden)");
    check(L("로그인: 비밀번호가 맞으면 인증 코드 칸이 나타나고 입력해 달라고 안내"), (await sec.textContent("#login-error")).includes("인증 코드"), await sec.textContent("#login-error"));
    await shot(sec, "73-login-totp", false);
    await sec.fill("#login-totp", "00000x");
    await sec.click("#login-submit");
    await sec.waitForFunction(() => document.querySelector("#login-error")?.textContent.includes("맞지 않"));
    check(L("로그인: 틀린 코드는 거절하고 코드 칸을 그대로 둠"), (await sec.locator("#login-totp-row").isVisible()) && (await sec.locator("#login-username").inputValue()) === secUser);
    await sec.fill("#login-totp", totp(secret, Date.now() + 30000));
    await sec.click("#login-submit");
    await sec.waitForSelector("#chat-account");
    check(L("로그인: 맞는 코드로 로그인됨"), (await sec.textContent("#chat-account")).includes(secUser));

    // 끄기: 복구 코드 한 개로 끈다(같은 30초 구간의 코드는 다시 쓸 수 없어서 복구 코드를 쓴다)
    await sec.goto(`${BASE}/account`);
    await sec.waitForSelector("#acct-totp-disable-form");
    await sec.fill("#acct-totp-off-password", secPassword);
    await sec.fill("#acct-totp-off-code", codes[0]);
    await sec.click("#acct-totp-disable");
    await sec.waitForFunction(() => document.querySelector("#acct-totp-state")?.textContent === "꺼짐");
    check(L("계정 보안: 비밀번호와 복구 코드로 2단계 인증을 끔"), (await sec.locator("#acct-totp-start-form").count()) === 1);
    await sec.evaluate(() => fetch("/v1/auth/logout", { method: "POST" }));
    const again = await sec.evaluate(async ([u, p]) => (await fetch("/v1/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username: u, password: p }) })).status, [secUser, secPassword]);
    check(L("로그인: 끈 뒤에는 코드 없이 로그인됨"), again === 200);
    await sec.evaluate(() => fetch("/v1/auth/logout", { method: "POST" }));

    // 비밀번호 찾기 화면: 이 서버는 메일 설정이 없다. 메일 링크(/reset#token=…)로 열면 새 비밀번호 폼이 나오고 주소창의 토큰은 지워진다.
    await sec.goto(`${BASE}/reset`);
    await sec.waitForSelector("#reset-off");
    check(L("비밀번호 찾기: 메일 설정이 없으면 폼 없이 안내만 보임"), (await sec.locator("#reset-request-form").count()) === 0 && (await sec.textContent("#reset-off")).includes("메일을 보내도록 설정되어 있지 않아"));
    await sec.goto(`${BASE}/reset#token=not-a-real-token`);
    await sec.waitForSelector("#reset-confirm-form");
    check(L("비밀번호 찾기: 링크로 열면 새 비밀번호 폼이 나오고 주소창의 토큰은 지워짐"), !sec.url().includes("token") && !sec.url().includes("#"), sec.url());
    await sec.fill("#reset-password", "another long password");
    await sec.fill("#reset-password2", "different long password");
    await sec.click("#reset-save");
    check(L("비밀번호 찾기: 두 비밀번호가 다르면 보내지 않고 알림"), (await sec.textContent("#reset-error")).includes("같지 않습니다"));
    await sec.fill("#reset-password2", "another long password");
    await sec.click("#reset-save");
    await sec.waitForFunction(() => document.querySelector("#reset-error")?.textContent.includes("링크"));
    check(L("비밀번호 찾기: 맞지 않는 링크는 오류 글로 알림"), (await sec.locator("#reset-changed").count()) === 0);
    await noHScroll(sec, L("비밀번호 찾기"));
    await smallTargets(sec, L("비밀번호 찾기"));
    await shot(sec, "74-reset", false);
    check(L("계정 보안 화면: 스크립트 오류 없음"), secErrors.length === 0, secErrors.slice(0, 3).join(" || "));
    await secContext.close();
  }
  // ---- /계정 보안 ----

  check(L("콘솔 오류 없음"), errors.length === 0, errors.slice(0, 5).join(" || "));
  await browser.close();
}

(async () => {
  // 서비스가 쓰는 프롬프트 버전은 서버에 묻는다(버전을 올려도 이 점검을 고치지 않게).
  ACTIVE_AGENT = (await (await fetch(`${BASE}/v1/release`)).json()).prompts.agent.id;
  for (const [name, viewport] of Object.entries(VIEWPORTS)) {
    if (only && only !== name) continue;
    try {
      await run(name, viewport);
    } catch (error) {
      check(`[${name}] 실행 중단`, false, String(error).slice(0, 400));
    }
  }
  const failed = results.filter((r) => !r.ok);
  console.log(`\n합계 ${results.length}건 중 통과 ${results.length - failed.length}건, 실패 ${failed.length}건`);
  process.exit(failed.length ? 1 : 0);
})();
