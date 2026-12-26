from django.db import migrations


def queue(apps, _schema_editor):
    """Owe the how-to video, once, to every customer who already had an account
    number when it launched. The worker sends it: at once inside the customer's
    24-hour WhatsApp window, else after their next message, for up to 7 days."""
    Wallet = apps.get_model("wallet", "Wallet")
    Notice = apps.get_model("wallet", "CustomerNotice")
    Delivery = apps.get_model("wallet", "TransactionAlertDelivery")
    Link = apps.get_model("whatsapp", "WhatsAppLink")

    linked = Link.objects.filter(status="active").exclude(wa_msisdn="").values("user_id")
    users = Wallet.objects.filter(user_id__in=linked, user__is_active=True).exclude(
        account_number="").exclude(account_number__isnull=True).values_list("user_id", flat=True)
    for user_id in users.distinct():
        # The same key as ``queue_welcome_video``: nobody can be sent it twice.
        notice, created = Notice.objects.get_or_create(
            user_id=user_id, kind="welcome_video", subject="how-to",
            defaults={"context": {"existing_customer": True}})
        if created:
            Delivery.objects.create(notice=notice, channel="whatsapp")


class Migration(migrations.Migration):

    dependencies = [
        ("wallet", "0039_welcome_video_notice"),
        ("whatsapp", "0018_db_default_for_deploy"),
    ]

    operations = [migrations.RunPython(queue, migrations.RunPython.noop)]
