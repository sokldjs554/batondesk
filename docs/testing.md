# 테스트 방법

> 모든 주문·고객·정책 데이터는 가상의 예시 쇼핑몰 "바통마켓"의 **예시 데이터**입니다.

## 준비

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
```

## 명령

| 층 | 명령 | 모델 호출 |
|---|---|---|
| 린트·타입 | `ruff check src tests scripts && ruff format --check src tests scripts && mypy` | 없음 |
| 단위·통합 테스트 | `pytest` | 없음(대역) |
| 프롬프트 잠금 | `batondesk prompts check` | 없음 |
| 평가 자료 | `python scripts/validate_eval_data.py`, `python -m batondesk.evals check-frozen` | 없음 |
| 채점기 기준선 | `python -m batondesk.evals baselines --split test` | 없음 |
| 검색 게이트 | `python -m batondesk.evals retrieval --split test --gate eval_results/gate.json` | 없음 |
| 화면 점검 | `tests/e2e/run.sh` | 없음 |
| 배포 이미지 | `docker build -t batondesk . && docker run -p 8000:8000 batondesk` | 없음 |
| 서버 두 대 | `python scripts/two_instance_check.py <주소 A> <주소 B>` (같은 저장소를 쓰는 규칙 엔진 서버 두 대) | 없음 |
| 동시 접속 | `python scripts/load_test.py <주소> --users 50 --turns 4 --pid <서버 PID>` (규칙 엔진 서버) | 없음 |
| 모델 호출 점검 | `python scripts/llm_smoke.py` | 있음 |
| 답변 품질 | `python -m batondesk.evals agent …` (`docs/evaluation.md` 9절) | 있음 |
| 회귀 게이트 | `python -m batondesk.evals gate <실행 폴더> --gate eval_results/gate.json` | 실행 결과를 읽음 |

모델 호출이 없는 줄은 `ci.yml`, 있는 줄과 회귀 게이트는 `eval-live.yml` 에서 돈다.

## 단위·통합 테스트 (`tests/`, 1,086건)

실제 모델 대신 정해 둔 응답을 돌려주는 대역(`QueueLLM`)을 쓴다. 답변 품질은 말해 주지 않는다. 저장소를 쓰는 162건은 Postgres 에서도 한 번 더 돈다.

| 파일 | 확인하는 것 |
|---|---|
| `test_kb.py` | 문서 형식, 절 단위 청크, 적용 기간, 검색 모드 |
| `test_embeddings.py` | 임베딩 랭커: 벡터 저장 형식, 융합, 질의 벡터 실패 때 융합으로 돌아가기, 저장된 벡터가 지금 문서와 맞는지 |
| `test_commerce.py` | 취소·반품 판정 규칙과 지식 문서 숫자의 일치, 고객 범위 |
| `test_tools.py` | 도구 스키마, 허용 목록, 쓰기 전 확인 코드와 동의 표현 |
| `test_checks.py` | 사실 추출, 판정 계산, 판정 모델 실패 시 규칙으로 대체 |
| `test_agent_graph.py` | 걸린 초안의 보류 → 재작성 → 인계, 오류 시 안전한 인계 |
| `test_service_api.py` | HTTP 전체 흐름: 답변, 인계 수명 주기, 지표, SSE, 웹훅 |
| `test_access.py` | 계정별 접근 범위(남의 대화는 404), 관리자 전체 보기, 보관 기간 |
| `test_accounts.py` | 가입·체험 계정·로그인·로그아웃·세션 만료, 비밀번호 규칙과 해시, 역할별 권한, 계정 중지와 비밀번호 재설정이 세션을 끝내는지, 감사 기록, 시도 횟수 제한 |
| `test_store.py` | SQLite·Postgres 저장소: 스키마 버전, 동시 쓰기, 정리 |
| `test_multi_server.py` | 서버 두 대가 저장소 하나를 쓸 때: 확인 코드를 A 가 내고 B 가 실행, 같은 대화에 겹쳐 온 메시지는 차례로 처리, 같은 주문 동시 취소는 한 번만, 요청 한도·비용 상한 합산, 프로세스 두 개를 띄워 번갈아 요청 |
| `test_anthropic_llm.py` | Claude 호출부의 요청 본문, 응답 해석, 재시도 |
| `test_prompts.py` | 버전 로딩, 잠금, 변경 이유 필수 |
| `test_evals.py` | 채점기, 기준선, 신뢰구간, 평가용 동결, 사람 검수 표본 |
| `test_eval_data.py` | 부품별 평가 자료 검증, 검색 게이트 |
| `test_agent_data_contracts.py` | 평가 자료의 형식과 중복 ID |
| `test_scoped_agent_evals.py` | 그럴듯하게 틀린 답을 떨어뜨리는 채점 |
| `test_customer_case_evidence.py` | 새 문항 점수를 원본 기록으로 다시 세기 |
| `test_gates.py` | 게이트와 배포 판단이 나쁘게 바꾼 입력을 막는지 |
| `test_fact_mutations.py` | 금액·기간을 바꾼 문장을 근거 규칙이 막는지 |
| `test_fact_subjects.py` | 근거에 있는 값을 다른 대상에 붙인 문장을 표시하는지, 맞는 문장은 건드리지 않는지 |
| `test_duration_facts.py` | 기간 대조(단위 변환, 영업일과 달력일) |
| `test_business_days.py` | 영업일 달력과 범위 밖 처리 |
| `test_promises.py` | 지킬 수 없는 약속을 코드가 막는지, 마쳤다는 말이 그 주문의 조회·실행 결과와 맞는지 |
| `test_compromised_model.py` | 모델의 출력을 공격자가 쓴다고 둘 때: 남의 주문 조회, 확인 코드 없는 쓰기, 허용 목록 밖 도구, 근거에 글 심기, 하지 않은 처리를 마쳤다는 답, 끝나지 않는 호출 |
| `test_offers.py` | 지킬 수 없는 도착 예정일 안내를 코드가 막는지 |
| `test_resolution_v2.py` | 해결 판정 v2, 재문의 기록, 운영 지표 |
| `test_response_metrics.py` | 대화당 응답 수 집계 |
| `test_judge_app.py` | 판정 API 단독 앱: 본 앱과 같은 판정, 토큰·비용 상한 |
| `test_sendbird.py` | Sendbird 봇: 요청 확인, 중복 무시, 입력 중 표시, 스트리밍 |
| `test_langgraph_runner.py` | LangGraph 실행기가 기본 실행기와 같은 결과를 내는지 |
| `test_replay.py` | 저장된 대화를 평가 문항 후보로 옮기기 |
| `test_otlp.py` | OTLP 내보내기의 본문 모양과 실패 처리 |
| `test_simulate.py` | 시뮬레이션 고객 하네스 |
| `test_docsite.py` | 문서 사이트(`/docs`)의 변환 규칙과 주소 |
| `test_small_modules.py` | 기준 시각, 한도 검사, 명령줄, 비밀 값 검사기 |

## CI (`ci.yml`)

| 작업 | 하는 일 |
|---|---|
| `checks` | 린트·타입, 테스트(`--cov-fail-under=85`, SQLite + Postgres), 프롬프트 잠금, 평가 자료, 검색 게이트, 비밀 값 검사(`scripts/scan_secrets.py`), 판정 API 단독 기동 |
| `security` | 의존 패키지 취약점 검사(`pip-audit`) |
| `ui` | 화면 점검(`tests/e2e/run.sh`) |
| `image` | 배포 이미지를 빌드하고 띄워서 확인. 같은 이미지로 컨테이너 두 대와 Postgres 를 띄워 로그인·대화·동시 메시지·로그아웃이 두 대에 걸쳐 맞는지 본다 |

로컬에서는 Postgres 쪽 테스트가 건너뛰어져 커버리지가 CI 보다 낮게 나온다.

`uptime.yml` 은 코드가 아니라 배포본을 본다: 한국 시간 08\~24시에 몇 분마다 공개 데모의 `/healthz` 를 부르고, 하루 한 번 모델 호출이 켜져 있는지 확인한다. 실패하면 GitHub 가 메일로 알린다.

## 화면 점검 (`tests/e2e/`)

`tests/e2e/run.sh` 가 서버 세 개를 띄우고 Playwright 로 1440×900 과 390×844 에서 314항목을 본다.

| 서버 | 보는 것 | 스크립트 |
|---|---|---|
| 규칙 엔진, 저장 기록 없음 (8811) | 대화·인계·오류 흐름 | `ui_flows.js` |
| 모델 꺼짐, 저장 기록 없음 (8812) | 아무것도 없을 때의 화면 | `ui_model_off.js` |
| 모델 꺼짐, 저장 기록 있음 (8813) | 실제 모델로 만든 기록을 읽기 전용으로 | `ui_recordings.js` |

- 대상: 고객·상담원·운영 화면, 위젯, `/cases`, `/review`, `/docs`, 로그인·가입·체험 계정, 계정별 접근 범위, 관리자의 계정 관리와 감사 기록.
- 모든 화면: 가로 스크롤 없음, 누르는 대상의 높이 40px 이상, 콘솔 오류 없음.
- 실제 모델에 실시간으로 문의하는 화면은 점검하지 않는다.
- 캡처를 2배 해상도로 찍기: `SCALE=2 SHOTS_DIR=var/shots tests/e2e/run.sh`

## 손으로 해 보기

```bash
BATONDESK_LLM_MODE=scripted batondesk serve      # 규칙 엔진(LLM 아님)
batondesk serve                                  # 키 없음: 저장된 기록만 읽기 전용
ANTHROPIC_API_KEY=… batondesk serve              # 실제 모델
```

`http://localhost:8000` 에서 고객 화면 → 상담원 화면 → 운영 화면 순서로 본다.
