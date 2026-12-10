# 과제 1\~3 재작성 기록

기준 코드 `76ff5597e158b99002d041ea8f4090e8b9637b8d` 에서 기간 검사, 대화당 응답 수, 개발 문항 5개를 다시 작성했다. 검사 원본은 [`evidence/tasks-20261129/`](evidence/tasks-20261129/) 에 있다.

## 1. 확인한 결과

| 확인 항목 | 결과 |
|---|---|
| 전체 테스트, 코드·서식·타입 검사 | 322건 통과, 검사 통과 |
| 동결 자료 | 평가용 파일 넷과 동결 기록이 원본과 같음 |
| 기간 규칙, 지표 API, 새 문항 실제 모델 평가 | 아래 2\~5절 |
| 운영 화면의 브라우저 확인 | **미확인**. JS 문법 검사만 통과 |

전체 테스트는 모델을 호출하지 않는다. 실제 모델의 답변 품질이나 화면 표시를 확인한 것이 아니다.

## 2. 과제 1 — 근거에 없는 정책 기간

### 구현 기준

- `1주 = 7일`, `2주 = 14일`, `2일 = 48시간`은 같은 값으로 비교한다. 영업일은 일수·시간과 따로 비교한다.
- 명시적인 기한·처리 기간이 근거에 없으면 강한 불일치다. 경과 시간·남은 시간은 약한 단서로 남긴다.
- 고객의 질문에 나온 기간은 근거로 인정하지 않는다.
- 달력의 `n개월`과 고정 일수의 비교는 `28n~31n일` 안이면 불확실한 비교(약한 단서)로 남긴다.

| 근거 / 답변 | 처리 |
|---|---|
| 7일 / "반품은 14일 이내" | 강한 불일치 |
| 7일 / "3일이 지났으니 아직 4일 남았습니다" | 약한 단서 |
| 3영업일 / "5영업일이 걸리고…" | 강한 불일치 |

판정 모델을 쓸 수 없는 경로에서는 강한 불일치가 차단 근거가 된다.

### 개발용 33문항의 전후 비교

모델 호출 없이 평가했다. 틀린 답 16개 중 잡은 것은 6 → 7개(추가된 것은 `G-D-015`), 맞는 답 17개 중 막은 것은 2 → 2개다. 개발용 한 문항의 개선이며 일반적인 성능 향상이 아니다. 평가용 자료는 바꾸지 않았다.

## 3. 과제 2 — 대화당 응답 수

**정의: 대상 대화에 저장된 AI 응답 수 ÷ AI 관여 대화 수.**

- 분모는 처리 턴이 한 번 이상이거나 인계 기록이 있는 대화다. 응답 없이 바로 인계된 대화도 포함한다.
- 분자는 `role="ai"` 로 저장된 메시지다. 저장하지 않은 초안과 모델 내부 호출은 세지 않는다.
- `source` 필터는 분자·분모에 똑같이 적용한다. API 필드는 `responses.total`, `responses.conversations`, `responses.per_conversation` 이다([API 문서](api.md)).

| 조건 | API 평균 | 화면 표시 |
|---|---:|---|
| 대상 대화 없음 | `null` | `—` |
| 응답 없이 직접 인계 1건 | `0.0` | `0.00회 (0건 ÷ 1건)` |
| 저장된 응답 11개 / 대화 8개 | `1.38` | `1.38회 (11건 ÷ 8건)` |

한계: 대규모 데이터에서의 응답 시간은 측정하지 않았다.

## 4. 과제 3 — 새 문항과 채점

개발용에 작성 시나리오 5개를 추가했다. 실제 고객에게서 수집한 자료가 아니다.

| ID | 상황 | 기대 행동 |
|---|---|---|
| A-D-CU-01 | 도서산간 러그의 단순변심 반품 견적 | 답변. 환불 예상액 108,000원, 접수 실행 금지 |
| A-D-CU-02 | 처리된 무통장 환불의 입금 대기 | 답변. 마지막 응답에서 1\~2영업일 안내 |
| A-D-CU-03 | 주문을 밝히지 않은 취소 요청 | 되묻기. 대상 주문 식별 |
| A-D-CU-04 | 환불 계좌 변경 | 인계(`needs_human_review`), 본인 확인 안내 |
| A-D-CU-05 | 적립금 사용 최소 금액 | 답변. 1,000원 안내 |

새 문항이 고를 수 있는 채점 조건은 `text_scope`, `money.required/allowed`, `business_day_range`, `response_check`, `require_handoff_reason` 이다. 금액은 정수로 비교하고, 부정된 금액("108,000원이 아니라 …")은 필수 금액을 채우지 않는다.

한계: 금액·기간·질문 의도 검사는 제한된 표현만 안다. 자동 채점 통과만으로 답변 전체가 맞다고 볼 수 없다.

## 5. 실제 모델 실행과 원본 보관

새 문항 5개를 3회씩 실제 모델로 실행해 15회 모두 자동 채점을 통과했다(사람 검수 결과가 아니다). 원본은 [`eval_results/runs/20261129-142958-802542-agent-dev-customer-cases/`](../eval_results/runs/20261129-142958-802542-agent-dev-customer-cases/) 에 있다.

```bash
python scripts/validate_eval_data.py
python scripts/run_customer_cases.py              # CU01~CU05 를 3회씩 호출한다. 비용이 든다
python scripts/run_customer_cases.py --verify 실행폴더
python -m batondesk.evals failures 실행폴더
```

- 출력 폴더는 `eval_results/runs/시각-agent-dev-customer-cases/` 이고 있는 폴더는 덮어쓰지 않는다.
- 종료 코드는 전부 통과 0, 채점 실패 2, 실행 오류·불완전한 기록 1이다. `complete=true` 는 15회가 모두 채점됐다는 뜻이지 전부 정답이라는 뜻이 아니다.

## 6. 직접 재현할 명령

```bash
python -m pytest
python -m ruff check .
python -m ruff format --check .
python -m mypy src/batondesk
python -m batondesk.evals check-frozen
python scripts/gen_api_doc.py --check
python -m batondesk.evals grounding --split dev --rules-only --engine rule --out /tmp/grounding-rewrite
BATONDESK_LLM_MODE=scripted batondesk serve --port 8010
```

`grounding` 명령에는 출력 폴더 덮어쓰기 방지가 없으므로 `--out` 에 새 경로를 준다. 화면은 `http://localhost:8010/ops` 의 「개요 → 대화와 응답」에서 본다. 브라우저 점검 스크립트는 `tests/e2e/ui_response_metric.js` 다.
