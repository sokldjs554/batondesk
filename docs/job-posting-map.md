# 공고 대조표 — 센드버드 AI Agent Software Engineer, Intern

> 모든 주문·고객·정책 데이터는 가상의 예시 쇼핑몰 "바통마켓"의 **예시 데이터**입니다.

- 공고: https://job-boards.greenhouse.io/get-delight/jobs/8639423002 (회사 표기 delight.ai, 서울, 인턴 8~12주, 주 3일 이상 사무실 출근)
- 공고 원문을 2026-12-01에 다시 내려받아 아래 문장을 옮겼다. 저장소 수치는 2026-12-01 `main` 기준이다(Vercel 배포는 2026-12-02).

**상태 표시**

| 표시 | 뜻 |
|---|---|
| ✅ 실행·확인 | 코드가 있고, 테스트나 실제 모델 실행으로 확인했다. 결과가 좋았다는 뜻이 아니다 — 결과는 "근거" 칸에 있다 |
| 🟡 준비만 | 코드와 설정은 있지만 실제 환경에서 실행해 보지 못했다 |
| 👤 본인 경험 | 이 저장소가 아니라 저장소 주인의 경험으로 대응한다 |

누가 무엇을 했는가는 `docs/how-this-was-built.md` 에 있다.

## 주요 업무 (이런 일을 하실 수 있어요)

| 공고 문장 | 상태 | 이 저장소에서 | 근거 |
|---|---|---|---|
| 에이전트 프로토타이핑 및 개발 | ✅ | 검색 → 모델·도구 반복 → 응답 제출 → 근거 검사 → 재작성/인계의 한 턴 상태 루프. 모델은 LangChain 으로 호출 | `src/batondesk/agent/graph.py`, `src/batondesk/llm/anthropic_llm.py`, `tests/test_agent_graph.py`. 평가용 64문항 × 3회: 89.6% [82.8, 95.3] (SDK 직접 호출 버전, 2026-11-26). LangChain 전환 뒤 개발용 45문항 × 2회: 98.9% [96.7, 100] (2026-12-01) — `docs/evaluation.md` |
| 프롬프트 엔지니어링으로 Hallucination 탐지 … 마이크로 API 개발 | ✅ | `POST /v1/checks/grounding`: 답변을 주장 단위로 판정(규칙 + LLM). 에이전트와 무관하게 단독 호출 가능. 판정 API만 있는 앱(`judge_app.py`)으로 따로 띄울 수 있다 | `src/batondesk/checks/grounding.py`, `prompts/grounding/v1~v4.yaml`. 평가용 54문항 × 3회: 어긋난 답 78/78 탐지, 멀쩡한 답 77/84 통과(v4). 판정기가 틀린 사례는 `docs/evaluation.md` 4절. 저장소 주인이 `/review` 에서 정답을 가리고 판정했다(결과 파일은 아직 저장소에 없음) |
| … 대화 Resolution 등 마이크로 API 개발 | ✅ | `POST /v1/checks/resolution`: 확인된 해결 / 가정된 해결 / 미해결 / 고객 답 대기 / 해당 없음 / 인계 | `src/batondesk/checks/resolution.py`, `prompts/resolution/v1.yaml`. 평가용 36문항 × 3회: 5분류 97.2% [91.7, 100], 미해결을 해결이라고 한 경우 0건 |
| 내부 데이터셋과 도구를 활용해 AI Agent의 정확도를 테스트하고 검증 | ✅ | 평가 자료 312문항(개발용·평가용 분리, 평가용 동결), 채점기, 반복 실행기, 문항 단위 신뢰구간, 같은 문항끼리의 비교, 재채점, 정답을 가리는 사람 검수 화면 | `data/evals/`, `src/batondesk/evals/`, `eval_results/runs/`(실행 27건), `web/review.html`, `data/human_review/`. 문항과 정답은 AI가 썼고, 사람 검수는 표본 64건·한 명이다(사람 ↔ AI 정답 일치 근거 판정 70.0%, 해결 판정 55.6%, 응대 62.5%). 2026-11-29 저장소 주인이 문항 5개를 더해 실제 모델로 5 × 3회 실행(15/15) |
| RAG, 지식 기반 및 맞춤형 툴체인을 지원하는 백엔드 API를 통합 | ✅ | 지식 문서 23건과 검색 API, 도구 7개와 예시 주문 시스템 API, 도구 실행기의 안전장치 | `src/batondesk/kb/`, `tools/`, `commerce/`. 검색: 평가용 5위 내 92.5%(청크마다 예상 고객 질문을 색인에 붙이기 전 77.5%, 같은 문항 비교 +15.0%p [+2.5, +27.5]) — `docs/evaluation.md` 3.1 |
| 다양한 사용 사례에 맞는 프롬프트를 제작, 테스트 및 세부 조정 | ✅ | 에이전트 프롬프트 v1~v4, 근거 판정 v1~v4, 해결 판정 v1. 버전마다 무엇을 왜 바꿨는지와 결과를 파일의 `changes` 에 기록 | `prompts/`. 같은 문항으로 버전을 비교했고, 평가용에서 v4 는 v1 보다 통과율이 높지 않았다(+0.5%p [−3.6, +5.2]). 지연 p95 는 15.0초 → 10.0초 |
| 프롬프트 버전 및 에이전트 배포를 위한 CI/CD 파이프라인을 설정 | ✅ | 프롬프트 파일 버전 + 해시 잠금, 프롬프트·에이전트 변경 시 실제 모델 평가와 회귀 게이트, 이미지 빌드, 검사와 평가 게이트가 통과한 커밋만 Render 에 배포(`deploy` 워크플로가 Deploy Hook 호출), 배포 뒤 배포본 검사 | `prompts/LOCK.json`, `.github/workflows/ci.yml`·`eval-live.yml`·`deploy.yml`·`live-gate.yml`, `eval_results/gate.json`. 게이트 실패 시 배포하지 않는 경로는 코드로 있고 테스트하지 않았다(실패한 커밋을 일부러 올려 보지 않았다). 통과한 커밋이 Deploy Hook 으로 배포되는 것은 `78d5f94` 에서 확인했다 |
| 웹, 채팅 및 API 중심 환경에 에이전트를 임베드 | ✅ | 웹 채팅 화면, 한 줄 스크립트로 넣는 위젯, REST·SSE API, 외부 채팅 채널용 웹훅, **Sendbird Chat 봇 연동**(Sendbird 앱의 채널에 봇으로 붙어 고객 글에 답함) | `web/chat.html`, `web/widget.js`, `/embed-demo`, `docs/api.md`, 브라우저 점검 176항목(`tests/e2e/`). `src/batondesk/channels/sendbird.py`, `docs/sendbird.md`. Sendbird 앱(테스트 고객·테스트 채널)에서 메시지를 보내 봇 답이 오는 것을 2026-12-02 에 확인했다. 실제 서비스의 사용자와는 연결하지 않았다 |
| 실시간 성능 지표를 모니터링하고 로그, 대시보드 등의 관측 기능을 구현 | ✅ | 구조화 로그(한 줄 JSON), 이벤트 저장, 운영 화면(해결률·인계율·근거 보류·단계별 지연·모델 호출·도구 실패·대화당 응답 수·검토 대기·프롬프트 버전별 평가 결과) | `src/batondesk/obs/`, `web/ops.html`, `GET /v1/metrics/summary`, `GET /v1/events`. 실제 트래픽은 없다 |
| 시니어 엔지니어, 제품 관리자 및 UX 디자이너와 긴밀히 협력 | 👤 | 이 저장소는 혼자 만들었다. 협업은 저장소 주인의 다른 경험으로 대응한다. 이 저장소가 보여 주는 것은 문서화(설계 결정, API 설명, 평가 방법, 한계, 변경 기록)와 PR → CI → 합치기 흐름이다 | `docs/`, `CHANGELOG.md`, PR #1·#2 |

## 자격 요건 (이런 분과 함께 하고 싶어요)

| 공고 문장 | 상태 | 이 저장소에서 |
|---|---|---|
| Python: 깔끔하고 유지 관리가 용이한 Python 코드 작성 경험 | ✅ | Python 3.12, 약 8,100줄과 테스트 약 3,000줄. `mypy --strict`, `ruff` 통과, 테스트 329건. 작성 범위는 `docs/how-this-was-built.md` |
| Backend: Django, FastAPI, Express 등 서버 측 프레임워크를 사용한 백엔드 개발 실무 경험 | ✅ FastAPI | 본 앱 API 29개(경로 28개)와 예시 주문 시스템 API 8개, 판정 API만 있는 앱, SSE, 하위 앱 마운트, 의존성 주입, 오류 형식 통일, OpenAPI 문서. 개인 프로젝트다 |
| 협업: 뛰어난 의사소통 능력, 문서화 기술, 애자일한 팀에서의 협업 경험 | 👤 + 문서화 | 협업은 저장소 주인의 경험. 문서화는 이 저장소의 `docs/` |

## 우대 사항 (이런 점이 있으시면 더 좋아요)

| 공고 문장 | 상태 | 내용 |
|---|---|---|
| 프롬프트 엔지니어링 프레임워크(예: LangChain) 사용 경험 | ✅ LangChain | `init_chat_model`과 `bind_tools`로 Claude를 호출하고 메시지를 LangChain 형식으로 바꾼다(`llm/anthropic_llm.py`). 전환 뒤 실제 모델 평가 게이트 통과(PR #2). 코드에서 LangGraph 는 가져오지 않는다(LangChain 이 설치할 때 함께 깔 뿐이다) |
| 클라우드 플랫폼(AWS Lambda, Vercel, GCP Cloud Functions)에 대한 이해도 | ✅ Vercel | 판정 API 두 개를 Vercel Functions 로 배포했다: <https://batondesk-judge.vercel.app> (2026-12-02, 커밋 `4a27a45`). 묶음과 검사는 `api/`, `vercel.json`, `judge_app.py`, `scripts/judge_smoke.py`. 배포본에서 규칙 검사 4항목 통과, 모델 판정 1회 응답. 계정 연결·환경 변수·프로젝트 설정은 저장소 주인이 했다 — `docs/deploy-vercel.md`. 전체 앱은 Render(Docker) 에 있다 |
| AI 제품 관련 UX 디자인 또는 제품 관리 경험 | ✅ | 출처 표시, 고객에게 보내지 않은 초안 표시, 인계 요약, 데이터 구분 표시, 검토 대기열, 상담원·운영 화면. 화면 방향과 제목은 저장소 주인이 정했다. 사용자 테스트는 하지 않았다 |
| Django 또는 유사한 Python 웹 프레임워크 사용 경험 | ✅ FastAPI | FastAPI 를 썼다 |

## 기술 스택 대조

| 공고에 나온 기술 | 이 저장소 |
|---|---|
| Python | 사용 (3.12) |
| FastAPI / Django / Express | FastAPI 사용 |
| LLM API | Claude API (`claude-haiku-5-5`), LangChain 으로 호출 |
| RAG, 지식 기반 | 사용 (형태소 BM25 + 문자 n-gram, 지식 문서 23건) |
| 툴체인(Tool Calling) | 사용 (조회·확인·실행 도구 7개와 응답 제출 도구, strict 스키마) |
| LangChain | 사용 (모델 호출, 도구 연결, 메시지 변환) |
| AWS Lambda / Vercel / GCP Cloud Functions | Vercel Functions: 판정 API 배포 (<https://batondesk-judge.vercel.app>) |
| CI/CD | GitHub Actions: 테스트·화면 점검·이미지 빌드, 판정 API 단독 기동 확인, 프롬프트 변경 시 실제 모델 평가와 게이트, 검사·평가 게이트 통과 뒤 Render 배포(Deploy Hook)와 배포본 검사 |
