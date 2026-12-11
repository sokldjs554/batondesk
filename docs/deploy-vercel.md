# 판정 API를 Vercel 함수로 배포하기

> 모든 주문·고객·정책 데이터는 가상의 예시 쇼핑몰 "바통마켓"의 **예시 데이터**입니다.

판정 API 두 개만 Vercel Functions(서버리스)로 따로 올린다. 화면이 있는 전체 앱은 Render 에 둔다. 배포본: <https://batondesk-judge.vercel.app> (OpenAPI 문서 `/docs`)

| 엔드포인트 | 하는 일 |
|---|---|
| `POST /v1/checks/grounding` | 근거 일치 판정. `use_llm=false` 면 규칙 검사(금액·기간·날짜 대조)만 한다 |
| `POST /v1/checks/resolution` | 대화 해결 여부 판정 |
| `GET /healthz`, `GET /v1/release` | 상태, 배포된 커밋과 프롬프트 버전 |

요청·응답 형식과 판정 결과는 본 앱의 같은 엔드포인트와 같다(`tests/test_judge_app.py`).

## 왜 판정 API만 올리나

- 판정 API 는 상태가 없다. DB 도 지식 검색도 쓰지 않는다.
- 전체 앱은 저장소가 있어야 한다. 서버리스에 올리려면 Postgres 를 붙여야 하고(SQLite 는 인스턴스마다 파일이 갈린다) 올려 보지 않았다.
- Vercel 파이썬 함수의 한도는 압축을 푼 크기 225MB 다. 저장소 전체 의존성은 299MB, 판정 API 의존성은 75MB 다.

## 파일

| 파일 | 역할 |
|---|---|
| `src/batondesk/judge_app.py` | 판정 API 만 있는 FastAPI 앱 |
| `api/index.py`, `api/requirements.txt` | Vercel 진입점과 이 함수의 의존성 |
| `vercel.json` | 모든 경로를 `api/index` 로, 필요 없는 폴더 제외, 최대 실행 60초, push 자동 배포 끔. `"framework": null` 이 없으면 루트 의존성 전체를 설치해 한도를 넘긴다 |
| `scripts/judge_smoke.py` | 판정 API 가 규칙 검사로 답하는지 확인(모델 호출 없음). `--url` 로 배포본에 돌린다 |

## 배포 순서

1. Anthropic 콘솔에 이 배포용 작업 공간을 만들고 월 지출 한도를 건 뒤 API 키를 새로 만든다. 배포 전체의 비용 상한은 이 한도다.
2. Vercel 에서 **Add New → Project** 로 저장소를 가져온다. Framework Preset 은 Other, **Root Directory 는 비워 둔다**.
3. 환경 변수를 넣고 **Deploy** 를 누른다.
4. Vercel **Settings → Git → Deploy Hooks** 에서 `main` 훅을 만들어 GitHub Actions 시크릿 `VERCEL_DEPLOY_HOOK_URL` 에 넣는다. `deploy` 워크플로가 게이트를 통과한 커밋에서만 훅을 부른다.
5. GitHub Actions 변수 `JUDGE_API_URL` 에 Production 주소를 넣는다. `live-gate` 워크플로가 배포본에 `judge_smoke.py` 를 돌린다.

| 환경 변수 | 값 | 필수 |
|---|---|---|
| `ANTHROPIC_API_KEY` | 1단계의 키 | 모델 판정에 필수. 없으면 규칙 검사만 한다 |
| `BATONDESK_JUDGE_API_TOKEN` | 긴 문자열 | 선택. 넣으면 모델 판정 요청에 `Authorization: Bearer <토큰>` 이 필요하다 |
| `BATONDESK_DAILY_USD_CAP` | 예: `0.5` | 선택. 인스턴스별 하루 추정 비용 상한(기본 1.5) |
| `BATONDESK_RATE_LIMIT_PER_HOUR` | 예: `20` | 선택. 인스턴스별 IP 당 시간당 모델 판정 요청 수(기본 40) |

## 부르는 법

```bash
curl -s https://batondesk-judge.vercel.app/v1/checks/grounding \
  -H 'content-type: application/json' \
  -d '{"answer": "반품은 14일 이내에 가능합니다.", "evidence": [{"id": "K1", "text": "받은 날부터 7일 이내에 반품을 신청할 수 있습니다."}], "use_llm": false}'
```

토큰을 건 배포에서 모델 판정을 부를 때는 `-H "Authorization: Bearer $BATONDESK_JUDGE_API_TOKEN"` 을 붙인다.

## AWS Lambda·Cloud Run

같은 `judge_app` 을 올린다.

Lambda (`deploy/lambda/handler.py`, Mangum 사용):

```bash
bash deploy/lambda/build.sh          # deploy/lambda/judge.zip (19MB). 묶음 안 GIT_SHA 에 커밋을 적는다
```

파이썬 3.12(x86_64) 함수에 `judge.zip` 을 올리고 핸들러를 `handler.handler` 로 둔 뒤 Function URL 을 켠다. 환경 변수는 위 표와 같다.

- `ci` 는 push 마다 묶음을 만들어 Function URL 이벤트 모양으로 불러 본다(`scripts/lambda_smoke.py`, AWS 계정 없이).
- `deploy` 워크플로의 `lambda` 작업은 게이트를 통과한 커밋만 `aws lambda update-function-code` 로 올린다. Actions 시크릿 `AWS_ACCESS_KEY_ID`·`AWS_SECRET_ACCESS_KEY`(이 함수의 `lambda:UpdateFunctionCode`·`lambda:GetFunctionConfiguration` 권한만 가진 IAM 사용자)와 변수 `AWS_REGION`·`LAMBDA_FUNCTION_NAME` 이 있을 때만 돈다.
- `live-gate` 워크플로의 `judge-lambda` 작업은 시크릿 `JUDGE_LAMBDA_URL` 이 있으면 배포된 커밋을 확인하고 `judge_smoke.py` 를 돌린다. 주소는 로그에 찍지 않는다.

Cloud Run 같은 컨테이너 호스트에는 `deploy/judge/Dockerfile` 로 만든 이미지를 올린다(`docker build -f deploy/judge/Dockerfile .`).

## 확인한 것

- Vercel: `scripts/judge_smoke.py --url` 4항목과 배포된 커밋 확인 통과, 모델 해결 판정 1회 응답.
- Lambda: 손으로 올린 묶음에서 `/healthz`, 규칙 검사 판정, 토큰 없을 때 401, 토큰을 붙인 모델 근거 판정 1건과 모델 해결 판정 1건(resolution-v1, 첫 호출 25.7초)을 확인했다. 2026-12-11 `deploy` 의 `lambda` 작업이 커밋 ef74b4e 를 올렸고 `live-gate` 의 `judge-lambda` 가 배포된 커밋과 `judge_smoke.py` 4항목을 확인했다.
- Cloud Run: 이미지를 빌드해 보지 못했고 올려 본 적이 없다.

## 한계

- 하루 비용 상한과 요청 수 제한은 인스턴스마다 따로 센다.
- Vercel 배포본은 모델 판정에 토큰을 걸지 않았다.
- 콜드 스타트 시간과 부하는 재지 않았다.
- Lambda 의 배포 뒤 확인은 모델을 부르지 않는다.
