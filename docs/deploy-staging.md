# 스테이징(시험용) 서비스

> **한 번 만들어 확인했다.** Render 블루프린트(`render.staging.yaml`)로 만든 서비스에서 `/healthz` 200 과 실제 모델 답 한 건(근거 판정 통과)을 받았고, `deploy-staging` 워크플로로 커밋을 올렸다. 평가·부하·장시간 운영은 확인하지 않았다. 주소는 적지 않는다.

공개 데모는 `main` 에 push 하면 검사·평가 게이트를 거쳐 바로 배포된다. 프롬프트나 검사를 바꾼 커밋을 사람이 실제 모델로 먼저 눌러 보고 싶을 때를 위한 두 번째 서비스가 스테이징이다.

## 만드는 순서

1. Render 대시보드에서 New > Blueprint 로 이 저장소를 고르고 파일 이름에 `render.staging.yaml` 을 지정한다.
2. 만들어진 서비스의 Environment 에서 `ANTHROPIC_API_KEY`, `BATONDESK_ADMIN_PASSWORD` 를 직접 넣는다(채팅이나 저장소에 적지 않는다). 공개 데모와 다른 키를 쓰면 비용이 따로 잡힌다.
3. 서비스 Settings 의 Deploy Hook 주소를 GitHub 저장소 Secrets 에 `RENDER_STAGING_DEPLOY_HOOK_URL` 로 넣는다.
4. 배포는 `.github/workflows/deploy-staging.yml` 을 Actions 화면에서 손으로 돌린다(`ref` 를 비우면 main 의 최신 커밋). 게이트 밖이고, 시크릿이 없으면 실패한다. 올라간 커밋은 `/v1/release` 로 확인한다.

## 공개 데모와 다른 점

| | 공개 데모 | 스테이징 |
|---|---|---|
| 블루프린트 | `render.yaml` | `render.staging.yaml` |
| 하루 비용 상한 | 1.5달러 | 0.5달러 |
| 시간당 요청 수 | 40 | 20 |
| Postgres | 선택 | 두지 않음(재배포하면 기록이 초기화된다) |

## 한계

- 무료 인스턴스라 15분 동안 접속이 없으면 잠든다. 재배포마다 대화 기록이 사라진다.
- 스테이징을 거치게 하는 절차(스테이징에서 사람이 확인해야 공개 데모로 가는 승인)는 만들지 않았다. 지금의 안전장치는 검사·평가 게이트뿐이다.
