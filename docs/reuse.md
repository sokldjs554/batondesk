# 기존 저장소 조사와 재사용 범위

같은 계정의 기존 저장소 13개와 `chartwire` 의 문서 관례를 조사했다. 각 저장소의 최신 커밋만 봤다.

## 결론

고객 상담·상담원 인계 제품에 해당하는 기존 저장소는 없었다. 새 프로젝트로 만들었고, 검색의 토크나이저와 BM25만 코드로 가져왔다. 나머지는 구조와 관례를 참고해 새로 썼다.

## 코드로 가져온 것

출처는 모두 `kodoc-ai` @ `d7d332c` 다. 각 파일 맨 위에 출처와 바꾼 점을 적었다. `kodoc-ai` 에는 라이선스 파일이 없지만 같은 작성자의 저장소다.

| 가져온 파일 | 이 저장소의 파일 | 바꾼 점 |
|---|---|---|
| `src/kodoc/rag/tokenizer.py` | `src/batondesk/kb/tokenizer.py` | 상담 복합어 24개를 사용자 사전에 등록, 사전 구성을 줄여 메모리 절감 |
| `src/kodoc/rag/bm25.py` | `src/batondesk/kb/bm25.py` | 타입 표기 정리 |
| `src/kodoc/rag/retriever.py` 의 RRF 융합 | `src/batondesk/kb/retriever.py` | 임베딩 랭커를 문자 n-gram 랭커로 교체, 유의어 확장 추가 |

## 구조·관례만 참고하고 새로 쓴 것

| 참고한 곳 | 이 저장소에서 |
|---|---|
| `five-whys-agent` 의 도구 호출 루프와 LLM Protocol | `llm/base.py` 의 `LLMClient`, `llm/scripted.py` 의 대역, `tools/executor.py` 의 `ToolResult` |
| `quarterguard` 의 비용 장부와 단계별 실행 기록 | `store/repo.py` 의 `spend_today`/`add_spend`, 턴 실행 기록 |
| `chartwire` 의 문장 단위 근거 대조 | `checks/facts.py`, `checks/grounding.py` |
| `chartwire` 의 배포 커밋 엔드포인트, 평가 자료 동결 | `GET /v1/release`, `data/evals/FROZEN.json`, `python -m batondesk.evals check-frozen` |
| `chartwire` 의 문서 관례 | `docs/how-this-was-built.md`, `docs/limitations.md` |

## 일부러 따라 하지 않은 것

| 기존 저장소의 방식 | 여기서는 |
|---|---|
| `minwon-rag` 의 벡터 거리 문턱값으로 답이 있는지 가리기 | 모델이 근거를 보고 판단하고, 그 판단을 평가 문항으로 잰다 |
| 키워드 일치 hit@k, 개발용/평가용 미분리 | 평가 자료를 개발용과 평가용으로 나누고 평가용을 동결한다 |
| SQLite FTS5 기본 토크나이저와 해싱 임베딩 | Kiwi 형태소 분석을 쓴다 |
| 평가 스크립트를 버전마다 복사 | 프롬프트를 데이터 파일로 두고 해시를 잠근다(`prompts/`) |
| 메모리 dict 저장 | SQLite 에 저장한다 |

## 조사한 저장소 목록

`minwon-rag`, `five-whys-agent`, `quarterguard`, `kodoc-ai`, `ko-search-clinic`, `medical-rag-qa`, `meeting-todo-agent`, `llm-data-analyst-agent`, `datatalk`, `PolicyGate`, `aiops-sentinel`, `careflow-backend`, `fitwitness`, `chartwire`.

## 글꼴

`web/fonts/pretendard/` 는 Pretendard Variable 1.3.9(npm `pretendard`, 길형진, SIL Open Font License 1.1)의 동적 부분집합(woff2 92조각)과 CSS, 라이선스 전문이다. 수정하지 않고 넣었다.
