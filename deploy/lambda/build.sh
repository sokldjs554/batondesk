#!/usr/bin/env bash
# Lambda 묶음(deploy/lambda/judge.zip)을 만든다. 파이썬 3.12, x86_64 함수 기준.
#   bash deploy/lambda/build.sh [커밋]
# 커밋을 주면 묶음 안 GIT_SHA 파일에 적고, 함수는 /v1/release 에서 그 값을 돌려준다.
set -euo pipefail

root="$(cd "$(dirname "$0")/../.." && pwd)"
build="$root/deploy/lambda/build"
sha="${1:-$(git -C "$root" rev-parse HEAD)}"

rm -rf "$build" "$root/deploy/lambda/judge.zip"
mkdir -p "$build/src"
if python3 -m pip --version >/dev/null 2>&1; then
  python3 -m pip install -q --target "$build" --platform manylinux2014_x86_64 --python-version 3.12 --only-binary=:all: \
    -r "$root/deploy/lambda/requirements.txt"
else # pip 없이 uv 로 만든 가상환경
  uv pip install -q --target "$build" --python-platform x86_64-manylinux2014 --python-version 3.12 --only-binary :all: \
    -r "$root/deploy/lambda/requirements.txt"
fi
cp "$root/deploy/lambda/handler.py" "$build/"
cp -r "$root/src/batondesk" "$build/src/"
cp -r "$root/prompts" "$build/prompts"
find "$build" -name __pycache__ -type d -prune -exec rm -rf {} +
printf '%s\n' "$sha" > "$build/GIT_SHA"
(cd "$build" && zip -qr ../judge.zip .)
du -h "$root/deploy/lambda/judge.zip" | cut -f1 | xargs echo "judge.zip"
