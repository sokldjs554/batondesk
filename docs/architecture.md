# 구조와 상담 흐름

> 모든 주문·고객·정책 데이터는 가상의 예시 쇼핑몰 "바통마켓"의 **예시 데이터**입니다.

## 상담 흐름

| # | 단계 | 무슨 일이 일어나는가 | 코드 |
|---|---|---|---|
| 1 | 고객이 질문한다 | 웹 채팅·임베드 위젯·API·웹훅으로 메시지가 들어온다 | `api/routers/conversations.py`, `api/routers/ops.py`(웹훅) |
| 2 | 맥락 확인과 지식 검색 | 이전 대화와 앞서 확보한 근거를 모으고, 메시지로 지식 문서를 미리 검색한다. 후속 질문이면 앞 메시지를 붙인 질의도 함께 검색한다. 공지의 한 절이 검색되면 같은 공지의 나머지 절도 근거로 준다 | `agent/graph.py` `prepare`, `kb/retriever.py` |
| 3 | 도구 호출 | 모델이 허용된 도구(주문 조회·배송 조회·취소/반품 확인·추가 검색)를 부른다. 실행기는 허용 목록·고객 범위·확인 코드를 검사한다. 성공한 결과뿐 아니라 실패한 호출(형식 오류, 시스템 오류)도 근거 묶음에 남는다 | `agent/graph.py` `model`·`tools`, `tools/executor.py` |
| 4 | 근거 있는 답변과 출처 | 모델이 `respond` 도구로 답과 인용한 근거 ID를 제출한다. 근거 검사는 근거 묶음, 대화, 상담 정보(지금 시각·고객 이름)를 보고 주장 단위로 판정한다. 통과하면 고객에게 나간다 | `agent/protocol.py`, `checks/grounding.py`, `agent/graph.py` `verify` |
| 5 | 보류와 인계 | 근거와 어긋나면 내보내지 않고 다시 쓰게 한다. 또 어긋나거나, 모델이 인계를 고르거나, 처리 중 오류가 나면 인계 티켓을 만든다 | `agent/graph.py` `revise`·`fallback`, `service.py` `_open_handoff` |
| 6 | 상담원 확인 | 상담원 화면에서 인계 요약, 대화, 근거, 도구 결과, 보내지 않은 AI 초안을 보고 답한다 | `api/routers/handoffs.py`, `web/desk.html` |
| 7 | 운영 확인 | 고객 확인 해결률·해결률·재문의율·검증된 해결·인계율·근거 보류·지연 시간·모델 호출·도구 실패를 본다 | `obs/metrics.py`, `api/routers/ops.py`, `web/ops.html` |

## 한 턴의 상태 전이

한 턴은 `src/batondesk/agent/graph.py` 의 `run_turn` 이 도는 **직접 쓴 비동기 루프**다. 기본 실행기는 그래프 라이브러리를 쓰지 않는다(`BATONDESK_AGENT_RUNNER=langgraph` 로 고르는 선택 실행기는 같은 표를 LangGraph `StateGraph` 에 얹어 돌린다, 아래 "LangGraph 선택 실행기"). 단계 함수와 다음 단계는 `build_agent_graph` 가 돌려주는 표 세 개(`nodes`, `next_node`, `branches`)에 있고, 루프는 단계를 실행한 뒤 그 표에서 다음 단계를 고른다. 아래 그림은 그 표를 손으로 옮긴 것이다. 2026-12-08 에 코드의 전이와 하나씩 대조했다.

> 2026-12-01 까지는 LangGraph 로 돌렸고 이 그림도 그때 라이브러리가 그려 준 것에서 시작했다. 그날 턴 실행을 직접 쓴 루프로 바꿨는데(`docs/design-decisions.md` D1) 이 문서의 설명은 2026-12-08 까지 옛 문장으로 남아 있었다. 단계와 전이는 그대로다.

### LangGraph 선택 실행기

`src/batondesk/agent/lg.py` 의 `run_turn_langgraph` 는 위 표 세 개(`nodes`, `next_node`, `branches`)를 그대로 LangGraph `StateGraph` 의 노드와 조건부 간선으로 옮겨 돌린다. 노드 함수, 분기, 진행 표시, 마무리(`finish_turn`)는 반복문과 같은 코드를 쓰고, 60단계 제한은 노드 래퍼가 같은 규칙으로 지킨다. `BATONDESK_AGENT_RUNNER=langgraph` 로 고를 때만 불러오고(기본은 `loop`), 턴 기록의 `detail.runner` 에 어느 쪽으로 돌았는지 남는다. 같은 결과를 내는지는 `tests/test_agent_graph.py`(모든 시험이 두 실행기로 돈다)와 `tests/test_langgraph_runner.py`(서비스 전체, 개발용 문항, 규칙 엔진 대역)로 맞췄고, 실제 모델로는 `docs/evaluation.md` 6.37절에서 쟀다. 서비스의 기본값은 바꾸지 않았다.

```mermaid
graph TD
  start([시작]) --> prepare
  prepare[prepare<br/>대화 맥락 + 지식 미리 검색] --> model
  model[model<br/>Claude 호출: 조회 도구 + 응답 제출 도구] -. 도구 호출 .-> tools
  tools[tools<br/>허용 목록·고객 범위·확인 코드 검사 후 실행] --> model
  model -. respond 도구로 제출 .-> verify
  model -. 글만 쓰고 끝냄 .-> nudge[nudge<br/>응답 제출 도구로 다시 내라고 요청] --> model
  model -. 오류·거절·잘림 .-> fallback
  model -. 도구 반복 한도 .-> limit --> fallback
  verify[verify<br/>근거 검사: 규칙 + LLM 주장 판정] -. 통과 .-> done([끝])
  verify -. 어긋남, 재작성 남음 .-> revise
  verify -. 어긋남, 재작성 소진 .-> give_up --> fallback
  revise[revise<br/>걸린 주장을 알려 주고 다시 쓰게 함] --> model
  fallback[fallback<br/>모델 없이 만드는 안전한 인계] --> done
```

| 지금 단계 | 조건 | 다음 단계 |
|---|---|---|
| `prepare` | 항상 | `model` |
| `model` | 조회 도구를 불렀다(응답 제출과 함께 불렀어도 조회만 실행) | `tools`. 도구 반복이 6번에 닿았으면 `limit` |
| `model` | `respond` 로 응답을 제출했다 | `verify`. 제출 형식이 틀리면 `tools` 로 돌아가 오류를 알려 준다 |
| `model` | 도구 없이 글만 쓰고 끝냈다 | `nudge`. 2번 넘게 그러면 `fallback` |
| `model` | 모델 호출 오류, 거절, 잘린 응답 | `fallback` |
| `tools`, `nudge`, `revise` | 항상 | `model` |
| `verify` | 근거와 맞다 | 끝 |
| `verify` | 어긋난다 | 다시 쓸 기회(1번)가 남았으면 `revise`, 아니면 `give_up` |
| `limit`, `give_up` | 항상 | `fallback` |
| `fallback` | 항상 | 끝 |

한도는 `TurnConfig`(도구 반복 6, 재작성 1)와 `graph.py` 의 상수(`MAX_NUDGES` 2, 한 턴 60단계)에 있다. 60단계에 닿으면 마지막 단계를 `fallback` 으로 쓴다.

고객에게 나가는 글은 `verify` 를 지난 `respond` 제출이거나 `fallback` 이 만든 정해진 문구뿐이다. 도구 없이 쓴 글은 나가지 않는다.

## 구성 요소

```
브라우저 (web/)                         외부 채널
 ├ /chat   고객 채팅 + 데모 제어          └ POST /v1/channels/webhook
 ├ /desk   상담원 화면
 ├ /ops    운영 화면
 └ widget.js 임베드 위젯
        │ HTTP · SSE
        ▼
FastAPI 앱 (src/batondesk/api)
 ├ 대화 API ─────────────┐
 ├ 인계 API              │
 ├ 지식 검색 API          ▼
 ├ 판정 API ──▶ SupportService (service.py)
 └ 운영·데모 API           │
                          ├─▶ 에이전트 상태 루프 (agent/graph.py)
                          │     ├─▶ Claude API (llm/anthropic_llm.py)
                          │     ├─▶ 지식 검색 (kb/: 형태소 BM25 + 문자 n-gram, RRF)
                          │     ├─▶ 도구 실행기 (tools/) ──HTTP──▶ 예시 주문 시스템 (commerce/, 별도 ASGI 앱)
                          │     └─▶ 근거 판정기 (checks/grounding.py)
                          ├─▶ 해결 판정기 (checks/resolution.py)
                          └─▶ 저장소 (store/: SQLite 또는 Postgres — 대화·메시지·턴·인계·이벤트·비용 장부)
```

- **예시 주문 시스템**은 같은 프로세스에 있지만 별도 ASGI 앱이고, 도구는 HTTP 클라이언트로 호출한다. 제한 시간·재시도·오류 응답이 실제 HTTP 경계에서 일어난다. `BATONDESK_COMMERCE_URL` 을 주면 다른 서버를 부른다.
- **판정기**(근거 일치, 해결 여부)는 에이전트와 무관하게 `POST /v1/checks/grounding`, `POST /v1/checks/resolution` 으로 단독 호출할 수 있다.

## 핵심 코드 위치

| 주제 | 파일 |
|---|---|
| 한 턴의 흐름(상태 루프) | `src/batondesk/agent/graph.py` |
| 출력 형식, 인계 사유 값 | `src/batondesk/agent/protocol.py` |
| 근거 등록부(K·T ID) | `src/batondesk/agent/evidence.py` |
| 도구 정의(허용 목록) | `src/batondesk/tools/specs.py` |
| 도구 실행기(고객 범위, 확인 코드) | `src/batondesk/tools/executor.py` |
| 주문 시스템 클라이언트(제한 시간, 재시도) | `src/batondesk/tools/client.py` |
| Claude 호출(캐시, strict 도구, 구조화 출력, 재시도) | `src/batondesk/llm/anthropic_llm.py` |
| 근거 일치 판정 | `src/batondesk/checks/grounding.py`, `checks/facts.py` |
| 해결 여부 판정 | `src/batondesk/checks/resolution.py` |
| 지식 검색 | `src/batondesk/kb/retriever.py`, `bm25.py`, `charngram.py`, `tokenizer.py` |
| 예시 주문 시스템 | `src/batondesk/commerce/app.py`, `store.py`, `policy.py` |
| 대화·인계·피드백 처리 | `src/batondesk/service.py` |
| 누가 무엇을 보는가(방문자 쿠키, 관리자 로그인) | `src/batondesk/api/auth.py` |
| 저장소(SQL 한 벌, SQLite·Postgres, 스키마 버전) | `src/batondesk/store/repo.py`, `db.py`, `postgres.py`, `schema.py` |
| 운영 지표 | `src/batondesk/obs/metrics.py` |
| 프롬프트 버전 저장소 | `src/batondesk/prompts/registry.py`, `prompts/` |
| 평가 실행기·채점·통계 | `src/batondesk/evals/` |
| CI·실제 모델 평가·회귀 게이트 | `.github/workflows/ci.yml`, `eval-live.yml`, `eval_results/gate.json` |
| 평가 실행 원자료 | `eval_results/runs/<실행 id>/` (실행 조건, 요약, 문항별 채점과 대화) |
| 실제 모델로 만든 상담 기록 | `data/recordings/*.json`, 만드는 스크립트 `scripts/record_demo.py` |

## 데이터 구분

화면과 API는 세 가지를 구분해 표시한다.

| 구분 | 무엇인가 | 표시되는 곳 |
|---|---|---|
| 실제 모델 호출 | 이 서버가 지금 Claude API를 불러 만든 응답 | 화면 상단의 엔진 배지, `GET /v1/release` 의 `engine`, 대화의 `source: live` |
| 저장된 상담 기록 | GitHub Actions에서 실제 모델로 만들어 저장소에 넣어 둔 대화. 읽기 전용이고, 만든 날짜·모델·프롬프트 버전·커밋·실행 링크가 붙어 있다 | 대화의 `source: recorded`, `meta.provenance` |
| 예시 주문 시스템 | 가상의 주문 데이터와 API. 실제 결제·주문과 연결되지 않는다 | 근거의 "예시 주문 시스템" 표시, 응답 헤더 `X-Example-System: true` |

키 없이 화면을 개발할 때 쓰는 **규칙 엔진**은 LLM이 아니며, 그 모드에서는 화면에 "규칙 엔진 (LLM 아님)"이 표시되고 대화의 `source` 가 `rule-engine` 이다. 품질 수치에 섞이지 않는다.
