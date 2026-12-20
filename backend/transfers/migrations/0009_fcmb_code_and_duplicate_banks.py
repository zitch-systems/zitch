"""FCMB's payout code, and duplicate bank rows taken out of the picker.

FCMB carried 214, its old three-digit sort code. The payout rail lists FCMB as
000003 (and FCMB's microfinance arm as 090409), so name enquiry failed for every
FCMB account: wema_name_enquiry_failed bank_code=214 on 20 Dec 2026.

The others are second rows for a bank the picker already lists, left over from
an earlier provider's bank list. Each either fails (its code is not on the
rail) or duplicates the main row, and either way it is a wrong choice to offer:
- Paycom(opay), StanbicIBTC Bank, StandardChartered, Wema/ALAT and FSDH Merchant
  Bank (601) beside OPay, Stanbic IBTC, Standard Chartered, Wema Bank and FSDH
  MERCHANT BANK LIMIT (400001);
- ACCESS BANK PLC (DIAMOND): Diamond Bank merged into Access in 2019;
- Amucha Microfinance Bank: renamed Nombank MFB, whose row carries the same
  code (090645) under the rail's name.
Each is matched by its exact name and code, so nothing else is touched.
"""
from django.db import migrations

FCMB = ("fcmb", "214", "000003")
DUPLICATES = (
    ("Paycom(opay)", "100004"),
    ("StanbicIBTC Bank", "221"),
    ("StandardChartered", "068"),
    ("Wema/ALAT", "035"),
    ("FSDH Merchant Bank", "601"),
    ("ACCESS BANK PLC (DIAMOND)", "063"),
    ("Amucha Microfinance Bank", "090645"),
)


def forwards(apps, schema_editor):
    Bank = apps.get_model("transfers", "Bank")
    slug, old, new = FCMB
    Bank.objects.filter(code=slug, bank_code=old).update(bank_code=new)
    for name, code in DUPLICATES:
        Bank.objects.filter(name=name, bank_code=code, popular=False).update(active=False)


def backwards(apps, schema_editor):
    Bank = apps.get_model("transfers", "Bank")
    slug, old, new = FCMB
    Bank.objects.filter(code=slug, bank_code=new).update(bank_code=old)
    for name, code in DUPLICATES:
        Bank.objects.filter(name=name, bank_code=code).update(active=True)


class Migration(migrations.Migration):

    dependencies = [
        ("transfers", "0008_flutterwave_mfb_name"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
