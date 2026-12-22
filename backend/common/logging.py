"""Defence-in-depth redaction for stdout/application log messages."""
import logging
import re


# Restrict the local part to email characters.  A broad ``[^\s@]*`` can start at
# the ``e`` in ``email=ada@example.com`` and accidentally retain the label's first
# character instead of the address's first character.
#
# This reads every line the server logs, so it has to read each character once. The
# look-behind and the possessive ``*+`` do that: without them a match was tried from
# every letter of "a.a.a.a...", and one 20,000-character field in a log line held
# the whole service for five seconds.
_EMAIL = re.compile(
    r"(?i)(?<![a-z0-9._%+-])([a-z0-9._%+-])[a-z0-9._%+-]*+@([a-z0-9.-]+\.[a-z]{2,})\b"
)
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
    text = _EMAIL.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", text)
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
