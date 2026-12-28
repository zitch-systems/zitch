"""Credential snapshots used to bind deferred WhatsApp authentication."""
import json

from django.contrib.auth.hashers import get_hashers_by_algorithm, make_password
from django.utils.crypto import salted_hmac

#: Rounds for a one-time code. A PIN or a password takes the ordinary number.
CHAT_CODE_ITERATIONS = 1000


def credentials(user):
    value = json.dumps([user.pk, user.phone, user.email, user.password,
                        user.transaction_pin, user.phone_verified, user.email_verified])
    # Keep the established signature domain so a deployment alone does not
    # invalidate an otherwise sound, already-authorised unlock challenge.
    return salted_hmac("whatsapp.vas.identity.credentials.v1", value,
                       algorithm="sha256").hexdigest()


def hash_chat_code(code: str) -> str:
    """Keep a 6-digit SMS or email code we sent. Never a PIN or a password.

    The slow hash protects a secret that stays valid after the stored copy leaks.
    A code does not: it ends in minutes, works once, and locks after two or three
    wrong tries, and with only a million codes no hash would hide one for long. It
    cost about half a second each time one was made or checked. check_password
    reads this as it is."""
    hasher = get_hashers_by_algorithm().get("pbkdf2_sha256")
    if hasher is None:
        return make_password(code)
    return hasher.encode(code, hasher.salt(), iterations=CHAT_CODE_ITERATIONS)
