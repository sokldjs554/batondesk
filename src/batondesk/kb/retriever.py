"""지식 검색기: 형태소 BM25 + 문자 n-gram, RRF 융합. 임베딩 랭커는 선택(hybrid_dense).

뼈대 출처: sokldjs554/kodoc-ai @ d7d332c `src/kodoc/rag/retriever.py` (같은 작성자의 저장소).
바꾼 점:
- dense(임베딩) 랭커를 문자 n-gram TF-IDF 랭커로 교체했다(이유는 charngram.py). 임베딩은 세 번째 랭커로 켤 수 있다(embeddings.py).
- 색인은 시작할 때 한 번 만들고 바꾸지 않으므로 증분 추가·영속화·락을 뺐다.
- 청크에 문서 종류와 적용 기간을 실어, 답변이 "현행 정책"과 "끝난 공지"를 구분할 수 있게 했다.
- 청크마다 모델이 만든 예상 고객 질문을 색인 텍스트에 붙인다(doc2query, kb/questions.yaml).

RRF: Cormack, Clarke & Buettcher (SIGIR 2009). 점수 스케일이 다른 두 랭커를 순위만으로 합친다.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Literal

import yaml

from batondesk.kb.bm25 import BM25
from batondesk.kb.charngram import CharNgramIndex
from batondesk.kb.embeddings import DenseIndex, QueryVectors
from batondesk.kb.loader import KnowledgeFormatError, load_docs, split_chunks, validate_supersession
from batondesk.kb.models import Chunk, KnowledgeDoc, SearchHit
from batondesk.kb.tokenizer import Tokenizer, get_tokenizer

# hybrid: BM25 + 문자 n-gram(기본). dense: 임베딩만. hybrid_dense: 셋을 융합.
SearchMode = Literal["hybrid", "bm25", "ngram", "dense", "hybrid_dense"]

# 각 랭커에서 최종 k의 몇 배수까지 후보를 볼지.
CANDIDATE_MULTIPLIER = 4


def rrf_fuse(rankings: list[list[int]], k: int = 60) -> dict[int, float]:
    """Reciprocal Rank Fusion. score(d) = Σ 1 / (k + rank_i(d)), rank는 1부터."""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    return scores


def _index_text(chunk: Chunk, questions: list[str] | None = None) -> str:
    # 제목과 절 제목은 질의와 겹칠 가능성이 높아 한 번 더 넣어 가중한다.
    # 예상 고객 질문(kb/questions.yaml)은 색인에만 붙인다. 근거로 보여 주는 본문은 그대로다.
    extra = " ".join(questions or [])
    return f"{chunk.title} {chunk.heading} {chunk.title} {chunk.heading} {chunk.text} {extra}".rstrip()


class KnowledgeBase:
    def __init__(
        self,
        docs: list[KnowledgeDoc],
        tokenizer: Tokenizer | None = None,
        rrf_k: int = 60,
        synonyms: list[tuple[tuple[str, ...], str]] | None = None,
        questions: dict[str, list[str]] | None = None,
    ) -> None:
        validate_supersession(docs)
        self.docs = {d.doc_id: d for d in docs}
        # 대체된 문서의 청크도 색인에는 남긴다(청크 순서가 질문·임베딩 파일과 맞아야 한다). 기본 검색에서만 걸러 낸다.
        self.chunks: list[Chunk] = [c for d in docs for c in split_chunks(d, self.docs.get(d.superseded_by or ""))]
        self.tokenizer = tokenizer or get_tokenizer()
        self.rrf_k = rrf_k
        self.questions = questions or {}
        texts = [_index_text(c, self.questions.get(c.chunk_id)) for c in self.chunks]
        self._bm25 = BM25([self.tokenizer.tokenize(t) for t in texts])
        self._ngram = CharNgramIndex(texts)
        self._by_id = {c.chunk_id: c for c in self.chunks}
        self._amended_by = self._index_amendments(docs)
        self._companions = self._index_companions(docs)
        self.synonyms = synonyms or []
        # 임베딩 랭커(선택). attach_dense() 로 붙인다. default_mode 는 에이전트의 검색이 쓰는 구성이다.
        self.dense: DenseIndex | None = None
        self.query_vectors: QueryVectors | None = None
        self.default_mode: SearchMode = "hybrid"

    def attach_dense(self, index: DenseIndex, query_vectors: QueryVectors) -> None:
        if len(index.vectors) != len(self.chunks):
            raise ValueError(f"청크 {len(self.chunks)}개에 벡터 {len(index.vectors)}개가 왔습니다")
        self.dense = index
        self.query_vectors = query_vectors

    async def warm(self, queries: list[str]) -> None:
        """임베딩 랭커가 쓸 질의 벡터를 미리 받아 둔다. 검색(search)은 동기 함수라 네트워크를 기다리지 않는다."""
        warm = getattr(self.query_vectors, "warm", None)
        if warm is not None:
            await warm(queries)

    @classmethod
    def from_dir(cls, kb_dir: Path, tokenizer: Tokenizer | None = None, *, with_questions: bool = True) -> KnowledgeBase:
        return cls(
            load_docs(kb_dir),
            tokenizer=tokenizer,
            synonyms=load_synonyms(kb_dir / "synonyms.yaml"),
            questions=load_questions(kb_dir / "questions.yaml") if with_questions else None,
        )

    def expand(self, query: str) -> str:
        """고객 표현을 문서 표현으로 이어 주는 단어를 질의 뒤에 붙인다."""
        added = [add for triggers, add in self.synonyms if any(t in query for t in triggers)]
        return f"{query} {' '.join(added)}" if added else query

    def get_chunk(self, chunk_id: str) -> Chunk | None:
        return self._by_id.get(chunk_id)

    def chunks_of(self, doc_id: str) -> list[Chunk]:
        return [c for c in self.chunks if c.doc_id == doc_id]

    def chunks_for_item_category(self, item_category: str, today: date | None = None) -> list[Chunk]:
        """주문 품목 분류(front matter 의 item_category)에 적용되는 문서의 모든 절. 대체된 문서(superseded_by)는 뺀다."""
        doc_ids = {d.doc_id for d in self.docs.values() if d.item_category == item_category}
        hidden = self.hidden_chunk_indexes(today)
        return [c for i, c in enumerate(self.chunks) if c.doc_id in doc_ids and i not in hidden]

    def _index_amendments(self, docs: list[KnowledgeDoc]) -> dict[str, list[str]]:
        """고쳐지는 절(chunk_id) → 그 절을 고치는 문서 id 들. 적힌 절이 없으면 색인을 만들 때 바로 실패한다."""
        by_heading = {(c.doc_id, c.heading): c.chunk_id for c in self.chunks}
        amended_by: dict[str, list[str]] = {}
        for doc in docs:
            for ref in doc.amends:
                target_doc, _, heading = ref.partition("#")
                chunk_id = by_heading.get((target_doc.strip(), heading.strip()))
                if chunk_id is None:
                    raise KnowledgeFormatError(f"{doc.path}: amends 가 가리키는 절이 없습니다: {ref!r}")
                amended_by.setdefault(chunk_id, []).append(doc.doc_id)
        return amended_by

    def amendments_for(self, chunk_id: str, today: date) -> list[Chunk]:
        """이 절을 고치는 문서(front matter 의 amends) 가운데 오늘 시행 중인 것의 모든 절."""
        doc_ids = [d for d in self._amended_by.get(chunk_id, []) if self.docs[d].is_effective(today)]
        hidden = self.hidden_chunk_indexes(today)
        return [c for i, c in enumerate(self.chunks) if c.doc_id in doc_ids and i not in hidden]

    def _index_companions(self, docs: list[KnowledgeDoc]) -> dict[str, list[str]]:
        """절(chunk_id) → 함께 읽는 절들(front matter 의 read_together). 적힌 절이 없으면 색인을 만들 때 바로 실패한다."""
        by_heading = {(c.doc_id, c.heading): c.chunk_id for c in self.chunks}
        companions: dict[str, list[str]] = {}
        for doc in docs:
            for group in doc.read_together:
                ids = []
                for heading in group:
                    chunk_id = by_heading.get((doc.doc_id, heading))
                    if chunk_id is None:
                        raise KnowledgeFormatError(f"{doc.path}: read_together 가 가리키는 절이 없습니다: {heading!r}")
                    ids.append(chunk_id)
                for chunk_id in ids:
                    companions.setdefault(chunk_id, []).extend(i for i in ids if i != chunk_id and i not in companions.get(chunk_id, []))
        return companions

    def companions_of(self, chunk_id: str) -> list[Chunk]:
        """이 절과 함께 읽는 같은 문서의 절들(front matter 의 read_together)."""
        return [self._by_id[i] for i in self._companions.get(chunk_id, [])]

    def chunks_with_tool(self, tool: str, today: date | None = None) -> list[Chunk]:
        """이 도구의 결과와 함께 주는 문서(with_tool)의 모든 절. 대체된 문서(superseded_by)는 뺀다."""
        doc_ids = {d.doc_id for d in self.docs.values() if d.with_tool == tool}
        hidden = self.hidden_chunk_indexes(today)
        return [c for i, c in enumerate(self.chunks) if c.doc_id in doc_ids and i not in hidden]

    def hidden_chunk_indexes(self, today: date | None = None) -> frozenset[int]:
        """기본 검색에서 빠지는 청크의 위치. 대체하는 문서가 today 에 시행 중인 문서(superseded_by)의 청크다.

        today 를 주지 않으면 대체하는 문서의 시행 기간을 보지 않고, superseded_by 가 적힌 문서를 모두 뺀다.
        """
        return frozenset(i for i, c in enumerate(self.chunks) if c.superseded_by is not None and (today is None or c.is_superseded(today)))

    def search(
        self,
        query: str,
        k: int = 5,
        mode: SearchMode | None = None,
        *,
        expand: bool = True,
        today: date | None = None,
        include_superseded: bool = False,
    ) -> list[SearchHit]:
        """mode 와 expand 는 평가·디버깅을 위해 따로 끌 수 있게 노출한다. mode 를 비우면 default_mode 를 쓴다.

        임베딩 랭커는 유의어를 붙이기 전의 질의로 찾는다. 질의 벡터가 없으면 hybrid_dense 는 hybrid 와 같고 dense 는 빈 결과다.

        대체된 문서(front matter 의 superseded_by)는 기본으로 결과에서 뺀다. 빼는 자리는 후보에서 채워 k 개를 유지한다.
        today 를 주면 대체하는 문서가 그날 시행 중일 때만 뺀다. include_superseded=True 는 도구·점검용으로 모두 보인다.
        대체된 문서가 없으면 이 인자들은 결과에 영향이 없다.
        """
        mode = mode or self.default_mode
        if k < 1:
            raise ValueError(f"k는 1 이상이어야 합니다: {k}")
        hidden = frozenset() if include_superseded else self.hidden_chunk_indexes(today)
        visible = len(self.chunks) - len(hidden)
        if visible < 1 or not query.strip():
            return []
        k = min(k, visible)
        depth = k * CANDIDATE_MULTIPLIER
        dense_ranked: list[tuple[int, float]] = []
        if mode in ("dense", "hybrid_dense") and self.dense is not None and self.query_vectors is not None:
            vector = self.query_vectors.get(query)
            if vector is not None:
                dense_ranked = [r for r in self.dense.top_n(vector, depth + len(hidden)) if r[0] not in hidden][:depth]
        dense_ids = [i for i, _ in dense_ranked]
        if expand:
            query = self.expand(query)

        bm25_ranked = [r for r in self._bm25.top_n(self.tokenizer.tokenize(query), depth + len(hidden)) if r[0] not in hidden][:depth]
        ngram_ranked = [r for r in self._ngram.top_n(query, depth + len(hidden)) if r[0] not in hidden][:depth]
        bm25_ids = [i for i, _ in bm25_ranked]
        ngram_ids = [i for i, _ in ngram_ranked]

        if mode == "bm25":
            fused = rrf_fuse([bm25_ids], k=self.rrf_k)
        elif mode == "ngram":
            fused = rrf_fuse([ngram_ids], k=self.rrf_k)
        elif mode == "dense":
            fused = rrf_fuse([dense_ids], k=self.rrf_k)
        elif mode == "hybrid_dense" and dense_ids:
            fused = rrf_fuse([bm25_ids, ngram_ids, dense_ids], k=self.rrf_k)
        else:
            fused = rrf_fuse([bm25_ids, ngram_ids], k=self.rrf_k)

        bm25_rank = {i: r for r, i in enumerate(bm25_ids, start=1)}
        ngram_rank = {i: r for r, i in enumerate(ngram_ids, start=1)}
        dense_rank = {i: r for r, i in enumerate(dense_ids, start=1)}
        bm25_score = dict(bm25_ranked)
        top = sorted(fused.items(), key=lambda x: (-x[1], x[0]))[:k]
        return [
            SearchHit(
                chunk=self.chunks[i],
                score=score,
                bm25_rank=bm25_rank.get(i),
                ngram_rank=ngram_rank.get(i),
                bm25_score=bm25_score.get(i),
                dense_rank=dense_rank.get(i),
            )
            for i, score in top
        ]


def load_questions(path: Path) -> dict[str, list[str]]:
    """scripts/gen_kb_questions.py 가 만든 청크별 예상 고객 질문. 파일이 없으면 빈 사전."""
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(cid): [str(q) for q in entry.get("questions", [])] for cid, entry in (raw.get("chunks") or {}).items()}


def load_synonyms(path: Path) -> list[tuple[tuple[str, ...], str]]:
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    return [(tuple(str(t) for t in item["when"]), str(item["add"])) for item in raw]
