# API 설명

> 모든 주문·고객·정책 데이터는 가상의 예시 쇼핑몰 "바통마켓"의 **예시 데이터**입니다. 대화를 시작하려면 로그인해야 합니다. 판정·검색 API 와 저장된 예시 기록은 로그인 없이 씁니다.

- 대화형 문서(Swagger): 서버의 `/api-docs`, 예시 주문 시스템은 `/example-commerce/docs`. 서버의 `/docs` 는 이 글을 포함한 문서 사이트다
- 아래 표는 `python scripts/gen_api_doc.py` 가 앱의 OpenAPI 스키마에서 만들어 넣는다. CI가 표와 코드가 같은지 확인한다.

## 먼저 해 볼 것

API 목록을 읽기 전에 두 가지를 불러 보면 이 서버가 무엇을 하는지 알 수 있다.

### 1. 정책은 7일인데 답은 14일이라고 할 때

근거 판정 API 는 답변과 근거를 받아 답이 근거와 맞는지 돌려준다. 에이전트가 고객에게 답을 보내기 전에 거치는 검사와 같은 것이다.

- **실행 조건**: 아래 그대로 공개 데모에 보내면 된다. `"use_llm": false` 는 모델을 부르지 않고 규칙 대조(금액·날짜·기간)만 하게 한다. 키가 필요 없고 비용이 들지 않는다. 데모 서버가 쉬고 있었다면 첫 응답까지 1분쯤 걸린다. 내 컴퓨터에서 띄웠다면 `BASE=http://localhost:8000`.

```bash
BASE=https://batondesk.onrender.com

curl -s -X POST $BASE/v1/checks/grounding -H 'content-type: application/json' -d '{
  "answer": "반품은 14일 이내에 가능하고 배송비는 3,000원입니다.",
  "evidence": [{"id": "K1", "text": "받은 날부터 7일 이내에 반품을 신청할 수 있습니다. 반품 배송비는 3,000원입니다."}],
  "today": "2026-11-20",
  "use_llm": false
}'
```

- **돌아오는 것** (2026-12-08 에 공개 데모와 로컬에서 받은 그대로):

```json
{
  "verdict": "ungrounded",
  "mode": "rules_only",
  "claims": [],
  "contradicted": 0,
  "unsupported": 0,
  "fact_flags": [{"fact": "dur:14d", "kind": "dur", "surface": "14일", "hard": true}],
  "problems": ["근거에서 찾지 못한 값: 14일"],
  "checker": {"engine": "rules", "model": null, "prompt": null},
  "evidence_count": 1,
  "failure": "rule"
}
```

- 읽는 법: `verdict` 가 `ungrounded` 면 에이전트는 이 답을 고객에게 보내지 않고 다시 쓰게 한다. `problems` 가 그 이유다. 3,000원은 근거에 있어 걸리지 않았다.
- `failure` 는 막힌 이유의 종류다(2026-12-08 부터). `no_evidence` 근거를 하나도 받지 못함(검색·도구 쪽을 볼 것), `contradicted` 근거와 어긋남, `insufficient` 근거는 있으나 답의 일부를 뒷받침하지 못함, `rule` 모델 판정 없이 코드 규칙(금액·기간·요일·약속)에만 걸림. 통과면 `null`. `evidence_count` 는 받은 근거 수다.
- 답을 "반품은 받은 날부터 7일 이내에 신청할 수 있고 배송비는 3,000원입니다."로 바꿔 보내면 `"verdict": "grounded"`, `"fact_flags": []` 가 온다.
- `"use_llm": false` 를 빼면 모델이 답을 주장 단위로 나눠 판정한다. `mode` 가 `llm+rules` 로 오고 `claims` 에 주장마다 `supported` / `contradicted` / `unsupported` 가 붙는다. 공개 데모에서는 실제 모델을 부르므로 하루 비용 상한에 닿으면 429 가 온다.
- 규칙 대조가 보는 것은 숫자로 적힌 값이다. 숫자가 없는 틀린 문장("반품은 언제든 가능합니다")은 모델 판정이 있어야 잡힌다.

### 2. 대화 한 번

- **실행 조건**: 공개 데모는 실제 모델(`claude-haiku-5-5`)로 답하고 하루 비용 상한이 있다. 키 없이 내 컴퓨터에서 보려면 `BATONDESK_LLM_MODE=scripted batondesk serve` 로 띄운다. 그때는 규칙 엔진이 답하고 응답의 `engine` 이 `rule-engine` 으로 온다(LLM 이 아니다).

```bash
# 1) 체험 계정을 만들고 세션 토큰 받기 — 예시 고객 C-1001(김하늘)에 연결된다
TOKEN=$(curl -s -X POST $BASE/v1/auth/trial -H 'content-type: application/json' \
  -d '{"customer_id": "C-1001", "token": true}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["token"])')

# 2) 대화 시작 — 고객은 계정에 연결된 예시 고객으로 정해진다
CID=$(curl -s -X POST $BASE/v1/conversations -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')

# 3) 메시지 보내기 — 응답에 답변, 출처, 턴 요약이 온다
curl -s -X POST $BASE/v1/conversations/$CID/messages -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"text": "BM-24011 가습기를 단순변심으로 반품하면 얼마 돌려받아요?"}'
```

- **돌아오는 것**: 답변 글, 답이 인용한 근거(지식 문서의 절이나 주문 시스템 조회 결과), 근거 검사 결과, 인계 여부. 답은 근거 검사를 통과한 것만 온다.

```jsonc
{
  "standby": false,                       // true 면 상담원이 응대 중이라 AI가 답하지 않았다
  "message": {
    "role": "ai",
    "text": "…",
    "payload": {
      "action": "answer",                 // answer | ask | handoff
      "citations": [                      // 답변이 인용한 근거. kind 는 kb(지식 문서) 또는 tool(예시 주문 시스템 조회 결과)
        {"id": "T1", "kind": "tool", "title": "예시 주문 시스템 · check_return(…)", "text": "{…}", "meta": {…}}
      ],
      "grounding": "grounded",
      "engine": "anthropic"               // anthropic(실제 모델) | rule-engine(LLM 아님)
    }
  },
  "handoff": null,                        // 인계가 열렸으면 사유·요약·상태
  "turn": {"latency_ms": 0, "llm_calls": 0, "tool_calls": 0, "grounding_verdict": "grounded", "revisions": 0, "blocked_count": 0, "stage_latency_ms": {…}}
}
```

## 엔드포인트

<!-- endpoints:begin -->

### 서비스 API

**접근**

| 메서드 | 경로 | 설명 |
|---|---|---|
| `GET` | `/v1/auth/me` | 지금 누구로 보고 있는지와 할 수 있는 일 |
| `POST` | `/v1/auth/signup` | 고객 계정 만들기 |
| `POST` | `/v1/auth/trial` | 체험 계정 만들기 |
| `POST` | `/v1/auth/login` | 로그인 |
| `POST` | `/v1/auth/logout` | 로그아웃 |
| `PUT` | `/v1/auth/password` | 내 비밀번호 바꾸기 |
| `POST` | `/v1/auth/totp/setup` | 2단계 인증 설정 시작 |
| `POST` | `/v1/auth/totp/enable` | 2단계 인증 켜기 |
| `POST` | `/v1/auth/totp/disable` | 2단계 인증 끄기 |
| `PUT` | `/v1/auth/email` | 내 이메일 주소 바꾸기 |
| `POST` | `/v1/auth/password-reset/request` | 비밀번호 재설정 메일 요청 |
| `POST` | `/v1/auth/password-reset/confirm` | 메일로 받은 토큰으로 새 비밀번호 정하기 |
| `PUT` | `/v1/auth/customer` | 내 계정이 쓰는 예시 고객 바꾸기 |

**계정·감사 기록**

| 메서드 | 경로 | 설명 |
|---|---|---|
| `GET` | `/v1/accounts` | 계정 목록(관리자 전용) |
| `POST` | `/v1/accounts` | 계정 만들기(관리자 전용) |
| `PATCH` | `/v1/accounts/{account_id}` | 계정 고치기(관리자 전용) |
| `GET` | `/v1/audit` | 감사 기록(관리자 전용) |

**대화**

| 메서드 | 경로 | 설명 |
|---|---|---|
| `POST` | `/v1/conversations` | 대화 시작 |
| `GET` | `/v1/conversations` | 대화 목록 |
| `GET` | `/v1/conversations/{conversation_id}` | 대화 조회 |
| `POST` | `/v1/conversations/{conversation_id}/messages` | 고객 메시지 보내기(응답을 한 번에 받음) |
| `POST` | `/v1/conversations/{conversation_id}/messages/stream` | 고객 메시지 보내기(진행 상황을 SSE로 받음) |
| `POST` | `/v1/conversations/{conversation_id}/handoff` | 고객이 상담원 연결을 요청 |
| `POST` | `/v1/conversations/{conversation_id}/feedback` | 해결 여부 피드백 |

**상담원 인계**

| 메서드 | 경로 | 설명 |
|---|---|---|
| `GET` | `/v1/handoffs` | 인계 목록 |
| `GET` | `/v1/handoffs/{handoff_id}` | 인계 건 상세(대화·근거·도구 결과·미해결 사유) |
| `POST` | `/v1/handoffs/{handoff_id}/claim` | 상담원이 맡기 |
| `POST` | `/v1/handoffs/{handoff_id}/reply` | 상담원이 고객에게 답하기 |
| `POST` | `/v1/handoffs/{handoff_id}/resolve` | 인계 건 종료 |

**지식 검색·판정**

| 메서드 | 경로 | 설명 |
|---|---|---|
| `POST` | `/v1/kb/search` | 지식 문서 검색 |
| `GET` | `/v1/kb/documents` | 지식 문서 목록 |
| `GET` | `/v1/kb/documents/{doc_id}` | 지식 문서 한 건 |
| `POST` | `/v1/checks/grounding` | 근거 일치 판정(환각 탐지) |
| `POST` | `/v1/checks/resolution` | 대화 해결 여부 판정 |

**운영**

| 메서드 | 경로 | 설명 |
|---|---|---|
| `GET` | `/healthz` | 상태 확인 |
| `GET` | `/v1/release` | 배포된 코드·프롬프트·모델 정보 |
| `GET` | `/v1/prompts` | 프롬프트 버전 목록 |
| `GET` | `/v1/prompts/{version_id}` | 프롬프트 버전 본문 |
| `GET` | `/v1/evals` | 저장소에 커밋된 평가 결과 요약 |
| `GET` | `/v1/metrics/summary` | 운영 지표 |
| `PUT` | `/v1/review/{conversation_id}/{turn_seq}` | 검토 대기열의 처리 상태 남기기(관리자 전용) |
| `GET` | `/v1/events` | 최근 운영 이벤트(로그) |

**데모 제어**

| 메서드 | 경로 | 설명 |
|---|---|---|
| `GET` | `/v1/demo/customers` | 예시 고객과 주문 |
| `GET` | `/v1/demo/sandbox` | 예시 주문 시스템 상태 |
| `PUT` | `/v1/demo/fault` | 예시 주문 시스템 장애 재현 켜기/끄기 |
| `POST` | `/v1/demo/reset` | 예시 주문 데이터 초기화 |

**채널 연동**

| 메서드 | 경로 | 설명 |
|---|---|---|
| `POST` | `/v1/channels/webhook` | 외부 채팅 채널용 웹훅 |
| `POST` | `/v1/channels/sendbird/bot` | Sendbird Chat 봇 콜백 |

### 예시 주문 시스템 API (`/example-commerce`)

가상의 예시 시스템입니다. 에이전트의 도구가 호출하며, 실제 주문·결제와 연결되어 있지 않습니다.

**기타**

| 메서드 | 경로 | 설명 |
|---|---|---|
| `GET` | `/example-commerce/customers/{customer_id}/orders` | List Orders |
| `GET` | `/example-commerce/orders/{order_id}` | Read Order |
| `GET` | `/example-commerce/orders/{order_id}/shipment` | Read Shipment |
| `POST` | `/example-commerce/orders/{order_id}/cancel` | Cancel Order |
| `POST` | `/example-commerce/orders/{order_id}/returns` | Request Return |
| `GET` | `/example-commerce/sandbox` | Read Sandbox |
| `PUT` | `/example-commerce/sandbox/fault` | Set Fault |
| `POST` | `/example-commerce/sandbox/reset` | Reset |

<!-- endpoints:end -->

## 운영 지표: 대화당 응답 수

`GET /v1/metrics/summary`의 `responses`는 **선택한 집계 대상에 저장된 AI 응답 수 ÷ AI 관여 대화 수**를 보여 준다.
`source`를 생략하거나 빈 값으로 보내면 전체를 집계한다. `?source=live`, `?source=recorded`, `?source=rule-engine`처럼
지정하면 그 출처의 대화만 분자와 분모에 똑같이 적용한다. 응답의 `source`는 선택한 값이며 전체 집계는 `"all"`이다.

| 필드 | 의미 |
|---|---|
| `responses.total` | 집계 대상인 AI 관여 대화에 저장된 `role="ai"` 메시지 수. 답변·되묻기·AI의 인계 안내를 포함한다. 고객·상담원·시스템 메시지와 고객에게 보내지 않은 초안은 제외한다. |
| `responses.conversations` | `turn_count >= 1`이거나 인계 기록이 하나 이상 있는 대화 수. 한 대화에 여러 응답·인계 기록이 있어도 한 번만 센다. `conversations.ai_involved`와 같은 정의다. |
| `responses.per_conversation` | `total / conversations`를 소수 둘째 자리까지 반올림한 값. 분모가 0이면 `null`이다. 화면에서는 항상 소수 둘째 자리까지, `null`은 `—`로 표시한다. |

AI 처리 턴도 인계 기록도 없는 대화는 집계 대상에서 뺀다. **AI 응답 없이 바로 상담원에게 인계된 대화는 분모에 포함한다.**
인계가 끝났거나 대화가 종료되어도 이 정의에 해당하면 포함한다. 인계율의 분모도 같은 AI 관여 대화 수다.
모델 호출 수나 처리 턴 수를 응답 수로 대신 세지 않는다.

AI 응답 11개, AI 관여 대화 8개인 경우 응답의 관련 필드는 다음과 같다.

```json
{
  "source": "live",
  "responses": {
    "total": 11,
    "conversations": 8,
    "per_conversation": 1.38
  }
}
```

AI 관여 대화가 없으면 `{"total": 0, "conversations": 0, "per_conversation": null}`이다.
AI 응답 없는 직접 인계 한 건만 있으면 `{"total": 0, "conversations": 1, "per_conversation": 0.0}`이며 화면에는 `0.00회`로 표시한다.
위 예시는 전체 응답에서 `source`와 `responses`만 발췌한 것으로, 기존 해결률·인계율·턴·도구 등의 지표도 함께 반환한다.

## 오류 형식

서비스 API의 오류는 모두 같은 모양이다.

```json
{"error": {"code": "conversation_closed", "message": "종료된 대화입니다. 새 대화를 시작해 주세요."}}
```

| HTTP | code | 언제 |
|---|---|---|
| 401 | `login_required` | 로그인이 필요한 요청을 로그인 없이 보냄 |
| 400 | `invalid_reset_token` | 비밀번호 재설정 링크의 토큰이 틀렸거나 기한(30분)이 지났거나 이미 씀. 어느 쪽이든 같은 답 |
| 401 | `wrong_credentials` | 아이디나 비밀번호가 틀림(중지된 계정도 같은 답) |
| 401 | `totp_required`, `invalid_totp` | 2단계 인증을 켠 계정: 비밀번호는 맞는데 `totp_code` 가 없음 / 코드가 틀렸거나 이미 쓴 코드(비밀번호가 틀리면 이 답은 나오지 않는다) |
| 403 | `admin_only`, `staff_only` | 그 역할이 할 수 없는 일 |
| 403 | `not_your_customer` | 고객 계정이 연결되지 않은 예시 고객으로 대화를 시작하려 함 |
| 404 | `conversation_not_found`, `handoff_not_found`, `customer_not_found`, `document_not_found`, `prompt_not_found`, `account_not_found` | 대상이 없음. 남의 대화·인계 번호도 같은 답이 온다 |
| 409 | `username_taken` | 이미 있는 아이디로 가입하려 함 |
| 409 | `totp_already_enabled`, `totp_not_enabled`, `totp_setup_missing` | 2단계 인증이 이미 켜져 있음 / 켜져 있지 않음 / 설정을 시작하지 않았거나 30분이 지남 |
| 409 | `conversation_closed` | 상담원이 종료한 대화에 메시지를 보냄 |
| 409 | `turn_in_progress` | 같은 대화의 앞선 메시지에 답하는 중이고 30초 안에 끝나지 않음 |
| 409 | `conversation_too_long` | 한 대화의 고객 메시지 수 상한을 넘김 |
| 409 | `recorded_conversation` | 저장된 상담 기록(읽기 전용)을 바꾸려 함 |
| 409 | `handoff_resolved` | 종료된 인계 건에 답하려 함 |
| 422 | `empty_message`, `message_too_long` | 메시지가 비었거나 600자를 넘음 |
| 422 | `invalid_email` | 이메일 주소 모양이 맞지 않음 |
| 422 | `invalid_credentials_format` | 아이디(영문 소문자·숫자 3\~32자)나 비밀번호(8자 이상)가 규칙에 맞지 않음 |
| 429 | `too_many_attempts`, `too_many_signups` | 같은 주소에서 로그인 시도나 가입이 시간당 상한을 넘김 |
| 429 | `budget_exhausted` | 공개 데모의 하루 모델 호출 추정 비용 상한에 닿음 |
| 429 | `rate_limited` | 같은 주소에서 시간당 요청 수 상한을 넘김 |
| 501 | `email_not_configured` | 메일 설정(`BATONDESK_SMTP_HOST`·`SMTP_FROM`·`PUBLIC_URL`)이 없어 비밀번호 찾기를 쓸 수 없음 |
| 503 | `llm_unavailable` | 서버에 모델 키가 없어 모델 호출이 꺼져 있음 |
| 503 | `store_unavailable` | 데이터베이스에 연결하지 못함(연결이 끊겼고 다시 맺지 못함). 쓰기 요청은 저장되지 않았을 수 있으니 확인한 뒤 다시 보낸다 |

## 그 밖의 사용 예

대화 한 번과 근거 판정은 위 "먼저 해 볼 것"에 있다. 아래 예는 같은 `BASE` 와, 대화 예에서 만든 `TOKEN`·`CID` 를 쓴다.

### 진행 상황을 받으며 보내기 (SSE)

```bash
curl -N -X POST $BASE/v1/conversations/$CID/messages/stream -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"text": "그럼 접수해 주세요."}'
# event: progress  data: {"stage": "prepare", "label": "지식 문서를 검색했습니다"}
# event: progress  data: {"stage": "tool_call", "label": "확인 중: execute_confirmed_action"}
# event: progress  data: {"stage": "verify", "label": "답변을 근거와 대조했습니다"}
# event: delta     data: {"text": "BM-24021 주문의 반품을 접수했습니다. "}
# event: delta     data: {"text": "환불 예상 금액은 83,000원입니다."}
# event: result    data: {…위와 같은 응답…}
```

`delta` 는 근거 검사를 마친 답을 나눠 보내는 것이다. 모델이 쓰는 중인 글자는 내보내지 않으므로(`docs/design-decisions.md` D2) 첫 글자까지 기다리는 시간은 줄지 않는다. 이어 붙이면 `result.message.text` 와 같다.

### 새 메시지 기다리기 (긴 폴링)

```bash
curl -s -H "authorization: Bearer $TOKEN" "$BASE/v1/conversations/$CID?after_seq=12&wait=20"
```

`after_seq` 뒤의 메시지가 아직 없으면 서버가 최대 `wait` 초(상한 25초) 붙잡았다가, 메시지가 오는 즉시 또는 시간이 다 되면 `wait` 없이 부른 것과 같은 모양으로 답한다. 기다리는 요청이 서버의 상한(`BATONDESK_LONG_POLL_MAX_WAITERS`)에 이르면 기다리지 않고 바로 답하므로, 새 메시지 없이 곧바로 온 답은 잠시 쉬었다가 다시 묻는다. 기다리는 동안 서버는 저장소 연결을 쥐지 않고 `BATONDESK_LONG_POLL_INTERVAL_SECONDS`(기본 0.5초)마다 저장소를 다시 읽으므로, 다른 서버가 쓴 메시지도 그 간격 안에 보인다.

### 상담원 쪽

```bash
AUTH="authorization: Bearer $TOKEN"
curl -s -H "$AUTH" "$BASE/v1/handoffs?status=waiting"             # 대기 중인 인계
curl -s -H "$AUTH" $BASE/v1/handoffs/$HID                          # 요약·대화·근거·도구 호출·보내지 않은 AI 초안
curl -s -X POST $BASE/v1/handoffs/$HID/reply -H "$AUTH" -H 'content-type: application/json' \
  -d '{"text": "확인해 보겠습니다."}'
curl -s -X POST $BASE/v1/handoffs/$HID/resolve -H "$AUTH" -H 'content-type: application/json' \
  -d '{"note": "안내 완료", "return_to_ai": false}'
```

상담원·관리자 계정은 모든 인계 건을 보고, 응대한 사람은 계정 이름으로 기록된다. 고객 계정은 자기 대화의 인계 건만 보고, 서버 설정(`BATONDESK_CUSTOMER_DESK_PREVIEW`)이 켜져 있을 때만 응대해 볼 수 있다.

### 해결 여부 판정만 따로 쓰기

판정 API 두 개는 에이전트와 무관하게 부를 수 있다. 근거 판정은 위 "먼저 해 볼 것"의 1번이다.

```bash
curl -s -X POST $BASE/v1/checks/resolution -H 'content-type: application/json' -d '{
  "messages": [{"role": "고객", "text": "반품 기한이 며칠이에요?"}, {"role": "AI", "text": "받은 날부터 7일 이내입니다."}, {"role": "고객", "text": "감사합니다"}]
}'
# → {"status": "resolved_confirmed", "customer_signal": "positive", "reason": "…", "resolved": true, "counted_in_rate": true}
```

### 다른 채팅 채널에 붙이기 (웹훅)

```bash
curl -s -X POST $BASE/v1/channels/webhook -H 'content-type: application/json' \
  -d '{"channel": "kakao", "external_user_key": "u-123", "customer_id": "C-1002", "text": "BM-24021 반품하고 싶어요"}'
# → {"conversation_id": "…", "reply": "…", "action": "ask", "sources": […], "handoff": false}
```

같은 `(channel, external_user_key)` 의 메시지는 같은 대화로 이어진다. 특정 메신저 플랫폼의 서명 검증·메시지 형식 변환은 구현하지 않았다.

### 웹 페이지에 넣기 (위젯)

```html
<script src="https://<서버 주소>/static/widget.js" data-customer="C-1001"></script>
```

`/embed-demo` 에서 동작하는 모습을 볼 수 있다.
