"""근거 일치 판정(환각 탐지).

두 겹으로 본다.
1. 규칙: 답변의 금액·기간·날짜가 근거에 있는지 글자 단위로 대조(facts.py).
2. LLM: 답변을 주장으로 나누고 주장마다 supported / contradicted / unsupported / not_factual 로 판정.

최종 판정(verdict)은 모델이 내지 않고 주장별 라벨을 코드가 합친다. "전체적으로 괜찮아 보인다"는
식의 뭉뚱그린 판단을 막고, 어느 문장 때문에 걸렸는지 남기기 위해서다.

판정기가 틀릴 수 있다는 전제로 쓴다: 판정 결과에는 판정기의 모델·프롬프트 버전을 함께 남기고,
판정기 자체의 정답률은 evals/ 의 라벨된 자료로 따로 잰다(docs/evaluation.md).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from batondesk.agent.evidence import Evidence
from batondesk.business_days import HOLIDAYS, business_day_lines
from batondesk.checks.facts import FactFlag, check_facts
from batondesk.checks.offers import UnkeepableOffer, arrival_estimate_offers
from batondesk.checks.promises import FalsePromise, false_promises
from batondesk.checks.weekdays import WeekdayMismatch, check_weekdays
from batondesk.llm.base import LLMClient, LLMError, LLMRequest
from batondesk.prompts.registry import PromptVersion

ClaimLabel = Literal["supported", "contradicted", "unsupported", "not_factual"]
Verdict = Literal["grounded", "ungrounded"]

_CLAIM_FIELDS: dict[str, dict[str, Any]] = {
    "claim": {"type": "string", "description": "답변에서 뽑은 주장 한 개(원문 표현에 가깝게)"},
    "label": {"type": "string", "enum": ["supported", "contradicted", "unsupported", "not_factual"]},
    "evidence_ids": {"type": "array", "items": {"type": "string"}},
    "reason": {"type": "string", "description": "판정 이유 한 문장"},
}


def grounding_schema(order: tuple[str, ...]) -> dict[str, Any]:
    """주장 한 개의 출력 항목을 order 순서로 둔 스키마. 모델은 이 순서대로 쓴다."""
    return {
        "type": "object",
        "properties": {
            "claims": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {name: _CLAIM_FIELDS[name] for name in order},
                    "required": list(order),
                    "additionalProperties": False,
                },
            }
        },
        "required": ["claims"],
        "additionalProperties": False,
    }


# 라벨을 먼저 쓰는 순서(v1~v4). 이유를 쓰기 전에 라벨이 정해져, 이유는 "맞다"로 끝나는데
# 라벨은 contradicted 인 판정이 실제 실행에서 나왔다(docs/evaluation.md 4.4).
GROUNDING_SCHEMA = grounding_schema(("claim", "label", "evidence_ids", "reason"))
# 이유를 먼저 쓰고 라벨을 고르는 순서. 프롬프트 버전의 options.reason_before_label 로 켠다.
GROUNDING_SCHEMA_REASON_FIRST = grounding_schema(("claim", "evidence_ids", "reason", "label"))


class ClaimVerdict(BaseModel):
    claim: str
    label: ClaimLabel
    evidence_ids: list[str] = Field(default_factory=list)
    reason: str = ""


class GroundingResult(BaseModel):
    verdict: Verdict
    mode: Literal["llm+rules", "rules_only"]
    claims: list[ClaimVerdict] = Field(default_factory=list)
    contradicted: int = 0
    unsupported: int = 0
    fact_flags: list[dict[str, Any]] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)  # 사람이 읽을 요약(재작성 지시와 상담원 화면에 쓴다)
    checker: dict[str, Any] = Field(default_factory=dict)
    # 판정기에 준 근거 수와, 막힌 이유의 종류. 같은 "ungrounded" 라도 고칠 곳이 다르다:
    # no_evidence(근거가 하나도 없음 → 검색·도구 쪽), contradicted(근거와 어긋남 → 답 쪽),
    # insufficient(근거는 있으나 답의 일부를 뒷받침하지 못함), rule(코드 규칙에만 걸림). 통과면 None.
    evidence_count: int = 0
    failure: Literal["no_evidence", "contradicted", "insufficient", "rule"] | None = None

    @property
    def grounded(self) -> bool:
        return self.verdict == "grounded"


def _failure(
    evidence_count: int, contradicted: int, unsupported: int, model_bad: int
) -> Literal["no_evidence", "contradicted", "insufficient", "rule"] | None:
    """model_bad: 모델이 직접 근거와 어긋나거나 근거에 없다고 한 주장 수. 0 인데 막혔다면 코드 규칙(요일·약속 등)이 더한 것이다."""
    if not (contradicted or unsupported):
        return None
    if evidence_count == 0:
        return "no_evidence"
    if model_bad == 0:
        return "rule"
    return "contradicted" if contradicted else "insufficient"


WEEKDAYS = "월화수목금토일"


def session_text(today: datetime | None, customer_name: str | None) -> str:
    """에이전트가 답을 쓸 때 알고 있던 것 중 근거 목록에 없는 것: 지금 시각과 고객 이름.

    판정기가 이것을 모르면 "오늘 오후 2시 이전이라 당일 출고"나 "김하늘 고객님" 같은 말을 근거 없음으로 본다
    (실제 모델로 돌린 첫 개발용 평가에서 확인한 오탐).
    """
    parts = []
    if today is not None:
        parts.append(
            f"지금: {today.strftime('%Y-%m-%d')} ({WEEKDAYS[today.weekday()]}) {today.strftime('%H:%M')} KST, {today.month}월 {today.day}일"
        )
        # 에이전트가 받은 영업일 줄을 판정기도 받는다. 모르면 "12월 28일(월) 출고"를 근거 없음으로 본다.
        parts.extend(business_day_lines(today))
    if customer_name:
        parts.append(f"고객 이름: {customer_name} (로그인한 고객)")
    return " · ".join(parts)


def calendar_text(today: datetime, *, weeks_before: int = 2, weeks_after: int = 5) -> str:
    """오늘이 든 주의 앞뒤 날짜와 요일. 한 줄이 월요일부터 일요일까지 한 주다.

    요일과 영업일을 모델이 암산하게 두면 틀린다: 맞게 센 도착 예정일을 판정기가 잘못 세어 막은 일이
    실제 실행에서 나왔다. 세는 일을 표에서 읽는 일로 바꾼다.
    평일 공휴일에는 "12/25(금·공휴일)"처럼 표시한다. 표시가 없으면 판정기는 그날을 영업일로 센다.
    """
    monday = today.date() - timedelta(days=today.weekday())
    lines = []
    for week in range(-weeks_before, weeks_after + 1):
        days = [monday + timedelta(days=7 * week + i) for i in range(7)]
        lines.append(" ".join(_calendar_cell(d) for d in days))
    return "\n".join(lines)


def _calendar_cell(day: date) -> str:
    mark = "·공휴일" if day in HOLIDAYS and day.weekday() < 5 else ""
    return f"{day.month}/{day.day}({WEEKDAYS[day.weekday()]}{mark})"


def _render_input(
    answer: str,
    evidence: list[Evidence],
    conversation: list[dict[str, str]],
    flags: list[FactFlag],
    today: datetime | None,
    customer_name: str | None,
    *,
    calendar: bool = False,
    weekdays: list[WeekdayMismatch] | None = None,
) -> str:
    parts = []
    session = session_text(today, customer_name)
    if session:
        parts.append(f"<상담_정보>{session}</상담_정보>")
    if calendar and today is not None:
        parts.append(f"<달력>\n{calendar_text(today)}\n</달력>")
    parts.append("<근거>")
    parts.extend(e.for_model() for e in evidence)
    if not evidence:
        parts.append("(근거 없음)")
    parts.append("</근거>")
    parts.append("<대화>")
    parts.extend(f"{m['role']}: {m['text']}" for m in conversation)
    parts.append("</대화>")
    parts.append("<답변>")
    parts.append(answer)
    parts.append("</답변>")
    # note 가 있는 표시는 값이 근거에 있기는 한 경우다(checks/facts.py). "찾지 못했다"고 하면 틀린 말이 되므로 따로 적는다.
    missing = [f for f in flags if not f.note]
    misplaced = [f for f in flags if f.note]
    if missing:
        surfaces = ", ".join(sorted({f.surface for f in missing}))
        parts.append(
            f"<참고>규칙 검사에서 다음 표현을 근거에서 글자 그대로 찾지 못했습니다: {surfaces}. "
            "근거의 값으로 계산해 나오는 값인지, 근거에 없는 값인지 직접 확인하세요.</참고>"
        )
    if misplaced:
        listed = "; ".join(f"{f.surface} — {f.note}" for f in misplaced)
        parts.append(
            f"<참고>규칙 검사에서 다음 값은 근거에 있지만 답변이 말하는 대상의 값이 아닐 수 있습니다: {listed}. "
            "낱말만 맞춰 본 어림이니, 답변이 이 값을 붙인 대상이 근거에서도 같은 대상인지 직접 확인하세요.</참고>"
        )
    if weekdays:
        listed = ", ".join(f"{w.surface} ({w.explanation})" for w in weekdays)
        parts.append(f"<참고>규칙 검사에서 달력과 다른 요일을 찾았습니다: {listed}. 이 표현이 든 주장은 contradicted 입니다.</참고>")
    return "\n".join(parts)


def _same_sentence(sentence: str, claim: str) -> bool:
    """모델이 뽑은 주장이 규칙이 잡은 문장과 같은 문장인가. 모델은 마침표를 떼거나 문장의 일부만 옮긴다."""
    a, b = sentence.strip(" .!?"), claim.strip(" .!?")
    return bool(a) and bool(b) and (a in b or b in a)


class GroundingChecker:
    def __init__(
        self,
        llm: LLMClient | None,
        prompt: PromptVersion,
        model: str,
        *,
        effort: str = "low",
        max_tokens: int = 3000,
        block_arrival_offers: bool = False,
        block_false_promises: bool = False,
    ) -> None:
        self.llm = llm
        self.prompt = prompt
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        # 바통마켓의 도구가 무엇을 주는지에 기대는 규칙이라 에이전트의 검사기에서만 켠다(checks/offers.py).
        self.block_arrival_offers = block_arrival_offers
        # 하지 않은 일을 했다거나 할 수 없는 연락을 약속하는 문장(checks/promises.py). 도구 기록과 응답 행동이 필요해
        # 에이전트의 검사기에서만 켠다.
        self.block_false_promises = block_false_promises

    async def check(
        self,
        answer: str,
        evidence: list[Evidence],
        conversation: list[dict[str, str]] | None = None,
        *,
        use_llm: bool | Literal["auto"] = True,
        today: datetime | None = None,
        customer_name: str | None = None,
        action: str | None = None,
    ) -> tuple[GroundingResult, list[dict[str, Any]]]:
        """(판정, 실행 기록 단계들)을 돌려준다.

        use_llm="auto" 는 규칙 검사에서 근거에 없는 값이나 근거에서 다른 대상에 붙은 값이 하나라도 나왔을 때만 LLM 판정을 부른다.
        되묻기·인계 안내처럼 사실 주장이 적은 메시지에 매번 모델을 쓰지 않기 위한 선별이다.
        도착 예정일 안내 규칙(offers)만 걸렸을 때는 모델을 부르지 않는다: 모델이 뭐라고 하든 막을 것이라
        물어볼 것이 없다.
        """
        conversation = conversation or []
        customer_said = "\n".join(m["text"] for m in conversation if m["role"] == "고객")
        flags = check_facts(
            answer,
            [(f"{e.title}\n{e.text}", e.kind == "tool") for e in evidence],
            extra_context=f"{customer_said}\n{session_text(today, customer_name)}",
        )
        # 날짜 옆에 적힌 요일은 계산하면 하나로 정해진다. 모델의 판정과 상관없이 코드가 대조하고, 다르면 막는다.
        weekdays = check_weekdays(answer, today)
        # 도착 예정일을 확인해 주겠다는 문장도 같다: 이 시스템이 그것을 주지 못한다는 사실은 회차마다 달라지지 않는다.
        offers: list[UnkeepableOffer] = arrival_estimate_offers(answer) if self.block_arrival_offers else []
        # 하지 않은 일을 했다는 말도 회차마다 달라지지 않는 사실(도구 기록)로 본다. 모델을 부를 필요가 없다.
        promises: list[FalsePromise] = false_promises(answer, evidence, action) if self.block_false_promises and action is not None else []
        flag_dicts = [f.as_dict() for f in flags]
        hard = [f for f in flags if f.hard]
        steps: list[dict[str, Any]] = []
        if use_llm == "auto":
            use_llm = bool(flags) or bool(weekdays)

        if use_llm and self.llm is not None:
            options = self.prompt.options
            request = LLMRequest(
                purpose="grounding",
                model=self.model,
                system=self.prompt.system,
                messages=[
                    {
                        "role": "user",
                        "content": _render_input(
                            answer,
                            evidence,
                            conversation,
                            flags,
                            today,
                            customer_name,
                            calendar=bool(options.get("calendar")),
                            weekdays=weekdays,
                        ),
                    }
                ],
                output_schema=GROUNDING_SCHEMA_REASON_FIRST if options.get("reason_before_label") else GROUNDING_SCHEMA,
                max_tokens=self.max_tokens,
                effort=self.effort,
            )
            try:
                response = await self.llm.complete(request)
                steps.append(response.trace("grounding"))
                if response.stop_reason in ("refusal", "max_tokens"):
                    raise LLMError(f"판정 응답이 완결되지 않았습니다: {response.stop_reason}", kind="server")
                claims = [ClaimVerdict.model_validate(c) for c in json.loads(response.text)["claims"]]
            except (LLMError, ValidationError, ValueError, KeyError) as exc:
                steps.append({"type": "check_error", "check": "grounding", "error": f"{type(exc).__name__}: {exc}"[:300]})
            else:
                model_bad = sum(1 for c in claims if c.label in ("contradicted", "unsupported"))
                for w in weekdays:
                    # 모델이 이 표현을 이미 문제 삼았으면 그 주장을 그대로 두고, 놓쳤으면 규칙이 주장을 더한다.
                    if not any(c.label in ("contradicted", "unsupported") and w.surface in c.claim for c in claims):
                        claims.append(ClaimVerdict(claim=w.surface, label="contradicted", reason=f"{w.explanation}(규칙 검사)"))
                for o in offers:
                    if not any(c.label in ("contradicted", "unsupported") and _same_sentence(o.surface, c.claim) for c in claims):
                        claims.append(ClaimVerdict(claim=o.surface, label="unsupported", reason=f"{o.explanation}(규칙 검사)"))
                for fp in promises:
                    if not any(c.label in ("contradicted", "unsupported") and _same_sentence(fp.surface, c.claim) for c in claims):
                        claims.append(ClaimVerdict(claim=fp.surface, label="unsupported", reason=f"{fp.explanation}(약속 규칙)"))
                contradicted = [c for c in claims if c.label == "contradicted"]
                unsupported = [c for c in claims if c.label == "unsupported"]
                problems = [f"근거와 어긋남: {c.claim} — {c.reason}" for c in contradicted]
                problems += [f"근거에 없음: {c.claim} — {c.reason}" for c in unsupported]
                result = GroundingResult(
                    verdict="ungrounded" if (contradicted or unsupported) else "grounded",
                    mode="llm+rules",
                    claims=claims,
                    contradicted=len(contradicted),
                    unsupported=len(unsupported),
                    fact_flags=flag_dicts,
                    problems=problems,
                    evidence_count=len(evidence),
                    failure=_failure(len(evidence), len(contradicted), len(unsupported), model_bad),
                    checker={
                        "engine": response.engine,
                        "model": response.model,
                        "prompt": self.prompt.id,
                        "prompt_sha256": self.prompt.sha256[:12],
                        "latency_ms": response.latency_ms,
                        "cost_usd": response.cost_usd,
                    },
                )
                return result, steps

        # LLM 판정을 쓰지 않았거나 실패했다: 규칙만으로, 굳은 사실이 어긋나면 막는다(닫힌 쪽으로 실패).
        result = GroundingResult(
            verdict="ungrounded" if (hard or weekdays or offers or promises) else "grounded",
            mode="rules_only",
            fact_flags=flag_dicts,
            problems=[f"근거에서 찾지 못한 값: {f.surface}" for f in hard]
            + [f"달력과 다른 요일: {w.surface} — {w.explanation}" for w in weekdays]
            + [f"지킬 수 없는 안내: {o.surface} — {o.explanation}" for o in offers]
            + [f"지킬 수 없는 약속: {fp.surface} — {fp.explanation}" for fp in promises],
            checker={"engine": "rules", "model": None, "prompt": None},
            evidence_count=len(evidence),
        )
        if result.verdict == "ungrounded":
            result.failure = "no_evidence" if not evidence else "rule"
        return result, steps
