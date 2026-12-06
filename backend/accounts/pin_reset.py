"""Pieces shared by every way a customer replaces an existing transaction PIN.

Two surfaces can replace a PIN without the old one: the WhatsApp chat reset
(verified identity plus a live SMS code, in the encrypted Flow) and the app's
forgot-PIN screen (account password plus a live SMS code). They share one
per-hour cap on reset SMS codes, so switching channel does not double the
allowance, and one "your PIN was changed" email to the verified address.
"""
import logging

from django.conf import settings

log = logging.getLogger("zitch")

#: PIN reset codes one account can be sent per hour, across WhatsApp and the
#: app. Each request sends a new SMS, which costs money and buzzes the account
#: owner's phone.
PIN_RESET_SMS_PER_HOUR = 5
#: And per day: each code allows 3 guesses, so the hourly cap alone still let a
#: hijacked chat try 360 codes a day against the 6-digit space.
PIN_RESET_SMS_PER_DAY = 10

#: Wrong codes allowed against one app PIN reset code before it is burned.
#: Matches the WhatsApp reset's three.
PIN_RESET_CODE_MAX_ATTEMPTS = 3


def pin_reset_sms_allowed(user) -> bool:
    """Count one PIN reset SMS for this account; False once the hour's or the
    day's cap is used. Off with the rest of the rate limiting (RATELIMIT_ENABLE)."""
    if not getattr(settings, "RATELIMIT_ENABLE", True):
        return True
    from django.core.cache import cache

    def count(key: str, ttl: int) -> int:
        cache.add(key, 0, ttl)
        try:
            return cache.incr(key)
        except ValueError:  # evicted between add and incr
            cache.set(key, 1, ttl)
            return 1

    # The keys predate the app path; keeping them means both channels draw on
    # the same counters. The day is checked first, so a send refused by the
    # hour cap does not also spend one of the day's sends.
    day_key = f"wa:pin-reset-sms-day:{user.pk}"
    if (cache.get(day_key) or 0) >= PIN_RESET_SMS_PER_DAY:
        return False
    if count(f"wa:pin-reset-sms:{user.pk}", 3600) > PIN_RESET_SMS_PER_HOUR:
        return False
    return count(day_key, 86400) <= PIN_RESET_SMS_PER_DAY


def email_pin_changed_notice(user, *, channel: str = "on WhatsApp") -> None:
    """Tell the owner, by email, that their PIN was replaced without the old one.

    A reset proves possession of the phone number (and, in the app, the
    password) and nothing else, so a SIM swap plus a leaked password is enough.
    The verified email is a channel the attacker does not get with those: the
    owner learns of it at once instead of from their next statement. Sent only
    to a verified address, and never raises - the reset itself has already
    happened.
    """
    from django.utils import timezone

    from common.emails import branded_message
    from utility.providers import send_email

    email = (getattr(user, "email", "") or "").strip()
    if not email or not getattr(user, "email_verified", False):
        return
    when = timezone.localtime().strftime("%d %b %Y, %H:%M")
    support = (getattr(settings, "ZITCH_LINKS", {}) or {}).get("SUPPORT_EMAIL", "")
    help_line = (f"If this wasn't you, email {support} right away so we can freeze "
                 "your account." if support else
                 "If this wasn't you, contact Zitch support right away so we can freeze "
                 "your account.")
    intro = f"Your Zitch payment PIN was changed {channel} on {when}."
    try:
        send_email(email, "Your Zitch PIN was changed",
                   f"{intro}\n\n{help_line}\n\nIf it was you, you don't need to do anything.",
                   html=branded_message("Your PIN was changed", intro,
                                        note=f"{help_line} If it was you, you don't need "
                                             "to do anything."))
    except Exception:  # noqa: BLE001 - a notice must never undo a completed reset
        log.warning("pin_changed_notice_failed user=%s", getattr(user, "pk", None),
                    exc_info=True)
