"""Renewal reminders out of the app: email (SMTP) and Home Assistant phone notifications."""
from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage


def smtp_ready(cfg) -> bool:
    return bool(cfg.smtp_host and (cfg.smtp_from or cfg.smtp_user))


def send_email(cfg, to: list[str], subject: str, body: str) -> None:
    """Blocking; run it in an executor."""
    msg = EmailMessage()
    msg["From"] = cfg.smtp_from or cfg.smtp_user
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if cfg.smtp_tls == "ssl":
        s = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=30, context=ctx)
    else:
        s = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30)
    with s:
        if cfg.smtp_tls == "starttls":
            s.starttls(context=ctx)
        if cfg.smtp_user:
            s.login(cfg.smtp_user, cfg.smtp_password)
        s.send_message(msg)


async def ha_notify(ha, service: str, title: str, message: str, url: str = "") -> None:
    """notify.<service>, e.g. mobile_app_pixel_8; tapping opens `url` in the companion app."""
    data = {"title": title, "message": message}
    if url and service.startswith("mobile_app_"):
        data["data"] = {"url": url, "clickAction": url, "tag": "fuelwise-renewal"}
    r = await ha._request("POST", f"/api/services/notify/{service}", json=data)
    r.raise_for_status()


def emails(s: str) -> list[str]:
    out = [e.strip() for e in str(s or "").replace(";", ",").split(",") if e.strip()]
    for e in out:
        if "@" not in e or " " in e or len(e) > 200:
            raise ValueError(f"not an email address: {e}")
    return out
