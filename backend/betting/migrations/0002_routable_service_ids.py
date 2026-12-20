"""Give seeded betting platforms the service id the bill router can resolve.

Older deploys seeded ``service_id`` as the bare platform code (``bet9ja``) and
rewrote it on every deploy. The router only resolves ``<code>-betting``, so every
funding was debited, refused by the bank and refunded. Only rows still holding
the old seed value are touched; an operator's own mapping is left alone.
"""
from django.db import migrations
from django.db.models import F


def forwards(apps, schema_editor):
    BettingPlatform = apps.get_model("betting", "BettingPlatform")
    for platform in BettingPlatform.objects.filter(service_id=F("code")):
        platform.service_id = f"{platform.code}-betting"
        platform.save(update_fields=["service_id"])


class Migration(migrations.Migration):
    dependencies = [("betting", "0001_initial")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
