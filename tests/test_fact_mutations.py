"""근거 규칙 검사의 변이 시험: 지식 문서의 실제 문장에서 금액·기간 하나만 바꿔 넣고 규칙이 무엇을 하는지 센다.

규칙(checks/facts.py)은 먼저 값 집합으로 대조한다: 답의 값이 근거 어디에도 없으면 걸린다.
- 금액·날짜·정책 기간·경과 조건("48시간이 지나면")을 바꾸면 규칙만으로 막힌다(hard).
- 경과를 말하는 기간처럼 확실하지 않은 것은 표시만 하고(soft) 모델 판정에 맡긴다. 답(answer)은 늘 모델 판정을 받는다.
- 바꾼 값이 같은 문서의 다른 곳에 있으면(간편결제 1~3영업일 ↔ 계좌이체 1~2영업일) 값 집합으로는 보이지 않는다.
  이때는 값이 든 절의 낱말을 근거의 절과 맞춰 보고, 근거에서 다른 대상에 붙은 값이면 표시한다(soft, FactFlag.note).
이 시험은 그 수가 나빠지지 않는지, 바뀌지 않은 원문은 하나도 걸리지 않는지를 본다.
"""

from __future__ import annotations

import re
from pathlib import Path

from batondesk.checks.facts import check_facts, extract_facts

KB = Path(__file__).resolve().parents[1] / "kb"
AMOUNT = re.compile(r"(\d{1,3}(?:,\d{3})+|\d+)(?=원)")
DURATION = re.compile(r"(\d+)(?=일|영업일|시간|개월)")
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def _mutants() -> list[tuple[str, str, str, str]]:
    """(문서, 원문 문장, 바꾼 문장, 문서 본문)"""
    out = []
    for path in sorted(KB.glob("*.md")):
        body = path.read_text(encoding="utf-8").split("---", 2)[-1]
        for raw in SENTENCE.split(body):
            sentence = raw.strip()
            if not sentence or sentence.startswith("#"):
                continue
            for pattern, bump in ((AMOUNT, lambda n: f"{n + 1000:,}"), (DURATION, lambda n: str(n + 1))):
                for m in pattern.finditer(sentence):
                    value = int(m.group(1).replace(",", ""))
                    out.append((path.name, sentence, sentence[: m.start(1)] + bump(value) + sentence[m.end(1) :], body))
    return out


def test_unchanged_policy_sentences_are_never_flagged() -> None:
    sentences = {(name, original, body) for name, original, _, body in _mutants()}
    assert sentences
    assert [(n, s) for n, s, body in sentences if check_facts(s, [(body, False)])] == []


def test_changed_amounts_and_durations_are_blocked_or_sent_to_the_judge() -> None:
    hard = soft = misplaced = unseen = 0
    for _name, _original, mutant, body in _mutants():
        flags = check_facts(mutant, [(body, False)])
        if any(f.hard for f in flags):
            hard += 1
        elif flags:
            soft += 1
            misplaced += all(f.note for f in flags)
        else:
            unseen += 1
            # 규칙이 못 본 변이는 바꾼 값이 같은 문서에 이미 있는 경우뿐이어야 한다.
            assert set(extract_facts(mutant)) <= set(extract_facts(body)) | _duration_facts(body), mutant
    # 2026-12-11 기준: 변이 57개 중 규칙만으로 막음 45, 모델 판정으로 넘김 12(그중 3은 근거에서 다른 대상에 붙은 값), 규칙이 못 봄 0.
    # 지식 문서가 바뀌면 다시 센다.
    assert hard + soft + unseen == 57 and hard >= 45 and unseen == 0
    assert misplaced == 3


def _duration_facts(body: str) -> set[str]:
    return {k for k in extract_facts(body) if k.startswith("dur:")}
