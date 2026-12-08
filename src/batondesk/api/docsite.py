"""문서 사이트(`/docs`).

`docs/` 의 마크다운을 **그대로** 읽어 화면으로 바꾼다. 글을 따로 옮겨 적지 않으므로 GitHub 에서 보는 문서와 여기서 보는 문서는 같은 파일이다.
모양은 흔한 문서 사이트를 따랐다: 위쪽 묶음 탭, 왼쪽 문서 목록, 가운데 본문, 오른쪽 "이 페이지" 목차, 검색.
왼쪽 목록은 이 문서 화면에만 둔다(docs/design-decisions.md D16 의 예외).

마크다운 안의 HTML 은 화면에 그대로 넣지 않는다(글자로 보인다). 문서끼리의 링크는 사이트 안 주소로, 저장소의 다른 파일은 GitHub 주소로 바꾼다.
"""

from __future__ import annotations

import gzip
import html
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import APIRouter, Request
from markdown_it import MarkdownIt
from markdown_it.token import Token
from starlette.responses import Response

from batondesk.settings import Settings

REPO_URL = "https://github.com/sokldjs554/batondesk"
ASSET_VERSION = "1"  # docs.css / docs.js 를 바꾸면 올린다(브라우저가 옛 파일을 쓰지 않게)


@dataclass(frozen=True)
class Page:
    slug: str
    file: str
    label: str  # 목록에 쓰는 짧은 이름
    summary: str  # 첫 화면 카드와 검색 엔진용 한 줄


@dataclass(frozen=True)
class Group:
    key: str
    label: str
    pages: tuple[Page, ...]


# 사이트에 올린 문서. 여기 없는 docs/*.md 는 GitHub 로 이어진다.
GROUPS: tuple[Group, ...] = (
    Group(
        "start",
        "시작하기",
        (
            Page(
                "architecture",
                "architecture.md",
                "구조와 상담 흐름",
                "문의 하나가 검색, 모델, 도구, 근거 검사, 인계를 거치는 순서와 각 단계의 코드 위치.",
            ),
            Page("api", "api.md", "API", "대화, 인계, 지식 검색, 운영 API 목록과 호출 예. 표는 코드의 OpenAPI 스키마에서 만든다."),
        ),
    ),
    Group(
        "eval",
        "평가",
        (
            Page(
                "evaluation",
                "evaluation.md",
                "평가",
                "평가 자료, 채점 기준, 검색·판정기·에이전트를 잰 결과와 고친 과정. 수치는 모두 자동 평가다.",
            ),
            Page("human-review", "human-review.md", "사람 검수", "정답을 가린 화면에서 사람이 평가 문항을 직접 판정한 방법과 일치도."),
            Page("user-testing", "user-testing.md", "사용자 평가", "다른 사람이 데모를 써 보고 남긴 응답과, 그 대화를 열어 확인한 결과."),
            Page("testing", "testing.md", "테스트 방법", "단위·통합 테스트와 브라우저 화면 점검이 무엇을 확인하는지, 어떻게 돌리는지."),
        ),
    ),
    Group(
        "design",
        "설계",
        (
            Page("design-decisions", "design-decisions.md", "설계 결정", "결정마다 무엇을 골랐고, 무엇을 버렸고, 왜 그랬는지."),
            Page(
                "research",
                "research.md",
                "조사 기록",
                "국내외 상담 AI 제품과 상담원 도구를 조사해 무엇을 가져오고 무엇을 가져오지 않았는지.",
            ),
            Page("reuse", "reuse.md", "재사용 범위", "같은 계정의 기존 저장소를 조사해 코드로 가져온 것과 새로 쓴 것."),
            Page(
                "sendbird",
                "sendbird.md",
                "Sendbird Chat 연동",
                "상담 AI 를 Sendbird Chat 의 봇으로 붙인 방법, 요청을 믿는 방식, 확인한 것과 한계.",
            ),
        ),
    ),
    Group(
        "ops",
        "운영",
        (
            Page(
                "deploy-postgres",
                "deploy-postgres.md",
                "대화 기록을 Postgres 에",
                "대화 기록을 Postgres 로 옮긴 이유, 바뀐 것, 확인한 것, 연결 순서.",
            ),
            Page(
                "deploy-vercel",
                "deploy-vercel.md",
                "판정 API Vercel 배포",
                "판정 API 두 개만 서버리스로 따로 올린 이유, 배포 순서, 부르는 법.",
            ),
        ),
    ),
    Group(
        "limits",
        "한계와 과정",
        (
            Page("limitations", "limitations.md", "한계와 하지 못한 것", "하지 못한 것과 알려진 문제."),
            Page("how-this-was-built", "how-this-was-built.md", "만들어진 방식", "저장소 주인이 한 일과 AI 가 한 일, 검토·재현한 범위."),
            Page(
                "tasks-rewrite",
                "tasks-rewrite.md",
                "과제 1~3 재작성 기록",
                "기간 검사, 대화당 응답 수, 개발 문항 5개를 다시 작성한 기록과 재현 명령.",
            ),
            Page("job-posting-map", "job-posting-map.md", "공고 대조표", "공고의 업무·자격·우대 항목마다 구현 여부와 근거."),
        ),
    ),
)

PAGES: tuple[Page, ...] = tuple(page for group in GROUPS for page in group.pages)
BY_SLUG: dict[str, Page] = {page.slug: page for page in PAGES}
BY_FILE: dict[str, Page] = {page.file: page for page in PAGES}
GROUP_OF: dict[str, Group] = {page.slug: group for group in GROUPS for page in group.pages}

_COMMENT_LINE = re.compile(r"^\s*<!--.*-->\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_DOC_PATH = re.compile(r"^(?:docs/)?([a-z0-9-]+\.md)$")


@dataclass
class Rendered:
    title: str
    body: str
    toc: list[tuple[int, str, str]] = field(default_factory=list)  # (단계, id, 제목)
    sections: list[dict[str, str]] = field(default_factory=list)  # 검색용: 절마다 제목과 글
    has_diagram: bool = False


def _markdown() -> MarkdownIt:
    return MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


def _strip_comment_lines(text: str) -> str:
    """코드 블록 밖의 `<!-- ... -->` 한 줄짜리 표시(생성 도구의 시작·끝 표시)를 지운다. HTML 을 끄면 글자로 보이기 때문이다."""
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        if not in_fence and _COMMENT_LINE.match(line):
            continue
        out.append(line)
    return "\n".join(out)


def _plain(inline: Token) -> str:
    parts: list[str] = []
    for child in inline.children or []:
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return "".join(parts).strip()


def slugify(text: str, used: dict[str, int]) -> str:
    """GitHub 가 제목에 붙이는 주소와 같은 규칙: 소문자, 글자·숫자·밑줄·붙임표만 남기고 빈칸은 붙임표로. 겹치면 -1, -2."""
    base = re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-") or "section"
    count = used.get(base, 0)
    used[base] = count + 1
    return base if count == 0 else f"{base}-{count}"


def resolve_link(href: str) -> tuple[str, bool]:
    """(바꾼 주소, 바깥 주소인가). 문서끼리의 링크는 사이트 안으로, 저장소의 다른 파일은 GitHub 로 보낸다."""
    if href.startswith(("http://", "https://", "mailto:")):
        return href, True
    if href.startswith(("#", "/")):
        return href, False
    path, _, fragment = href.partition("#")
    tail = f"#{fragment}" if fragment else ""
    parts: list[str] = ["docs"]
    for piece in path.split("/"):
        if piece in ("", "."):
            continue
        if piece == "..":
            if parts:
                parts.pop()
            continue
        parts.append(piece)
    if len(parts) == 2 and parts[0] == "docs" and parts[1] in BY_FILE:
        return f"/docs/{BY_FILE[parts[1]].slug}{tail}", False
    kind = "blob" if "." in (parts[-1] if parts else "") else "tree"
    return f"{REPO_URL}/{kind}/main/{'/'.join(parts)}{tail}", True


def _html_block(content: str) -> Token:
    token = Token("html_block", "", 0)
    token.content = content
    return token


def render_markdown(text: str) -> Rendered:
    md = _markdown()
    tokens = md.parse(_strip_comment_lines(text))
    used: dict[str, int] = {}
    title = ""
    toc: list[tuple[int, str, str]] = []
    sections: list[dict[str, str]] = [{"heading": "", "id": "", "text": ""}]
    out: list[Token] = []
    has_diagram = False
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.type == "heading_open":
            inline = tokens[i + 1]
            text_of = _plain(inline)
            if token.tag == "h1" and not title:
                title = text_of
                i += 3  # 첫 큰 제목은 화면 머리에 따로 쓴다
                continue
            anchor = slugify(text_of, used)
            token.attrSet("id", anchor)
            level = int(token.tag[1])
            if level in (2, 3):
                toc.append((level, anchor, text_of))
            sections.append({"heading": text_of, "id": anchor, "text": ""})
        elif token.type == "inline":
            if tokens[i - 1].type != "heading_open":
                sections[-1]["text"] += _plain(token) + " "  # 링크로 바꾸기 전에 읽는다(바꾼 뒤에는 문서 이름 글자가 빠진다)
            _rewrite_inline(token)
        elif token.type == "fence":
            lang = (token.info or "").strip().split(" ")[0]
            code = html.escape(token.content)
            if lang == "mermaid":
                has_diagram = True
                out.append(
                    _html_block(f'<figure class="diagram" data-mermaid><pre class="diagram-src"><code>{code}</code></pre></figure>\n')
                )
            else:
                label = f' data-lang="{html.escape(lang)}"' if lang else ""
                out.append(_html_block(f'<div class="code"{label}><pre><code>{code}</code></pre></div>\n'))
            sections[-1]["text"] += token.content + " "
            i += 1
            continue
        elif token.type == "table_open":
            out.append(_html_block('<div class="table-wrap" tabindex="0" role="region" aria-label="표">\n'))
        out.append(token)
        if token.type == "table_close":
            out.append(_html_block("</div>\n"))
        i += 1
    body = md.renderer.render(out, md.options, {})
    for section in sections:
        section["text"] = re.sub(r"\s+", " ", section["text"]).strip()
    return Rendered(title=title, body=body, toc=toc, sections=[s for s in sections if s["heading"] or s["text"]], has_diagram=has_diagram)


def _rewrite_inline(inline: Token) -> None:
    children = inline.children or []
    for index, child in enumerate(children):
        if child.type == "link_open":
            href, external = resolve_link(str(child.attrGet("href") or ""))
            child.attrSet("href", href)
            if external:
                child.attrSet("target", "_blank")
                child.attrSet("rel", "noopener")
        elif child.type == "code_inline":
            # `docs/evaluation.md` 처럼 사이트에 있는 문서 이름을 적은 곳은 그 문서로 가는 링크로 만든다.
            match = _DOC_PATH.match(child.content)
            if match and match.group(1) in BY_FILE and not _inside_link(children, index):
                page = BY_FILE[match.group(1)]
                linked = Token("html_inline", "", 0)
                linked.content = f'<a class="doc-ref" href="/docs/{page.slug}"><code>{html.escape(child.content)}</code></a>'
                children[index] = linked


def _inside_link(children: list[Token], index: int) -> bool:
    depth = 0
    for child in children[:index]:
        if child.type == "link_open":
            depth += 1
        elif child.type == "link_close":
            depth -= 1
    return depth > 0


# ---- 화면 틀 ---------------------------------------------------------------------------

_SEARCH_ICON = (
    '<svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true"><circle cx="9" cy="9" r="5.5" fill="none" stroke="currentColor" '
    'stroke-width="1.8"/><path d="m13.2 13.2 3.6 3.6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>'
)
_MENU_ICON = (
    '<svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true"><path d="M3 5.5h14M3 10h14M3 14.5h14" stroke="currentColor" '
    'stroke-width="1.8" stroke-linecap="round"/></svg>'
)


def _e(value: str) -> str:
    return html.escape(value, quote=True)


def _tabs(active_group: str | None) -> str:
    items = [f'<a href="/docs"{_current(active_group is None)}>개요</a>']
    for group in GROUPS:
        items.append(f'<a href="/docs/{group.pages[0].slug}"{_current(group.key == active_group)}>{_e(group.label)}</a>')
    return "".join(items)


def _current(on: bool, kind: str = "true") -> str:
    return f' class="active" aria-current="{kind}"' if on else ""


def _sidebar(active_slug: str | None) -> str:
    blocks: list[str] = []
    for group in GROUPS:
        links = "".join(
            f'<li><a href="/docs/{page.slug}"{_current(page.slug == active_slug, "page")}>{_e(page.label)}</a></li>' for page in group.pages
        )
        blocks.append(f'<div class="side-group"><div class="side-title">{_e(group.label)}</div><ul>{links}</ul></div>')
    blocks.append(
        '<div class="side-group"><div class="side-title">바로 가기</div><ul>'
        '<li><a href="/">데모 첫 화면</a></li>'
        '<li><a href="/api-docs">API 직접 호출해 보기</a></li>'
        '<li><a href="/review">사람 검수 화면</a></li>'
        f'<li><a href="{REPO_URL}" target="_blank" rel="noopener">GitHub 저장소 <span aria-hidden="true">↗</span></a></li>'
        "</ul></div>"
    )
    return "".join(blocks)


def _shell(
    *, title: str, description: str, active_group: str | None, crumb: str, main: str, sidebar: str, toc: str, git_sha: str, home: bool
) -> str:
    close = '<button class="btn btn-s btn-quiet side-close" id="menu-close" type="button">목록 닫기</button>'
    side = f'<aside class="docs-side" id="docs-side" aria-label="문서 목록">{close}{sidebar}</aside>' if sidebar else ""
    menu = (
        f'<div class="docs-crumb"><button class="docs-menu-btn" id="menu-open" type="button" aria-controls="docs-side" aria-expanded="false">'
        f'{_MENU_ICON}<span class="sr">문서 목록 열기</span></button><span class="docs-crumb-text">{crumb}</span></div>'
        if sidebar
        else ""
    )
    body_class = "docs docs-home" if home else "docs"
    return f"""<!doctype html>
<html lang="ko">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>{_e(title)}</title>
    <meta name="description" content="{_e(description)}" />
    <link rel="stylesheet" href="/static/fonts/pretendard/pretendard.css" />
    <link rel="stylesheet" href="/static/app.css?v=6" />
    <link rel="stylesheet" href="/static/docs.css?v={ASSET_VERSION}" />
  </head>
  <body class="{body_class}">
    <a class="docs-skip" href="#content">본문으로 건너뛰기</a>
    <header class="docs-top">
      <div class="docs-bar">
        <a class="brand" href="/docs"><span class="brand-mark"></span>BatonDesk<span class="docs-brand-sub">문서</span></a>
        <button class="docs-search-btn" id="search-open" type="button" aria-haspopup="dialog">
          {_SEARCH_ICON}<span class="docs-search-label">문서 검색…</span><kbd>Ctrl K</kbd>
        </button>
        <div class="docs-actions">
          <a class="btn btn-s docs-gh" href="{REPO_URL}" target="_blank" rel="noopener">GitHub</a>
          <a class="btn btn-s btn-primary" href="/">데모 열기</a>
        </div>
      </div>
      <nav class="docs-tabs" aria-label="문서 묶음">{_tabs(active_group)}</nav>
      {menu}
    </header>
    <div class="docs-shell">
      {side}
      <main class="docs-main" id="content">
        {main}
        <footer class="docs-foot">
          <span>BatonDesk — 쇼핑몰 고객센터 AI. 주문·고객·정책은 가상의 쇼핑몰 '바통마켓'의 예시 데이터입니다.</span>
          <span>커밋 <span class="mono" id="docs-sha">{_e(git_sha[:7])}</span> · 이 화면은 저장소의 <span class="mono">docs/</span> 마크다운을 그대로 보여 줍니다.</span>
        </footer>
      </main>
      {toc}
    </div>
    <div class="docs-backdrop" id="docs-backdrop" hidden></div>
    <dialog class="docs-search" id="search" aria-label="문서 검색">
      <div class="docs-search-head">
        {_SEARCH_ICON}
        <input id="search-input" type="text" inputmode="search" enterkeyhint="search" placeholder="찾을 말을 적으세요" autocomplete="off" spellcheck="false" aria-label="찾을 말" />
        <button class="btn btn-s btn-quiet" id="search-close" type="button">닫기</button>
      </div>
      <div class="docs-search-status" id="search-status" role="status">두 글자 이상 적으면 문서 {len(PAGES)}개의 제목과 본문에서 찾습니다.</div>
      <ol class="docs-search-results" id="search-results"></ol>
    </dialog>
    <script type="module" src="/static/docs.js?v={ASSET_VERSION}"></script>
  </body>
</html>
"""


def render_home(git_sha: str) -> str:
    sections: list[str] = []
    for group in GROUPS:
        cards = "".join(
            f'<a class="doc-card" href="/docs/{page.slug}"><h3>{_e(page.label)}</h3><p>{_e(page.summary)}</p>'
            f'<span class="doc-card-go">읽기 <span aria-hidden="true">→</span></span></a>'
            for page in group.pages
        )
        sections.append(f'<section class="home-group"><h2>{_e(group.label)}</h2><div class="doc-cards">{cards}</div></section>')
    groups = "".join(sections)
    main = f"""<div class="home-head">
          <h1>BatonDesk 문서</h1>
          <p class="home-lead">쇼핑몰 고객센터 AI 상담 에이전트 BatonDesk 를 어떻게 만들었는지, 얼마나 맞히는지 어떻게 쟀는지, 무엇이 아직 안 되는지 적은 문서입니다.
          주문·고객·정책은 가상의 쇼핑몰 '바통마켓'의 예시 데이터입니다.</p>
        </div>
        {groups}
        <section class="home-group">
          <h2>함께 보기</h2>
          <div class="doc-cards">
            <a class="doc-card" href="/"><h3>데모</h3><p>고객 화면에서 문의하고, 상담원 화면과 운영 화면에서 같은 대화를 봅니다.</p><span class="doc-card-go">열기 <span aria-hidden="true">→</span></span></a>
            <a class="doc-card" href="/api-docs"><h3>API 직접 호출</h3><p>브라우저에서 API 를 하나씩 불러 볼 수 있는 화면(Swagger)입니다.</p><span class="doc-card-go">열기 <span aria-hidden="true">→</span></span></a>
            <a class="doc-card" href="{REPO_URL}" target="_blank" rel="noopener"><h3>GitHub 저장소</h3><p>코드, 평가 원자료, 그리고 이 문서 {len(PAGES)}개의 마크다운 원본이 있습니다.</p><span class="doc-card-go">GitHub <span aria-hidden="true">↗</span></span></a>
          </div>
        </section>"""
    return _shell(
        title="BatonDesk 문서",
        description="쇼핑몰 고객센터 AI 상담 에이전트 BatonDesk 의 구조, 평가, 설계 결정, 운영, 한계와 만든 과정을 적은 문서.",
        active_group=None,
        crumb="",
        main=main,
        sidebar="",
        toc="",
        git_sha=git_sha,
        home=True,
    )


def render_page(page: Page, rendered: Rendered, git_sha: str) -> str:
    group = GROUP_OF[page.slug]
    index = PAGES.index(page)
    prev_page = PAGES[index - 1] if index > 0 else None
    next_page = PAGES[index + 1] if index + 1 < len(PAGES) else None
    pager = '<nav class="docs-pager" aria-label="앞뒤 문서">'
    pager += (
        f'<a class="pager-prev" href="/docs/{prev_page.slug}"><span class="pager-dir">이전</span><span class="pager-name">{_e(prev_page.label)}</span></a>'
        if prev_page
        else "<span></span>"
    )
    pager += (
        f'<a class="pager-next" href="/docs/{next_page.slug}"><span class="pager-dir">다음</span><span class="pager-name">{_e(next_page.label)}</span></a>'
        if next_page
        else "<span></span>"
    )
    pager += "</nav>"
    toc_items = "".join(f'<li class="toc-l{level}"><a href="#{_e(anchor)}">{_e(text)}</a></li>' for level, anchor, text in rendered.toc)
    toc = (
        f'<aside class="docs-toc" aria-label="이 페이지 목차"><div class="docs-toc-title">이 페이지</div><ul id="toc">{toc_items}</ul></aside>'
        if rendered.toc
        else ""
    )
    source = f"{REPO_URL}/blob/main/docs/{page.file}"
    diagram = " data-has-diagram" if rendered.has_diagram else ""
    crumb = f'{_e(group.label)} <span aria-hidden="true">›</span> <b>{_e(page.label)}</b>'
    main = f"""<div class="docs-head">
          <div>
            <span class="docs-group">{_e(group.label)}</span>
            <h1>{_e(rendered.title or page.label)}</h1>
          </div>
          <div class="docs-head-actions">
            <button class="btn btn-s" id="copy-page" type="button" data-src="/docs/{page.slug}.md">페이지 복사</button>
            <a class="btn btn-s btn-quiet" href="{source}" target="_blank" rel="noopener">GitHub 에서 보기</a>
          </div>
        </div>
        <article class="prose" id="prose"{diagram}>
{rendered.body}
        </article>
        {pager}"""
    return _shell(
        title=f"{rendered.title or page.label} — BatonDesk 문서",
        description=page.summary,
        active_group=group.key,
        crumb=crumb,
        main=main,
        sidebar=_sidebar(page.slug),
        toc=toc,
        git_sha=git_sha,
        home=False,
    )


def render_missing(git_sha: str, what: str) -> str:
    main = f"""<div class="home-head">
          <h1>문서를 찾지 못했습니다</h1>
          <p class="home-lead">{_e(what)} <a href="/docs">문서 첫 화면</a>에서 다시 골라 주세요.</p>
        </div>"""
    return _shell(
        title="문서를 찾지 못했습니다 — BatonDesk 문서",
        description="",
        active_group=None,
        crumb="",
        main=main,
        sidebar="",
        toc="",
        git_sha=git_sha,
        home=True,
    )


# ---- 읽기·캐시·라우터 --------------------------------------------------------------------


class DocSite:
    """문서 파일을 읽어 바꾼 결과를 파일이 바뀔 때까지 들고 있는다."""

    def __init__(self, docs_dir: Path, git_sha: str) -> None:
        self.docs_dir = docs_dir
        self.git_sha = git_sha
        self._pages: dict[str, tuple[int, Rendered]] = {}
        self._packed: dict[str, tuple[object, bytes, bytes]] = {}

    def source(self, page: Page) -> str | None:
        path = self.docs_dir / page.file
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def rendered(self, page: Page) -> Rendered | None:
        path = self.docs_dir / page.file
        if not path.is_file():
            return None
        stamp = path.stat().st_mtime_ns
        cached = self._pages.get(page.slug)
        if cached and cached[0] == stamp:
            return cached[1]
        result = render_markdown(path.read_text(encoding="utf-8"))
        self._pages[page.slug] = (stamp, result)
        return result

    def search_index(self) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = []
        for page in PAGES:
            rendered = self.rendered(page)
            if rendered is None:
                continue
            for section in rendered.sections:
                rows.append(
                    {"slug": page.slug, "page": page.label, "heading": section["heading"], "id": section["id"], "text": section["text"]}
                )
        return rows

    def packed(self, key: str, stamp: object, build: Callable[[], str]) -> tuple[bytes, bytes]:
        """같은 내용을 여러 번 만들고 누르지 않게 (원문, gzip) 을 들고 있는다."""
        cached = self._packed.get(key)
        if cached and cached[0] == stamp:
            return cached[1], cached[2]
        raw = build().encode("utf-8")
        zipped = gzip.compress(raw, compresslevel=6)
        self._packed[key] = (stamp, raw, zipped)
        return raw, zipped

    def stamp(self, page: Page | None = None) -> object:
        pages = [page] if page else list(PAGES)
        stamps: list[int] = []
        for item in pages:
            path = self.docs_dir / item.file
            stamps.append(path.stat().st_mtime_ns if path.is_file() else 0)
        return tuple(stamps)


def _send(request: Request, raw: bytes, zipped: bytes, media_type: str, status_code: int = 200) -> Response:
    headers = {"Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        headers["Content-Encoding"] = "gzip"
        return Response(zipped, status_code=status_code, media_type=media_type, headers=headers)
    return Response(raw, status_code=status_code, media_type=media_type, headers=headers)


def create_docs_router(settings: Settings) -> APIRouter:
    site = DocSite(settings.docs_dir, settings.resolved_git_sha)
    router = APIRouter(include_in_schema=False)
    html_type = "text/html; charset=utf-8"

    def missing(request: Request, what: str) -> Response:
        raw, zipped = site.packed(f"missing:{what}", 0, lambda: render_missing(site.git_sha, what))
        return _send(request, raw, zipped, html_type, 404)

    @router.get("/docs")
    async def docs_home(request: Request) -> Response:
        raw, zipped = site.packed("home", site.stamp(), lambda: render_home(site.git_sha))
        return _send(request, raw, zipped, html_type)

    @router.get("/docs/search.json")
    async def docs_search(request: Request) -> Response:
        raw, zipped = site.packed(
            "search", site.stamp(), lambda: json.dumps(site.search_index(), ensure_ascii=False, separators=(",", ":"))
        )
        return _send(request, raw, zipped, "application/json")

    @router.get("/docs/{name}")
    async def docs_page(name: str, request: Request) -> Response:
        if name.endswith(".md"):
            page = BY_SLUG.get(name[:-3])
            source = site.source(page) if page else None
            if page is None or source is None:
                return missing(request, "그 이름의 문서가 없습니다.")
            raw, zipped = site.packed(f"md:{page.slug}", site.stamp(page), lambda: source)
            return _send(request, raw, zipped, "text/markdown; charset=utf-8")
        page = BY_SLUG.get(name)
        rendered = site.rendered(page) if page else None
        if page is None or rendered is None:
            return missing(request, "그 주소의 문서가 없습니다.")
        raw, zipped = site.packed(f"page:{page.slug}", site.stamp(page), lambda: render_page(page, rendered, site.git_sha))
        return _send(request, raw, zipped, html_type)

    return router
