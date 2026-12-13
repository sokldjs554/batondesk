"""지식 문서(markdown + front matter) 로더와 청크 분할.

문서는 `## ` 제목 단위로 나눈다. 정책 문서는 한 절이 한 가지 규칙을 다루도록 써 두었기
때문에 고정 길이 분할보다 절 단위가 근거 표시(어느 절을 인용했는가)에 맞다.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from batondesk.kb.models import Chunk, KnowledgeDoc

_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.S)
_HEADING = re.compile(r"^## +(.+)$", re.M)


class KnowledgeFormatError(ValueError):
    pass


def _as_date(value: Any, field_name: str, path: Path) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise KnowledgeFormatError(f"{path}: {field_name} 은 날짜여야 합니다: {value!r}")


def parse_doc(path: Path) -> KnowledgeDoc:
    raw = path.read_text(encoding="utf-8")
    match = _FRONT_MATTER.match(raw)
    if not match:
        raise KnowledgeFormatError(f"{path}: front matter(--- ... ---)가 없습니다")
    meta = yaml.safe_load(match.group(1)) or {}
    for key in ("id", "title", "category", "doc_type", "effective_from"):
        if key not in meta:
            raise KnowledgeFormatError(f"{path}: front matter에 {key} 가 없습니다")
    if meta["doc_type"] not in ("policy", "notice", "faq", "guide"):
        raise KnowledgeFormatError(f"{path}: 알 수 없는 doc_type {meta['doc_type']!r}")
    effective_to = meta.get("effective_to")
    amends = meta.get("amends") or []
    if not isinstance(amends, list) or not all(isinstance(a, str) and "#" in a for a in amends):
        raise KnowledgeFormatError(f'{path}: amends 는 "문서 id#절 제목" 의 목록이어야 합니다: {amends!r}')
    groups = meta.get("read_together") or []
    if not isinstance(groups, list) or not all(
        isinstance(g, list) and len(g) >= 2 and all(isinstance(h, str) and h.strip() for h in g) for g in groups
    ):
        raise KnowledgeFormatError(f"{path}: read_together 는 절 제목 둘 이상으로 된 묶음의 목록이어야 합니다: {groups!r}")
    superseded_by = meta.get("superseded_by")
    if superseded_by is not None and not (isinstance(superseded_by, str) and superseded_by.strip()):
        raise KnowledgeFormatError(f"{path}: superseded_by 는 문서 id 한 개여야 합니다: {superseded_by!r}")
    sections = meta.get("superseded_sections") or []
    if not isinstance(sections, list) or not all(isinstance(h, str) and h.strip() for h in sections):
        raise KnowledgeFormatError(f"{path}: superseded_sections 는 절 제목의 목록이어야 합니다: {sections!r}")
    if sections and superseded_by is None:
        raise KnowledgeFormatError(f"{path}: superseded_sections 는 superseded_by 와 함께 적어야 합니다")
    return KnowledgeDoc(
        doc_id=str(meta["id"]),
        title=str(meta["title"]),
        category=str(meta["category"]),
        doc_type=meta["doc_type"],
        effective_from=_as_date(meta["effective_from"], "effective_from", path),
        effective_to=_as_date(effective_to, "effective_to", path) if effective_to else None,
        body=match.group(2).strip(),
        path=str(path),
        item_category=str(meta["item_category"]) if meta.get("item_category") else None,
        with_tool=str(meta["with_tool"]) if meta.get("with_tool") else None,
        amends=tuple(amends),
        read_together=tuple(tuple(h.strip() for h in g) for g in groups),
        superseded_by=superseded_by.strip() if superseded_by is not None else None,
        superseded_sections=tuple(h.strip() for h in sections),
    )


def validate_supersession(docs: list[KnowledgeDoc]) -> None:
    """superseded_by 가 없는 문서·자기 자신·고리를 가리키면 실패한다. 조용히 무시하면 낡은 문서가 계속 검색된다."""
    by_id = {d.doc_id: d for d in docs}
    for doc in docs:
        target = doc.superseded_by
        if target is None:
            continue
        if target == doc.doc_id:
            raise KnowledgeFormatError(f"{doc.path}: superseded_by 가 자기 자신입니다: {target!r}")
        if target not in by_id:
            raise KnowledgeFormatError(f"{doc.path}: superseded_by 가 가리키는 문서가 없습니다: {target!r}")
    for doc in docs:
        chain = [doc.doc_id]
        nxt = doc.superseded_by
        while nxt is not None:
            if nxt in chain:
                raise KnowledgeFormatError(f"superseded_by 가 고리를 이룹니다: {' -> '.join([*chain, nxt])}")
            chain.append(nxt)
            nxt = by_id[nxt].superseded_by


def split_chunks(doc: KnowledgeDoc, successor: KnowledgeDoc | None = None) -> list[Chunk]:
    """`## ` 제목마다 한 청크. 제목 앞의 머리말이 있으면 첫 청크로 둔다.

    doc 이 superseded_by 를 가지면 청크에 대신하는 문서(successor)의 시행 기간을 싣는다. successor 를 주지 않으면 기간 없이 언제나 대체된 것으로 본다.
    superseded_sections 가 있으면 그 절만 대체된 것으로 표시하고 나머지 절은 그대로 둔다. 적힌 절이 문서에 없으면 실패한다.
    """
    parts: list[tuple[str, str]] = []
    matches = list(_HEADING.finditer(doc.body))
    preamble = doc.body[: matches[0].start()].strip() if matches else doc.body.strip()
    if preamble:
        parts.append(("개요", preamble))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(doc.body)
        text = doc.body[m.end() : end].strip()
        if text:
            parts.append((m.group(1).strip(), text))
    unknown = [h for h in doc.superseded_sections if h not in {heading for heading, _ in parts}]
    if unknown:
        raise KnowledgeFormatError(f"{doc.path}: superseded_sections 가 가리키는 절이 없습니다: {unknown!r}")

    def replaced(heading: str) -> bool:
        return doc.superseded_by is not None and (not doc.superseded_sections or heading in doc.superseded_sections)

    return [
        Chunk(
            chunk_id=f"{doc.doc_id}#{n}",
            doc_id=doc.doc_id,
            title=doc.title,
            heading=heading,
            text=text,
            category=doc.category,
            doc_type=doc.doc_type,
            effective_from=doc.effective_from,
            effective_to=doc.effective_to,
            superseded_by=doc.superseded_by if replaced(heading) else None,
            successor_from=successor.effective_from if successor is not None and replaced(heading) else None,
            successor_to=successor.effective_to if successor is not None and replaced(heading) else None,
        )
        for n, (heading, text) in enumerate(parts, start=1)
    ]


def load_docs(kb_dir: Path) -> list[KnowledgeDoc]:
    docs = [parse_doc(p) for p in sorted(kb_dir.glob("*.md"))]
    ids = [d.doc_id for d in docs]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise KnowledgeFormatError(f"중복된 문서 id: {sorted(dupes)}")
    validate_supersession(docs)
    return docs
