"""추적 중인 파일에 비밀 값처럼 생긴 문자열이 들어 있는지 찾는다(CI 의 security 작업이 쓴다).

모델 API 키, 클라우드 키, 토큰, 개인 키 블록처럼 모양이 뚜렷한 것만 본다. 문서와 시험 자료에 적힌 자리표시자
(`sk-ant-...`, `AKIA` 뒤에 `EXAMPLE` 등)는 통과시킨다. 찾으면 파일과 줄 번호만 보여 주고 값은 출력하지 않는다.

    python scripts/scan_secrets.py
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

PATTERNS: dict[str, re.Pattern[str]] = {
    "Anthropic API 키": re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    "OpenAI 형식 키": re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"),
    "AWS 액세스 키 ID": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "GitHub 토큰": re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{50,}\b"),
    "Slack 토큰": re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{20,}"),
    "Google API 키": re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    "개인 키 블록": re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY"),
}
# 자리표시자로 쓰는 표시. 매치 줄에 이 글자가 있으면 건너뛴다.
PLACEHOLDERS = ("EXAMPLE", "example", "xxxx", "XXXX", "<", "...", "…")
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".woff", ".woff2", ".zip", ".gz"}


def scan(root: Path, files: list[str]) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for name in files:
        path = root / name
        if path.suffix.lower() in SKIP_SUFFIXES or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for label, pattern in PATTERNS.items():
                match = pattern.search(line)
                if match and not any(mark in line for mark in PLACEHOLDERS):
                    found.append((name, number, label))
    return found


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    listed = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, check=True).stdout.splitlines()
    # 이 파일은 패턴 정의를 담고 있어 자기 자신은 건너뛴다.
    problems = scan(root, [name for name in listed if name != "scripts/scan_secrets.py"])
    for name, number, label in problems:
        print(f"{name}:{number}: {label} 처럼 보이는 값 (값은 출력하지 않음)", file=sys.stderr)
    if problems:
        return 1
    print(f"추적 파일 {len(listed)}개에서 비밀 값 형태를 찾지 못했습니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
