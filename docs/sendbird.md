# Sendbird Chat 연동

BatonDesk 의 상담 AI 를 Sendbird Chat 의 **봇**으로 붙인다. 고객이 Sendbird 채널에 글을 쓰면 BatonDesk 가 지식 검색과 주문 조회로 답을 만들고, 근거 검사를 통과한 답만 봇 메시지로 올린다. 근거를 못 찾으면 상담원에게 넘긴다.

## 흐름

```
고객 ─▶ Sendbird ─(봇 콜백)─▶ POST /v1/channels/sendbird/bot   확인 · 받은 번호 기록 → 곧바로 200
        Sendbird ◀─ POST /v3/group_channels/{url}/typing        "입력 중" 켜기
                     지식 검색 · 주문 조회 · 근거 검사
        Sendbird ◀─ DELETE …/typing                             "입력 중" 끄기
고객 ◀─ Sendbird ◀─ POST /v3/bots/{bot_userid}/send             봇 메시지(+ data)
```

- 채널·보낸 사람마다 대화 하나를 이어 쓴다(`sendbird:{channel_url}:{user_id}`).
- 상담원이 이어받은 대화에서는 봇이 답하지 않는다.
- 같은 콜백이 다시 와도 한 번만 답한다. 받은 `message_id` 를 저장소의 `channel_receipts` 표에 적고 30일 뒤에 지운다.
- 답을 만드는 동안 "입력 중" 표시를 띄운다(그룹 채널만). 표시 요청이 실패해도 답은 보낸다.
- 봇 메시지의 `data` 에 `conversation_id`, `action`, `sources`(근거 문서 제목), `handoff` 가 JSON 으로 들어간다.

## 요청 확인

콜백 주소는 공개되어 있으므로 모델을 부르기 전에 다음 순서로 확인한다(`src/batondesk/channels/sendbird.py`).

1. `x-sendbird-signature` 헤더가 있으면 본문의 HMAC-SHA256(키는 마스터 API 토큰)과 맞아야 한다. 틀리면 401.
2. 헤더가 없고 `BATONDESK_SENDBIRD_BOT_TOKEN` 을 설정했으면 본문의 `bot.bot_token` 이 같아야 한다. 틀리면 401.
3. 둘 다 없으면 그 메시지를 Sendbird 에서 다시 읽어 같은 채널·보낸 사람·글인지 확인한다. 없는 메시지면 모델을 부르지 않고 버린다.

믿은 방법은 이벤트의 `verified_by`(`signature` / `bot_token` / `refetch`)에 남는다. `BATONDESK_SENDBIRD_API_TOKEN` 이 없으면 이 주소는 503 이다.

## 설정

| 환경 변수 | 값 | 필요 |
|---|---|---|
| `BATONDESK_SENDBIRD_APP_ID` | Sendbird Application ID | 필요 |
| `BATONDESK_SENDBIRD_API_TOKEN` | 마스터 API 토큰(답 전송, 서명·메시지 확인) | 필요 |
| `BATONDESK_SENDBIRD_BOT_TOKEN` | 봇을 만들 때 받은 토큰 | 선택 |
| `BATONDESK_SENDBIRD_CUSTOMER_ID` | 채널의 고객을 어느 예시 고객으로 볼지(기본 `C-1001`) | 선택 |
| `BATONDESK_SENDBIRD_TYPING` | "입력 중" 표시(기본 `true`) | 선택 |
| `BATONDESK_SENDBIRD_STREAM` | 검사를 마친 답을 `send_stream` 으로 약 40자씩 나눠 보내기(기본 `false`) | 선택 |

토큰은 저장소에 넣지 않는다. 스트리밍을 켜도 검사를 마친 글을 나눠 보낼 뿐이라 첫 글자가 빨라지지 않고, `data` 를 실을 수 없어 기본으로 꺼 두었다.

봇과 테스트 채널 만들기, 한 마디 보내 봇 답 기다려 보기:

```bash
export SENDBIRD_API_TOKEN=...   # 마스터 API 토큰
python scripts/sendbird_setup.py --app-id <Application ID>
python scripts/sendbird_setup.py --app-id <Application ID> --check
```

`--check` 는 테스트 고객으로 질문 하나를 보내고 봇의 답과 걸린 시간을 출력한다(기본 120초 대기).

## 코드

- `src/batondesk/channels/sendbird.py` — 서명 확인, 콜백 해석, Platform API 호출
- `src/batondesk/api/routers/ops.py` — `POST /v1/channels/sendbird/bot`
- `src/batondesk/store/repo.py` — `claim_channel_message`: 받은 메시지 번호를 한 번만 적는다
- `scripts/sendbird_setup.py` — 봇·채널 준비와 종단 확인
- `tests/test_sendbird.py` — Sendbird 서버에 닿지 않고 보낸 내용을 확인한다

## 확인한 것

- Sendbird 테스트 앱의 테스트 채널에서 메시지를 보내 근거 문서가 실린 봇 답과 "입력 중" 표시를 받았다(답까지 6\~11초, 5건뿐이라 지연 분포는 말할 수 없다).
- 서명 검증, 봇 토큰 비교, 위조 거부, 재전송 중복 처리, 스트리밍 전송은 테스트로만 확인했다.

## 한계

- 텍스트 메시지만 받는다. 파일·이미지는 무시한다.
- 그룹 채널의 봇 콜백 기준이다. 오픈 채널은 메시지 재확인 경로만 대응한다.
- 채널의 고객을 모두 같은 예시 고객으로 취급한다.
- 응답 시간은 BatonDesk 가 답을 만드는 시간에 Sendbird 왕복이 더해진다.
- 모델 키 한도와 요청 수 제한은 웹 채팅과 같은 것을 쓴다.
