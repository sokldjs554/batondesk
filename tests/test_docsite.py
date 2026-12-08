"""문서 사이트(/docs): docs/ 의 마크다운이 화면으로 바뀌는 규칙과 주소.

글 내용을 검사하지 않는다(글은 문서 파일이 정한다). 여기서 보는 것은 바꾸는 규칙이다:
제목 주소, 목차, 표·코드·그림 틀, 링크가 어디로 가는지, 마크다운 안의 HTML 이 화면에 그대로 들어가지 않는지.
"""

from __future__ import annotations

import gzip
import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from batondesk.api.app import create_app
from batondesk.api.docsite import BY_SLUG, GROUPS, OFF_SITE, PAGES, REPO_URL, render_markdown, resolve_link
from batondesk.llm.scripted import QueueLLM
from batondesk.settings import REPO_ROOT, Settings

SAMPLE = """# 큰 제목 — 부제

> 알림 글

## 1. 첫 절 (2026-12-07)

글 `docs/evaluation.md` 과 [평가](evaluation.md#결과), [조사](research.md), [코드](../src/batondesk/api/app.py), [밖](https://example.com/a).

<!-- endpoints:begin -->

| 이름 | 값 |
|---|---:|
| a | 1 |

<!-- endpoints:end -->

### 같은 제목

```bash
echo "<!-- 코드 안의 표시는 남는다 -->"
```

### 같은 제목

<script>alert(1)</script>

```mermaid
graph TD
  a[<b>굵게</b>] --> b
```
"""


def test_first_heading_becomes_the_title_and_the_rest_get_github_style_anchors() -> None:
    page = render_markdown(SAMPLE)
    assert page.title == "큰 제목 — 부제"
    assert "<h1" not in page.body
    # GitHub 규칙: 소문자, 문장부호는 지우고 빈칸은 붙임표. 같은 제목은 -1 을 붙인다.
    assert page.toc == [(2, "1-첫-절-2026-12-07", "1. 첫 절 (2026-12-07)"), (3, "같은-제목", "같은 제목"), (3, "같은-제목-1", "같은 제목")]
    assert '<h2 id="1-첫-절-2026-12-07">' in page.body


def test_tables_code_and_diagrams_get_their_frames() -> None:
    page = render_markdown(SAMPLE)
    assert '<div class="table-wrap"' in page.body and page.body.count("</table>") == 1
    assert 'style="text-align:right"' in page.body  # 표의 오른쪽 맞춤이 남는다
    assert '<div class="code" data-lang="bash"><pre><code>' in page.body
    assert page.has_diagram and '<figure class="diagram" data-mermaid>' in page.body
    assert not render_markdown("# 제목\n\n글").has_diagram


def test_html_in_markdown_is_shown_as_text_and_marker_comments_are_dropped() -> None:
    page = render_markdown(SAMPLE)
    assert "<script>" not in page.body and "&lt;script&gt;alert(1)&lt;/script&gt;" in page.body
    assert "&lt;b&gt;굵게&lt;/b&gt;" in page.body  # 그림 원문도 글자로 들어간다
    assert "endpoints:begin" not in page.body and "endpoints:end" not in page.body
    assert "코드 안의 표시는 남는다" in page.body  # 코드 블록 안의 것은 지우지 않는다


def test_links_go_to_the_site_github_or_outside() -> None:
    body = render_markdown(SAMPLE).body
    assert '<a href="/docs/evaluation#결과">평가</a>' in body.replace("%EA%B2%B0%EA%B3%BC", "결과")
    assert '<a href="/docs/research">조사</a>' in body
    assert resolve_link("없는-문서.md") == (f"{REPO_URL}/blob/main/docs/없는-문서.md", True)  # 사이트에 없는 문서는 GitHub 로
    assert f'<a href="{REPO_URL}/blob/main/src/batondesk/api/app.py" target="_blank" rel="noopener">코드</a>' in body
    assert '<a href="https://example.com/a" target="_blank" rel="noopener">밖</a>' in body
    # 문서 이름을 코드로 적은 곳은 그 문서로 가는 링크가 된다.
    assert '<a class="doc-ref" href="/docs/evaluation"><code>docs/evaluation.md</code></a>' in body
    assert resolve_link("#여기") == ("#여기", False)
    assert resolve_link("../README.md") == (f"{REPO_URL}/blob/main/README.md", True)
    assert resolve_link("evidence/") == (f"{REPO_URL}/tree/main/docs/evidence", True)


def test_search_sections_follow_the_headings() -> None:
    sections = render_markdown(SAMPLE).sections
    assert [s["heading"] for s in sections] == ["", "1. 첫 절 (2026-12-07)", "같은 제목", "같은 제목"]
    assert sections[0]["text"] == "알림 글"
    assert "docs/evaluation.md" in sections[1]["text"] and "이름 값 a 1" in sections[1]["text"]
    assert sections[2]["id"] == "같은-제목" and "echo" in sections[2]["text"]


@pytest.fixture
def site(tmp_path: Path) -> Iterator[TestClient]:
    settings = Settings(db_path=tmp_path / "docs.sqlite3", llm_mode="scripted", load_recordings=False, _env_file=None)  # type: ignore[call-arg]
    with TestClient(create_app(settings, llm=QueueLLM())) as client:
        yield client


def test_home_lists_every_page_and_points_to_the_rest_on_github(site: TestClient) -> None:
    response = site.get("/docs")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    for page in PAGES:
        assert f'href="/docs/{page.slug}"' in response.text and page.summary in response.text
    # docs/ 의 마크다운은 내리기로 한 둘을 빼고 모두 사이트에 있다. 새 문서를 더하고 어느 쪽에도 넣지 않으면 여기서 걸린다.
    assert {path.name for path in (REPO_ROOT / "docs").glob("*.md")} == {page.file for page in PAGES} | OFF_SITE
    assert not OFF_SITE & {page.file for page in PAGES}
    assert "만들어진 방식" not in response.text and "재작성 기록" not in response.text
    assert "나머지 문서" not in response.text and f"문서 {len(PAGES)}개의 마크다운 원본" in response.text
    assert 'href="/api-docs"' in response.text


@pytest.mark.parametrize("slug", sorted(BY_SLUG))
def test_each_page_renders_with_list_tabs_and_contents(site: TestClient, slug: str) -> None:
    page = BY_SLUG[slug]
    response = site.get(f"/docs/{slug}")
    assert response.status_code == 200
    text = response.text
    source = (REPO_ROOT / "docs" / page.file).read_text(encoding="utf-8")
    title = re.sub(r"\\(.)", r"\1", source.splitlines()[0].removeprefix("# ").strip())  # 제목의 마크다운 이스케이프(\\~)는 화면에서 풀린다
    assert f"<title>{title.replace('&', '&amp;')} — BatonDesk 문서</title>" in text
    assert f'<a href="/docs/{slug}" class="active" aria-current="page">' in text  # 왼쪽 목록에서 지금 문서
    assert text.count('aria-current="true"') == 1  # 위쪽 탭은 하나만 고른 상태
    assert 'id="toc"' in text and f'data-src="/docs/{slug}.md"' in text
    assert f"{REPO_URL}/blob/main/docs/{page.file}" in text
    # 본문의 사이트 안 링크는 모두 있는 문서로 간다.
    article = text[text.index('<article class="prose"') : text.index("</article>")]
    for target in re.findall(r'href="/docs/([a-z0-9-]+)', article):
        assert target in BY_SLUG, target
    # 절 제목마다 주소가 하나씩 있다(목차가 가리키는 곳이 본문에 있다).
    ids = re.findall(r'<h[234] id="([^"]+)"', article)
    assert len(ids) == len(set(ids))
    for anchor in re.findall(r'<li class="toc-l[23]"><a href="#([^"]+)"', text):
        assert anchor in ids


def test_raw_markdown_is_the_file_itself(site: TestClient) -> None:
    response = site.get("/docs/limitations.md")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/markdown")
    assert response.text == (REPO_ROOT / "docs" / "limitations.md").read_text(encoding="utf-8")


def test_search_index_covers_every_page(site: TestClient) -> None:
    rows = site.get("/docs/search.json").json()
    assert {row["slug"] for row in rows} == set(BY_SLUG)
    assert all(set(row) == {"slug", "page", "heading", "id", "text"} for row in rows)
    assert any(row["slug"] == "design-decisions" and row["heading"].startswith("D16.") for row in rows)


def test_unknown_page_is_a_404_with_a_way_back(site: TestClient) -> None:
    # evidence 는 docs/ 의 폴더이지 문서가 아니다. 뒤의 넷은 사이트에서 내린 문서다(파일은 있어도 열리지 않는다).
    for path in (
        "/docs/nope",
        "/docs/nope.md",
        "/docs/evidence",
        "/docs/how-this-was-built",
        "/docs/how-this-was-built.md",
        "/docs/tasks-rewrite",
        "/docs/tasks-rewrite.md",
    ):
        response = site.get(path)
        assert response.status_code == 404 and 'href="/docs"' in response.text


def test_pages_are_gzipped_only_when_the_browser_accepts_it(site: TestClient) -> None:
    plain = site.get("/docs/evaluation", headers={"accept-encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.headers["vary"] == "Accept-Encoding"
    with site.stream("GET", "/docs/evaluation", headers={"accept-encoding": "gzip"}) as zipped:
        raw = b"".join(zipped.iter_raw())
        assert zipped.headers["content-encoding"] == "gzip"
    assert gzip.decompress(raw) == plain.content
    assert len(raw) < len(plain.content) / 3


def test_swagger_moved_and_docs_routes_stay_out_of_the_api_schema(site: TestClient) -> None:
    swagger = site.get("/api-docs")
    assert swagger.status_code == 200 and "swagger" in swagger.text.lower()
    schema = json.loads(site.get("/openapi.json").text)
    assert not [path for path in schema["paths"] if path.startswith("/docs")]


def test_site_map_is_consistent() -> None:
    assert len({page.slug for page in PAGES}) == len(PAGES) == sum(len(group.pages) for group in GROUPS)
    for page in PAGES:
        assert (REPO_ROOT / "docs" / page.file).is_file(), page.file
        assert page.summary.endswith(".")
