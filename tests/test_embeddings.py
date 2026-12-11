"""임베딩 랭커. 실제 임베딩 API 는 부르지 않는다(대역 전송 계층과 손으로 만든 벡터)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from batondesk.evals.component import eval_retrieval
from batondesk.kb.embeddings import (
    DenseIndex,
    OpenAIQueryEmbedder,
    StoredQueryVectors,
    embedding_text,
    load_dense_index,
    pack,
    text_sha,
    unit,
    unpack,
)
from batondesk.kb.retriever import KnowledgeBase
from batondesk.service import SupportService
from batondesk.settings import REPO_ROOT, Settings

KB_VECTORS = REPO_ROOT / "data" / "embeddings" / "kb.json"
QUERY_VECTORS = REPO_ROOT / "data" / "embeddings" / "retrieval_queries.json"


class FixedVectors:
    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self.vectors = vectors

    def get(self, text: str) -> list[float] | None:
        return self.vectors.get(text)


def one_hot(index: int, size: int) -> list[float]:
    return [1.0 if i == index else 0.0 for i in range(size)]


@pytest.fixture
def fresh_kb() -> KnowledgeBase:
    # 공용 kb 는 다른 테스트와 나눠 쓰므로, 임베딩을 붙이는 테스트는 새로 만든다.
    return KnowledgeBase.from_dir(REPO_ROOT / "kb")


def test_vectors_survive_packing_and_are_unit_length() -> None:
    vector = unit([3.0, 4.0, 0.0])
    assert vector == [0.6, 0.8, 0.0]
    assert unpack(pack(vector)) == pytest.approx(vector, abs=1e-6)
    assert unit([0.0, 0.0]) == [0.0, 0.0]


def test_dense_index_ranks_by_cosine_and_skips_chunks_without_a_vector() -> None:
    index = DenseIndex([[1.0, 0.0], None, unit([1.0, 1.0]), [0.0, 1.0]], model="m", dimensions=2)
    assert index.covered == 3
    assert [i for i, _ in index.top_n([1.0, 0.0], 10)] == [0, 2, 3]
    assert [i for i, _ in index.top_n([0.0, 1.0], 2)] == [3, 2]


def test_stored_vector_of_a_changed_chunk_is_dropped(fresh_kb: KnowledgeBase, tmp_path: Path) -> None:
    first, second = fresh_kb.chunks[0], fresh_kb.chunks[1]
    body = {
        "model": "m",
        "dimensions": 2,
        "chunks": {
            first.chunk_id: {"sha": text_sha(embedding_text(first, fresh_kb.questions.get(first.chunk_id))), "vector": pack([1.0, 0.0])},
            second.chunk_id: {"sha": "글이-바뀌기-전", "vector": pack([0.0, 1.0])},
        },
    }
    path = tmp_path / "kb.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    index = load_dense_index(path, fresh_kb.chunks, fresh_kb.questions)
    assert index is not None and index.covered == 1 and index.vectors[0] == [1.0, 0.0] and index.vectors[1] is None
    assert load_dense_index(tmp_path / "없음.json", fresh_kb.chunks, fresh_kb.questions) is None


def test_dense_ranker_lifts_a_chunk_the_lexical_rankers_miss(fresh_kb: KnowledgeBase) -> None:
    query = "쿠폰"
    lexical = [h.chunk.chunk_id for h in fresh_kb.search(query, k=5)]
    target = next(i for i, c in enumerate(fresh_kb.chunks) if c.chunk_id not in lexical and c.doc_id == "warranty")
    size = len(fresh_kb.chunks)
    fresh_kb.attach_dense(
        DenseIndex([one_hot(i, size) for i in range(size)], model="m", dimensions=size), FixedVectors({query: one_hot(target, size)})
    )

    dense = fresh_kb.search(query, k=5, mode="dense")
    assert dense[0].chunk.chunk_id == fresh_kb.chunks[target].chunk_id and dense[0].dense_rank == 1
    wanted = fresh_kb.chunks[target].chunk_id
    fused = [h.chunk.chunk_id for h in fresh_kb.search(query, k=10, mode="hybrid_dense")]
    without = [h.chunk.chunk_id for h in fresh_kb.search(query, k=10, mode="hybrid")]
    assert wanted in fused and (wanted not in without or fused.index(wanted) < without.index(wanted))
    # 기본 구성은 그대로다: mode 를 비우면 hybrid.
    assert [h.chunk.chunk_id for h in fresh_kb.search(query, k=5)] == lexical


def test_without_a_query_vector_hybrid_dense_equals_hybrid(fresh_kb: KnowledgeBase) -> None:
    size = len(fresh_kb.chunks)
    fresh_kb.attach_dense(DenseIndex([one_hot(i, size) for i in range(size)], model="m", dimensions=size), FixedVectors({}))
    query = "반품 배송비는 누가 내나요"
    plain = [(h.chunk.chunk_id, h.score) for h in fresh_kb.search(query, k=5, mode="hybrid")]
    assert [(h.chunk.chunk_id, h.score) for h in fresh_kb.search(query, k=5, mode="hybrid_dense")] == plain
    assert fresh_kb.search(query, k=5, mode="dense") == []


def test_attach_rejects_an_index_of_the_wrong_size(fresh_kb: KnowledgeBase) -> None:
    with pytest.raises(ValueError):
        fresh_kb.attach_dense(DenseIndex([[1.0]], model="m", dimensions=1), FixedVectors({}))


def embedding_api(calls: list[list[str]], *, status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body["input"])
        assert request.headers["authorization"] == "Bearer test-key" and body["dimensions"] == 3
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "실패"}})
        # 순서를 뒤집어 돌려줘도 index 로 맞춘다.
        data = [{"index": i, "embedding": [float(len(text)), 1.0, 0.0]} for i, text in enumerate(body["input"])]
        return httpx.Response(200, json={"data": list(reversed(data))})

    return httpx.MockTransport(handler)


async def test_query_embedder_fetches_once_and_serves_from_cache() -> None:
    calls: list[list[str]] = []
    embedder = OpenAIQueryEmbedder("test-key", dimensions=3, transport=embedding_api(calls))
    assert embedder.get("환불") is None
    await embedder.warm(["환불", "교환해 주세요", "환불", " "])
    await embedder.warm(["환불"])
    assert calls == [["환불", "교환해 주세요"]]
    assert embedder.get("환불") == pytest.approx(unit([2.0, 1.0, 0.0]))
    assert embedder.get("교환해 주세요") == pytest.approx(unit([7.0, 1.0, 0.0]))
    assert embedder.calls == 1 and embedder.failures == 0 and embedder.last_ms is not None
    await embedder.aclose()


async def test_query_embedder_failure_leaves_search_on_the_lexical_rankers(fresh_kb: KnowledgeBase) -> None:
    calls: list[list[str]] = []
    embedder = OpenAIQueryEmbedder("test-key", dimensions=3, transport=embedding_api(calls, status=500))
    size = len(fresh_kb.chunks)
    fresh_kb.attach_dense(DenseIndex([one_hot(i, size) for i in range(size)], model="m", dimensions=size), embedder)
    fresh_kb.default_mode = "hybrid_dense"
    query = "제주 추가 배송비"
    await fresh_kb.warm([query])
    assert embedder.failures == 1 and embedder.get(query) is None
    hits = fresh_kb.search(query, k=3)
    assert hits[0].chunk.doc_id == "shipping-remote" and all(h.dense_rank is None for h in hits)
    await embedder.aclose()


def test_committed_vectors_match_the_knowledge_base() -> None:
    done = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "build_kb_embeddings.py"), "--check"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_retrieval_eval_reports_dense_modes_from_stored_vectors(fresh_kb: KnowledgeBase) -> None:
    index = load_dense_index(KB_VECTORS, fresh_kb.chunks, fresh_kb.questions)
    assert index is not None and index.covered == len(fresh_kb.chunks)
    plain = eval_retrieval(fresh_kb, REPO_ROOT / "data" / "evals", "dev")["modes"]
    assert "hybrid_dense" not in plain
    fresh_kb.attach_dense(index, StoredQueryVectors(QUERY_VECTORS))
    modes = eval_retrieval(fresh_kb, REPO_ROOT / "data" / "evals", "dev")["modes"]
    assert modes["hybrid"] == plain["hybrid"]  # 게이트가 보는 구성은 임베딩을 붙여도 그대로다
    assert {"dense", "hybrid_dense"} <= set(modes)


def test_service_stays_lexical_when_dense_is_requested_without_a_key(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    service = SupportService(settings.model_copy(update={"retrieval_mode": "hybrid_dense"}))
    assert service.embedder is None and service.kb.default_mode == "hybrid"
    assert service.retrieval_info() == {"mode": "hybrid"}
    service.db.close()


def test_search_api_serves_dense_modes_only_when_enabled(client: TestClient) -> None:
    refused = client.post("/v1/kb/search", json={"query": "제주 추가 배송비", "mode": "hybrid_dense"})
    assert refused.status_code == 400 and refused.json()["error"]["code"] == "dense_unavailable"
    assert client.get("/v1/release").json()["retrieval"] == {"mode": "hybrid"}

    service: SupportService = client.app.state.service  # type: ignore[attr-defined]
    index = load_dense_index(KB_VECTORS, service.kb.chunks, service.kb.questions)
    assert index is not None
    target = next(i for i, c in enumerate(service.kb.chunks) if c.doc_id == "shipping-remote")
    vector = index.vectors[target]
    assert vector is not None

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": vector}]})

    service.use_dense(
        index, OpenAIQueryEmbedder("test-key", model=index.model, dimensions=index.dimensions, transport=httpx.MockTransport(handler))
    )
    body = client.post("/v1/kb/search", json={"query": "제주 추가 배송비", "k": 3, "mode": "hybrid_dense"}).json()
    assert body["hits"][0]["doc_id"] == "shipping-remote" and body["hits"][0]["dense_rank"] == 1
    release = client.get("/v1/release").json()["retrieval"]
    assert release["mode"] == "hybrid_dense" and release["embedding"]["calls"] == 1 and release["embedding"]["failures"] == 0
