"""Vercel Functions 진입점: 판정 마이크로 API(batondesk.judge_app)만 띄운다.

Vercel 은 이 파일의 `app`(ASGI)을 함수로 실행한다. 의존성은 같은 폴더의 requirements.txt 만 설치하므로
저장소 전체 의존성(형태소 분석기 포함)이 실리지 않는다. 배포 방법: docs/deploy-vercel.md
"""

import sys
from pathlib import Path

# 패키지를 설치하지 않고 저장소의 src/ 를 그대로 읽는다(설치하면 전체 의존성이 따라온다).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from batondesk.judge_app import create_judge_app

app = create_judge_app()
