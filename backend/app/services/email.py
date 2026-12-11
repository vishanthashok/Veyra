"""Pluggable outbound email helper for invites and password resets.

Never logs secret tokens in production. Tests can attach a capture sink.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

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


def send_email(to: str, subject: str, body: str, kind: str) -> None:
    msg = OutboundEmail(to=to, subject=subject, body=body, kind=kind)
    if _sink is not None:
        _sink(msg)
        return
    # Default transport: structured metadata only — never log reset/invite tokens.
    logger.info("email_dispatched", extra={"kind": kind, "recipient_domain": to.split("@")[-1] if "@" in to else ""})
