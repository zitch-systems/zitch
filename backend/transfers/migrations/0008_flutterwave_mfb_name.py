"""OROKAM MFB is Flutterwave MFB: show it by the name people use.

The payout rail lists code 090567 as "FLUTTERWAVE MFB"; our row for that code
still carried the bank's old name, OROKAM MFB, so "send to ... flutterwave mfb"
found nothing (19 Dec 2026). The code was already right, so only the name
changes, and the old name is kept in brackets so "orokam" still finds it.

"Flutterwave Technology Solutions Limited" (110002) is the payments company,
not a bank the rail can pay: it is not on the rail's list, so every transfer
picked against it failed name enquiry. It leaves the picker.
"""
from django.db import migrations

NEW_NAME = "Flutterwave MFB (Orokam)"


def forwards(apps, schema_editor):
    Bank = apps.get_model("transfers", "Bank")
    Bank.objects.filter(bank_code="090567", name__iexact="OROKAM MFB").update(name=NEW_NAME)
    Bank.objects.filter(bank_code="110002", name__icontains="flutterwave",
                        active=True).update(active=False)


def backwards(apps, schema_editor):
    Bank = apps.get_model("transfers", "Bank")
    Bank.objects.filter(bank_code="090567", name=NEW_NAME).update(name="OROKAM MFB")
    Bank.objects.filter(bank_code="110002", name__icontains="flutterwave").update(active=True)


class Migration(migrations.Migration):

    dependencies = [
        ("transfers", "0007_beneficiary_last_sent_at"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
