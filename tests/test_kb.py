from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from batondesk.kb.loader import KnowledgeFormatError, parse_doc, split_chunks
from batondesk.kb.retriever import KnowledgeBase, rrf_fuse
from batondesk.kb.tokenizer import KiwiTokenizer


def test_all_documents_load_with_unique_ids(kb: KnowledgeBase) -> None:
    assert len(kb.docs) >= 20
    assert len({c.chunk_id for c in kb.chunks}) == len(kb.chunks)
    assert all(c.text.strip() for c in kb.chunks)


def test_front_matter_is_required(tmp_path: Path) -> None:
    path = tmp_path / "bad.md"
    path.write_text("## 제목\n본문", encoding="utf-8")
    with pytest.raises(KnowledgeFormatError):
        parse_doc(path)


def test_chunks_follow_headings(kb: KnowledgeBase) -> None:
    doc = kb.docs["return-policy"]
    headings = [c.heading for c in split_chunks(doc)]
    assert "반품 신청 기간" in headings and "단순변심 반품 배송비" in headings


def test_validity_label_separates_current_and_expired(kb: KnowledgeBase) -> None:
    today = date(2026, 11, 20)
    expired = kb.chunks_of("notice-2025-yearend-returns")[0]
    current = kb.chunks_of("return-policy")[0]
    limited = kb.chunks_of("notice-2026-winter-shipping")[0]
    assert expired.validity_label(today).startswith("적용 종료")
    assert current.validity_label(today).startswith("현행")
    assert limited.validity_label(today).startswith("기간 한정")
    assert not kb.docs["notice-2025-yearend-returns"].is_effective(today)


def test_tokenizer_keeps_domain_compounds() -> None:
    tokens = KiwiTokenizer().tokenize("무료배송으로 받았는데 반품비가 얼마인가요?")
    assert "무료배송" in tokens and "반품비" in tokens
    assert "는데" not in tokens and "가" not in tokens


@pytest.mark.parametrize(
    ("query", "expected_doc"),
    [
        ("반품하면 배송비 얼마 내요?", "return-policy"),
        ("카드로 결제했는데 환불 언제 들어와요", "refund-policy"),
        ("제주도 추가 배송비", "shipping-remote"),
        ("각인 텀블러 취소할 수 있나요", "custom-made"),
        ("과일이 상해서 왔어요", "fresh-food"),
        ("상담원 운영 시간", "cs-hours"),
    ],
)
def test_search_finds_the_policy_document(kb: KnowledgeBase, query: str, expected_doc: str) -> None:
    hits = kb.search(query, k=5)
    assert expected_doc in [h.chunk.doc_id for h in hits]


def test_search_modes_and_bounds(kb: KnowledgeBase) -> None:
    assert kb.search("", k=3) == []
    assert kb.search("반품", k=3, mode="bm25")
    assert kb.search("반품", k=3, mode="ngram")
    with pytest.raises(ValueError):
        kb.search("반품", k=0)


def test_rrf_prefers_documents_ranked_by_both() -> None:
    fused = rrf_fuse([[1, 2, 3], [3, 1, 4]])
    assert max(fused, key=fused.__getitem__) == 1
    assert fused[3] > fused[2] > fused[4]


def test_expected_questions_are_indexed_but_not_shown(kb: KnowledgeBase, tmp_path: Path) -> None:
    """kb/questions.yaml 의 예상 질문은 검색 색인에만 붙고, 근거로 보여 줄 청크 본문은 그대로다."""
    assert len(kb.questions) == len(kb.chunks)
    doc = parse_doc(Path(kb.docs["warranty"].path))
    chunk = split_chunks(doc)[0]
    plain = KnowledgeBase([doc])
    marked = KnowledgeBase([doc], questions={chunk.chunk_id: ["얼룩말무늬 청소기 고쳐 주세요"]})
    assert marked.get_chunk(chunk.chunk_id) == plain.get_chunk(chunk.chunk_id)
    assert marked.search("얼룩말무늬", k=1)[0].chunk.chunk_id == chunk.chunk_id
    assert all(h.bm25_rank is None for h in plain.search("얼룩말무늬", k=3))


def test_expected_questions_match_current_documents() -> None:
    """문서를 고치고 질문을 다시 만들지 않으면 실패한다(scripts/gen_kb_questions.py --check)."""
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, str(root / "scripts" / "gen_kb_questions.py"), "--check"], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout


def test_only_changed_sections_are_regenerated(kb: KnowledgeBase) -> None:
    """문서 한 절을 고치면 그 절의 질문만 다시 만들 대상이 된다(scripts/gen_kb_questions.py --only-stale)."""
    import importlib.util
    from dataclasses import replace

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("gen_kb_questions", root / "scripts" / "gen_kb_questions.py")
    assert spec is not None and spec.loader is not None
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)

    chunks = list(kb.chunks)
    entries = {c.chunk_id: {"text_sha": gen.text_sha(c), "questions": ["질문"]} for c in chunks}
    assert gen.stale_chunk_ids(entries, chunks) == []

    edited = [replace(c, text=c.text + " 다만 예외가 있습니다.") if c.chunk_id == "return-policy#3" else c for c in chunks]
    assert gen.stale_chunk_ids(entries, edited) == ["return-policy#3"]

    without = {cid: e for cid, e in entries.items() if cid != "fresh-food#2"}
    assert gen.stale_chunk_ids(without, chunks) == ["fresh-food#2"]


def test_item_category_documents(kb: KnowledgeBase) -> None:
    """front matter 의 item_category 로 주문 품목 분류에만 적용되는 문서를 찾는다."""
    assert kb.docs["fresh-food"].item_category == "fresh" and kb.docs["return-policy"].item_category is None
    assert [c.chunk_id for c in kb.chunks_for_item_category("fresh")] == ["fresh-food#1", "fresh-food#2", "fresh-food#3"]
    assert kb.chunks_for_item_category("general") == []


def test_documents_given_with_a_tool(kb: KnowledgeBase) -> None:
    """front matter 의 with_tool 로 도구 결과와 함께 줄 문서를 찾는다."""
    assert kb.docs["product-scope"].with_tool == "list_my_orders" and kb.docs["return-policy"].with_tool is None
    assert [c.chunk_id for c in kb.chunks_with_tool("list_my_orders")] == ["product-scope#1"]
    assert kb.chunks_with_tool("get_order") == []


def test_a_notice_names_the_policy_section_it_changes(kb: KnowledgeBase) -> None:
    """공지가 고치는 정책 절(front matter 의 amends)이 검색되면, 시행 중일 때만 그 공지를 함께 준다."""
    in_effect = kb.amendments_for("shipping-policy#4", date(2026, 11, 20))
    assert {c.chunk_id for c in in_effect} == {
        "notice-2026-winter-shipping#1",
        "notice-2026-winter-shipping#2",
        "notice-2026-winter-shipping#3",
    }
    assert kb.get_chunk("shipping-policy#4").heading == "배송 기간", "전제: 공지가 가리키는 절"
    assert kb.amendments_for("shipping-policy#4", date(2026, 11, 9)) == [], "시행 전"
    assert kb.amendments_for("shipping-policy#4", date(2027, 1, 1)) == [], "끝난 공지"
    assert kb.amendments_for("shipping-policy#3", date(2026, 11, 20)) == [], "가리키지 않은 절"


def _doc(tmp_path: Path, name: str, front: str, body: str = "## 절\n본문") -> Path:
    path = tmp_path / f"{name}.md"
    path.write_text(f"---\n{front}\n---\n{body}\n", encoding="utf-8")
    return path


_POLICY_FRONT = "id: p\ntitle: 정책\ncategory: shipping\ndoc_type: policy\neffective_from: 2026-01-01"
_NOTICE_FRONT = "id: n\ntitle: 공지\ncategory: shipping\ndoc_type: notice\neffective_from: 2026-11-10\neffective_to: 2026-12-31"


def test_amends_must_name_a_section(tmp_path: Path) -> None:
    path = _doc(tmp_path, "n", _NOTICE_FRONT + '\namends:\n  - "p"')
    with pytest.raises(KnowledgeFormatError, match="amends"):
        parse_doc(path)


def test_amends_pointing_at_a_missing_section_fails_at_index_time(tmp_path: Path) -> None:
    """절 제목을 바꾸고 공지를 그대로 두면, 조용히 연결이 끊기지 않고 색인을 만들 때 실패한다."""
    policy = parse_doc(_doc(tmp_path, "p", _POLICY_FRONT, "## 배송 기간\n1~3영업일"))
    notice = parse_doc(_doc(tmp_path, "n", _NOTICE_FRONT + '\namends:\n  - "p#없는 절"'))
    with pytest.raises(KnowledgeFormatError, match="없는 절"):
        KnowledgeBase([policy, notice], tokenizer=KiwiTokenizer())
    ok = parse_doc(_doc(tmp_path, "n", _NOTICE_FRONT + '\namends:\n  - "p#배송 기간"'))
    base = KnowledgeBase([policy, ok], tokenizer=KiwiTokenizer())
    assert [c.doc_id for c in base.amendments_for("p#1", date(2026, 11, 20))] == ["n"]


def test_sections_read_together(kb: KnowledgeBase) -> None:
    """배송 정책의 출고 시점과 배송 기간은 한쪽만 읽으면 답이 반쪽이다(front matter 의 read_together)."""
    assert [c.chunk_id for c in kb.companions_of("shipping-policy#4")] == ["shipping-policy#3"]
    assert [c.chunk_id for c in kb.companions_of("shipping-policy#3")] == ["shipping-policy#4"]
    assert kb.companions_of("shipping-policy#2") == [], "묶지 않은 절"
    # 취소: "상품준비중이면 바로 취소"만 읽으면 주문제작 주문에 틀린 안내가 된다(사용자 평가 P6, 2026-12-08).
    cancel = {c.heading: c.chunk_id for c in kb.chunks_of("order-cancel")}
    assert [c.chunk_id for c in kb.companions_of(cancel["취소할 수 있는 단계"])] == [cancel["주문제작 상품의 취소"]]
    assert [c.chunk_id for c in kb.companions_of(cancel["주문제작 상품의 취소"])] == [cancel["취소할 수 있는 단계"]]
    assert kb.companions_of(cancel["부분 취소"]) == []
    assert kb.get_chunk("shipping-policy#3").heading == "출고 시점", "전제: 절 번호"


def test_read_together_must_be_groups_of_section_titles(tmp_path: Path) -> None:
    for bad in ('read_together: "배송 기간"', 'read_together:\n  - ["배송 기간"]', 'read_together:\n  - "출고 시점"'):
        with pytest.raises(KnowledgeFormatError, match="read_together"):
            parse_doc(_doc(tmp_path, "p", _POLICY_FRONT + "\n" + bad))


def test_read_together_pointing_at_a_missing_section_fails_at_index_time(tmp_path: Path) -> None:
    """절 제목을 바꾸고 묶음을 그대로 두면, 조용히 연결이 끊기지 않고 색인을 만들 때 실패한다."""
    body = "## 출고 시점\n다음 영업일\n\n## 배송 기간\n1~3영업일"
    broken = parse_doc(_doc(tmp_path, "p", _POLICY_FRONT + '\nread_together:\n  - ["출고 시점", "없는 절"]', body))
    with pytest.raises(KnowledgeFormatError, match="없는 절"):
        KnowledgeBase([broken], tokenizer=KiwiTokenizer())
    ok = parse_doc(_doc(tmp_path, "p", _POLICY_FRONT + '\nread_together:\n  - ["출고 시점", "배송 기간"]', body))
    base = KnowledgeBase([ok], tokenizer=KiwiTokenizer())
    assert [c.heading for c in base.companions_of("p#1")] == ["배송 기간"]
