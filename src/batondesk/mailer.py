"""메일 보내기: 표준 라이브러리 `smtplib` 로 SMTP 서버에 한 통을 보낸다.

- 보내는 일은 막는 호출이라 스레드에서 돌린다(`send_async`). 요청을 처리하는 이벤트 루프를 붙잡지 않는다.
- STARTTLS 를 켠 연결에서만 로그인한다. 암호화하지 않은 연결로 아이디·비밀번호를 보내지 않는다
  (같은 컴퓨터의 서버(127.0.0.1)는 예외다).
- 받는 주소·본문·SMTP 비밀번호는 로그에 쓰지 않는다. 호출하는 쪽도 예외 객체의 글을 로그에 넣지 않는다.
"""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage

from batondesk.settings import Settings

LOOPBACK = ("127.0.0.1", "localhost", "::1")
TIMEOUT_S = 10.0


class MailError(Exception):
    """보내지 못했다. 원인 글은 담지 않는다(주소나 서버 응답이 들어 있을 수 있다)."""


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    sender: str
    user: str | None = None
    password: str | None = field(default=None, repr=False)
    starttls: bool = True


def config_from(settings: Settings) -> SmtpConfig | None:
    """설정에 SMTP 가 갖춰져 있으면 그 설정, 아니면 None."""
    if not (settings.smtp_host and settings.smtp_from):
        return None
    return SmtpConfig(
        host=settings.smtp_host,
        port=settings.smtp_port,
        sender=settings.smtp_from,
        user=settings.smtp_user or None,
        password=settings.smtp_password.get_secret_value() if settings.smtp_password else None,
        starttls=settings.smtp_starttls,
    )


def build_message(config: SmtpConfig, to: str, subject: str, body: str) -> EmailMessage:
    message = EmailMessage()
    message["From"] = config.sender
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    return message


def send(config: SmtpConfig, to: str, subject: str, body: str) -> None:
    """한 통을 보낸다(막는 호출). 실패하면 MailError."""
    if config.user and not config.starttls and config.host not in LOOPBACK:
        raise MailError("암호화하지 않은 연결로는 SMTP 로그인을 하지 않습니다.")
    try:
        message = build_message(config, to, subject, body)
        with smtplib.SMTP(config.host, config.port, timeout=TIMEOUT_S) as smtp:
            smtp.ehlo()
            if config.starttls:
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if config.user and config.password:
                smtp.login(config.user, config.password)
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException, ValueError) as error:
        raise MailError(type(error).__name__) from None


async def send_async(config: SmtpConfig, to: str, subject: str, body: str) -> None:
    await asyncio.get_running_loop().run_in_executor(None, send, config, to, subject, body)
