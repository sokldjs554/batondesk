# BatonDesk

**쇼핑몰 고객센터 AI.** 반품·배송·취소 문의에 근거를 붙여 답하고, 모르거나 해결하지 못하면 대화·근거·사유를 묶어 상담원에게 넘깁니다.

- 공개 데모: <https://batondesk.onrender.com> (한국 시간 08\~24시 밖에는 첫 접속에 1분쯤 걸립니다)
- 근거 없는 답을 막는 과정을 한 화면에: [저장된 사례](https://batondesk.onrender.com/cases)
- 문서: <https://batondesk.onrender.com/docs>

> 주문·고객·정책은 가상의 쇼핑몰 "바통마켓"의 예시 데이터입니다.

![첫 화면](docs/images/desktop-01-landing-fold.png)

## 무엇을 하는가

1. 지식 문서를 검색하고, 필요하면 허용된 도구로 주문 시스템을 조회합니다.
2. 근거에 있는 내용으로 답하고 출처를 보여 줍니다.
3. 답이 근거와 어긋나면 고객에게 보내지 않고 다시 씁니다. 그래도 안 되면 멈춥니다.
4. 해결할 수 없으면 대화·근거·도구 결과·사유를 묶어 상담원에게 넘깁니다.
5. 운영 화면에서 해결률·재문의율·인계율·걸러진 답변·응답 시간을 봅니다.

| 고객 화면: 답변, 출처, 보내지 않은 초안 | 상담원 화면: AI가 넘긴 요약·근거 |
|---|---|
| ![고객](docs/images/desktop-41-rec-chat.png) | ![상담원](docs/images/desktop-43-rec-desk.png) |

## 결과

실제 모델(`claude-haiku-5-5`)로 잰 값입니다. 평가용 자료는 프롬프트와 코드를 고치는 데 쓰지 않았습니다.

| 무엇을 쟀나 | 결과 |
|---|---|
| 에이전트 통과율 (평가용 64문항 × 3회) | **95.8%** [90.6, 100] |
| 세 번 모두 맞힌 문항 | 61/64 |
| 처음 보는 문항 통과율 (잠금 묶음 37문항 × 3회, 한 번만 측정) | 94.6% [89.2, 99.1] |
| agent-v16 의 처음 보는 문항 통과율 (새 잠금 묶음 36문항 × 3회, 한 번만 측정) | 99.1% [97.2, 100] |
| 지금 서비스(agent-v17)의 처음 보는 문항 통과율 (네 번째 잠금 묶음 36문항 × 3회, 한 번만 측정) | 92.6% [84.3, 99.1] |
| 넘겨야 할 때 상담원에게 넘김 (잠금 묶음) | 6/6 |
| 넣어 둔 틀린 초안을 근거 검사가 막음 (잠금 묶음) | 9/9 |
| 해결 판정 API 정확도 | 97.2% (105/108) |
| 검색: 정답 문단이 5위 안 | 92.5% |
| 턴 응답 시간 중앙값 (잠금 묶음) | 5.5초 |

- 평가 문항·정답·채점 규칙은 AI가 썼습니다. 사람 검수는 표본(64건 두 명, 58건 두 명)뿐입니다.
- 사용자 평가는 10명입니다. 40개 상황 중 31개 "해결됨", 7개 "일부만", 2개 "안 됨".
- 방법과 전체 수치: [평가](docs/evaluation.md) · 하지 못한 것: [한계](docs/limitations.md)

## 설계 원칙

- **틀린 답이 나가는 경로를 없앤다.** 고객에게 보이는 글은 근거 검사를 지난 답이거나 정해진 인계 문구뿐입니다. (`src/batondesk/agent/graph.py`)
- **안전장치는 프롬프트가 아니라 코드에 둔다.** 도구 허용 목록, 본인 주문만 조회, 취소·반품은 확인 코드를 받은 다음 턴에만 실행. (`src/batondesk/tools/executor.py`)
- **판정기도 평가한다.** 근거 판정과 해결 판정을 따로 호출하는 API로 두고 라벨된 자료로 잽니다. (`src/batondesk/checks/`)
- **평가를 넘은 커밋만 배포한다.** 프롬프트·에이전트 코드가 바뀌면 실제 모델 평가가 돌고, 기준에 못 미치면 배포하지 않습니다.

## 실행

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

BATONDESK_LLM_MODE=scripted batondesk serve     # 규칙 엔진(LLM 아님)
batondesk serve                                 # 키 없음: 저장된 상담 기록만 읽기 전용
ANTHROPIC_API_KEY=… batondesk serve             # 실제 모델
```

<http://localhost:8000> 에서 `/chat`(고객), `/desk`(상담원), `/ops`(운영), `/docs`(문서), `/api-docs`(Swagger).

```bash
pytest                                             # 테스트 1,305건
tests/e2e/run.sh                                   # 브라우저 화면 점검
python -m batondesk.evals retrieval --split test   # 검색 평가(모델 호출 없음)
docker build -t batondesk . && docker run -p 8000:8000 batondesk
```

## 배포

- **데모**: Render 웹 서비스 한 개(`render.yaml`, `Dockerfile`). `main` 에 push 하면 실제 모델 평가를 넘은 커밋만 배포되고, 배포본을 다시 검사합니다.
- **판정 API**: <https://batondesk-judge.vercel.app> 에 Vercel Functions 로 따로 올렸습니다. ([docs/deploy-vercel.md](docs/deploy-vercel.md))
- **대화 기록**: 기본은 SQLite, `BATONDESK_DATABASE_URL` 을 넣으면 Postgres. ([docs/deploy-postgres.md](docs/deploy-postgres.md))
- **보호**: 하루 추정 비용 상한과 시간당 요청 수 상한. 대화는 로그인한 뒤 시작합니다(체험 계정은 버튼 한 번).
- **관측**: `BATONDESK_OTLP_ENDPOINT` 를 넣으면 턴마다 트레이스(OTLP/HTTP)를 보낸다. 공개 데모는 Grafana Cloud 로 보낸다.

## 구성

```
src/batondesk/
  agent/      한 턴의 상태 루프, 출력 형식, 근거 등록부
  tools/      도구 정의(허용 목록), 실행기, 주문 시스템 클라이언트
  checks/     근거 일치 판정(규칙 + LLM), 해결 여부 판정
  kb/         지식 검색(형태소 BM25 + 문자 n-gram, RRF. 임베딩 랭커는 선택)
  commerce/   예시 주문 시스템(별도 ASGI 앱, 장애 재현. 상태는 저장소에 둔다)
  prompts/    프롬프트 버전 저장소
  evals/      평가 실행기, 채점, 통계
  api/ obs/ store/ llm/ service.py
kb/           지식 문서        prompts/     프롬프트 버전 + 잠금
data/evals/   평가 자료        web/         화면
```

`FastAPI` · `LangChain` (Claude API) · `Kiwi` · `SQLite` / `PostgreSQL` · `pytest` · `Playwright` · `GitHub Actions` · `Docker` · `Render` · `Vercel Functions`

## 문서

| 문서 | 내용 |
|---|---|
| [구조와 상담 흐름](docs/architecture.md) | 턴 상태 루프, 핵심 코드 위치 |
| [설계 결정](docs/design-decisions.md) | 고른 것과 버린 것 |
| [평가](docs/evaluation.md) | 자료, 채점 기준, 결과 |
| [API](docs/api.md) | 엔드포인트 표와 사용 예 |
| [테스트 방법](docs/testing.md) | 무엇을 어떻게 확인하는가 |
| [Sendbird 연동](docs/sendbird.md) | Sendbird Chat 봇으로 붙이는 방법 |
| [사람 검수](docs/human-review.md) · [사용자 평가](docs/user-testing.md) | 방법과 결과 |
| [한계](docs/limitations.md) | 하지 못한 것 |
| [만들어진 방식](docs/how-this-was-built.md) | 누가 무엇을 했나 |
| [변경 기록](CHANGELOG.md) | |
