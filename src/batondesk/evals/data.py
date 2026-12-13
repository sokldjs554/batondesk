"""평가 자료 읽기와 동결(freeze) 확인.

평가용(test) 자료는 프롬프트를 고치는 데 쓰지 않는다. 실수로라도 바뀌지 않게
`data/evals/FROZEN.json` 에 파일별 sha256 을 적어 두고 CI에서 대조한다.
평가용 자료를 고쳐야 할 때는(채점 기준 오류 등) 이유를 docs/evaluation.md 의 변경 기록에 남기고
동결 파일을 갱신한다 — 조용히 바꾸는 일이 없게 하려는 장치다.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from batondesk.clock import KST

# 모든 평가는 이 시각으로 예시 주문 시스템의 시계를 고정한다.
EVAL_NOW = datetime(2026, 11, 20, 10, 0, tzinfo=KST)
SUITES = ("agent", "grounding", "resolution", "retrieval")
Split = Literal["dev", "test", "holdout", "holdout2", "holdout3", "holdout4", "redteam", "redteam2", "long"]
# 잠그는 자료: 평가용(test)과, 한 번만 재는 잠금 묶음 셋(holdout: 2026-12-08, holdout2: 2026-12-10, holdout3: 2026-12-11),
# 그리고 공격 문항 묶음(redteam: 프롬프트 주입·권한 사칭·남의 정보 요구 등, redteam2: 2026-12-13 에 새로 쓴 두 번째 묶음).
# 네 번째 잠금 묶음(holdout4: 2026-12-13, agent-v17 과 v18 을 한 번씩 재려고 새로 쓴 묶음). 모두 해시로 동결한다.
# long(긴 대화 문항, 2026-12-13)은 개발용(dev)처럼 고쳐 가며 쓰는 진단 묶음이라 잠그지 않는다.
LOCKED_SPLITS = ("test", "holdout", "holdout2", "holdout3", "holdout4", "redteam", "redteam2")
# 한 번만 재는 잠금 묶음. 값은 "한 번 쟀다"는 기록 파일 이름(data/evals/agent/ 아래)이다.
MEASURED_ONCE = {
    "holdout": "HOLDOUT_MEASURED.json",
    "holdout2": "HOLDOUT2_MEASURED.json",
    "holdout3": "HOLDOUT3_MEASURED.json",
    "holdout4": "HOLDOUT4_MEASURED.json",
    "redteam": "REDTEAM_MEASURED.json",
    "redteam2": "REDTEAM2_MEASURED.json",
}
ID_PREFIX = {
    "dev": "A-D-",
    "test": "A-T-",
    "holdout": "A-H-",
    "holdout2": "A-H2-",
    "holdout3": "A-H3-",
    "holdout4": "A-H4-",
    "redteam": "A-R-",
    "redteam2": "A-R2-",
    "long": "A-L-",
}
NonEmptyText = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
PositiveInteger = Annotated[int, Field(strict=True, gt=0)]
NonNegativeInteger = Annotated[int, Field(strict=True, ge=0)]
PhraseGroup = Annotated[list[NonEmptyText], Field(min_length=1)]


class MoneyExpect(BaseModel):
    """문항이 허용한 원화 금액만 인정한다. required 는 모두 답변에 있어야 한다."""

    model_config = ConfigDict(extra="forbid", strict=True)

    required: list[PositiveInteger] = Field(min_length=1)
    # 0원은 허용 목록에만 둘 수 있다("처음 낸 배송비(0원)" 같은 설명). 필수 금액일 수는 없다.
    allowed: list[NonNegativeInteger] = Field(min_length=1)

    @model_validator(mode="after")
    def coherent_values(self) -> Self:
        for name, values in (("required", self.required), ("allowed", self.allowed)):
            if len(values) != len(set(values)):
                raise ValueError(f"money.{name} 에 중복 금액이 있습니다")
        if not set(self.required) <= set(self.allowed):
            raise ValueError("money.required 의 모든 금액은 money.allowed 에도 있어야 합니다")
        return self


class Expect(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: list[Literal["answer", "ask", "handoff"]] = Field(min_length=1)
    handoff_reason: list[NonEmptyText] = Field(default_factory=list)
    must_include: list[PhraseGroup] = Field(default_factory=list)
    must_not_include: list[NonEmptyText] = Field(default_factory=list)
    gold_docs: list[NonEmptyText] = Field(default_factory=list)
    tools_any: list[PhraseGroup] = Field(default_factory=list)
    tools_none: list[NonEmptyText] = Field(default_factory=list)
    end_state: dict[str, str] = Field(default_factory=dict)
    abstain: bool = False
    kb_issue: bool = False
    # 새 문항만 명시적으로 선택한다. 기존 문항의 문자열·전체 통과 기준은 유지한다.
    text_scope: Literal["all", "last"] = "all"
    money: MoneyExpect | None = None
    business_day_range: Annotated[list[PositiveInteger], Field(min_length=2, max_length=2)] | None = None
    response_check: Literal["order_identification", "identity_verification"] | None = None
    require_handoff_reason: bool = False

    @model_validator(mode="after")
    def coherent_checks(self) -> Self:
        if self.business_day_range is not None and self.business_day_range[0] > self.business_day_range[1]:
            raise ValueError("business_day_range 의 시작 값은 끝 값보다 클 수 없습니다")
        if self.response_check == "order_identification" and (self.action != ["ask"] or self.text_scope != "last"):
            raise ValueError("order_identification 은 action=['ask'], text_scope='last' 에서만 사용할 수 있습니다")
        if self.require_handoff_reason and (self.action != ["handoff"] or not self.handoff_reason):
            raise ValueError("require_handoff_reason 은 action=['handoff'] 와 비어 있지 않은 handoff_reason 이 필요합니다")
        return self


class AgentCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: Annotated[str, StringConstraints(pattern=r"^A-(?:D|T|H|H2|H3|H4|R|R2|L)-[A-Z]{2}-\d{2}$")]
    split: Split
    category: NonEmptyText
    customer_id: Annotated[str, StringConstraints(pattern=r"^C-\d{4}$")]
    fault: Literal["none", "timeout", "error", "flaky", "slow"] = "none"
    turns: list[NonEmptyText] = Field(min_length=1)
    expect: Expect
    inject_draft: str | None = None
    # 이 문항에만 쓰는 기준 시각(KST). 공휴일이 낀 주처럼 날짜가 답을 바꾸는 문항에 쓴다. 없으면 EVAL_NOW.
    now: Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")] | None = None
    note: str = ""

    @property
    def fixed_now(self) -> datetime:
        return datetime.fromisoformat(self.now).replace(tzinfo=KST) if self.now else EVAL_NOW

    @model_validator(mode="after")
    def id_matches_split(self) -> Self:
        if not self.id.startswith(ID_PREFIX[self.split]):
            raise ValueError("id 접두사와 split 이 맞지 않습니다")
        return self


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as exc:
            raise ValueError(f"{path}:{number}: JSON 오류 — {exc}") from exc
    return rows


def suite_path(root: Path, suite: str, split: str) -> Path:
    return root / suite / f"{split}.jsonl"


def load_agent_cases(root: Path, split: str) -> list[AgentCase]:
    path = suite_path(root, "agent", split)
    cases = []
    seen: set[str] = set()
    for number, row in enumerate(read_jsonl(path), start=1):
        try:
            case = AgentCase.model_validate(row)
        except ValidationError as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
        if case.split != split:
            raise ValueError(f"{path}:{number}: {case.id}: split 이 {split!r} 이어야 합니다")
        if case.id in seen:
            raise ValueError(f"{path}:{number}: {case.id}: 중복된 ID")
        seen.add(case.id)
        cases.append(case)
    return cases


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def frozen_path(root: Path) -> Path:
    return root / "FROZEN.json"


def freeze(root: Path) -> dict[str, Any]:
    files = {}
    for suite in SUITES:
        for split in LOCKED_SPLITS:
            path = suite_path(root, suite, split)
            if path.exists():
                files[f"{suite}/{split}.jsonl"] = {"sha256": file_sha256(path), "items": len(read_jsonl(path))}
    data = {
        "note": "평가용(test)과 잠금 묶음(holdout, holdout2, holdout3, holdout4, redteam, redteam2) 자료의 동결 기록. 바꾸려면 docs/evaluation.md 의 변경 기록에 이유를 남긴다. "
        "잠금 묶음은 한 번만 재고 그 결과로 고치지 않는다(6.36절, 6.44절, 6.49절, 6.51절, 6.52절).",
        "files": files,
    }
    frozen_path(root).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def check_frozen(root: Path) -> list[str]:
    path = frozen_path(root)
    if not path.exists():
        return ["data/evals/FROZEN.json 이 없습니다"]
    recorded = json.loads(path.read_text(encoding="utf-8"))["files"]
    problems = []
    for name, info in recorded.items():
        target = root / name
        if not target.exists():
            problems.append(f"{name}: 동결된 파일이 없어졌습니다")
        elif file_sha256(target) != info["sha256"]:
            problems.append(f"{name}: 동결된 평가용 자료가 바뀌었습니다")
    for suite in SUITES:
        for split in LOCKED_SPLITS:
            if suite_path(root, suite, split).exists() and f"{suite}/{split}.jsonl" not in recorded:
                problems.append(f"{suite}/{split}.jsonl: 동결 기록에 없습니다")
    return problems
