# 구조와 상담 흐름

> 모든 주문·고객·정책 데이터는 가상의 예시 쇼핑몰 "바통마켓"의 **예시 데이터**입니다.

## 상담 흐름

| # | 단계 | 하는 일 | 코드 |
|---|---|---|---|
| 1 | 질문 | 웹 채팅·임베드 위젯·API·웹훅으로 메시지가 들어온다 | `api/routers/conversations.py`, `api/routers/ops.py` |
| 2 | 맥락·검색 | 이전 대화와 근거를 모으고 지식 문서를 미리 검색한다 | `agent/graph.py` `prepare`, `kb/retriever.py` |
| 3 | 도구 호출 | 모델이 허용된 도구(주문·배송 조회, 취소/반품 확인, 추가 검색)를 부른다 | `tools/executor.py` |
| 4 | 답변 | `respond` 도구로 낸 답이 근거 검사를 통과하면 고객에게 나간다 | `agent/protocol.py`, `checks/grounding.py` |
| 5 | 보류·인계 | 어긋나면 다시 쓰게 하고, 또 어긋나거나 모델이 인계를 고르거나 오류가 나면 인계 티켓을 만든다 | `service.py` `_open_handoff` |
| 6 | 상담원 | 인계 요약, 대화, 근거, 보내지 않은 초안을 보고 답한다 | `api/routers/handoffs.py`, `web/desk.html` |
| 7 | 운영 | 해결률, 재문의율, 인계율, 근거 보류, 지연 시간을 본다 | `obs/metrics.py`, `web/ops.html` |

## 한 턴의 상태 전이

한 턴은 `src/batondesk/agent/graph.py` 의 `run_turn` 이 도는 직접 쓴 비동기 루프다. 단계 함수와 다음 단계는 `build_agent_graph` 가 돌려주는 표 세 개(`nodes`, `next_node`, `branches`)에 있다.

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

- 한도: 도구 반복 6번, 재작성 1번(`TurnConfig`), `nudge` 2번(`MAX_NUDGES`), 한 턴 60단계. 넘으면 `fallback` 으로 간다.
- 조회 도구와 `respond` 를 함께 부르면 조회만 실행한다. 제출 형식이 틀리면 오류를 알려 주고 다시 받는다.
- 고객에게 나가는 글은 `verify` 를 지난 `respond` 제출이거나 `fallback` 의 정해진 문구뿐이다.

### LangGraph 선택 실행기

`BATONDESK_AGENT_RUNNER=langgraph`(기본 `loop`)로 고르면 `src/batondesk/agent/lg.py` 의 `run_turn_langgraph` 가 같은 표 세 개를 LangGraph `StateGraph` 로 돌린다. 노드 함수, 분기, 진행 표시, 마무리(`finish_turn`), 60단계 제한은 루프와 같다. 턴 기록의 `detail.runner` 에 실행기가 남는다. 두 실행기의 결과가 같은지는 `tests/test_agent_graph.py`, `tests/test_langgraph_runner.py` 가 본다.

## 구성 요소

```
브라우저 (web/): /chat 고객, /desk 상담원, /ops 운영, widget.js      외부 채널: POST /v1/channels/webhook
        │ HTTP · SSE
        ▼
FastAPI 앱 (src/batondesk/api) ──▶ SupportService (service.py)
  ├─▶ 에이전트 상태 루프 (agent/graph.py)
  │     ├─▶ Claude API (llm/anthropic_llm.py)
  │     ├─▶ 지식 검색 (kb/: 형태소 BM25 + 문자 n-gram, RRF)
  │     ├─▶ 도구 실행기 (tools/) ──HTTP──▶ 예시 주문 시스템 (commerce/, 별도 ASGI 앱)
  │     └─▶ 근거 판정기 (checks/grounding.py)
  ├─▶ 해결 판정기 (checks/resolution.py)
  └─▶ 저장소 (store/: SQLite 또는 Postgres)
```

- 예시 주문 시스템은 같은 프로세스의 별도 ASGI 앱이고, 도구는 HTTP 클라이언트로 부른다. `BATONDESK_COMMERCE_URL` 을 주면 다른 서버를 부른다.
- 판정기는 `POST /v1/checks/grounding`, `POST /v1/checks/resolution` 으로 단독 호출할 수 있다.

## 핵심 코드 위치

경로는 `src/batondesk/` 기준이다.

| 주제 | 파일 |
|---|---|
| 한 턴의 흐름 | `agent/graph.py` |
| 출력 형식, 인계 사유 값 | `agent/protocol.py` |
| 근거 등록부(K·T ID) | `agent/evidence.py` |
| 도구 정의, 실행기, 주문 시스템 클라이언트 | `tools/specs.py`, `tools/executor.py`, `tools/client.py` |
| 근거 일치·해결 여부 판정 | `checks/grounding.py`, `checks/facts.py`, `checks/resolution.py` |
| 지식 검색 | `kb/retriever.py`, `bm25.py`, `charngram.py`, `tokenizer.py` |
| 예시 주문 시스템 | `commerce/app.py`, `store.py`, `policy.py` |
| 대화·인계·피드백 처리 | `service.py` |
| 계정·세션·역할별 권한, 감사 기록 | `accounts.py`, `api/auth.py` |
| 저장소 | `store/repo.py`, `db.py`, `postgres.py`, `schema.py` |
| 프롬프트 버전 | `prompts/registry.py`, 저장소 루트의 `prompts/` |
| 평가 실행기·채점·통계 | `evals/` |

저장소 루트에는 CI와 평가 워크플로(`.github/workflows/ci.yml`, `eval-live.yml`), 회귀 게이트(`eval_results/gate.json`), 평가 원자료(`eval_results/runs/<실행 id>/`), 저장된 상담 기록(`data/recordings/*.json`, `scripts/record_demo.py`)이 있다.

## 데이터 구분

| 구분 | 무엇인가 | 표시 |
|---|---|---|
| 실제 모델 호출 | 이 서버가 지금 Claude API를 불러 만든 응답 | 대화의 `source: live`, `GET /v1/release` 의 `engine` |
| 저장된 상담 기록 | GitHub Actions에서 실제 모델로 만들어 저장소에 넣은 읽기 전용 대화 | `source: recorded`, `meta.provenance` |
| 예시 주문 시스템 | 가상의 주문 데이터와 API. 실제 결제·주문과 연결되지 않는다 | 응답 헤더 `X-Example-System: true` |

키 없이 화면을 개발할 때 쓰는 규칙 엔진은 LLM이 아니다. 대화의 `source` 가 `rule-engine` 이고 품질 수치에 섞이지 않는다.
