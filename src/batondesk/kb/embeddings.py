"""임베딩(dense) 랭커: 미리 계산한 청크 벡터와 질의 벡터의 코사인.

청크 벡터는 scripts/build_kb_embeddings.py 가 만들어 data/embeddings/kb.json 에 둔다. 서버는 뜰 때 그 파일만 읽고,
질의 한 건만 임베딩 API 로 보낸다. 청크가 75개라 넘파이 없이 순수 파이썬 내적으로 충분하다.

질의 벡터를 못 구하면(키 없음, 시간 초과, 오류) 검색은 BM25 + 문자 n-gram 융합으로 돌아간다.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import struct
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Protocol

import httpx

from batondesk.kb.models import Chunk

log = logging.getLogger(__name__)

EMBEDDINGS_URL = "https://api.openai.com/v1/embeddings"
DEFAULT_MODEL = "text-embedding-3-small"
DEFAULT_DIMENSIONS = 512


def embedding_text(chunk: Chunk, questions: list[str] | None = None) -> str:
    """청크를 임베딩할 때 넣는 글. BM25·n-gram 색인과 같은 재료(제목, 절 제목, 본문, 예상 고객 질문)를 쓴다."""
    lines = [f"{chunk.title} - {chunk.heading}", chunk.text, *(questions or [])]
    return "\n".join(line for line in lines if line.strip())


def text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm else list(vector)


def pack(vector: list[float]) -> str:
    return base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode("ascii")


def unpack(blob: str) -> list[float]:
    raw = base64.b64decode(blob)
    return list(struct.unpack(f"<{len(raw) // 4}f", raw))


class DenseIndex:
    """kb.chunks 와 같은 순서의 단위 벡터. 벡터가 없는 청크(None)는 순위에 넣지 않는다."""

    def __init__(self, vectors: list[list[float] | None], *, model: str, dimensions: int) -> None:
        self.vectors = vectors
        self.model = model
        self.dimensions = dimensions

    @property
    def covered(self) -> int:
        return sum(1 for v in self.vectors if v is not None)

    def top_n(self, query_vector: list[float], n: int) -> list[tuple[int, float]]:
        scored = [(i, sum(a * b for a, b in zip(query_vector, v, strict=True))) for i, v in enumerate(self.vectors) if v is not None]
        scored.sort(key=lambda x: (-x[1], x[0]))
        return scored[:n]


def load_dense_index(path: Path, chunks: list[Chunk], questions: dict[str, list[str]]) -> DenseIndex | None:
    """저장된 청크 벡터를 읽는다. 글이 바뀐 청크(sha 불일치)의 벡터는 버린다. 파일이 없으면 None."""
    if not path.exists():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    stored: dict[str, dict[str, str]] = raw["chunks"]
    vectors: list[list[float] | None] = []
    for chunk in chunks:
        entry = stored.get(chunk.chunk_id)
        fresh = entry is not None and entry["sha"] == text_sha(embedding_text(chunk, questions.get(chunk.chunk_id)))
        vectors.append(unit(unpack(entry["vector"])) if entry is not None and fresh else None)
    return DenseIndex(vectors, model=raw["model"], dimensions=raw["dimensions"])


class QueryVectors(Protocol):
    def get(self, text: str) -> list[float] | None: ...


class StoredQueryVectors:
    """파일에 저장한 질의 벡터(검색 평가용). 키 없이 같은 숫자를 다시 낼 수 있게 한다."""

    def __init__(self, path: Path) -> None:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"queries": {}}
        self.model: str | None = raw.get("model")
        self.dimensions: int | None = raw.get("dimensions")
        self._vectors = {text: unit(unpack(blob)) for text, blob in raw["queries"].items()}

    def get(self, text: str) -> list[float] | None:
        return self._vectors.get(text)


def _payload(texts: list[str], model: str, dimensions: int) -> dict[str, Any]:
    return {"model": model, "input": texts, "dimensions": dimensions, "encoding_format": "float"}


def _vectors_from(response: httpx.Response, expected: int) -> list[list[float]]:
    response.raise_for_status()
    data = sorted(response.json()["data"], key=lambda d: d["index"])
    if len(data) != expected:
        raise ValueError(f"임베딩 {expected}건을 요청했는데 {len(data)}건이 왔습니다")
    return [unit([float(x) for x in d["embedding"]]) for d in data]


def embed_sync(
    texts: list[str], *, api_key: str, model: str = DEFAULT_MODEL, dimensions: int = DEFAULT_DIMENSIONS, timeout_s: float = 30.0
) -> list[list[float]]:
    """색인을 만들 때 쓰는 동기 호출. 실패하면 예외를 그대로 올린다."""
    response = httpx.post(
        EMBEDDINGS_URL, json=_payload(texts, model, dimensions), headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout_s
    )
    return _vectors_from(response, len(texts))


class OpenAIQueryEmbedder:
    """서버가 쓰는 질의 임베더. warm() 으로 미리 받아 두고, 동기 검색은 get() 으로 꺼낸다.

    검색은 동기 함수라 그 안에서 네트워크를 기다리면 이벤트 루프가 멈춘다. 그래서 받아 오기(warm)와 쓰기(get)를 나눴다.
    """

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_MODEL,
        dimensions: int = DEFAULT_DIMENSIONS,
        timeout_s: float = 2.0,
        max_cache: int = 2048,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self.dimensions = dimensions
        self._client = httpx.AsyncClient(headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout_s, transport=transport)
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._max_cache = max_cache
        self.calls = 0
        self.failures = 0
        self.last_ms: float | None = None

    def get(self, text: str) -> list[float] | None:
        return self._cache.get(text)

    async def warm(self, texts: list[str]) -> None:
        missing = [t for t in dict.fromkeys(texts) if t.strip() and t not in self._cache]
        if not missing:
            return
        started = time.perf_counter()
        self.calls += 1
        try:
            response = await self._client.post(EMBEDDINGS_URL, json=_payload(missing, self.model, self.dimensions))
            vectors = _vectors_from(response, len(missing))
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            self.failures += 1
            log.warning("질의 임베딩 실패, 이번 검색은 임베딩 없이 합니다: %s", type(exc).__name__)
            return
        finally:
            self.last_ms = round((time.perf_counter() - started) * 1000, 1)
        for text, vector in zip(missing, vectors, strict=True):
            self._cache[text] = vector
        while len(self._cache) > self._max_cache:
            self._cache.popitem(last=False)

    async def aclose(self) -> None:
        await self._client.aclose()
