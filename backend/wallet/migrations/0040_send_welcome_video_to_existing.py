import logging
from datetime import timedelta

from django.db import migrations
from django.utils import timezone

log = logging.getLogger("zitch")

# The worker of the release being replaced keeps running for a few minutes after
# this migration. It does not know these rows and would close them.
START_AFTER = timedelta(minutes=20)


def queue(apps, _schema_editor):
    """Owe the how-to video, once, to every active customer with WhatsApp linked.
    The worker sends it: at once inside the customer's 24-hour WhatsApp window,
    else after their next message, for up to 30 days."""
    Notice = apps.get_model("wallet", "CustomerNotice")
    Delivery = apps.get_model("wallet", "TransactionAlertDelivery")
    Link = apps.get_model("whatsapp", "WhatsAppLink")
    Message = apps.get_model("whatsapp", "WaMessageLog")

    now = timezone.now()
    links = Link.objects.filter(status="active").exclude(wa_msisdn="")
    inbound = Message.objects.filter(direction="in").exclude(msisdn="").order_by()
    chatted = set(inbound.values_list("msisdn", flat=True).distinct())
    today = set(inbound.filter(created__gte=now - timedelta(hours=24))
                .values_list("msisdn", flat=True).distinct())
    queued, wrote_today = 0, 0
    for user_id, msisdn in links.filter(user__is_active=True).values_list("user_id", "wa_msisdn"):
        # The same key as ``queue_welcome_video``: nobody can be sent it twice.
        notice, created = Notice.objects.get_or_create(
            user_id=user_id, kind="welcome_video", subject="how-to",
            defaults={"context": {"existing_customer": True}})
        if created:
            Delivery.objects.create(notice=notice, channel="whatsapp",
                                    next_attempt_at=now + START_AFTER)
            queued += 1
            wrote_today += msisdn in today
    linked = set(links.values_list("wa_msisdn", flat=True))
    log.info("welcome_video_backfill queued=%s wrote_today=%s chatted=%s not_joined=%s",
             queued, wrote_today, len(chatted), len(chatted - linked))


class Migration(migrations.Migration):

    dependencies = [
        ("wallet", "0039_welcome_video_notice"),
        ("whatsapp", "0018_db_default_for_deploy"),
    ]

    operations = [migrations.RunPython(queue, migrations.RunPython.noop)]
