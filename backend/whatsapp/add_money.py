"""From an account number to a first deposit.

* One reminder to add money, a few hours after a new customer last wrote, if
  nothing has ever been paid in. Once per customer, inside WhatsApp's 24-hour
  window, by day, and never to a number that asked us to stop or a chat a person
  from support has. It rides the customer-notice outbox (``wallet.notices``),
  which checks ``not_owed`` again just before it sends.
* When the first deposit lands, what they can do with it, as buttons.
"""
import logging
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Max
from django.utils import timezone

from wallet.services import customer_funding_account

from .how_to_video import asked_to_stop
from .models import ConversationState, WaMessageLog, WhatsAppLink
from .signup_reminder import DAY, WINDOW

log = logging.getLogger("whatsapp")

WAIT = timedelta(hours=3)
#: Only people who joined this recently: it is a sign-up reminder, not a campaign.
NEW_FOR = timedelta(days=7)

REMINDER = ("*Add money to start using Zitch*\n\n"
            "Transfer any amount from any bank to your Zitch account:\n\n"
            "🔢 *{account_number}*\n🏛️ {bank_name}\n👤 {account_name}")

NEXT_TEXT = "Your account is ready to use. What would you like to do?"
#: (the word the chat answers, the button, the funding flag that must be on)
NEXT_STEPS = (("send money", "Send money", "transfers_available"),
              ("airtime", "Airtime", "bill_payments_available"),
              ("bill", "Pay bills", "bill_payments_available"))


def _ever_funded(user) -> bool:
    from wallet.models import Transaction, Wallet

    return (Wallet.objects.filter(user=user).exclude(balance=0).exists()
            or Transaction.objects.filter(user=user, direction=Transaction.IN)
            .exclude(transaction_status=Transaction.FAILED).exists())


def not_owed(user, msisdn) -> str:
    """Why the reminder should not go out now ("" when it should). The reasons
    are the outbox's: ``no_longer_owed`` closes it, others are checked again."""
    now = timezone.now()
    if (not msisdn or not user.is_active or not user.transaction_pin or _ever_funded(user)
            or asked_to_stop([msisdn])
            or ConversationState.objects.filter(msisdn=msisdn)
            .exclude(status=ConversationState.BOT).exists()
            or not WaMessageLog.objects.filter(msisdn=msisdn, direction=WaMessageLog.IN,
                                               created__gte=now - WINDOW).exists()):
        return "no_longer_owed"
    if timezone.localtime(now).hour not in DAY:
        return "quiet_hours"
    funding = customer_funding_account(user)
    if not funding.get("can_fund") or not funding.get("account_number"):
        return "account_unavailable"
    return ""


def queue_due() -> int:
    """Queue every reminder due. Returns how many."""
    from wallet.models import CustomerNotice
    from wallet.notices import queue_notice

    now = timezone.now()
    if timezone.localtime(now).hour not in DAY:
        return 0
    links = list(WhatsAppLink.objects.filter(
        status=WhatsAppLink.ACTIVE, user__is_active=True, user__date_joined__gte=now - NEW_FOR,
        user__wallet__balance=0).exclude(wa_msisdn="").exclude(user__transaction_pin="")
        .exclude(user__wallet__account_number="")
        .exclude(user__in=CustomerNotice.objects.filter(
            kind=CustomerNotice.ADD_MONEY).values("user")).select_related("user"))
    wrote = dict(WaMessageLog.objects.filter(
        direction=WaMessageLog.IN, msisdn__in=[link.wa_msisdn for link in links],
        created__gte=now - WINDOW).order_by().values_list("msisdn").annotate(Max("created")))
    count = 0
    for link in links:
        last = wrote.get(link.wa_msisdn)
        if last is None or now - last < WAIT or not_owed(link.user, link.wa_msisdn):
            continue
        count += bool(queue_notice(link.user, CustomerNotice.ADD_MONEY, "first-deposit"))
    return count


def send_reminder(user, msisdn) -> dict:
    """Send it now; returns Meta's answer for the outbox."""
    from wallet.deposit_sync import expect_deposit

    from .router import reply, send_number_to_copy

    funding = customer_funding_account(user)
    result = reply(msisdn, REMINDER.format(**{key: funding.get(key, "") for key in (
        "account_number", "bank_name", "account_name")}))
    if isinstance(result, dict) and result.get("success") is True:
        send_number_to_copy(msisdn, funding.get("account_number"))
        expect_deposit(user)
    return result


def after_deposit(txn, msisdn) -> None:
    """Follow the alert for a customer's first deposit with what they can do now.
    Never raises: the alert has gone and must not be sent again."""
    from wallet.models import Transaction

    from .router import reply_buttons

    try:
        user = txn.user
        if not user.transaction_pin or Transaction.objects.filter(
                user=user, direction=Transaction.IN, pk__lt=txn.pk,
                transaction_status=Transaction.SUCCESS).exists():
            return
        funding = customer_funding_account(user)
        buttons = [(word, title) for word, title, needs in NEXT_STEPS if funding.get(needs)]
        if buttons and cache.add(f"whatsapp:first-deposit:{user.pk}", 1, timeout=7 * 86400):
            reply_buttons(msisdn, NEXT_TEXT, buttons)
    except Exception:  # noqa: BLE001
        log.warning("wa_first_deposit_next_steps_failed", exc_info=True)
