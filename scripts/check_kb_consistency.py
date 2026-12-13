"""지식 문서끼리 금액·기간이 어긋나는 곳과, 끝났는데 대체 표시가 없는 문서를 찾아 보고한다(읽기 전용).

kb/ 를 고치지 않는다. 문서를 읽어 보고서만 출력하며, 문서가 읽히지 않을 때(front matter 오류,
superseded_by 가 없는 문서를 가리킴 등)만 종료 코드 1이다. 어긋남을 찾아도 종료 코드는 0이다.
어느 문서를 고치거나 대체 표시할지는 문서 담당자가 정한다. 이 보고서는 후보를 줄 뿐이다.

    python scripts/check_kb_consistency.py            # 보고서
    python scripts/check_kb_consistency.py --today 2026-11-20   # 기준일을 정해서(기본: 오늘)
    python scripts/check_kb_consistency.py --kb path/to/kb

찾는 것 세 가지
1. 충돌: 같은 주제(아래)에서 서로 다른 문서가 같은 종류의 값(금액, 또는 같은 단위의 기간)을 다르게 적었다.
   예) 가구 회수비 30,000원(furniture-delivery) / 20,000원(return-policy).
2. 낮은 권위 문서만 말하는 값: 공지·안내·자주 묻는 질문(DOC_TYPE_RANK 가 정책보다 큰 문서)이 적은 금액·기간을,
   같은 category 이고 같은 주제로 본 정책(policy) 절이 하나도 적지 않았다. 정책이 정본이라는 전제에서 "정책에 반영됐는가"를
   묻는 후보다. 기간이 정해진 공지(effective_to 가 있는 문서)는 일부러 정책을 덮어쓰므로 이 목록에서 뺀다.
3. 만료됐는데 대체 표시가 없는 문서: effective_to 가 기준일보다 앞서고 superseded_by 도 없는 문서. 같은 category 의 현행 문서를 대체 후보로 적는다.

주제를 묶는 방식(front matter 에 tags 가 없어 있는 메타데이터로 어림한다)
- 충돌(1): 값이 든 절과 그 절의 제목(## 제목)에서 조사를 뗀 낱말을 모아 주제 낱말로 쓴다("받은", "이내" 같은 흔한 말은 뺀다).
  같은 값 종류(금액, 또는 같은 단위의 기간)의 값이 서로 다른 문서에 있고, 겹치는 낱말 가운데 드문 낱말(값이 든 절에서
  RARE_WORD_MAX_DOCS 개 이하의 문서에만 나오는 낱말)이 둘 이상이면 같은 주제로 본다.
  category 가 달라도 묶는다(가구 회수비는 배송 문서와 반품 문서에 걸쳐 있다). 낱말 하나만 겹치면 묶지 않는다("배송비 3,000원"과
  "왕복 배송비 6,000원"은 다른 대상이다). 그래서 낱말이 하나만 겹치는 진짜 충돌은 놓친다.
- 낮은 권위(2): front matter 의 category 가 같은 정책 문서 가운데, 값이 든 절의 낱말(절 제목 포함)이 둘 이상 겹치는 절을 같은 주제로 본다.
- 값 추출은 batondesk.checks.facts.extract_facts 가 한다. 금액(amt:)과 기간(dur:)만 본다. 절(쉼표·문장 단위)마다 따로 뽑는다.
어림이라 오탐과 미탐이 있다. 값의 앞 낱말이 같아도 다른 대상일 수 있으니 인용한 절을 보고 판단한다.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from batondesk.checks.facts import extract_facts  # noqa: E402
from batondesk.kb.loader import KnowledgeFormatError, load_docs  # noqa: E402
from batondesk.kb.models import DOC_TYPE_RANK, KnowledgeDoc  # noqa: E402

_CLAUSE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n|[,;]\s*(?!\d{3})")
_WORD = re.compile(r"[가-힣]{2,}")
# 값 앞 낱말에서 떼어 낼 조사. 긴 것부터 맞춘다.
_PARTICLES = (
    "류는",
    "류를",
    "류",
    "으로는",
    "에서는",
    "으로",
    "에서",
    "에는",
    "이나",
    "까지",
    "부터",
    "보다",
    "은",
    "는",
    "이",
    "가",
    "을",
    "를",
    "의",
    "에",
    "도",
    "만",
    "로",
)
_TOPIC_STOPWORDS = frozenset(
    {
        "받은",
        "날부터",
        "이내",
        "이상",
        "미만",
        "이후",
        "경우",
        "때는",
        "있습니다",
        "없습니다",
        "합니다",
        "됩니다",
        "습니다",
        "별도",
        "모두",
        "그리고",
        "또는",
        "다만",
        "안내",
    }
)
MIN_SHARED_TOPIC_WORDS = 2
# 값이 든 절의 낱말 가운데 이만큼 이하의 문서에서만 나오는 낱말을 "드문 낱말"로 본다. 영업일·배송비처럼 여러 문서에 흔한 말로는 주제를 가르지 못한다.
RARE_WORD_MAX_DOCS = 4
_VERBAL = re.compile(r"(?:니다|할|한|된|하는|되는|돼요|해요|원을|원이)$")
_KINDS = ("amt", "dur")


@dataclass(frozen=True)
class FactOccurrence:
    doc_id: str
    heading: str
    clause: str
    facts: tuple[str, ...]  # 같은 표현에서 나온 사실 키. "1~3영업일" 은 ("dur:1bd", "dur:3bd")
    surface: str
    topic: frozenset[str]  # 값이 든 절과 절 제목의 낱말(조사를 뗀 것)
    family: str  # "amt" 또는 "dur:<단위>"


@dataclass(frozen=True)
class Conflict:
    shared: tuple[str, ...]  # 두 절이 겹치는 주제 낱말
    family: str
    a: tuple[FactOccurrence, ...]  # 앞 문서의 절에서, 상대 절에 없는 값을 적은 곳
    b: tuple[FactOccurrence, ...]


@dataclass(frozen=True)
class LowerAuthorityOnly:
    occurrence: FactOccurrence
    doc_type: str
    category: str
    related_policy: tuple[str, ...]  # 같은 주제로 본 정책 절("문서 id › 절 제목"). 비어 있으면 같은 주제의 정책 절이 없다


@dataclass(frozen=True)
class EndedUnreferenced:
    doc_id: str
    effective_to: date
    candidates: tuple[str, ...]


@dataclass(frozen=True)
class Report:
    today: date
    documents: int
    occurrences: int
    conflicts: list[Conflict]
    lower_authority: list[LowerAuthorityOnly]
    ended: list[EndedUnreferenced]
    dangling_successor: list[tuple[str, str]]  # (문서 id, 대체 문서 id): 대체 문서가 기준일에 시행 중이 아니다


def _strip_particle(word: str) -> str:
    for particle in _PARTICLES:
        if word.endswith(particle) and len(word) - len(particle) >= 2:
            return word[: -len(particle)]
    return word


def _topic_words(*texts: str) -> frozenset[str]:
    words = {_strip_particle(w) for text in texts for w in _WORD.findall(text)}
    return frozenset(w for w in words if len(w) >= 2 and w not in _TOPIC_STOPWORDS and not _VERBAL.search(w))


def _family(fact: str) -> str | None:
    kind, _, value = fact.partition(":")
    if kind == "amt":
        return "amt"
    if kind == "dur":
        unit = re.sub(r"^\d+", "", value)
        return f"dur:{unit}"
    return None


def clauses_of(text: str) -> list[str]:
    return [c.strip() for c in _CLAUSE_SPLIT.split(text) if c and c.strip()]


def collect_occurrences(docs: list[KnowledgeDoc], today: date | None = None) -> list[FactOccurrence]:
    """문서마다 절(청크 제목 아래의 문장·쉼표 단위)에서 금액·기간을 뽑는다. 같은 표현의 사실은 한 건으로 묶는다.

    today 를 주면 그날 대체된 절(superseded_by, superseded_sections)은 뺀다. 검색에서 빠진 절의 값은 어긋남으로 세지 않는다.
    """
    from batondesk.kb.loader import split_chunks

    by_id = {d.doc_id: d for d in docs}
    found: list[FactOccurrence] = []
    for doc in docs:
        for chunk in split_chunks(doc, by_id.get(doc.superseded_by or "")):
            if today is not None and chunk.is_superseded(today):
                continue
            for clause in clauses_of(chunk.text):
                by_surface: dict[str, list[str]] = defaultdict(list)
                for fact, surface in extract_facts(clause).items():
                    if fact.partition(":")[0] in _KINDS:
                        by_surface[surface].append(fact)
                for surface, facts in by_surface.items():
                    family = _family(facts[0])
                    if family is None:
                        continue
                    found.append(
                        FactOccurrence(
                            doc_id=doc.doc_id,
                            heading=chunk.heading,
                            clause=clause,
                            facts=tuple(facts),
                            surface=surface,
                            topic=_topic_words(clause, chunk.heading),
                            family=family,
                        )
                    )
    return found


def find_conflicts(occurrences: list[FactOccurrence]) -> list[Conflict]:
    """다른 문서의 두 절이 같은 주제에서 같은 종류의 값을 적었는데, 양쪽에 상대에게 없는 값이 하나씩 이상 있는 경우.

    한쪽 값이 다른 쪽의 부분집합이면(공통 값 + 추가 값) 충돌로 보지 않는다. 절 쌍마다 한 번만, 문서 id 순으로 적는다.
    """
    docs_of_word: dict[str, set[str]] = defaultdict(set)
    for occ in occurrences:
        for word in occ.topic:
            docs_of_word[word].add(occ.doc_id)
    rare = {w for w, ids in docs_of_word.items() if len(ids) <= RARE_WORD_MAX_DOCS}
    sections: dict[tuple[str, str, str], list[FactOccurrence]] = defaultdict(list)
    for occ in occurrences:
        sections[(occ.doc_id, occ.heading, occ.family)].append(occ)
    keys = sorted(sections)
    out: list[Conflict] = []
    for i, ka in enumerate(keys):
        for kb_ in keys[i + 1 :]:
            if ka[0] == kb_[0] or ka[2] != kb_[2]:
                continue
            shared: set[str] = set(_topic_words(ka[1]) & _topic_words(kb_[1]))
            if len(shared) < MIN_SHARED_TOPIC_WORDS:
                shared = {w for x in sections[ka] for y in sections[kb_] for w in (x.topic & y.topic) & rare}
            if len(shared) < MIN_SHARED_TOPIC_WORDS:
                continue
            facts_a = {f for o in sections[ka] for f in o.facts}
            facts_b = {f for o in sections[kb_] for f in o.facts}
            only_a = tuple(o for o in sections[ka] if not set(o.facts) <= facts_b)
            only_b = tuple(o for o in sections[kb_] if not set(o.facts) <= facts_a)
            if only_a and only_b:
                out.append(Conflict(tuple(sorted(shared)), ka[2], only_a, only_b))
    return out


def find_lower_authority_only(docs: list[KnowledgeDoc], occurrences: list[FactOccurrence]) -> list[LowerAuthorityOnly]:
    """정책보다 권위가 낮은 문서(기간 한정 공지 제외)가 적은 값을, 같은 category·같은 주제의 정책 절이 하나도 적지 않은 경우.

    같은 주제 = 값이 든 절의 낱말(절 제목 포함)이 둘 이상 겹침. 값 종류가 다르거나 주제가 다른 정책 절은 보지 않는다
    (다른 대상이 우연히 같은 금액인 경우를 근거로 치지 않기 위해서다). 같은 주제의 정책 절이 없으면 related_policy 가 비어 있다.
    """
    by_id = {d.doc_id: d for d in docs}
    out: list[LowerAuthorityOnly] = []
    for occ in occurrences:
        doc = by_id[occ.doc_id]
        if DOC_TYPE_RANK[doc.doc_type] <= DOC_TYPE_RANK["policy"] or doc.effective_to is not None:
            continue
        related = [
            p
            for p in occurrences
            if by_id[p.doc_id].doc_type == "policy"
            and by_id[p.doc_id].category == doc.category
            and p.family == occ.family
            and len(p.topic & occ.topic) >= MIN_SHARED_TOPIC_WORDS
        ]
        if any(set(occ.facts) & set(p.facts) for p in related):
            continue
        out.append(LowerAuthorityOnly(occ, doc.doc_type, doc.category, tuple(sorted({f"{p.doc_id} › {p.heading}" for p in related}))))
    return out


def find_ended_unreferenced(docs: list[KnowledgeDoc], today: date) -> list[EndedUnreferenced]:
    """effective_to 가 지났는데 superseded_by 가 없는 문서. 같은 category 에서 오늘 시행 중인 문서를 후보로 붙인다."""
    out: list[EndedUnreferenced] = []
    for doc in docs:
        if doc.effective_to is None or doc.effective_to >= today or doc.superseded_by is not None:
            continue
        candidates = tuple(
            sorted(d.doc_id for d in docs if d.doc_id != doc.doc_id and d.category == doc.category and d.is_effective(today))
        )
        out.append(EndedUnreferenced(doc.doc_id, doc.effective_to, candidates))
    return sorted(out, key=lambda e: e.doc_id)


def find_inactive_successors(docs: list[KnowledgeDoc], today: date) -> list[tuple[str, str]]:
    by_id = {d.doc_id: d for d in docs}
    return sorted(
        (d.doc_id, d.superseded_by) for d in docs if d.superseded_by is not None and not by_id[d.superseded_by].is_effective(today)
    )


def build_report(docs: list[KnowledgeDoc], today: date) -> Report:
    occurrences = collect_occurrences(docs, today)
    return Report(
        today=today,
        documents=len(docs),
        occurrences=len(occurrences),
        conflicts=find_conflicts(occurrences),
        lower_authority=find_lower_authority_only(docs, occurrences),
        ended=find_ended_unreferenced(docs, today),
        dangling_successor=find_inactive_successors(docs, today),
    )


def _q(occ: FactOccurrence) -> str:
    return f'{occ.doc_id} › {occ.heading}: "{occ.surface}"  ← {occ.clause}'


def format_report(report: Report) -> str:
    lines = [f"지식 문서 일관성 점검 (기준일 {report.today.isoformat()}, 문서 {report.documents}건, 금액·기간 {report.occurrences}건)", ""]
    lines.append(f"1. 같은 주제인데 값이 다른 문서 쌍: {len(report.conflicts)}건")
    for c in report.conflicts:
        lines.append(f"  - 겹친 낱말 {', '.join(c.shared)} ({c.family})")
        lines.extend(f"      {_q(o)}" for o in c.a)
        lines.append("      ↔")
        lines.extend(f"      {_q(o)}" for o in c.b)
    lines.append("")
    lines.append(f"2. 정책 절에 없는 값을 적은 낮은 권위 문서: {len(report.lower_authority)}건")
    for item in report.lower_authority:
        same = f"같은 주제의 정책: {', '.join(item.related_policy)}" if item.related_policy else "같은 주제의 정책 절 없음"
        lines.append(f"  - [{item.doc_type}/{item.category}] {_q(item.occurrence)}  ({same})")
    lines.append("")
    lines.append(f"3. 적용 기간이 끝났는데 superseded_by 가 없는 문서: {len(report.ended)}건")
    for e in report.ended:
        lines.append(
            f"  - {e.doc_id} (effective_to {e.effective_to.isoformat()}), 같은 category 의 현행 문서: {', '.join(e.candidates) or '없음'}"
        )
    if report.dangling_successor:
        lines.append("")
        lines.append(f"참고: 대체 문서가 기준일에 시행 중이 아니라 아직 검색에 남는 문서: {len(report.dangling_successor)}건")
        for doc_id, target in report.dangling_successor:
            lines.append(f"  - {doc_id} → {target}")
    lines.append("")
    lines.append("(어림 점검입니다. 인용한 절을 읽고 판단하세요. 이 스크립트는 kb/ 를 고치지 않습니다.)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else None)
    parser.add_argument("--kb", type=Path, default=ROOT / "kb", help="지식 문서 폴더")
    parser.add_argument("--today", type=date.fromisoformat, default=None, help="기준일(YYYY-MM-DD). 기본은 오늘")
    args = parser.parse_args(argv)
    try:
        docs = load_docs(args.kb)
    except (KnowledgeFormatError, OSError, ValueError) as exc:
        print(f"지식 문서를 읽지 못했습니다: {exc}", file=sys.stderr)
        return 1
    print(format_report(build_report(docs, args.today or date.today())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
