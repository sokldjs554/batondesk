"""front matter 의 superseded_by: 대체된 문서는 기본 검색에서 빠지고, 없는 문서·고리를 가리키면 로드가 실패한다.

실제 kb/ 는 건드리지 않고 임시 폴더에 만든 작은 지식 문서로 확인한다.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import ModuleType

import pytest

from batondesk.kb.loader import KnowledgeFormatError, load_docs, parse_doc, split_chunks
from batondesk.kb.retriever import KnowledgeBase
from batondesk.kb.tokenizer import KiwiTokenizer

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 11, 20)


def _write(kb_dir: Path, doc_id: str, *, extra: str = "", doc_type: str = "policy", effective_from: str = "2026-01-01", body: str) -> None:
    front = f"id: {doc_id}\ntitle: 문서 {doc_id}\ncategory: 배송\ndoc_type: {doc_type}\neffective_from: {effective_from}"
    if extra:
        front += "\n" + extra
    (kb_dir / f"{doc_id}.md").write_text(f"---\n{front}\n---\n## 무료배송 기준\n{body}\n", encoding="utf-8")


@pytest.fixture
def kb_dir(tmp_path: Path) -> Path:
    _write(
        tmp_path,
        "faq-old",
        doc_type="faq",
        effective_from="2025-06-01",
        extra="superseded_by: policy-new",
        body="30,000원 이상 주문하면 무료배송입니다.",
    )
    _write(tmp_path, "policy-new", body="50,000원 이상 주문하면 무료배송입니다.")
    _write(tmp_path, "other", body="결제 영수증은 마이페이지에서 출력합니다.")
    return tmp_path


def _kb(kb_dir: Path) -> KnowledgeBase:
    return KnowledgeBase(load_docs(kb_dir), tokenizer=KiwiTokenizer())


def test_superseded_document_is_left_out_of_search_by_default(kb_dir: Path) -> None:
    base = _kb(kb_dir)
    default = [h.chunk.doc_id for h in base.search("무료배송 기준", k=5)]
    assert "faq-old" not in default and "policy-new" in default
    assert "faq-old" not in [h.chunk.doc_id for h in base.search("무료배송 기준", k=5, today=TODAY)]


def test_include_superseded_shows_the_old_document(kb_dir: Path) -> None:
    base = _kb(kb_dir)
    shown = [h.chunk.doc_id for h in base.search("무료배송 기준", k=5, include_superseded=True)]
    assert "faq-old" in shown and "policy-new" in shown
    assert "faq-old" in base.docs and base.chunks_of("faq-old"), "문서와 청크는 그대로 읽을 수 있다"
    assert [c.chunk_id for c in base.chunks] == [f"{d}#1" for d in ("faq-old", "other", "policy-new")], (
        "색인 순서는 그대로(질문·임베딩 파일과 맞아야 한다)"
    )


def test_hidden_results_are_filled_up_to_k(kb_dir: Path) -> None:
    base = _kb(kb_dir)
    assert len(base.search("무료배송 기준 영수증", k=2)) == 2, "빠진 자리는 다음 후보가 채운다"
    assert len(base.search("무료배송 기준", k=100)) <= 2


def test_search_with_every_chunk_hidden_returns_nothing(tmp_path: Path) -> None:
    _write(tmp_path, "a", extra="superseded_by: b", body="옛 기준")
    _write(tmp_path, "b", extra="superseded_by: c", body="중간 기준")
    _write(tmp_path, "c", body="새 기준")
    base = _kb(tmp_path)
    assert [h.chunk.doc_id for h in base.search("기준", k=5)] == ["c"], "사슬의 앞 문서는 모두 빠진다"
    assert base.search("기준", k=5, include_superseded=True) != []


def test_successor_that_is_not_in_effect_does_not_hide_the_old_document(tmp_path: Path) -> None:
    """대신하는 문서가 아직 시행 전이거나 이미 끝났으면 낡은 문서가 여전히 현행이다(today 를 줄 때)."""
    _write(tmp_path, "old", extra="superseded_by: later", body="무료배송 기준 옛 문서")
    _write(tmp_path, "later", effective_from="2027-03-01", body="무료배송 기준 새 문서")
    base = _kb(tmp_path)
    assert "old" in [h.chunk.doc_id for h in base.search("무료배송 기준", k=5, today=date(2026, 12, 1))]
    assert "old" not in [h.chunk.doc_id for h in base.search("무료배송 기준", k=5, today=date(2027, 3, 1))]
    assert "old" not in [h.chunk.doc_id for h in base.search("무료배송 기준", k=5)], "today 를 주지 않으면 기간을 보지 않고 뺀다"

    (tmp_path / "later.md").write_text(
        "---\nid: later\ntitle: 문서 later\ncategory: 배송\ndoc_type: notice\neffective_from: 2026-01-01\neffective_to: 2026-06-30\n---\n## 절\n새 문서 무료배송 기준\n",
        encoding="utf-8",
    )
    ended = _kb(tmp_path)
    assert "old" in [h.chunk.doc_id for h in ended.search("무료배송 기준", k=5, today=date(2026, 11, 20))], "대신하는 문서의 기간이 끝났다"


def test_a_document_whose_validity_ended_stays_searchable_without_superseded_by(tmp_path: Path) -> None:
    """적용 기간이 끝난 것만으로는 검색에서 빠지지 않는다. 빼려면 superseded_by 를 적는다."""
    (tmp_path / "ended.md").write_text(
        "---\nid: ended\ntitle: 끝난 공지\ncategory: 배송\ndoc_type: notice\neffective_from: 2025-12-01\neffective_to: 2026-01-15\n---\n## 행사\n무료배송 기준 행사 안내\n",
        encoding="utf-8",
    )
    base = _kb(tmp_path)
    assert [h.chunk.doc_id for h in base.search("무료배송 기준 행사", k=3, today=TODAY)] == ["ended"]
    assert base.chunks[0].validity_label(TODAY) == "적용 종료 (2026-01-15까지)"


def test_dangling_superseded_by_fails_loudly(tmp_path: Path) -> None:
    _write(tmp_path, "a", extra="superseded_by: missing", body="본문")
    with pytest.raises(KnowledgeFormatError, match="missing"):
        load_docs(tmp_path)
    with pytest.raises(KnowledgeFormatError, match="missing"):
        KnowledgeBase([parse_doc(tmp_path / "a.md")], tokenizer=KiwiTokenizer())


def test_superseded_by_cycles_and_self_reference_fail(tmp_path: Path) -> None:
    _write(tmp_path, "a", extra="superseded_by: b", body="본문")
    _write(tmp_path, "b", extra="superseded_by: c", body="본문")
    _write(tmp_path, "c", extra="superseded_by: a", body="본문")
    with pytest.raises(KnowledgeFormatError, match="고리"):
        load_docs(tmp_path)
    for name in "abc":
        (tmp_path / f"{name}.md").unlink()
    _write(tmp_path, "self", extra="superseded_by: self", body="본문")
    with pytest.raises(KnowledgeFormatError, match="자기 자신"):
        load_docs(tmp_path)


@pytest.mark.parametrize("bad", ["superseded_by: [a, b]", "superseded_by: 3", 'superseded_by: ""'])
def test_superseded_by_must_be_one_document_id(tmp_path: Path, bad: str) -> None:
    _write(tmp_path, "a", extra=bad, body="본문")
    with pytest.raises(KnowledgeFormatError, match="superseded_by"):
        parse_doc(tmp_path / "a.md")


def test_validity_label_keeps_the_existing_format_and_names_the_successor(kb_dir: Path) -> None:
    base = _kb(kb_dir)
    old, new = base.chunks_of("faq-old")[0], base.chunks_of("policy-new")[0]
    assert new.validity_label(TODAY) == "현행 (2026-01-01부터)"
    assert old.validity_label(TODAY) == "현행 (2025-06-01부터) · policy-new 문서로 대체됨"
    assert old.validity_label(date(2025, 12, 31)) == "현행 (2025-06-01부터)", "대신하는 문서가 시행되기 전"
    assert split_chunks(parse_doc(kb_dir / "faq-old.md"))[0].is_superseded(TODAY), "대신하는 문서의 기간을 모르면 언제나 대체된 것으로 본다"


def test_other_lookups_skip_superseded_documents(tmp_path: Path) -> None:
    _write(tmp_path, "old", extra="superseded_by: new\nwith_tool: list_my_orders\nitem_category: fresh", body="옛")
    _write(tmp_path, "new", extra="with_tool: list_my_orders\nitem_category: fresh", body="새")
    base = _kb(tmp_path)
    assert [c.doc_id for c in base.chunks_with_tool("list_my_orders", TODAY)] == ["new"]
    assert [c.doc_id for c in base.chunks_for_item_category("fresh", TODAY)] == ["new"]


def test_only_the_listed_sections_are_replaced(tmp_path: Path) -> None:
    """superseded_sections: 문서의 낡은 절만 검색에서 빠지고, 아직 맞는 절은 그대로 검색된다."""
    front = "id: faq\ntitle: FAQ\ncategory: 배송\ndoc_type: faq\neffective_from: 2025-06-01\nsuperseded_by: new\nsuperseded_sections:\n  - 무료배송 기준"
    (tmp_path / "faq.md").write_text(
        f"---\n{front}\n---\n## 무료배송 기준\n30,000원 이상 무료배송입니다.\n\n## 묶음 주문 배송비\n한 번에 결제하면 배송비는 한 번입니다.\n",
        encoding="utf-8",
    )
    _write(tmp_path, "new", body="50,000원 이상 주문하면 무료배송입니다.")
    base = _kb(tmp_path)
    old, kept = base.chunks_of("faq")
    assert old.is_superseded(TODAY) and not kept.is_superseded(TODAY)
    assert kept.superseded_by is None and kept.validity_label(TODAY) == "현행 (2025-06-01부터)"
    assert [base.chunks[i].chunk_id for i in base.hidden_chunk_indexes(TODAY)] == ["faq#1"]
    assert "faq#1" not in [h.chunk.chunk_id for h in base.search("무료배송 기준", k=5, today=TODAY)]
    assert "faq#2" in [h.chunk.chunk_id for h in base.search("묶음 주문 배송비 한 번", k=5, today=TODAY)]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("superseded_sections:\n  - 무료배송 기준", "superseded_by 와 함께"),
        ("superseded_by: new\nsuperseded_sections: 무료배송 기준", "절 제목의 목록"),
        ("superseded_by: new\nsuperseded_sections:\n  - 없는 절", "가리키는 절이 없습니다"),
    ],
)
def test_superseded_sections_must_name_real_sections_next_to_superseded_by(tmp_path: Path, extra: str, message: str) -> None:
    _write(tmp_path, "a", extra=extra, body="본문")
    _write(tmp_path, "new", body="새 본문")
    with pytest.raises(KnowledgeFormatError, match=message):
        _kb(tmp_path)


def test_real_kb_hides_only_the_stale_free_shipping_answer(kb: KnowledgeBase) -> None:
    """kb/ 에서 대체 처리된 것은 FAQ 의 낡은 무료배송 기준(30,000원) 한 절뿐이다(2026-12-13, sokldjs554 의 결정)."""
    assert {d.doc_id: (d.superseded_by, d.superseded_sections) for d in kb.docs.values() if d.superseded_by} == {
        "faq-shipping-fee": ("shipping-policy", ("무료배송 기준이 어떻게 되나요?",))
    }
    assert [kb.chunks[i].chunk_id for i in kb.hidden_chunk_indexes(TODAY)] == ["faq-shipping-fee#1"]
    found = [h.chunk.chunk_id for h in kb.search("무료배송은 얼마 이상 사야 되나요?", k=5, today=TODAY)]
    assert "shipping-policy#2" in found and "faq-shipping-fee#1" not in found
    assert "faq-shipping-fee#1" in [
        h.chunk.chunk_id for h in kb.search("무료배송은 얼마 이상 사야 되나요?", k=5, today=TODAY, include_superseded=True)
    ]
    # 아직 맞는 절(한 번에 결제하면 배송비는 한 번)은 그대로 검색된다.
    assert "faq-shipping-fee#2" in [h.chunk.chunk_id for h in kb.search("여러 개 한꺼번에 결제하면 배송비를 따로 받나요", k=5, today=TODAY)]


# ---- scripts/check_kb_consistency.py ------------------------------------------------------------------------------


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_kb_consistency", ROOT / "scripts" / "check_kb_consistency.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_consistency_script_finds_conflicts_and_lower_authority_values(tmp_path: Path) -> None:
    script = _script()
    _write(tmp_path, "shipping-policy", body="50,000원 이상 주문하면 무료배송입니다. 기본 배송비는 3,000원입니다.")
    _write(
        tmp_path,
        "faq-shipping",
        doc_type="faq",
        effective_from="2025-06-01",
        body="30,000원 이상 주문하면 무료배송입니다. 기본 배송비는 3,000원입니다.",
    )
    _write(tmp_path, "faq-same", doc_type="faq", body="50,000원 이상 주문하면 무료배송입니다.")
    docs = load_docs(tmp_path)
    report = script.build_report(docs, TODAY)

    pairs = {(c.a[0].doc_id, c.b[0].doc_id) for c in report.conflicts}
    assert ("faq-shipping", "shipping-policy") in pairs
    assert not any("faq-same" in pair and "shipping-policy" in pair for pair in pairs), "값이 같은 문서는 충돌이 아니다"
    conflict = next(c for c in report.conflicts if (c.a[0].doc_id, c.b[0].doc_id) == ("faq-shipping", "shipping-policy"))
    assert all(o.surface != "3,000원" for o in (*conflict.a, *conflict.b)), "공통 값(3,000원)은 충돌이 아니다"
    assert [o.surface for o in conflict.a] == ["30,000원"] and [o.surface for o in conflict.b] == ["50,000원"]
    assert [(i.occurrence.doc_id, i.occurrence.surface) for i in report.lower_authority] == [("faq-shipping", "30,000원")]
    text = script.format_report(report)
    assert "faq-shipping" in text and "30,000원" in text and "50,000원" in text


def test_consistency_script_leaves_out_replaced_sections(kb_dir: Path) -> None:
    """대체 처리된 절의 값(30,000원)은 검색에서 빠지므로 어긋남으로 세지 않는다."""
    script = _script()
    report = script.build_report(load_docs(kb_dir), TODAY)
    assert report.conflicts == [] and report.lower_authority == []
    before = script.build_report(load_docs(kb_dir), date(2025, 12, 31))
    assert [(c.a[0].doc_id, c.b[0].doc_id) for c in before.conflicts] == [("faq-old", "policy-new")], (
        "대신하는 문서가 시행되기 전에는 그대로 센다"
    )


def test_consistency_script_lists_ended_documents_without_superseded_by(tmp_path: Path) -> None:
    script = _script()
    (tmp_path / "ended.md").write_text(
        "---\nid: ended\ntitle: 끝난 공지\ncategory: 배송\ndoc_type: notice\neffective_from: 2025-12-01\neffective_to: 2026-01-15\n---\n## 행사\n안내\n",
        encoding="utf-8",
    )
    (tmp_path / "marked.md").write_text(
        "---\nid: marked\ntitle: 표시한 공지\ncategory: 배송\ndoc_type: notice\neffective_from: 2025-12-01\neffective_to: 2026-01-15\nsuperseded_by: current\n---\n## 행사\n안내\n",
        encoding="utf-8",
    )
    _write(tmp_path, "current", body="안내")
    report = script.build_report(load_docs(tmp_path), TODAY)
    assert [(e.doc_id, e.candidates) for e in report.ended] == [("ended", ("current",))]
    assert report.dangling_successor == [], "대신하는 문서가 시행 중이다"
    assert script.build_report(load_docs(tmp_path), date(2025, 12, 15)).ended == []


def test_consistency_script_exit_codes(kb_dir: Path, tmp_path: Path) -> None:
    run = [sys.executable, str(ROOT / "scripts" / "check_kb_consistency.py")]
    ok = subprocess.run([*run, "--kb", str(kb_dir), "--today", "2026-11-20"], capture_output=True, text=True)
    assert ok.returncode == 0 and "지식 문서 일관성 점검" in ok.stdout
    real = subprocess.run([*run, "--today", "2026-11-20"], capture_output=True, text=True)
    assert real.returncode == 0, "어긋남을 찾아도 종료 코드는 0이다"
    bad = tmp_path / "bad"
    bad.mkdir()
    _write(bad, "a", extra="superseded_by: missing", body="본문")
    broken = subprocess.run([*run, "--kb", str(bad)], capture_output=True, text=True)
    assert broken.returncode == 1 and "missing" in broken.stderr
