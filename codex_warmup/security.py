"""Secret redaction and email masking utilities."""

from __future__ import annotations

import logging
import re

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.=]+", re.IGNORECASE)
_TOKEN_KV_RE = re.compile(
    r'("(?:access_token|refresh_token|id_token|token|cookie|authorization)"\s*:\s*")([^"]+)(")',
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+\-]{1,64})@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")


def mask_email(email: str | None) -> str:
    """Return a privacy-safe masked email like 'ab***@domain.com'."""
    if not email:
        return "unknown"
    if "@" not in email:
        return email[:2] + "***" if len(email) > 2 else "***"
    local, domain = email.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{domain}"


def redact_text(text: str) -> str:
    """Redact JWTs, bearer tokens, JSON token fields, and full email addresses."""
    if not text:
        return text
    text = _JWT_RE.sub("[REDACTED_JWT]", text)
    text = _BEARER_RE.sub(r"\1[REDACTED_TOKEN]", text)
    text = _TOKEN_KV_RE.sub(r"\1[REDACTED]\3", text)
    text = _EMAIL_RE.sub(lambda m: mask_email(m.group(0)), text)
    return text


class RedactingFilter(logging.Filter):
    """Logging filter that redacts secrets and emails from all log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            record.msg = redact_text(rendered)
            record.args = ()
        except Exception:
            pass
        return True
