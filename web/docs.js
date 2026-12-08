// 문서 사이트(/docs)의 움직임: 검색, 오른쪽 목차 따라가기, 복사 버튼, 좁은 화면의 문서 목록, 그림(mermaid).
// 글과 목록은 서버가 이미 만들어 보냈다. 이 파일이 실패해도 문서는 읽힌다.

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "text") node.textContent = value;
    else if (key === "class") node.className = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) if (child) node.append(child);
  return node;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // 권한이 없거나 오래된 브라우저: 보이지 않는 입력칸으로 복사한다.
    const area = el("textarea", { class: "sr", "aria-hidden": "true" });
    area.value = text;
    document.body.append(area);
    area.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    area.remove();
    return ok;
  }
}

function flash(button, text) {
  const before = button.dataset.label || button.textContent;
  button.dataset.label = before;
  button.textContent = text;
  clearTimeout(button._timer);
  button._timer = setTimeout(() => (button.textContent = before), 1600);
}

// ---- 제목 주소, 코드 복사, 페이지 복사 ------------------------------------------------

function mountHeadingAnchors() {
  for (const heading of $$(".prose h2[id], .prose h3[id], .prose h4[id]")) {
    heading.append(el("a", { class: "h-anchor", href: `#${heading.id}`, "aria-label": `${heading.textContent.trim()} 절의 주소`, text: "#" }));
  }
}

function mountCodeCopy() {
  for (const block of $$(".prose .code")) {
    const button = el("button", { class: "code-copy", type: "button", text: "복사" });
    button.addEventListener("click", async () => flash(button, (await copyText($("code", block).textContent)) ? "복사됨" : "복사 실패"));
    block.append(button);
  }
}

function mountCopyPage() {
  const button = $("#copy-page");
  if (!button) return;
  button.addEventListener("click", async () => {
    try {
      const response = await fetch(button.dataset.src);
      if (!response.ok) throw new Error(String(response.status));
      flash(button, (await copyText(await response.text())) ? "복사됨 (마크다운)" : "복사 실패");
    } catch {
      flash(button, "복사 실패");
    }
  });
}

// ---- 넓은 표 ------------------------------------------------------------------------
// 칸이 많아 화면보다 넓은 표는 칸마다 낱말이 잘게 접힌다. 그런 표만 골라 칸을 내용만큼 넓히고 표 안에서 옆으로 밀게 한다.

function mountWideTables() {
  const mark = () => {
    for (const wrap of $$(".table-wrap")) {
      wrap.classList.toggle("wide", false);
      wrap.classList.toggle("wide", wrap.scrollWidth > wrap.clientWidth + 1);
    }
  };
  mark();
  let timer = null;
  window.addEventListener("resize", () => {
    clearTimeout(timer);
    timer = setTimeout(mark, 150);
  });
}

// ---- 오른쪽 목차: 지금 읽는 절을 표시 --------------------------------------------------

function mountToc() {
  const links = $$("#toc a");
  if (!links.length) return;
  const targets = links.map((link) => document.getElementById(decodeURIComponent(link.hash.slice(1)))).filter(Boolean);
  let current = null;
  const update = () => {
    const line = (parseInt(getComputedStyle(document.body).getPropertyValue("--top-h"), 10) || 105) + 28;
    let active = targets[0];
    for (const target of targets) {
      if (target.getBoundingClientRect().top <= line) active = target;
      else break;
    }
    // 맨 아래까지 내리면 마지막 절을 고른다(짧은 마지막 절은 기준선까지 올라오지 못한다).
    if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2) active = targets[targets.length - 1];
    if (active === current) return;
    current = active;
    for (const link of links) {
      const on = decodeURIComponent(link.hash.slice(1)) === active.id;
      link.classList.toggle("active", on);
      if (on) link.scrollIntoView({ block: "nearest" });
    }
  };
  let queued = false;
  window.addEventListener(
    "scroll",
    () => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(() => {
        queued = false;
        update();
      });
    },
    { passive: true },
  );
  update();
}

// ---- 좁은 화면: 문서 목록을 옆에서 꺼낸다 ------------------------------------------------

function mountMenu() {
  const button = $("#menu-open");
  const side = $("#docs-side");
  const backdrop = $("#docs-backdrop");
  if (!button || !side) return;
  const set = (open) => {
    side.classList.toggle("open", open);
    backdrop.hidden = !open;
    button.setAttribute("aria-expanded", String(open));
    if (open) (side.querySelector("a.active") || side.querySelector("a"))?.focus();
    else if (document.activeElement && side.contains(document.activeElement)) button.focus();
  };
  button.addEventListener("click", () => set(!side.classList.contains("open")));
  $("#menu-close")?.addEventListener("click", () => set(false));
  backdrop.addEventListener("click", () => set(false));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && side.classList.contains("open")) set(false);
  });
}

// ---- 검색 --------------------------------------------------------------------------
// 서버가 만든 절 단위 색인(/docs/search.json)을 처음 열 때 한 번 받아, 브라우저 안에서 찾는다. 모델을 부르지 않는다.

let indexPromise = null;
function loadIndex() {
  indexPromise ??= fetch("/docs/search.json")
    .then((response) => {
      if (!response.ok) throw new Error(String(response.status));
      return response.json();
    })
    .then((rows) => rows.map((row) => ({ ...row, lowHeading: row.heading.toLowerCase(), lowText: row.text.toLowerCase(), lowPage: row.page.toLowerCase() })))
    .catch((error) => {
      indexPromise = null;
      throw error;
    });
  return indexPromise;
}

export function searchRows(rows, query, limit = 30) {
  const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!terms.length) return [];
  const hits = [];
  for (const row of rows) {
    let score = 0;
    let all = true;
    for (const term of terms) {
      const inHeading = row.lowHeading.includes(term);
      const inPage = row.lowPage.includes(term);
      const inText = row.lowText.includes(term);
      if (!inHeading && !inPage && !inText) {
        all = false;
        break;
      }
      score += (inHeading ? 12 : 0) + (inPage ? 4 : 0) + (inText ? 1 + Math.min(4, row.lowText.split(term).length - 1) : 0);
    }
    if (all) hits.push({ row, score });
  }
  hits.sort((a, b) => b.score - a.score);
  return hits.slice(0, limit).map((hit) => hit.row);
}

function snippet(row, terms) {
  const low = row.lowText;
  let at = -1;
  for (const term of terms) {
    const found = low.indexOf(term);
    if (found >= 0 && (at < 0 || found < at)) at = found;
  }
  const start = Math.max(0, (at < 0 ? 0 : at) - 40);
  const piece = row.text.slice(start, start + 150);
  return (start > 0 ? "… " : "") + piece + (start + 150 < row.text.length ? " …" : "");
}

function marked(text, terms) {
  // 찾은 말을 <mark> 로 감싼다. 글은 textContent 로만 넣는다.
  const nodes = [];
  const low = text.toLowerCase();
  let cursor = 0;
  while (cursor < text.length) {
    let next = -1;
    let length = 0;
    for (const term of terms) {
      const found = low.indexOf(term, cursor);
      if (found >= 0 && (next < 0 || found < next)) {
        next = found;
        length = term.length;
      }
    }
    if (next < 0) break;
    if (next > cursor) nodes.push(document.createTextNode(text.slice(cursor, next)));
    nodes.push(el("mark", { text: text.slice(next, next + length) }));
    cursor = next + length;
  }
  if (cursor < text.length) nodes.push(document.createTextNode(text.slice(cursor)));
  return nodes;
}

function mountSearch() {
  const dialog = $("#search");
  const input = $("#search-input");
  const status = $("#search-status");
  const list = $("#search-results");
  const opener = $("#search-open");
  if (!dialog || !opener) return;
  const idle = status.textContent;
  let active = -1;

  if (!/Mac|iPhone|iPad/.test(navigator.platform)) $("kbd", opener).textContent = "Ctrl K";
  else $("kbd", opener).textContent = "⌘ K";

  const setActive = (index) => {
    const items = $$("li", list);
    active = items.length ? (index + items.length) % items.length : -1;
    items.forEach((item, i) => item.classList.toggle("active", i === active));
    if (active >= 0) items[active].scrollIntoView({ block: "nearest" });
  };

  const run = async () => {
    const query = input.value.trim();
    list.replaceChildren();
    active = -1;
    if (query.length < 2) {
      status.textContent = idle;
      return;
    }
    let rows;
    try {
      rows = await loadIndex();
    } catch {
      status.textContent = "검색 자료를 불러오지 못했습니다. 잠시 뒤 다시 해 주세요.";
      return;
    }
    if (input.value.trim() !== query) return; // 받는 사이에 글이 바뀌었다
    const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
    const found = searchRows(rows, query);
    status.textContent = found.length ? `${found.length}곳에서 찾았습니다${found.length === 30 ? " (앞의 30곳만 보여 줍니다)" : ""}. ↑↓ 로 고르고 Enter 로 엽니다.` : `‘${query}’ 를 찾지 못했습니다.`;
    for (const row of found) {
      const href = `/docs/${row.slug}${row.id ? `#${encodeURIComponent(row.id)}` : ""}`;
      list.append(
        el(
          "li",
          {},
          el(
            "a",
            { href },
            el("span", { class: "hit-where", text: row.page }),
            el("span", { class: "hit-title" }, marked(row.heading || row.page, terms)),
            row.text ? el("span", { class: "hit-text" }, marked(snippet(row, terms), terms)) : null,
          ),
        ),
      );
    }
    setActive(0);
  };

  const open = () => {
    if (dialog.open) return;
    dialog.showModal();
    input.select();
    loadIndex().catch(() => {});
  };
  const close = () => dialog.open && dialog.close();

  opener.addEventListener("click", open);
  $("#search-close").addEventListener("click", close);
  dialog.addEventListener("click", (event) => event.target === dialog && close());
  input.addEventListener("input", run);
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActive(active + 1);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive(active - 1);
    } else if (event.key === "Enter") {
      const link = $$("li a", list)[active];
      if (link) {
        event.preventDefault();
        close();
        location.href = link.href;
      }
    }
  });
  list.addEventListener("click", (event) => event.target.closest("a") && close());
  document.addEventListener("keydown", (event) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || "");
    if ((event.key === "k" || event.key === "K") && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      open();
    } else if (event.key === "/" && !typing && !dialog.open) {
      event.preventDefault();
      open();
    }
  });
  // 데모 화면 머리의 검색(/docs?search=1)으로 왔으면 바로 연다. 주소에서는 표시를 지운다.
  const params = new URLSearchParams(location.search);
  if (params.has("search")) {
    params.delete("search");
    history.replaceState(null, "", location.pathname + (params.size ? `?${params}` : "") + location.hash);
    open();
  }
}

// ---- 그림(mermaid) -------------------------------------------------------------------
// 문서에 그림 원문이 있을 때만 바깥 라이브러리를 받는다. 받지 못하면 원문을 그대로 두고 그 사실을 적는다.

const MERMAID_URL = "https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.esm.min.mjs";

async function mountDiagrams() {
  const figures = $$("[data-mermaid]");
  if (!figures.length) return;
  try {
    const { default: mermaid } = await import(MERMAID_URL);
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: "strict",
      theme: "base",
      themeVariables: {
        fontFamily: getComputedStyle(document.body).fontFamily,
        fontSize: "14px",
        primaryColor: "#f4f1ff",
        primaryBorderColor: "#1b1a44",
        primaryTextColor: "#1b1a44",
        lineColor: "#4a4872",
        edgeLabelBackground: "#ffffff",
        tertiaryColor: "#ffffff",
      },
    });
    let n = 0;
    for (const figure of figures) {
      const source = $("code", figure).textContent;
      const { svg } = await mermaid.render(`diagram-${++n}`, source);
      const holder = el("div", { class: "diagram-svg", role: "img", "aria-label": "흐름 그림" });
      holder.innerHTML = svg; // mermaid 가 securityLevel strict 로 만든 SVG
      figure.replaceChildren(holder);
      figure.dataset.rendered = "1";
    }
  } catch {
    for (const figure of figures) {
      if (figure.dataset.rendered) continue;
      figure.dataset.rendered = "0";
      figure.append(el("p", { class: "diagram-note", text: "그림을 그리는 라이브러리를 받지 못해 원문을 그대로 보여 줍니다." }));
    }
  }
}

// 머리(상표 줄 + 탭 + 좁은 화면의 목록 줄)의 실제 높이를 재서, 옆 목록과 목차가 그 아래에 붙게 한다.
function measureTop() {
  const top = $(".docs-top");
  if (!top) return;
  document.body.style.setProperty("--top-h", `${top.offsetHeight}px`);
  document.documentElement.style.scrollPaddingTop = `${top.offsetHeight + 20}px`;
}
measureTop();
window.addEventListener("resize", measureTop);

mountHeadingAnchors();
mountCodeCopy();
mountCopyPage();
mountWideTables();
mountToc();
mountMenu();
mountSearch();
mountDiagrams();
