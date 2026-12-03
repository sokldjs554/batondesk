"""지식 문서의 절(청크)마다 "고객이 물을 법한 질문"을 모델로 만들어 kb/questions.yaml 에 둔다(doc2query).

검색이 놓치는 질의는 대부분 고객이 문서와 다른 말로 묻는 경우다("산 지 열 달 된 청소기가 멈췄는데
공짜로 고쳐주나요" → 보증 문서). 질의마다 유의어를 손으로 더하는 대신, 문서 쪽에 고객 말투의 질문을
미리 붙여 색인한다. 모델은 청크 본문만 본다. 평가 자료(data/evals)는 읽지 않는다.

참고: Nogueira et al., "Document Expansion by Query Prediction" (2019).

# 전부 생성(모델 호출, 청크 72개 × 1회). 색인이 통째로 바뀌므로 검색 수치를 다시 재야 한다
ANTHROPIC_API_KEY=... python scripts/gen_kb_questions.py

# 문서가 바뀐 절만 다시 생성(나머지 질문은 글자 그대로 둔다). 문서 한 절을 고쳤을 때는 이쪽을 쓴다.
# CI 의 kb-questions 워크플로가 돌린다(기본값).
ANTHROPIC_API_KEY=... python scripts/gen_kb_questions.py --only-stale

# 확인(모델 호출 없음): 모든 청크에 질문이 있고, 문서가 바뀐 뒤 다시 만들지 않은 청크가 없는지
python scripts/gen_kb_questions.py --check
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from batondesk.kb.loader import load_docs, split_chunks  # noqa: E402
from batondesk.kb.models import Chunk  # noqa: E402

OUT = ROOT / "kb" / "questions.yaml"
MODEL = "claude-haiku-5-5"
PER_CHUNK = 6

SYSTEM = """당신은 온라인 쇼핑몰 고객센터에 들어오는 문의를 잘 아는 사람입니다.
쇼핑몰 지식 문서의 한 절을 보여 주면, 그 절을 읽어야 답할 수 있는 고객 문의를 만듭니다.

규칙
- 고객이 채팅창에 실제로 칠 법한 한국어 문장으로 씁니다.
- 문서에 쓰인 용어를 그대로 쓰지 말고, 고객이 쓰는 일상어로 바꿔 말합니다.
- 6개 중 2개는 구어체·줄임말, 1개는 띄어쓰기나 맞춤법이 틀린 문장으로 씁니다.
- 고객 자신의 상황(산 물건, 언제 샀는지, 무슨 일이 있었는지)을 넣어 묻는 문장을 섞습니다. 물건과 상황은 이 절의 내용에 맞게 문장마다 다르게 정합니다.
- 절 안의 숫자(금액, 기간)를 답으로 적지 않습니다. 고객은 답을 모르고 묻는 사람입니다.
- 이 절과 관계없는 다른 주제의 질문은 만들지 않습니다."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"questions": {"type": "array", "items": {"type": "string"}}},
    "required": ["questions"],
    "additionalProperties": False,
}


def text_sha(chunk: Chunk) -> str:
    return hashlib.sha256(f"{chunk.title}\n{chunk.heading}\n{chunk.text}".encode()).hexdigest()[:12]


def prompt_sha() -> str:
    return hashlib.sha256(f"{SYSTEM}\n{PER_CHUNK}".encode()).hexdigest()[:12]


def all_chunks() -> list[Chunk]:
    return [c for d in load_docs(ROOT / "kb") for c in split_chunks(d)]


def stale_chunk_ids(entries: dict[str, Any], chunks: list[Chunk]) -> list[str]:
    """질문을 (다시) 만들어야 하는 청크: 질문이 없거나, 질문을 만든 뒤 본문이 바뀐 청크."""
    stale: list[str] = []
    for chunk in chunks:
        entry = entries.get(chunk.chunk_id)
        if not entry or entry.get("text_sha") != text_sha(chunk) or not entry.get("questions"):
            stale.append(chunk.chunk_id)
    return stale


def check() -> int:
    if not OUT.exists():
        print(f"{OUT.relative_to(ROOT)} 가 없습니다")
        return 1
    data = yaml.safe_load(OUT.read_text(encoding="utf-8"))
    entries = data.get("chunks", {})
    problems: list[str] = []
    for chunk in all_chunks():
        entry = entries.get(chunk.chunk_id)
        if entry is None:
            problems.append(f"{chunk.chunk_id}: 질문 없음")
        elif entry.get("text_sha") != text_sha(chunk):
            problems.append(f"{chunk.chunk_id}: 문서가 바뀐 뒤 질문을 다시 만들지 않음")
        elif not entry.get("questions"):
            problems.append(f"{chunk.chunk_id}: 질문 목록이 비어 있음")
    live = {c.chunk_id for c in all_chunks()}
    problems += [f"{cid}: 없는 청크의 질문" for cid in entries if cid not in live]
    for p in problems:
        print("FAIL", p)
    print(f"청크 {len(live)}개, 문제 {len(problems)}건")
    return 1 if problems else 0


async def generate(concurrency: int, *, only_stale: bool = False) -> int:
    chunks = all_chunks()
    previous: dict[str, Any] = {}
    targets = chunks
    if only_stale:
        if not OUT.exists():
            print(f"{OUT.relative_to(ROOT)} 가 없습니다. --only-stale 없이 전부 만드세요.")
            return 1
        previous = yaml.safe_load(OUT.read_text(encoding="utf-8"))
        same_recipe = (previous.get("prompt_sha"), previous.get("model"), previous.get("per_chunk")) == (prompt_sha(), MODEL, PER_CHUNK)
        if not same_recipe:
            print("질문을 만든 프롬프트·모델·개수가 지금과 다릅니다. 일부만 다시 만들면 섞이므로 --only-stale 없이 전부 만드세요.")
            return 1
        stale = set(stale_chunk_ids(previous.get("chunks", {}), chunks))
        targets = [c for c in chunks if c.chunk_id in stale]
        print(f"다시 만들 청크 {len(targets)}개: {', '.join(c.chunk_id for c in targets) or '없음'}", flush=True)
        if not targets and set(previous.get("chunks", {})) == {c.chunk_id for c in chunks}:
            print(f"\n{OUT.relative_to(ROOT)}: 바뀐 청크 없음, 그대로 둠")
            return 0

    from batondesk.llm.anthropic_llm import AnthropicLLM
    from batondesk.llm.base import LLMRequest

    # 지울 청크만 있고 새로 만들 것이 없으면 모델(키)이 필요 없다.
    llm = AnthropicLLM(timeout_s=60, max_attempts=3) if targets else None
    sem = asyncio.Semaphore(concurrency)
    results: dict[str, list[str]] = {}
    cost = 0.0

    async def one(chunk: Chunk) -> None:
        nonlocal cost
        body = f"문서: {chunk.title} ({chunk.doc_type})\n절 제목: {chunk.heading}\n\n{chunk.text}"
        request = LLMRequest(
            purpose="kb_questions",
            model=MODEL,
            system=SYSTEM,
            messages=[{"role": "user", "content": f"<절>\n{body}\n</절>\n\n고객 문의 {PER_CHUNK}개를 만드세요."}],
            output_schema=SCHEMA,
            max_tokens=2000,
            effort="low",
        )
        assert llm is not None
        async with sem:
            response = await llm.complete(request)
        cost += response.cost_usd or 0.0
        questions = json.loads(response.text)["questions"]
        results[chunk.chunk_id] = [q.strip() for q in questions if q.strip()][:PER_CHUNK]
        print(f"{chunk.chunk_id}: {len(results[chunk.chunk_id])}개", flush=True)

    await asyncio.gather(*(one(c) for c in targets))
    made = {c.chunk_id: {"text_sha": text_sha(c), "questions": results[c.chunk_id]} for c in targets if c.chunk_id in results}
    out: dict[str, Any] = {
        "note": "검색 색인에 덧붙이는 예상 고객 질문(doc2query). scripts/gen_kb_questions.py 가 만들었다. 손으로 고치지 않는다.",
        "generated": previous.get("generated", date.today().isoformat()),
        "model": MODEL,
        "prompt_sha": prompt_sha(),
        "per_chunk": PER_CHUNK,
    }
    if only_stale:
        # 일부만 다시 만든 기록. 나머지 청크의 질문은 generated 날짜에 만든 그대로다.
        out["partial_updates"] = [*previous.get("partial_updates", []), {"date": date.today().isoformat(), "chunks": sorted(made)}]
        kept = previous.get("chunks", {})
        out["chunks"] = {c.chunk_id: made.get(c.chunk_id) or kept[c.chunk_id] for c in chunks if c.chunk_id in made or c.chunk_id in kept}
    else:
        out["chunks"] = {c.chunk_id: made[c.chunk_id] for c in chunks if c.chunk_id in made}
    OUT.write_text(yaml.safe_dump(out, allow_unicode=True, sort_keys=False, width=200), encoding="utf-8")
    print(f"\n{OUT.relative_to(ROOT)}: 새로 만든 청크 {len(made)}개(전체 {len(out['chunks'])}개), 추정 비용 ${cost:.4f}")
    return 0 if len(made) == len(targets) and len(out["chunks"]) == len(chunks) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="모델 호출 없이 질문이 지금 문서와 맞는지 확인")
    parser.add_argument("--only-stale", action="store_true", help="질문이 없거나 본문이 바뀐 청크만 다시 만든다")
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    if args.check:
        return check()
    return asyncio.run(generate(args.concurrency, only_stale=args.only_stale))


if __name__ == "__main__":
    raise SystemExit(main())
