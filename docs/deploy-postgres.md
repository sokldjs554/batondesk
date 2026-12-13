# 대화 기록을 Postgres 에 두기

> 모든 주문·고객·정책 데이터는 가상의 예시 쇼핑몰 "바통마켓"의 **예시 데이터**입니다.

**상태: 공개 데모는 Postgres 로 뜬다.** 지금 어느 쪽인지는 `GET /v1/release` 의 `store.kind` 에 나온다.

기본값은 SQLite 한 파일이고 `BATONDESK_DATABASE_URL` 이 있으면 Postgres 를 쓴다. 무료 호스팅의 디스크는 재배포하거나 쉬었다 깨어나면 비워지므로, 대화 기록과 하루 비용 장부를 남기려면 Postgres 가 필요하다.

## 연결하기

1. Postgres 를 하나 만든다(`postgresql://…` 주소를 주는 호스팅이면 된다). 지역은 Render 서비스와 가까운 곳으로 고른다.
2. Render 대시보드 → Environment 에 `BATONDESK_DATABASE_URL` 을 넣는다. 주소에 비밀번호가 들어 있으니 저장소에 적지 않는다.
3. 저장하면 Render 가 다시 띄운다. 표는 서버가 뜰 때 스스로 만든다. `https://batondesk.onrender.com/v1/release` 에 `"store": {"kind": "postgres", …}` 가 보이면 된 것이다.
4. 기록이 남으므로 `BATONDESK_ADMIN_PASSWORD` 도 넣는다. 서버가 뜰 때 이 비밀번호로 관리자 계정(`admin`)을 만든다. 관리자와 상담원 계정만 모든 대화를 본다.

주소가 틀리거나 데이터베이스에 닿지 못하면 서버는 뜨지 않는다(30초 뒤 실패).

## 환경 변수

| 이름 | 뜻 |
|---|---|
| `BATONDESK_DATABASE_URL` | Postgres 주소. 없으면 SQLite |
| `BATONDESK_DATABASE_WAIT_SECONDS` | 요청 하나가 데이터베이스 연결을 얻으려고 기다리는 최대 시간(기본 15초). 넘으면 503 `store_unavailable` |
| `BATONDESK_RETENTION_DAYS` | 이 기간 넘게 바뀌지 않은 대화를 지운다(기본 30일). 예시 기록은 지우지 않는다 |
| `BATONDESK_ADMIN_PASSWORD` | 관리자 계정의 비밀번호. 바꾸면 그 계정의 로그인이 모두 끝난다. 비우면 관리자 계정이 꺼진다 |
| `BATONDESK_ADMIN_USERNAME` | 관리자 계정의 아이디(기본 `admin`) |
| `BATONDESK_SIGNUP_ENABLED` | 고객 가입과 체험 계정을 받을지(기본 켬) |
| `BATONDESK_CUSTOMER_DESK_PREVIEW` | 고객 계정이 자기 대화의 인계 건을 상담원 화면에서 받아 볼 수 있는지(기본 켬) |

## 구현

- SQL 은 `store/repo.py` 한 곳에 있고 Postgres 는 자리표시만 바꿔 같은 문장을 쓴다(`store/postgres.py`).
- 스키마는 번호를 매긴 변경 목록(`store/schema.py`)과 적용 기록 표 `schema_migrations` 로 관리한다. 앞으로만 간다.
- Postgres 에서는 메시지 번호를 대화 줄을 `FOR UPDATE` 로 잡고 매기고, 인계 건은 조건을 붙인 한 문장으로 한 명만 맡는다.
- 시각은 두 데이터베이스 모두 ISO 8601 문자열이다(`docs/design-decisions.md` D28).
- 호스팅된 Postgres 는 쉬는 동안 연결을 끊는다. 풀은 연결을 빌려 줄 때마다 살아 있는지 보고(죽은 것을 만나면 놀던 나머지도 새로 맺는다), 30분 넘게 쓴 연결과 2분 넘게 논 연결(최소 1개 제외)을 미리 닫는다. 읽기는 연결이 끊겨 실패하면 한 번 다시 시도한다. 쓰기는 다시 시도하지 않는다. 그래도 안 되면 API 가 503 `store_unavailable` 로 답한다(`docs/design-decisions.md` D41).

## 확인한 것

- 저장소를 쓰는 테스트가 SQLite 와 Postgres 16 에서 한 번씩 돈다(CI 는 Postgres 컨테이너를 띄운다).
- 공개 데모에서 재배포 뒤에도 대화가 남고 예시 기록 8건이 겹쳐 실리지 않는 것을 한 번 확인했다.

## 한계

- 서버 두 대가 데이터베이스 하나를 쓰는 것은 테스트(`tests/test_multi_server.py`)와 CI 의 컨테이너 두 대(`scripts/two_instance_check.py`)로 확인했다. 공개 데모는 한 대로 돈다.
- 데이터베이스 호출이 동기식이라 호출하는 동안 다른 요청이 기다린다.
- 끊긴 연결의 재연결은 로컬 Postgres 에서 `pg_terminate_backend` 와, 서버 앞의 중계기를 닫았다 여는 것으로 확인했다(`tests/test_store_resilience.py`). 잠드는 무료 요금제의 데이터베이스를 깨우는 첫 요청, 무료 요금제의 한도, 동시 접속이 많을 때는 확인하지 못했다.
