"""Pluggable outbound email helper for invites and password resets.

Never logs secret tokens in production. Tests can attach a capture sink.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from email.message import EmailMessage

from ..config import settings

logger = logging.getLogger("veyra.email")


@dataclass(frozen=True)
class OutboundEmail:
    to: str
    subject: str
    body: str
    kind: str


_sink: Callable[[OutboundEmail], None] | None = None


def set_sink(fn: Callable[[OutboundEmail], None] | None) -> None:
    """Register a custom delivery sink (used in tests or custom transports)."""
    global _sink
    _sink = fn


def _send_via_smtp(msg: OutboundEmail) -> None:
    mime = EmailMessage()
    mime["From"] = settings.smtp_from
    mime["To"] = msg.to
    mime["Subject"] = msg.subject
    mime.set_content(msg.body)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
        if settings.smtp_use_tls:
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(mime)


def send_email(to: str, subject: str, body: str, kind: str) -> None:
    msg = OutboundEmail(to=to, subject=subject, body=body, kind=kind)
    if _sink is not None:
        _sink(msg)
        return
    domain = to.split("@")[-1] if "@" in to else ""
    if settings.smtp_host:
        try:
            _send_via_smtp(msg)
            logger.info("email_sent_smtp", extra={"kind": kind, "recipient_domain": domain})
        except Exception:
            logger.exception("email_send_failed", extra={"kind": kind, "recipient_domain": domain})
        return
    # Local/unconfigured fallback: structured metadata only — never log reset/invite tokens.
    logger.warning("email_transport_unconfigured", extra={"kind": kind, "recipient_domain": domain})
