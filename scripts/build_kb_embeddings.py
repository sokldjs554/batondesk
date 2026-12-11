"""지식 청크와 검색 평가 질의의 임베딩을 만들어 data/embeddings 에 둔다.

서버는 청크 벡터(kb.json)를 읽기만 하고 질의 한 건만 임베딩 API 로 보낸다. 평가 질의 벡터
(retrieval_queries.json)는 키 없이도 검색 평가의 dense / hybrid_dense 수치를 다시 낼 수 있게 저장한다.

# 바뀐 청크와 새 질의만 임베딩한다(모델 호출)
OPENAI_API_KEY=... python scripts/build_kb_embeddings.py

# 확인(모델 호출 없음): 모든 청크와 평가 질의에 지금 글과 맞는 벡터가 있는지
python scripts/build_kb_embeddings.py --check
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from batondesk.kb.embeddings import (  # noqa: E402
    DEFAULT_DIMENSIONS,
    DEFAULT_MODEL,
    embed_sync,
    embedding_text,
    pack,
    text_sha,
)
from batondesk.kb.loader import load_docs, split_chunks  # noqa: E402
from batondesk.kb.retriever import load_questions  # noqa: E402

KB_DIR = ROOT / "kb"
OUT_DIR = ROOT / "data" / "embeddings"
KB_OUT = OUT_DIR / "kb.json"
QUERIES_OUT = OUT_DIR / "retrieval_queries.json"
RETRIEVAL_SPLITS = ("dev", "test")
BATCH = 64


def chunk_texts() -> dict[str, str]:
    questions = load_questions(KB_DIR / "questions.yaml")
    chunks = [c for d in load_docs(KB_DIR) for c in split_chunks(d)]
    return {c.chunk_id: embedding_text(c, questions.get(c.chunk_id)) for c in chunks}


def eval_queries() -> list[str]:
    queries: list[str] = []
    for split in RETRIEVAL_SPLITS:
        path = ROOT / "data" / "evals" / "retrieval" / f"{split}.jsonl"
        queries += [json.loads(line)["query"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return list(dict.fromkeys(queries))


def read(path: Path, key: str) -> dict[str, Any]:
    if not path.exists():
        return {"model": DEFAULT_MODEL, "dimensions": DEFAULT_DIMENSIONS, key: {}}
    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if (raw["model"], raw["dimensions"]) != (DEFAULT_MODEL, DEFAULT_DIMENSIONS):
        # 모델이나 차원이 바뀌면 예전 벡터와 섞어 쓸 수 없다.
        return {"model": DEFAULT_MODEL, "dimensions": DEFAULT_DIMENSIONS, key: {}}
    return raw


def write(path: Path, body: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def plan() -> tuple[dict[str, Any], dict[str, Any], dict[str, str], list[str], list[str]]:
    texts = chunk_texts()
    kb = read(KB_OUT, "chunks")
    queries = read(QUERIES_OUT, "queries")
    stale = [cid for cid, text in texts.items() if kb["chunks"].get(cid, {}).get("sha") != text_sha(text)]
    missing = [q for q in eval_queries() if q not in queries["queries"]]
    return kb, queries, texts, stale, missing


def embed_all(texts: list[str], api_key: str) -> list[list[float]]:
    vectors: list[list[float]] = []
    for start in range(0, len(texts), BATCH):
        vectors += embed_sync(texts[start : start + BATCH], api_key=api_key)
    return vectors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="모델을 부르지 않고 벡터가 지금 글과 맞는지만 본다")
    args = parser.parse_args()

    kb, queries, texts, stale, missing = plan()
    extra = [cid for cid in kb["chunks"] if cid not in texts]
    if args.check:
        problems = [f"청크 벡터 없음 또는 글이 바뀜: {cid}" for cid in stale]
        problems += [f"없어진 청크의 벡터가 남아 있음: {cid}" for cid in extra]
        problems += [f"평가 질의 벡터 없음: {q}" for q in missing]
        print(f"청크 {len(texts)}개, 평가 질의 {len(eval_queries())}개, 문제 {len(problems)}건")
        for problem in problems:
            print("  " + problem, file=sys.stderr)
        return 1 if problems else 0

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("OPENAI_API_KEY 가 없습니다.", file=sys.stderr)
        return 2
    if stale:
        for cid, vector in zip(stale, embed_all([texts[cid] for cid in stale], api_key), strict=True):
            kb["chunks"][cid] = {"sha": text_sha(texts[cid]), "vector": pack(vector)}
    kb["chunks"] = {cid: kb["chunks"][cid] for cid in texts}  # 문서 순서대로, 없어진 청크는 뺀다
    write(KB_OUT, kb)
    if missing:
        for query, vector in zip(missing, embed_all(missing, api_key), strict=True):
            queries["queries"][query] = pack(vector)
    wanted = eval_queries()
    queries["queries"] = {q: queries["queries"][q] for q in wanted}
    write(QUERIES_OUT, queries)
    print(f"청크 {len(stale)}개, 평가 질의 {len(missing)}개를 새로 임베딩했습니다 ({DEFAULT_MODEL}, {DEFAULT_DIMENSIONS}차원).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
