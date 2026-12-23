"""Customers whose phone number WhatsApp keeps from us.

A customer can use a WhatsApp username. Meta then names the sender of a message by
`from_user_id` and leaves `from` out, unless that number and ours exchanged a message in
the last 30 days. Everything here is tied to the phone number, so such a message was
dropped, without a word to the customer or in the log.

The customer is now asked for the number, with WhatsApp's own button for it. What they
share is not taken as proof of who is writing: it is only sent one line of text. That is an
exchange, so WhatsApp names the number itself in the next webhook, and that is what the
rest of this channel trusts.

https://developers.facebook.com/documentation/business-messaging/whatsapp/business-scoped-user-ids/
"""
import logging
import re
import threading

from django.conf import settings

from common.phones import whatsapp_number
from common.ratelimit import count_in_window, opaque_cache_identifier

from .providers import ask_for_number, send_text

log = logging.getLogger("whatsapp")

#: The customer's country, a dot, and up to 128 letters and digits.
_USER_ID = re.compile(r"[A-Z]{2}\.(?:ENT\.)?[A-Za-z0-9]{1,128}")
#: What the log may call a message. The word in the webhook itself is never logged.
_KINDS = ("text", "interactive", "button", "image", "audio", "video", "document", "sticker",
          "location", "contacts", "order", "unsupported")
#: Each customer is answered once in this many seconds, whatever they send.
ONCE_IN = 600

ASK = ("Hi, this is Zitch. You use a WhatsApp username, so WhatsApp hides your phone number "
       "from us, and a Zitch account belongs to a phone number.\n\n"
       "Tap the button to share yours, then send your message again.")
THANKS = ("Thank you, I have your number now. Send your message again, or say *Hi* to see "
          "what I can do.")


def without_number(msg) -> bool:
    """Whether this is a customer's message that names them by user ID only."""
    return (isinstance(msg, dict) and not msg.get("from")
            and isinstance(msg.get("from_user_id"), str)
            and bool(_USER_ID.fullmatch(msg["from_user_id"]))
            and msg.get("type") not in ("reaction", "system"))


def _shared_number(msg) -> str:
    """The number shared with our button, else "". A contact picked from the customer's
    address book (origin "other") is somebody else's number, and is never written to."""
    contacts = msg.get("contacts")
    for contact in contacts if isinstance(contacts, list) else ():
        phones = contact.get("phones") if isinstance(contact, dict) else None
        if not isinstance(phones, list) or contact.get("origin") != "contact_request":
            continue
        for phone in phones:
            number = whatsapp_number(phone.get("wa_id")) if isinstance(phone, dict) else ""
            if number:
                return number
    return ""


def _send(answers) -> None:
    for send, recipient, text in answers:
        try:
            send(recipient, text)
        except Exception:  # noqa: BLE001 - one failure must not cost the next customer theirs
            log.exception("wa_username_answer_failed")


def answer(messages) -> None:
    """Answer messages that came without a number, off the webhook's thread."""
    answers = []
    for msg in messages:
        number = _shared_number(msg)
        kind = next((k for k in _KINDS if k == msg.get("type")), "other")
        log.warning("wa_sender_without_number type=%s number_shared=%s", kind, bool(number))
        who = opaque_cache_identifier("whatsapp-username", msg["from_user_id"])
        if count_in_window(f"wa:username:{'thanks' if number else 'ask'}:{who}", ONCE_IN) == 1:
            answers.append((send_text, number, THANKS) if number
                           else (ask_for_number, msg["from_user_id"], ASK))
    if not answers:
        return
    if getattr(settings, "WHATSAPP_PROCESS_INLINE", False):
        return _send(answers)
    try:
        threading.Thread(target=_send, args=(answers,), name="wa-username", daemon=True).start()
    except RuntimeError:  # no more threads: Meta must still get its acknowledgement
        log.warning("wa_username_not_answered")
