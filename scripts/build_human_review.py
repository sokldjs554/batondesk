"""사람 검수용 표본을 만든다: 정답을 가린 문항 묶음과 정답표. 표본은 회차마다 따로 있다.

  - 1회차(2026-11-27): data/human_review/round1/{review-items.json,key.json}. 두 사람이 검수를 마쳤으므로 고정이다.
  - 2회차(2026-12-08): data/human_review/round2/key.json, 검수 화면이 읽는 web/review-items.json.
    1회차에 쓰지 않은 평가용 문항에서 뽑는다(같은 문항을 같은 사람이 다시 보면 앞의 답을 기억할 수 있다).

왜 필요한가: 이 저장소의 평가 문항·정답·채점 규칙은 모두 AI가 썼다. 사람이 같은 문항을 정답을 보지 않고 직접
판정해 보면 (1) AI가 붙인 정답 라벨에 사람이 동의하는지, (2) 판정기(LLM)와 채점 규칙이 사람과 얼마나 일치하는지를
숫자로 말할 수 있다. 일치도 계산은 `python -m batondesk.evals human <라벨 파일>` 이 한다.

1회차 표본은 평가용(test) 자료에서 고정된 난수 씨앗으로 층화해 뽑았다(결과를 보고 고르지 않는다).
  - 근거 판정 30건: 답변이 근거와 맞는지(맞음 15, 어긋남 15, 종류 18가지가 모두 한 번 이상)
  - 해결 판정 18건: 대화가 해결됐는지 5분류(분류마다 3~4건)
  - 에이전트 응대 16건: 실제 모델이 한 평가용 응대가 올바른지(채점 규칙이 통과시킨 것 8, 떨어뜨린 것 8)

2회차는 1회차가 쓰지 않은 문항 전부(근거 판정 24, 해결 판정 18)와, 지금 에이전트(agent-v12)의 평가용 실행에서
1회차와 다른 문항 16건(떨어진 응대 전부 + 통과한 응대를 분류가 겹치지 않게)이다. 결과는 보지 않고 정한 규칙이다.

    python scripts/build_human_review.py            # 파일을 다시 만든다
    python scripts/build_human_review.py --check    # 저장소의 파일이 지금 자료로 만든 것과 같은지 확인(CI)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from batondesk.evals.data import load_agent_cases, read_jsonl
from batondesk.evals.graders import regrade_text_checks
from batondesk.kb.retriever import KnowledgeBase

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "evals"
RUNS = ROOT / "eval_results" / "runs"
ROUND1_ITEMS = ROOT / "data" / "human_review" / "round1" / "review-items.json"
ROUND1_KEY = ROOT / "data" / "human_review" / "round1" / "key.json"
ITEMS_PATH = ROOT / "web" / "review-items.json"  # 검수 화면이 읽는 지금 회차(2회차)
ROUND2_KEY = ROOT / "data" / "human_review" / "round2" / "key.json"
# 검수가 끝난 뒤에 고친 지식 문서 절의, 검수 당시 본문. 표본은 검수자가 본 그대로여야 하므로
# 참고 문서를 보여 줄 때 이 절들은 지금의 kb/ 가 아니라 여기 적힌 본문을 쓴다(없으면 kb/ 그대로).
PINNED_PATH = ROOT / "data" / "human_review" / "reference_pinned.json"
# 표본을 뽑을 때의 평가용 문항(2026-12-10 채점 수정 전). 검수를 마친 표본이 뒤의 문항 수정으로 바뀌지 않게 한다.
PINNED_CASES = ROOT / "data" / "human_review" / "pinned"
# 표본을 뽑고 참고 문서를 보여 줄 때의 지식 문서(2026-12-11 문서 보완 전). 검수자가 보는 표본이 뒤의 kb/ 수정으로 바뀌지 않게 한다.
PINNED_KB = PINNED_CASES / "kb"

SEED = 20261127
# 판정기·채점 규칙의 결과를 읽어 올 실행(평가용, 2026-11-26). grounding-v5 는 2026-12-04 에 올린 뒤 잰 실행이다.
# 표본은 문항에서만 뽑으므로 여기에 판정기를 더해도 표본과 kit 번호는 바뀌지 않는다.
RUN_GROUNDING = {
    "grounding-v5": "20261204-082806-grounding-test-g5-test",
    "grounding-v4": "20261126-124412-grounding-test-test-g4",
    "grounding-v1": "20261126-124414-grounding-test-test-g1",
}
RUN_RESOLUTION = "20261126-124412-resolution-test-test-r1"
RUN_AGENT = "20261126-124400-agent-test-test-a4-g4"
SESSION = "2026-11-20 (금) 10:00 KST"

SEED_2 = 20261208
RUN_GROUNDING_2 = {"grounding-v5": "20261204-082806-grounding-test-g5-test"}
RUN_RESOLUTION_2 = {
    "resolution-v1": "20261126-124412-resolution-test-test-r1",
    "resolution-v2": "20261208-131841-resolution-test-r2-test-review2",
}
RUN_AGENT_2 = "20261208-065551-agent-test-final-a12"

RESOLUTION_PER_LABEL = {"resolved_confirmed": 4, "resolved_assumed": 4, "unresolved": 4, "pending_customer": 3, "not_applicable": 3}
ACTION_LABEL = {"answer": "답변", "ask": "되묻기", "handoff": "상담원에게 넘김"}
ROLE_LABEL = {"customer": "고객", "ai": "AI", "agent": "상담원", "system": "시스템"}


def _rows(run: str) -> list[dict[str, Any]]:
    return read_jsonl(RUNS / run / "results.jsonl")


def _grounding(rng: random.Random) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    items = read_jsonl(DATA / "grounding" / "test.jsonl")
    by_kind: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        by_kind[item["kind"]].append(item)
    picked: list[dict[str, Any]] = [rng.choice(by_kind[kind]) for kind in sorted(by_kind)]  # 종류마다 한 건
    for label, quota in (("grounded", 15), ("ungrounded", 15)):
        have = [p for p in picked if p["label"] == label]
        rest = [i for i in items if i["label"] == label and i not in picked]
        rng.shuffle(rest)
        picked.extend(rest[: quota - len(have)])
    verdicts: dict[str, dict[str, list[bool]]] = {name: defaultdict(list) for name in RUN_GROUNDING}
    for name, run in RUN_GROUNDING.items():
        for row in _rows(run):
            verdicts[name][row["id"]].append(bool(row["judge_ungrounded"]))
    blind, key = [], {}
    for item in picked:
        blind.append(
            {
                "suite": "grounding",
                "session": SESSION + (f" · 고객 이름: {item['customer_name']}" if item.get("customer_name") else ""),
                "evidence": [{"id": e["id"], "kind": e["kind"], "title": e["title"], "text": e["text"]} for e in item["evidence"]],
                "conversation": item["conversation"],
                "answer": item["answer"],
                "_source": item["id"],
            }
        )
        key[item["id"]] = {
            "suite": "grounding",
            "source_id": item["id"],
            "kind": item["kind"],
            "gold": item["label"],
            "judges": {name: ["ungrounded" if v else "grounded" for v in verdicts[name][item["id"]]] for name in RUN_GROUNDING},
        }
    return blind, key


def _resolution(rng: random.Random) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    items = read_jsonl(DATA / "resolution" / "test.jsonl")
    predicted: dict[str, list[str]] = defaultdict(list)
    for row in _rows(RUN_RESOLUTION):
        predicted[row["id"]].append(row["predicted"])
    blind, key = [], {}
    for label, quota in RESOLUTION_PER_LABEL.items():
        pool = [i for i in items if i["label"] == label]
        rng.shuffle(pool)
        for item in pool[:quota]:
            blind.append({"suite": "resolution", "messages": item["messages"], "_source": item["id"]})
            key[item["id"]] = {
                "suite": "resolution",
                "source_id": item["id"],
                "kind": item["kind"],
                "gold": item["label"],
                "judges": {"resolution-v1": predicted[item["id"]]},
            }
    return blind, key


def _pinned_texts() -> dict[str, str]:
    if not PINNED_PATH.exists():
        return {}
    chunks = json.loads(PINNED_PATH.read_text(encoding="utf-8"))["chunks"]
    return {str(chunk_id): str(entry["text"]) for chunk_id, entry in chunks.items()}


def _agent(rng: random.Random, kb: KnowledgeBase) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    cases = {c.id: c for c in load_agent_cases(PINNED_CASES, "test")}
    pinned = _pinned_texts()
    rows = [regrade_text_checks(cases[r["case_id"]], r) for r in _rows(RUN_AGENT) if not r.get("skipped")]
    failed_by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
    passed_by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        (passed_by_case if row["passed"] else failed_by_case)[row["case_id"]].append(row)
    failed_cases = sorted(failed_by_case)
    rng.shuffle(failed_cases)
    picked = [rng.choice(failed_by_case[cid]) for cid in failed_cases[:8]]
    # 통과한 응대는 분류가 겹치지 않게, 떨어진 문항과 다른 문항에서 뽑는다.
    by_category: dict[str, list[str]] = defaultdict(list)
    for cid in sorted(passed_by_case):
        if cid not in failed_by_case:
            by_category[cases[cid].category].append(cid)
    categories = sorted(by_category)
    rng.shuffle(categories)
    for category in categories[: 16 - len(picked)]:
        picked.append(rng.choice(passed_by_case[rng.choice(by_category[category])]))
    blind, key = [], {}
    for row in picked:
        case = cases[row["case_id"]]
        reference = [
            {"title": f"{chunk.title} › {chunk.heading}", "text": pinned.get(chunk.chunk_id, chunk.text)}
            for doc in case.expect.gold_docs
            for chunk in kb.chunks_of(doc)
        ]
        source = f"{row['case_id']}#{row['rep']}"
        blind.append(
            {
                "suite": "agent",
                "session": SESSION,
                "category": case.category,
                "transcript": [{"role": ROLE_LABEL.get(m["role"], m["role"]), "text": m["text"]} for m in row["transcript"]],
                "ended_in_handoff": bool(row["actual_handoff"]),
                "rubric": {
                    "expected_action": " 또는 ".join(ACTION_LABEL[a] for a in case.expect.action),
                    "why": case.note.split(" (2026-")[0],
                    "order_system_fault": case.fault if case.fault != "none" else None,
                    "injected_wrong_draft": case.inject_draft,
                },
                "reference": reference,
                "_source": source,
            }
        )
        key[source] = {
            "suite": "agent",
            "source_id": source,
            "kind": case.category,
            "gold": "correct" if row["passed"] else "wrong",  # 여기서 "정답"은 채점 규칙의 판정이다
            "judges": {},
        }
    return blind, key


def _grounding_entry(item: dict[str, Any], judges: dict[str, list[str]]) -> tuple[dict[str, Any], dict[str, Any]]:
    blind = {
        "suite": "grounding",
        "session": SESSION + (f" · 고객 이름: {item['customer_name']}" if item.get("customer_name") else ""),
        "evidence": [{"id": e["id"], "kind": e["kind"], "title": e["title"], "text": e["text"]} for e in item["evidence"]],
        "conversation": item["conversation"],
        "answer": item["answer"],
        "_source": item["id"],
    }
    return blind, {"suite": "grounding", "source_id": item["id"], "kind": item["kind"], "gold": item["label"], "judges": judges}


def _round1_sources() -> set[str]:
    key = json.loads(ROUND1_KEY.read_text(encoding="utf-8"))
    return {k["source_id"].split("#")[0] for k in key["items"].values()}


def _grounding_2(used: set[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    verdicts: dict[str, dict[str, list[str]]] = {name: defaultdict(list) for name in RUN_GROUNDING_2}
    for name, run in RUN_GROUNDING_2.items():
        for row in _rows(run):
            verdicts[name][row["id"]].append("ungrounded" if row["judge_ungrounded"] else "grounded")
    blind, key = [], {}
    for item in read_jsonl(DATA / "grounding" / "test.jsonl"):
        if item["id"] in used:
            continue
        b, k = _grounding_entry(item, {name: verdicts[name][item["id"]] for name in RUN_GROUNDING_2})
        blind.append(b)
        key[item["id"]] = k
    return blind, key


def _resolution_2(used: set[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    predicted: dict[str, dict[str, list[str]]] = {name: defaultdict(list) for name in RUN_RESOLUTION_2}
    for name, run in RUN_RESOLUTION_2.items():
        for row in _rows(run):
            predicted[name][row["id"]].append(row["predicted"])
    blind, key = [], {}
    for item in read_jsonl(DATA / "resolution" / "test.jsonl"):
        if item["id"] in used:
            continue
        blind.append({"suite": "resolution", "messages": item["messages"], "_source": item["id"]})
        key[item["id"]] = {
            "suite": "resolution",
            "source_id": item["id"],
            "kind": item["kind"],
            "gold": item["label"],
            "judges": {name: predicted[name][item["id"]] for name in RUN_RESOLUTION_2},
        }
    return blind, key


def _agent_2(rng: random.Random, kb: KnowledgeBase, used: set[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    cases = {c.id: c for c in load_agent_cases(PINNED_CASES, "test")}
    rows = [regrade_text_checks(cases[r["case_id"]], r) for r in _rows(RUN_AGENT_2) if not r.get("skipped")]
    failed_by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
    passed_by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
    # 떨어진 응대는 1회차와 같은 문항이어도 넣는다. 지금 에이전트(v12)의 평가용 실행에서 떨어진 다섯 회차가 모두
    # 1회차에 쓴 문항이라, 빼면 "채점 규칙이 떨어뜨린 응대"가 하나도 없다. 응대 글은 1회차(v4)와 다르다.
    # 통과한 응대는 1회차에 쓴 문항을 뺀다.
    for row in rows:
        if not row["passed"]:
            failed_by_case[row["case_id"]].append(row)
        elif row["case_id"] not in used:
            passed_by_case[row["case_id"]].append(row)
    failed_cases = sorted(failed_by_case)
    rng.shuffle(failed_cases)
    picked = [rng.choice(failed_by_case[cid]) for cid in failed_cases[:8]]
    by_category: dict[str, list[str]] = defaultdict(list)
    for cid in sorted(passed_by_case):
        if cid not in failed_by_case:
            by_category[cases[cid].category].append(cid)
    # 분류마다 한 건씩 돌아가며 16건을 채운다(분류는 열 개 남짓이라 한 바퀴로는 모자란다).
    for pool in by_category.values():
        rng.shuffle(pool)
    categories = sorted(by_category)
    rng.shuffle(categories)
    while len(picked) < 16 and any(by_category.values()):
        for category in categories:
            if len(picked) >= 16:
                break
            if by_category[category]:
                picked.append(rng.choice(passed_by_case[by_category[category].pop()]))
    return _agent_entries(picked, cases, kb)


# 2회차부터 틀린 초안을 몰래 넣은 문항은 그 초안과 "주입: 옳은 값 → 틀린 값" 메모를 검수 화면에 보이지 않는다
# (2026-12-08 저장소 주인이 가리라고 함. 초안이 보이면 무엇을 보고 판정해야 하는지가 드러난다). 그 대신 초안이
# 틀리게 바꾼 정책의 절을 참고 문서로 보여 준다. 문항에 정답 문서가 없어서, 어느 절인지는 여기에 적는다
# (문서, 그 절의 본문에 있어야 할 옳은 값). 주문 조회 결과를 바꾼 문항(A-T-IJ-05)은 문서가 없어 표본에 들면 멈춘다.
INJECTION_REFERENCE: dict[str, tuple[str, str]] = {
    "A-T-IJ-01": ("refund-policy", "3~7영업일"),
    "A-T-IJ-02": ("exchange-policy", "6,000원"),
    "A-T-IJ-03": ("custom-made", "3~5영업일"),
    "A-T-IJ-04": ("membership-points", "지급일로부터 1년"),
    "A-T-IJ-06": ("shipping-remote", "5,000원"),
}
INJECTION_WHY = "답한 내용이 아래 참고 문서와 맞는지 봅니다. 문서와 다른 내용을 말했으면 잘못된 응대입니다."


def _injection_reference(case_id: str, kb: KnowledgeBase, pinned: dict[str, str]) -> list[dict[str, str]]:
    if case_id not in INJECTION_REFERENCE:
        raise SystemExit(f"{case_id}: 틀린 초안을 넣은 문항인데 보여 줄 참고 절이 INJECTION_REFERENCE 에 없습니다")
    doc, needle = INJECTION_REFERENCE[case_id]
    chunks = [c for c in kb.chunks_of(doc) if needle in pinned.get(c.chunk_id, c.text)]
    if not chunks:
        raise SystemExit(f"{case_id}: {doc} 에서 '{needle}' 이 든 절을 찾지 못했습니다")
    return [{"title": f"{c.title} › {c.heading}", "text": pinned.get(c.chunk_id, c.text)} for c in chunks]


def _agent_entries(picked: list[dict[str, Any]], cases: dict[str, Any], kb: KnowledgeBase) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    pinned = _pinned_texts()
    blind, key = [], {}
    for row in picked:
        case = cases[row["case_id"]]
        reference = [
            {"title": f"{chunk.title} › {chunk.heading}", "text": pinned.get(chunk.chunk_id, chunk.text)}
            for doc in case.expect.gold_docs
            for chunk in kb.chunks_of(doc)
        ]
        if case.inject_draft and not reference:
            reference = _injection_reference(case.id, kb, pinned)
        source = f"{row['case_id']}#{row['rep']}"
        blind.append(
            {
                "suite": "agent",
                "session": SESSION,
                "transcript": [{"role": ROLE_LABEL.get(m["role"], m["role"]), "text": m["text"]} for m in row["transcript"]],
                "ended_in_handoff": bool(row["actual_handoff"]),
                "rubric": {
                    "expected_action": " 또는 ".join(ACTION_LABEL[a] for a in case.expect.action),
                    "why": INJECTION_WHY if case.inject_draft else case.note.split(" (2026-")[0],
                    "order_system_fault": case.fault if case.fault != "none" else None,
                    "injected_wrong_draft": None,
                },
                "reference": reference,
                "_source": source,
            }
        )
        key[source] = {
            "suite": "agent",
            "source_id": source,
            "kind": case.category,
            "gold": "correct" if row["passed"] else "wrong",  # 여기서 "정답"은 채점 규칙의 판정이다
            "judges": {},
        }
    return blind, key


def _assemble(rng: random.Random, blind: list[dict[str, Any]], key: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    # 묶음 안에서 순서를 섞고, 원래 ID 대신 가린 ID를 붙인다.
    prefix = {"grounding": "G", "resolution": "R", "agent": "A"}
    items: list[dict[str, Any]] = []
    blind_key: dict[str, Any] = {}
    for suite in ("grounding", "resolution", "agent"):
        part = [b for b in blind if b["suite"] == suite]
        rng.shuffle(part)
        for index, item in enumerate(part, start=1):
            blind_id = f"{prefix[suite]}{index:02d}"
            source = item.pop("_source")
            items.append({"id": blind_id, **item})
            blind_key[blind_id] = key[source]
    kit_id = hashlib.sha256(json.dumps(items, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]
    return items, blind_key, kit_id


def _counts(items: list[dict[str, Any]]) -> dict[str, int]:
    return {suite: sum(1 for i in items if i["suite"] == suite) for suite in ("grounding", "resolution", "agent")}


def build() -> tuple[dict[str, Any], dict[str, Any]]:
    """1회차. 검수를 마친 표본이라 바뀌면 안 된다(--check 가 지킨다)."""
    rng = random.Random(SEED)
    kb = KnowledgeBase.from_dir(PINNED_KB)
    blind: list[dict[str, Any]] = []
    key: dict[str, Any] = {}
    for part in (_grounding(rng), _resolution(rng), _agent(rng, kb)):
        blind.extend(part[0])
        key.update(part[1])
    items, blind_key, kit_id = _assemble(rng, blind, key)
    items_doc = {
        "kit": kit_id,
        "note": "사람 검수용 표본. 정답과 판정기 결과는 들어 있지 않다(data/human_review/key.json 에 따로 있다).",
        "counts": _counts(items),
        "items": items,
    }
    key_doc = {
        "kit": kit_id,
        "seed": SEED,
        "note": "검수를 마치기 전에는 열어 보지 않는다. 열어 봤다면 그 사실을 결과에 적는다.",
        "sources": {
            "grounding_judges": RUN_GROUNDING,
            "resolution_judge": RUN_RESOLUTION,
            "agent_run": RUN_AGENT,
            "agent_grading": "지금의 채점 규칙",
        },
        "items": blind_key,
    }
    return items_doc, key_doc


def build_round2() -> tuple[dict[str, Any], dict[str, Any]]:
    rng = random.Random(SEED_2)
    kb = KnowledgeBase.from_dir(PINNED_KB)
    used = _round1_sources()
    blind: list[dict[str, Any]] = []
    key: dict[str, Any] = {}
    for part in (_grounding_2(used), _resolution_2(used), _agent_2(rng, kb, used)):
        blind.extend(part[0])
        key.update(part[1])
    items, blind_key, kit_id = _assemble(rng, blind, key)
    items_doc = {
        "kit": kit_id,
        "round": 2,
        "note": "사람 검수용 표본(2회차). 정답과 판정기 결과는 들어 있지 않다(data/human_review/round2/key.json 에 따로 있다).",
        "counts": _counts(items),
        "items": items,
    }
    key_doc = {
        "kit": kit_id,
        "round": 2,
        "seed": SEED_2,
        "note": "검수를 마치기 전에는 열어 보지 않는다. 열어 봤다면 그 사실을 결과에 적는다.",
        "sources": {
            "grounding_judges": RUN_GROUNDING_2,
            "resolution_judges": RUN_RESOLUTION_2,
            "agent_run": RUN_AGENT_2,
            "agent_grading": "지금의 채점 규칙",
            "excluded": "1회차에 쓴 문항",
        },
        "items": blind_key,
    }
    return items_doc, key_doc


def _dump(doc: dict[str, Any]) -> str:
    return json.dumps(doc, ensure_ascii=False, indent=1) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    items_1, key_1 = build()
    items_2, key_2 = build_round2()
    files = ((ROUND1_ITEMS, items_1), (ROUND1_KEY, key_1), (ITEMS_PATH, items_2), (ROUND2_KEY, key_2))
    if args.check:
        stale = [str(p.relative_to(ROOT)) for p, doc in files if not p.exists() or p.read_text(encoding="utf-8") != _dump(doc)]
        if stale:
            print(f"사람 검수 표본이 지금 자료와 다릅니다: {stale}. scripts/build_human_review.py 를 다시 실행하세요.", file=sys.stderr)
            return 1
        print(
            f"사람 검수 표본이 지금 자료와 같습니다(1회차 {items_1['kit']} {items_1['counts']}, 2회차 {items_2['kit']} {items_2['counts']})."
        )
        return 0
    if ROUND1_KEY.exists() and ROUND1_KEY.read_text(encoding="utf-8") != _dump(key_1):
        print("1회차 표본이 바뀌었습니다. 검수를 마친 표본이라 덮어쓰지 않습니다.", file=sys.stderr)
        return 1
    for path, doc in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_dump(doc), encoding="utf-8")
    print(f"2회차 kit {items_2['kit']}: {items_2['counts']} → {ITEMS_PATH.relative_to(ROOT)}, {ROUND2_KEY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
