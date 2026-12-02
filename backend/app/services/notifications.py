"""Slack / Telegram / email notifications. Failures are logged, never raised."""

import imaplib
import logging
import smtplib
import time
from email.message import EmailMessage

import httpx

from app.config import settings

log = logging.getLogger(__name__)


def notify(title: str, lines: list[str] | None = None, link: str | None = None) -> None:
    body = "\n".join(lines or [])
    if link:
        body += f"\n{link}"
    if settings.slack_webhook_url:
        try:
            httpx.post(settings.slack_webhook_url, json={"text": f"*{title}*\n{body}"}, timeout=10).raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("Slack notify failed: %s", exc)
    if settings.telegram_bot_token and settings.telegram_chat_id:
        try:
            httpx.post(
                f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                json={"chat_id": settings.telegram_chat_id, "text": f"{title}\n{body}", "disable_web_page_preview": True},
                timeout=10,
            ).raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("Telegram notify failed: %s", exc)
    if settings.notify_email and settings.smtp_host:
        try:
            msg = EmailMessage()
            msg["From"] = settings.sender_email or settings.smtp_user
            msg["To"] = settings.notify_email
            msg["Subject"] = f"[Lead Engine] {title}"
            msg.set_content(body)
            _smtp_send(msg)
        except Exception as exc:  # noqa: BLE001
            log.warning("Email notify failed: %s", exc)
    if not (settings.slack_webhook_url or settings.telegram_bot_token or settings.notify_email):
        log.info("NOTIFY %s | %s", title, body.replace("\n", " | "))


def _smtp_send(msg: EmailMessage) -> None:
    if settings.smtp_ssl:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=30) as s:
            if settings.smtp_user:
                s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as s:
            if settings.smtp_starttls:
                s.starttls()
            if settings.smtp_user:
                s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(msg)


def save_sent_copy(msg: EmailMessage) -> bool:
    """Put a copy in the mailbox's Sent folder (SMTP alone does not). Failures are logged, never raised."""
    if not (settings.imap_host and settings.imap_user):
        return False
    try:
        with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=30) as m:
            m.login(settings.imap_user, settings.imap_password)
            folder = "Sent"
            for raw in m.list()[1]:
                line = raw.decode(errors="replace") if isinstance(raw, bytes) else ""
                if r"\Sent" in line.split(")")[0]:
                    folder = line.split('"')[-2] if line.endswith('"') else line.split()[-1]
                    break
            typ, resp = m.append(f'"{folder}"', r"(\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
            if typ != "OK":
                raise imaplib.IMAP4.error(str(resp))
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not save a copy to Sent: %s", exc)
        return False
