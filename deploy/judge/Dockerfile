# 판정 마이크로 API(batondesk.judge_app)만 담은 작은 이미지. Cloud Run·ECS·Fly 같은 컨테이너 호스트용.
# 빌드(저장소 루트에서): docker build -f deploy/judge/Dockerfile --build-arg GIT_SHA=$(git rev-parse HEAD) -t batondesk-judge .
# 본 앱 이미지(Dockerfile)와 달리 형태소 분석기·SQLite·웹 화면·예시 주문 시스템·지식 문서가 없다. 판정 프롬프트(prompts/)만 싣는다.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY api/requirements.txt ./requirements.txt
RUN pip install -r requirements.txt "uvicorn>=0.30"

COPY src ./src
COPY prompts ./prompts

ARG GIT_SHA=""
ENV PYTHONPATH=/app/src \
    BATONDESK_GIT_SHA=${GIT_SHA} \
    BATONDESK_PROMPTS_DIR=/app/prompts \
    PORT=8080

RUN useradd --create-home app && chown -R app /app
USER app
EXPOSE 8080
# 모델 키(ANTHROPIC_API_KEY)와 호출 토큰(BATONDESK_JUDGE_API_TOKEN)은 이미지에 넣지 않고 호스트의 비밀 저장소로 넣는다.
CMD ["sh", "-c", "uvicorn --factory batondesk.judge_app:create_judge_app --host 0.0.0.0 --port ${PORT}"]
