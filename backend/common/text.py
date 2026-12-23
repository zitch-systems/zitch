"""Text the database can hold, and what must not be kept of it."""
import re

#: The characters an address may start with, as many as there are, and the rest of the
#: address if there is one. Taken whole and never given back (``++``), so a text is read
#: once: tried from every letter of "a.a.a.a...", one 20,000-character field in a log
#: line held the whole service for five seconds.
_ADDRESS = re.compile(r"(?i)([a-z0-9._%+-]++)(?:@([a-z0-9.-]+\.[a-z]{2,})\b)?+")


def mask_emails(text: str, mask) -> str:
    """`text` with mask(name, domain) in place of every email address."""
    if "@" not in text:
        return text
    return _ADDRESS.sub(lambda m: mask(m[1], m[2]) if m[2] else m[0], text)


def storable(value):
    """`value` (a parsed JSON body) without the characters PostgreSQL refuses.

    Those are the NUL character and half an emoji. A customer's request holding one
    is refused (common.http.parse_json_object). A provider's callback is cleaned
    instead: the bank does not resend, so refusing it would lose what it reported.
    """
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")
    if isinstance(value, dict):
        return {storable(key): storable(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [storable(inner) for inner in value]
    return value
