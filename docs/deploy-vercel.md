# 판정 API를 Vercel 함수로 배포하기

> 모든 주문·고객·정책 데이터는 가상의 예시 쇼핑몰 "바통마켓"의 **예시 데이터**입니다.

판정 마이크로 API 두 개만 Vercel Functions(서버리스)로 따로 올린다. 화면이 있는 전체 상담 앱은 지금처럼 Render 에 둔다.

| 엔드포인트 | 하는 일 |
|---|---|
| `POST /v1/checks/grounding` | 근거 일치 판정(환각 탐지). 답변을 주장 단위로 나눠 근거가 뒷받침하는지 본다. `use_llm=false` 면 규칙 검사(금액·기간·날짜 대조)만 한다 |
| `POST /v1/checks/resolution` | 대화 해결 여부 판정 |
| `GET /healthz`, `GET /v1/release`, `GET /docs` | 상태, 배포된 커밋과 프롬프트 버전, OpenAPI 문서 |

요청·응답 형식과 판정 결과는 본 앱의 같은 엔드포인트와 같다(같은 판정기·같은 프롬프트 파일을 쓴다). `tests/test_judge_app.py` 가 본 앱 테스트와 같은 입력으로 같은 결과를 확인한다.

## 왜 판정 API만 올리나

Vercel·AWS Lambda·GCP Cloud Functions 는 요청이 많아지면 인스턴스를 여러 개 띄우고, 인스턴스끼리 디스크와 메모리를 나누지 않는다.

- **전체 앱은 그대로 못 올린다.** 대화 기록을 컨테이너 안의 SQLite 에 둔다. 인스턴스마다 DB가 따로 생기면 고객 화면에서 만든 인계 건이 상담원 화면에 안 보일 수 있다. 하루 비용 상한도 인스턴스마다 따로 세게 된다. 옮기려면 외부 DB로 바꿔야 한다(하지 않았다).
- **판정 API는 상태가 없다.** 입력(답변·근거·대화)을 받아 판정만 돌려준다. DB도 지식 검색(형태소 분석기)도 쓰지 않는다.
- **배포 묶음 한도.** Vercel 파이썬 함수는 압축을 푼 크기가 225MB 를 넘으면 안 된다. 저장소 전체 의존성은 299MB 다(형태소 분석기 모델만 105MB). 판정 API 의존성(`api/requirements.txt`)은 75MB 다.

## 저장소에 있는 것

| 파일 | 역할 |
|---|---|
| `src/batondesk/judge_app.py` | 판정 API만 있는 FastAPI 앱. 본 앱의 판정기·프롬프트·요청 형식을 그대로 쓴다 |
| `api/index.py` | Vercel 진입점. `src/` 를 경로에 넣고 `app` 을 만든다 |
| `api/requirements.txt` | 이 함수에만 설치할 의존성(LangChain, FastAPI 등). Vercel 은 진입점과 같은 폴더의 의존성 파일을 먼저 쓴다 |
| `api/.python-version` | 파이썬 3.12 |
| `vercel.json` | 프레임워크 자동 인식을 끄고(`"framework": null`), 모든 경로를 `api/index` 로 보내고, 판정에 필요 없는 폴더(`web`, `kb`, `data`, `eval_results` 등)를 함수 묶음에서 뺀다. 함수 최대 실행 시간 60초 |
| `scripts/judge_smoke.py` | 판정 API가 뜨고 규칙 검사로 답하는지 확인(모델 호출 없음). CI 는 `api/requirements.txt` 만 설치한 환경에서, 배포 검사는 공개 주소에 돌린다 |

`"framework": null` 이 필요한 이유: 이 저장소는 루트의 `pyproject.toml` 에 FastAPI 가 있어 Vercel 이 FastAPI 프로젝트로 자동 인식한다. 그 방식은 루트의 의존성 전체(315MB)를 설치해 한도를 넘기고, 넘는 부분을 실행할 때 내려받게 바뀐다. 2026-12-01 에 Vercel CLI 68.0.0 의 `vercel build` 로 두 방식을 모두 빌드해 확인했다.

## 배포 순서 (저장소 주인이 한다)

### 1. 이 배포에만 쓸 Anthropic API 키 만들기

서버리스 인스턴스끼리는 비용 장부를 나누지 않으므로, 앱 안의 하루 비용 상한(`BATONDESK_DAILY_USD_CAP`)과 시간당 요청 수 제한은 인스턴스마다 따로 센다. **배포 전체의 상한은 Anthropic 콘솔에서 건다.**

1. Anthropic 콘솔에서 이 배포용 작업 공간(Workspace)을 하나 만든다.
2. 그 작업 공간에 월 지출 한도를 낮게 건다(예: 5달러).
3. 그 작업 공간에서 API 키를 새로 만든다. Render·GitHub 에 넣은 키와 따로 쓴다.

키는 채팅이나 파일에 적지 않는다. 아래 3단계에서 Vercel 화면에 바로 붙여 넣는다.

### 2. Vercel 프로젝트 만들기

1. <https://vercel.com> 에 GitHub 계정으로 가입한다(Hobby 요금제는 무료이며 개인·비상업 용도다).
2. **Add New → Project** 에서 `sokldjs554/batondesk` 를 가져온다(Import).
3. Framework Preset 은 Other 로 둔다(`vercel.json` 이 자동 인식을 끄지만 화면과 맞춰 둔다). **Root Directory 는 비워 둔다**(저장소 루트). `api` 로 두면 함수가 아니라 파일이 그대로 올라간다(아래 "처음 배포에서 겪은 것").

### 3. 환경 변수

**Environment Variables** 에 넣는다.

| 이름 | 값 | 필수 |
|---|---|---|
| `ANTHROPIC_API_KEY` | 1단계에서 만든 키 | 모델 판정을 쓰려면 필수. 없으면 규칙 검사만 한다 |
| `BATONDESK_JUDGE_API_TOKEN` | 아무 긴 문자열 | 선택. 넣으면 모델을 부르는 요청은 `Authorization: Bearer <토큰>` 이 있어야 한다 |
| `BATONDESK_DAILY_USD_CAP` | 예: `0.5` | 선택. 인스턴스 하나의 하루 추정 비용 상한(기본 1.5) |
| `BATONDESK_RATE_LIMIT_PER_HOUR` | 예: `20` | 선택. 인스턴스 하나에서 IP 하나가 한 시간에 보낼 수 있는 모델 판정 요청 수(기본 40) |

그다음 **Deploy** 를 누른다. 이후에는 `main` 에 push 할 때마다 Vercel 이 다시 배포한다.

### 3-1. 평가 게이트 뒤에서만 배포하기 (2026-12-08 부터)

처음 설정대로면 Vercel 은 `main` 에 push 할 때마다 바로 배포한다. 그러면 검사(`ci`)나 실제 모델 평가(`eval-live`)에 떨어진 커밋도 판정 API 에는 올라간다. 본 앱(Render)과 같은 게이트를 지나게 하려면:

1. Vercel 프로젝트 **Settings → Git → Deploy Hooks** 에서 이름(예: `gate`)과 브랜치 `main` 으로 훅을 만들고 주소를 복사한다.
2. GitHub 저장소 **Settings → Secrets and variables → Actions → Secrets** 에 `VERCEL_DEPLOY_HOOK_URL` 로 넣는다.
3. 그 뒤 `deploy` 워크플로가 게이트를 통과한 커밋에서 Render 훅 다음에 이 훅을 부른다(`.github/workflows/deploy.yml`). 시크릿이 없으면 알림만 남기고 넘어간다.
4. 훅으로 배포되는 것을 한 번 확인한 뒤 `vercel.json` 에 `"git": {"deploymentEnabled": {"main": false}}` 를 넣어 Vercel 의 push 자동 배포를 끈다. 이 순서를 지키지 않으면 판정 API 가 새 커밋을 받지 못한다.

이 저장소의 상태(2026-12-09): `deploy` 실행 로그에 `Vercel Deploy Hook → 201` 이 찍히는 것을 확인했고, 그 뒤 `vercel.json` 에 위 설정을 넣었다. 이 설정을 넣은 커밋이 훅으로 실제 배포되는지는 다음 `deploy` 실행에서 다시 확인한다.

훅은 부르는 순간의 `main` 머리를 배포한다. `deploy` 는 그사이 `main` 에 더 새 커밋이 올라왔으면 배포하지 않으므로(그 커밋이 자기 게이트를 지난 뒤 배포된다) 게이트를 지나지 않은 커밋이 올라가지는 않는다. 다만 판단과 훅 호출 사이의 몇 초 안에 새 커밋이 올라오면 그 커밋이 먼저 배포될 수 있다.

### 4. 확인과 배포 검사 연결

1. 배포가 끝나면 프로젝트의 Production 주소(`https://<프로젝트 이름>.vercel.app`)에서 `/healthz` 와 `/docs` 를 열어 본다. 미리보기 배포(브랜치·PR)의 주소는 Vercel 로그인이 필요할 수 있으니 Production 주소를 쓴다.
2. GitHub 저장소 **Settings → Secrets and variables → Actions → Variables** 에 `JUDGE_API_URL` 을 그 주소로 넣는다.
3. 그 뒤로 `main` 에 push 할 때마다 `live-gate` 워크플로의 `judge-api` 작업이 그 주소가 새 커밋을 서빙할 때까지 기다린 뒤 `scripts/judge_smoke.py --url` 을 돌린다(모델 호출 없음).

## 배포본 (2026-12-02)

- 주소: <https://batondesk-judge.vercel.app> (OpenAPI 문서 `/docs`)
- 커밋 `4a27a45` 를 서빙하는 것을 `/v1/release` 로 확인했다. `scripts/judge_smoke.py --url` 4항목(상태, 프롬프트 버전, 규칙 검사 근거 판정, 인계 대화 해결 판정)과 배포된 커밋 확인 통과.
- 모델 판정 1회: 해결 여부 판정이 `resolved_confirmed` 로 응답(모델 `claude-haiku-5-5`, 1.5초, 추정 0.0002달러). 환경 변수의 API 키가 들어간 것을 이것으로 확인했다.
- 모델 판정 토큰(`BATONDESK_JUDGE_API_TOKEN`)은 걸지 않았다(`/` 의 `token_required_for_model: false`).

### 처음 배포에서 겪은 것

처음 배포한 주소가 판정 API 대신 `api/index.py` 파일을 그대로 내려받게 했다. 프로젝트의 **Root Directory** 가 `api` 로 되어 있어서 Vercel 이 그 폴더만 정적 파일로 올렸기 때문이다(`vercel.json` 과 `src/` 가 묶음에 없었다). Settings 에서 Root Directory 를 비우고, Framework Preset 을 Other 로 두고, 빌드 캐시 없이 다시 배포해 고쳤다.

## 부르는 법

규칙 검사만(모델 호출 없음):

```bash
curl -s https://batondesk-judge.vercel.app/v1/checks/grounding \
  -H 'content-type: application/json' \
  -d '{"answer": "반품은 14일 이내에 가능합니다.", "evidence": [{"id": "K1", "text": "받은 날부터 7일 이내에 반품을 신청할 수 있습니다."}], "use_llm": false}'
```

모델 판정(토큰을 걸었다면 헤더 추가):

```bash
curl -s https://batondesk-judge.vercel.app/v1/checks/resolution \
  -H 'content-type: application/json' \
  -H "Authorization: Bearer $BATONDESK_JUDGE_API_TOKEN" \
  -d '{"messages": [{"role": "고객", "text": "반품 접수됐나요?"}, {"role": "AI", "text": "네, 접수됐습니다."}, {"role": "고객", "text": "감사합니다!"}]}'
```

## 같은 판정 API 를 AWS Lambda·Cloud Run 으로 올리는 길 (Lambda 는 2026-12-09 에 한 번 올려 확인, Cloud Run 은 올려 본 적 없음)

공고가 Lambda·GCP Cloud Functions 를 같이 말해서, 같은 `judge_app` 을 두 곳에도 올릴 수 있게 묶음을 만들었다. **Lambda 는 2026-12-09 에 저장소 주인이 AWS 콘솔에서 올렸고(Python 3.12, x86_64, Function URL), 아래 "Lambda 에서 확인한 것"만 실제 함수에 대해 확인했다. Cloud Run 은 올려 본 적이 없다.** 표의 "확인한 것"은 이 컨테이너에서 확인한 것이다.

| 파일 | 역할 | 확인한 것 | 확인하지 못한 것 |
|---|---|---|---|
| `deploy/lambda/handler.py`, `deploy/lambda/requirements.txt` | Lambda 진입점. ASGI 앱을 Lambda 이벤트로 바꾸는 일은 Mangum(MIT)이 한다. 의존성은 `api/requirements.txt` + `mangum` | 형태소 분석기 없이 이 파일 목록만 설치한 새 가상환경에서 API Gateway HTTP API(v2) 이벤트 세 개(`/healthz`, `/v1/release`, 규칙 검사 판정)를 넣어 200 과 `ungrounded` 응답을 받았다 | 메모리·시간 제한이 실제 모델 호출에 충분한지, 요청이 몰릴 때의 동작(아래 "Lambda 에서 확인한 것" 참고) |
| `deploy/judge/Dockerfile` | Cloud Run·ECS 같은 컨테이너 호스트용 작은 이미지(판정 프롬프트만 싣는다) | 같은 시작 명령(`uvicorn --factory batondesk.judge_app:create_judge_app`)을 이 저장소에서 띄워 `/healthz`, `/v1/release` 가 답하는 것을 봤다 | **이미지를 빌드하지 못했다**(이 컨테이너에는 도커 데몬이 없다). Cloud Run 에서의 실제 동작 |

### Lambda (저장소 주인이 한다)

```bash
# 저장소 루트에서. 묶음은 deploy/lambda/build/ 에 만든다(저장소에 넣지 않는다).
# 플랫폼 지정이 있어 Mac·Windows 에서도 Lambda(Linux x86_64, Python 3.12)용 의존성을 받는다.
uv pip install --target deploy/lambda/build --python-platform x86_64-manylinux2014 --python-version 3.12 --only-binary :all: -r deploy/lambda/requirements.txt
cp deploy/lambda/handler.py deploy/lambda/build/
mkdir -p deploy/lambda/build/src && cp -r src/batondesk deploy/lambda/build/src/
cp -r prompts deploy/lambda/build/prompts
(cd deploy/lambda/build && zip -qr ../judge.zip .)
```

Lambda 함수를 파이썬 3.12 로 만들고 `judge.zip` 을 올린 뒤, 핸들러를 `handler.handler` 로 두고 Function URL 을 켠다. 환경 변수는 Vercel 때와 같다(`ANTHROPIC_API_KEY`, `BATONDESK_JUDGE_API_TOKEN`, 이 배포 전용 키에 Anthropic 콘솔의 지출 한도). 압축을 푼 크기가 250MB 를 넘으면 컨테이너 이미지(아래)로 올린다.

#### Lambda 에서 확인한 것 (2026-12-09, 한 번, 이 컨테이너에서 Function URL 로)

묶음은 이 저장소의 `src/batondesk` 와 `prompts/` 를 Linux x86_64·Python 3.12 용 의존성과 함께 압축한 것이다(압축 19MB, 푼 크기 약 82MB, 한도 250MB 의 3분의 1 안쪽). 저장소 주인이 콘솔에서 함수를 만들고 올렸으며, 환경 변수(모델 키, `BATONDESK_JUDGE_API_TOKEN`)도 콘솔에 직접 넣었다. 주소는 인증 없이 열려 있어 이 저장소에는 적지 않는다.

| 확인 | 결과 |
|---|---|
| 핸들러를 `handler.handler` 로 바꾸기 전 | `/healthz` 가 502. 기본 핸들러 이름이 그대로여서 코드를 못 찾은 것으로 보이고, 바꾼 뒤 풀렸다(로그는 보지 않았다) |
| `GET /healthz`, `GET /v1/release` | 200. 엔진 `live`, 프롬프트 grounding-v5·resolution-v1. 바꾼 뒤 첫 요청은 7.8초(콜드 스타트로 보이지만 따로 재지 않았다). `/v1/release` 의 `commit` 은 `unknown` 이다(커밋 번호를 묶음에 넣지 않았다) |
| `POST /v1/checks/grounding` (규칙 검사) | 200. `ungrounded`, 어긋난 값 `14일`·`5,000원` 둘 다 잡음 |
| 토큰 없이 모델을 쓰는 요청 | 401 `token_required`. `use_llm=true` 근거 판정과 해결 판정 둘 다 |
| 토큰을 붙인 모델 판정 1회 (저장소 주인이 AWS CloudShell 에서 직접 보내고 결과를 알려 줌) | `mode` `llm+rules`, 판정 `ungrounded`. 같은 근거 문서와 어긋난 답(반품 14일·배송비 5,000원 대 근거 7일·3,000원)에서 두 주장 모두 `contradicted`. 모델 claude-haiku-5-5, 프롬프트 grounding-v5, 판정 지연 7.0초, 비용 $0.00066. 이 한 건은 내가 보낸 것이 아니라 알려 준 응답을 옮긴 것이다 |

**확인하지 않은 것.** 모델 판정은 위 한 건뿐이다(한 건이라 통과율이나 지연 분포는 말할 수 없다. 7.0초는 같은 판정의 평가 실행 중앙값 약 1.9초보다 길고, 콜드 스타트 탓인지 리전(시드니) 탓인지는 가르지 못했다). 해결 판정의 모델 경로는 보내지 않았다. 메모리 512MB·제한 시간 60초는 내가 추정한 값이고 재 본 값이 아니다. 동시에 요청이 몰릴 때의 동작, 인스턴스별로 따로 세는 시간당 요청 수·하루 비용 상한, CloudWatch 로그와 지출은 보지 않았다. 이 함수는 손으로 올린 묶음이라 `main` 의 평가 게이트와 자동 배포 밖에 있고, 코드를 바꾸면 다시 만들어 올려야 한다. 모델 키에는 Anthropic 콘솔의 지출 한도가 걸려 있어야 한다.

`scripts/judge_smoke.py --url <주소>` 는 토큰을 건 배포에서 해결 판정이 토큰 없이 401 을 돌려주는 것을 통과로 본다. 토큰을 환경 변수 `BATONDESK_JUDGE_API_TOKEN` 에 두고 돌리면 그 값으로 해결 판정을 확인한다. 이 한 군데는 이번에 스크립트가 토큰을 건 배포를 몰랐던 것을 고친 것이다.

### Cloud Run (저장소 주인이 한다)

```bash
docker build -f deploy/judge/Dockerfile --build-arg GIT_SHA=$(git rev-parse HEAD) -t REGION-docker.pkg.dev/PROJECT/REPO/batondesk-judge .
docker push REGION-docker.pkg.dev/PROJECT/REPO/batondesk-judge
gcloud run deploy batondesk-judge --image REGION-docker.pkg.dev/PROJECT/REPO/batondesk-judge --region asia-northeast3 --set-secrets ANTHROPIC_API_KEY=anthropic-key:latest
```

REGION·PROJECT·REPO 는 자리 표시다. 명령은 문서를 보고 적었고 실행해 보지 않았다.

### 평가 게이트 뒤에서 배포하기

Vercel 과 같은 원칙이다(앞의 3-1). 두 곳은 계정이 없어 자동 배포 단계를 만들지 않았다. 계정과 배포 방식(Deploy Hook 이 없는 두 곳은 OIDC 로 역할을 맡는 방식이 맞다)을 정한 뒤 `deploy.yml` 에 `deploy_gate.py` 가 `deploy` 라고 한 경우에만 도는 단계로 넣는다. 그 전까지 두 곳은 **게이트 밖**이다: 손으로 올리면 평가를 거치지 않은 커밋이 올라갈 수 있다.

## 한계

- 하루 비용 상한과 요청 수 제한은 인스턴스마다 따로 센다. 배포 전체의 상한은 Anthropic 콘솔의 지출 한도다.
- 판정 API만 서버리스다. 화면·대화·인계·운영 지표가 있는 전체 앱은 Render(컨테이너 1개)에 있다.
- 콜드 스타트 시간은 재지 않았다.
