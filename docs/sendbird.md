# Sendbird Chat 연동

BatonDesk 의 상담 AI 를 Sendbird Chat 의 **봇**으로 붙인 것입니다. 고객이 Sendbird 채널에 글을 쓰면 BatonDesk 가 지식 검색과 주문 조회로 답을 만들고, 근거 검사를 통과한 답만 봇 메시지로 채널에 올립니다. 근거를 못 찾으면 상담원에게 넘기는 것도 그대로입니다.

> 이 문서는 **연동 방법과 동작**을 적습니다. 실제 Sendbird 앱에서 확인한 결과는 맨 아래 "확인한 것"에 날짜와 함께 적고, 확인하지 않은 것은 적지 않습니다.

## 흐름

```
고객(Sendbird 클라이언트)
   │  채널에 메시지
   ▼
Sendbird ──(봇 콜백, bot_message_notification)──▶ POST /v1/channels/sendbird/bot
                                                       │ 확인 · 받은 번호 기록 → 곧바로 200
                                                       ▼
Sendbird ◀──(POST /v3/group_channels/{url}/typing)── "입력 중" 켜기
                                          지식 검색 · 주문 조회 · 근거 검사 (기존 에이전트)
Sendbird ◀──(DELETE …/typing)──────────────────────── "입력 중" 끄기
                                                       │
Sendbird ◀──(POST /v3/bots/{bot_userid}/send)──────────┘  (설정하면 send_stream)
   │  봇 메시지(+ data: 근거 문서 제목, 인계 여부)
   ▼
고객
```

- 채널·보낸 사람마다 BatonDesk 대화 하나를 이어 씁니다(`sendbird:{channel_url}:{user_id}`). 이전 대화를 기억하고 후속 질문에 답합니다.
- 상담원이 이어받은 대화에서는 봇이 답하지 않습니다(BatonDesk 상담원 화면과 같은 규칙).
- Sendbird 가 같은 콜백을 다시 보내도(200 을 못 받았을 때) 한 번만 답합니다. 받은 `message_id` 를 저장소의 `channel_receipts` 표에 적고, 이미 있으면 답하지 않습니다. 2026-12-08 전에는 서버 메모리에만 적어서, 서버가 다시 뜨면(배포, 무료 서버의 잠) 잊었습니다. 표의 기록은 대화 기록과 같은 30일 뒤에 지웁니다.
- 답을 만드는 동안(보통 수 초) 채널에 봇의 "입력 중" 표시를 띄우고, 답을 보내기 직전에 끕니다(그룹 채널만). 표시를 켜고 끄는 요청이 실패해도 답은 보냅니다.
- 봇 메시지의 `data` 에 `conversation_id`, `action`, `sources`(근거 문서 제목), `handoff` 가 JSON 으로 들어갑니다. 위젯이 근거 표시를 하려면 이 값을 읽으면 됩니다.

## 요청을 어떻게 믿는가

콜백 주소는 공개되어 있으니 아무나 보낼 수 있습니다. 모델 호출은 비용이므로 다음 순서로 확인합니다(`src/batondesk/channels/sendbird.py`).

1. `x-sendbird-signature` 헤더가 있으면 본문의 HMAC-SHA256(키는 마스터 API 토큰)과 맞아야 합니다. 틀리면 401.
2. 헤더가 없고 `BATONDESK_SENDBIRD_BOT_TOKEN` 을 설정했으면 본문의 `bot.bot_token` 이 같아야 합니다. 틀리면 401.
3. 둘 다 없으면, 답을 만들기 **전에** 그 메시지를 Sendbird 에서 다시 읽어 같은 채널·같은 보낸 사람·같은 글인지 확인합니다. 없는 메시지를 꾸며 보낸 요청은 모델을 부르지 않고 버립니다(200 으로 끝내 재전송은 막음).

어느 방법으로 믿었는지는 이벤트에 남습니다(`channel.sendbird.received`, `channel.sendbird.replied` 의 `verified_by`: `signature` / `bot_token` / `refetch`, 다시 읽어 봐도 없던 메시지는 `channel.sendbird.rejected`). 3번 방식에서는 다시 읽어 확인한 **뒤에** 받은 번호를 적습니다. 꾸민 요청이 앞으로 올 메시지 번호를 먼저 차지해 진짜 메시지를 막지 못하게 하려는 것입니다.

`BATONDESK_SENDBIRD_API_TOKEN` 이 없으면 이 주소는 503 입니다(연동을 켜지 않은 서버).

## 스트리밍으로 보내기 (기본 꺼짐)

Sendbird 는 모델이 만드는 글을 바로 흘려보내는 `POST /v3/bots/{bot_userid}/send_stream` 을 줍니다(첫 조각은 `message`·`channel_url`, 다음부터는 `message_delta`). `BATONDESK_SENDBIRD_STREAM=true` 로 켤 수 있습니다. 켜면 답을 띄어쓰기 자리에서 약 40자씩 나눠 한 요청에 이어 보내고, 어느 고객 메시지에 대한 답인지(`target_message_id`)를 적습니다.

기본으로 끈 이유:

- BatonDesk 는 **근거 검사를 지난 답만** 고객에게 보냅니다. 모델이 글을 만드는 동안 흘려보내면 검사에 걸릴 문장이 먼저 나갑니다. 그래서 스트리밍을 켜도 검사를 마친 글을 나눠 보낼 뿐이고, 첫 글자가 뜨는 시각은 빨라지지 않습니다. 기다리는 동안의 신호는 "입력 중" 표시가 맡습니다.
- 스트리밍 요청에는 `data`(근거 문서 제목, 인계 여부)를 실을 곳이 없습니다.

검사를 지나는 문장부터 흘려보내는 방식(문장 단위로 검사하고 통과한 문장만 내보내기)은 만들지 않았습니다. 한 문장을 이어지는 문장이 고치는 답("…가능합니다. 다만 주문제작 상품은 …")에서 앞 문장만 나가는 문제가 있습니다.

## 설정

서버(Render)의 환경 변수:

| 이름 | 값 | 필요 |
|---|---|---|
| `BATONDESK_SENDBIRD_APP_ID` | Sendbird Application ID | 필요 |
| `BATONDESK_SENDBIRD_API_TOKEN` | 마스터 API 토큰 (답 전송, 서명·메시지 확인) | 필요 |
| `BATONDESK_SENDBIRD_BOT_TOKEN` | 봇을 만들 때 받은 토큰 | 선택 (위 2번 방식을 쓸 때만) |
| `BATONDESK_SENDBIRD_CUSTOMER_ID` | 이 채널의 고객을 어느 예시 고객으로 볼지 (기본 `C-1001`) | 선택 |
| `BATONDESK_SENDBIRD_TYPING` | 답을 만드는 동안 "입력 중" 표시 (기본 `true`) | 선택 |
| `BATONDESK_SENDBIRD_STREAM` | 검사를 마친 답을 `send_stream` 으로 나눠 보내기 (기본 `false`, 위 절) | 선택 |

토큰은 저장소에 넣지 않습니다. 서버 환경 변수와 본인 터미널에만 둡니다.

봇과 테스트 채널 만들기 (본인 터미널에서):

```bash
export SENDBIRD_API_TOKEN=...   # 마스터 API 토큰
python scripts/sendbird_setup.py --app-id <Application ID>
```

실제로 한 마디 보내 봇 답을 기다려 보기:

```bash
python scripts/sendbird_setup.py --app-id <Application ID> --check
```

`--check` 는 테스트 고객으로 "반품하려면 배송비가 얼마예요?" 를 보내고, 봇의 답이 올 때까지 기다려 답과 걸린 시간을 출력합니다. 무료 서버가 자고 있으면 첫 답이 늦을 수 있어 기본 120초를 기다립니다.

## 코드

- `src/batondesk/channels/sendbird.py` — 서명 확인, 콜백 해석, Platform API 호출(답 보내기, 스트리밍, 입력 중 표시, 메시지 다시 읽기)
- `src/batondesk/store/repo.py` — `claim_channel_message`: 받은 메시지 번호를 한 번만 적는다(저장소 스키마 3번)
- `src/batondesk/api/routers/ops.py` — `POST /v1/channels/sendbird/bot`, 답 만들어 올리기
- `scripts/sendbird_setup.py` — 봇·채널 준비와 종단 확인
- `tests/test_sendbird.py` — 서명, 봇 토큰, 메시지 재확인, 중복 무시(서버를 다시 띄운 뒤에도), 같은 대화 이어가기, 위조 거부, 믿은 방법 기록, 입력 중 표시, 스트리밍 본문
- `tests/test_store.py` — 같은 메시지 번호를 여러 요청이 겹쳐 적어도 하나만 성공(SQLite·Postgres)

테스트는 Sendbird 서버에 닿지 않고, 답을 보내는 함수를 대신 두어 무엇을 보냈는지 봅니다. 실제 앱에서의 동작은 `--check` 로 확인합니다.

## 한계

- 텍스트 메시지만 받습니다. 파일·이미지는 무시합니다.
- 그룹 채널의 봇 콜백을 기준으로 만들었습니다. 오픈 채널은 메시지 재확인 경로만 대응합니다.
- 채널의 고객은 모두 같은 예시 고객(`BATONDESK_SENDBIRD_CUSTOMER_ID`)으로 취급합니다. 실제 서비스라면 Sendbird 사용자 ID 를 자기 서비스의 고객 ID 로 연결해야 합니다.
- 응답 시간은 BatonDesk 가 답을 만드는 시간(`docs/evaluation.md` 6.6)에 Sendbird 왕복이 더해집니다.

## 확인한 것

2026-12-02, 저장소 주인이 만든 Sendbird 앱에서 `scripts/sendbird_setup.py --check` 와 직접 보낸 메시지로 확인했다. 배포된 서버(Render)가 콜백을 받았다.

| 고객 메시지 | 봇 답 | 답까지 |
|---|---|---:|
| 반품하려면 배송비가 얼마예요? | 반품 정책에서 답함(근거 문서 4개가 `data.sources` 에 실림, 인계 아님) | 8.6초 |
| BM-24011 주문 지금 어디쯤이에요? | 예시 주문 조회 결과로 배송 완료·운송장 번호를 안내. 같은 `conversation_id` 로 이어짐 | 6.0초 |

- 두 번 모두 한 번씩만 답했다. 두 번이라는 표본이라 지연 분포나 안정성은 말할 수 없다.
- 서명 검증, 봇 토큰 비교, 메시지 재확인, 위조 거부는 `tests/test_sendbird.py` 로만 확인했다. 실제 앱에서 어느 경로로 확인되었는지는 따로 살펴보지 않았다. 2026-12-08 부터는 이벤트의 `verified_by` 로 볼 수 있다.
- 2026-12-08 에 넣은 것 가운데 중복 처리, 믿은 방법 기록, 스트리밍 전송은 테스트로만 확인했다. `send_stream` 의 요청 모양은 Sendbird 문서(같은 날 읽음)를 따랐다.

2026-12-08, 저장소 주인이 허락해 테스트 채널에 다시 보냈다. 이번에는 Sendbird Chat SDK(JavaScript)로 테스트 고객이 접속해 메시지를 보내고, 봇의 답과 입력 중 이벤트를 SDK 쪽에서 받았다(접속 스크립트는 저장소에 넣지 않았다).

- 첫 시도: 두 메시지 모두 2초쯤 뒤 "문제가 생겼습니다" 안내가 오고 대화가 상담원에게 넘어갔다. Render 에 넣어 둔 모델 키가 막혀 있었다. 넘어간 대화에는 봇이 더 답하지 않으므로 그 채널은 그대로 두었다.
- 저장소 주인이 키를 바꾼 뒤 새 채널에서 두 질문 모두 근거 문서와 함께 답했다(8.2초, 8.7초). 그런데 **입력 중 표시가 한 번도 오지 않았다.** 봇 콜백의 `channel.channel_type` 이 문서를 보고 예상한 `"group"` 이 아니라 `"group_messaging"` 이어서, 그룹 채널이 아니라고 보고 표시를 건너뛰었다. 고쳤다(`_channel_kind`, 테스트 추가).
- 고친 배포본(`711d648`)에서 한 번 더 보냈다: 입력 중 표시가 1.2초에 켜지고 10.8초에 꺼졌고, 답은 11.0초에 왔다(서버가 깨어난 지 1분이 안 된 때). 한 번이라 지연에 대해서는 말할 수 없다.
- 모델 키 한도와 요청 수 제한은 웹 채팅과 같은 것을 쓴다.
