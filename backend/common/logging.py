"""Defence-in-depth redaction for stdout/application log messages."""
import logging
import re

from .text import mask_emails

_NG_PHONE = re.compile(r"(?<!\d)(?:\+?234|0)[789]\d{9}(?!\d)")
_LABELLED_SECRET = re.compile(
    r"(?i)\b(phone|msisdn|account|account_number|nuban|bvn|nin|securityinfo|"
    r"access_token|authorization|token)=([\"']?)([^\s,;]+)"
)


def _mask_phone(match: re.Match) -> str:
    value = match.group(0)
    return f"{value[:4]}***{value[-2:]}"


def redact_log_text(value: str) -> str:
    """Redact common fintech identifiers while preserving useful event context."""
    text = str(value or "")
    text = mask_emails(text, lambda name, domain: f"{name[0]}***@{domain}")
    text = _NG_PHONE.sub(_mask_phone, text)
    text = _LABELLED_SECRET.sub(lambda m: f"{m.group(1)}=[redacted]", text)
    return text


class RedactingFormatter(logging.Formatter):
    """Final log-line scrubber for messages missed by call-site masking."""

    def format(self, record):
        from .telemetry import scrub_text

        # Django's own "Internal Server Error: <path>" line prints the callback
        # path, and with it the bank callbacks' shared value.
        return scrub_text(redact_log_text(super().format(record)))
