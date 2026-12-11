// 전용 테스트 서버: scripted + 저장 기록 8건 + 새 DB. 이 스크립트는 직접 인계 대화 한 건을 만든다.
// BASE=http://localhost:8821 SHOTS_DIR=var/response-metric node tests/e2e/ui_response_metric.js
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const BASE = process.env.BASE || "http://localhost:8821";
const OUT = path.resolve(process.env.SHOTS_DIR || "var/response-metric");
const checks = [];
fs.mkdirSync(OUT, { recursive: true });

async function main() {
  const browser = await chromium.launch({
    ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}),
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, locale: "ko-KR" });
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto(`${BASE}/ops`);
    const panel = page.locator("section.panel").filter({ has: page.getByRole("heading", { name: "대화와 응답", exact: true }) });
    const value = panel.locator("tr").filter({ hasText: "대화당 응답 수" }).locator("td").last();
    async function check(source, expected, label) {
      await page.locator(`[data-source="${source}"]`).click();
      await page.waitForFunction(({ expected }) => [...document.querySelectorAll("tr")].some(row =>
        row.cells[0]?.textContent === "대화당 응답 수" && row.cells[1]?.textContent === expected), { expected });
      assert.equal(await value.textContent(), expected);
      const response = await page.request.get(`${BASE}/v1/metrics/summary?source=${source}`);
      assert.equal(response.status(), 200);
      checks.push({ label, source, displayed: expected, responses: (await response.json()).responses });
      await panel.screenshot({ path: path.join(OUT, `${label}.png`) });
    }
    await check("rule-engine", "—", "empty");
    await check("recorded", "1.38회 (11건 ÷ 8건)", "recorded");
    assert.match(await panel.textContent(), /AI 응답 없이 바로 인계된 대화도 포함/);

    assert.equal((await page.request.post(`${BASE}/v1/auth/trial`, { data: { customer_id: "C-1001" } })).status(), 200);
    const started = await page.request.post(`${BASE}/v1/conversations`, { data: { customer_id: "C-1001" } });
    assert.equal(started.status(), 200);
    const cid = (await started.json()).id;
    const handoff = await page.request.post(`${BASE}/v1/conversations/${cid}/handoff`);
    assert.equal(handoff.status(), 200);
    await check("rule-engine", "0.00회 (0건 ÷ 1건)", "direct-handoff");

    // 이미 있는 기록 필터를 다시 선택해 새 인계가 저장 기록의 분모에 섞이지 않는지 확인한다.
    await check("recorded", "1.38회 (11건 ÷ 8건)", "source-isolation");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => document.fonts.ready);
    assert.equal(await value.textContent(), "1.38회 (11건 ÷ 8건)");
    const widths = await page.evaluate(() => ({ scroll: document.documentElement.scrollWidth, viewport: document.documentElement.clientWidth }));
    assert.ok(widths.scroll <= widths.viewport + 1, JSON.stringify(widths));
    checks.push({ label: "mobile", displayed: await value.textContent(), ...widths });
    await panel.screenshot({ path: path.join(OUT, "mobile.png") });
    assert.deepEqual(errors, []);
    fs.writeFileSync(path.join(OUT, "results.json"), JSON.stringify({ checks, page_errors: errors }, null, 2) + "\n");
    console.log(JSON.stringify({ passed: checks.length, checks, page_errors: errors }, null, 2));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
