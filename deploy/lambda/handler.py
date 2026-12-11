"""AWS Lambda 진입점: 판정 마이크로 API(batondesk.judge_app)를 Lambda Function URL(또는 API Gateway HTTP API) 뒤에서 띄운다.

ASGI 앱을 Lambda 이벤트로 바꾸는 일은 Mangum(MIT)이 한다. 배포 묶음에는 api/requirements.txt 의 의존성과 mangum,
이 파일, `src/batondesk`, `prompts/` 만 넣는다(deploy/lambda/build.sh, docs/deploy-vercel.md). 핸들러 이름: `handler.handler`.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# 묶음 안에서는 src/ 와 prompts/ 가 이 파일 옆에 있고, 저장소에서는 저장소 루트 아래에 있다.
for candidate in (HERE / "src", HERE.parents[1] / "src"):
    if candidate.is_dir():
        sys.path.insert(0, str(candidate))
        break

import os  # noqa: E402

for candidate in (HERE / "prompts", HERE.parents[1] / "prompts"):
    if candidate.is_dir():
        os.environ.setdefault("BATONDESK_PROMPTS_DIR", str(candidate))
        break

# 묶음을 만들 때 적어 둔 커밋(deploy/lambda/build.sh). /v1/release 가 이 값을 돌려주므로 배포 뒤 확인이 커밋을 맞춰 볼 수 있다.
sha_file = HERE / "GIT_SHA"
if sha_file.is_file():
    os.environ.setdefault("BATONDESK_GIT_SHA", sha_file.read_text(encoding="utf-8").strip())

from mangum import Mangum  # noqa: E402

from batondesk.judge_app import create_judge_app  # noqa: E402

# lifespan="off": 시작·종료 이벤트가 필요한 상태가 없다(요청마다 새 인스턴스가 떠도 된다).
handler = Mangum(create_judge_app(), lifespan="off")
