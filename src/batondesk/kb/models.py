"""지식 문서와 청크 모델."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Literal

DocType = Literal["policy", "notice", "faq", "guide"]

# 문서끼리 내용이 다를 때 어느 쪽을 따를지의 기본 순서. 숫자가 작을수록 우선한다.
# 공지(notice)는 "정해진 기간·대상에 한해" 정책을 덮어쓰므로 정책보다 뒤에 두고,
# 적용 범위 판단은 에이전트 프롬프트와 문서 본문(적용 기간)에 맡긴다.
DOC_TYPE_RANK: dict[str, int] = {"policy": 0, "notice": 1, "guide": 2, "faq": 3}


@dataclass(frozen=True)
class KnowledgeDoc:
    doc_id: str
    title: str
    category: str
    doc_type: DocType
    effective_from: date
    effective_to: date | None
    body: str
    path: str
    # 주문 시스템의 품목 분류(예: fresh)에만 적용되는 문서면 그 분류. 그 품목의 주문을 조회했을 때 함께 근거로 준다.
    item_category: str | None = None
    # 이 도구(예: list_my_orders)의 결과와 함께 읽어야 하는 문서면 그 도구 이름. 도구가 성공하면 함께 근거로 준다.
    with_tool: str | None = None
    # 이 문서가 기간을 정해 고치는 다른 문서의 절("문서 id#절 제목"). 공지가 정책의 한 절을 바꿀 때 적는다.
    # 그 절이 검색되고 이 문서가 오늘 시행 중이면 함께 근거로 준다.
    amends: tuple[str, ...] = ()
    # 이 문서 안에서 함께 읽어야 하는 절들의 묶음(절 제목). 한 절만 읽으면 답이 반쪽이 되는 경우에 적는다
    # (배송 기간 "출고 후 1~3영업일"은 언제 출고되는지를 적은 "출고 시점"과 함께 읽어야 한다).
    # 묶음의 한 절이 검색되면 나머지 절도 함께 근거로 준다.
    read_together: tuple[tuple[str, ...], ...] = ()
    # 이 문서를 대신하는 문서의 id. 대신하는 문서가 시행 중이면 이 문서는 기본 검색에서 빠진다(문서는 그대로 읽을 수 있다).
    # 존재하는 문서만 가리킬 수 있고 서로를 가리키는 고리는 만들 수 없다(loader.validate_supersession).
    superseded_by: str | None = None
    # 문서의 일부 절만 대체된 경우 그 절 제목들. 비어 있으면 문서 전체가 대체된 것이다. superseded_by 와 함께만 쓴다.
    superseded_sections: tuple[str, ...] = ()

    def is_effective(self, today: date) -> bool:
        if today < self.effective_from:
            return False
        return self.effective_to is None or today <= self.effective_to


@dataclass(frozen=True)
class Chunk:
    chunk_id: str  # "{doc_id}#{n}"
    doc_id: str
    title: str
    heading: str
    text: str
    category: str
    doc_type: DocType
    effective_from: date
    effective_to: date | None
    # 이 청크의 문서를 대신하는 문서와 그 문서의 시행 기간(None 은 시작·끝이 없다는 뜻). 대체된 문서가 아니면 모두 None.
    superseded_by: str | None = None
    successor_from: date | None = None
    successor_to: date | None = None

    def is_superseded(self, today: date) -> bool:
        """대신하는 문서가 오늘 시행 중이면 True. 대신하는 문서가 아직 시작 전이거나 끝났으면 이 문서가 여전히 현행이다."""
        if self.superseded_by is None:
            return False
        if self.successor_from is not None and today < self.successor_from:
            return False
        return self.successor_to is None or today <= self.successor_to

    def validity_label(self, today: date) -> str:
        label = self._date_label(today)
        if self.is_superseded(today):
            label += f" · {self.superseded_by} 문서로 대체됨"
        return label

    def _date_label(self, today: date) -> str:
        if today < self.effective_from:
            return f"시행 전 ({self.effective_from.isoformat()}부터)"
        if self.effective_to is not None and today > self.effective_to:
            return f"적용 종료 ({self.effective_to.isoformat()}까지)"
        if self.effective_to is not None:
            return f"기간 한정 ({self.effective_from.isoformat()} ~ {self.effective_to.isoformat()})"
        return f"현행 ({self.effective_from.isoformat()}부터)"


@dataclass
class SearchHit:
    chunk: Chunk
    score: float
    bm25_rank: int | None = None
    ngram_rank: int | None = None
    bm25_score: float | None = None
    dense_rank: int | None = None
    extra: dict[str, object] = field(default_factory=dict)
