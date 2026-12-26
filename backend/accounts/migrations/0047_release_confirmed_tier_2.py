"""Tier 2 no longer waits for the customer's tap (26 Dec 2026).

Moves customers the bank already confirmed, but who were held on Tier 1 until
they tapped, to Tier 2. Tier 3 still waits for its own tap.
"""
from django.db import migrations
from django.db.models import Q


def release(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    held = User.objects.filter(tier_cap__lt=2)
    held.filter(
        Q(bvn_verified=True) | Q(nin_verified=True),
        tier__lt=2, face_verified=True, phone_verified=True,
    ).update(tier=2)
    held.update(tier_cap=2)


class Migration(migrations.Migration):

    dependencies = [("accounts", "0046_db_default_for_deploy")]

    operations = [migrations.RunPython(release, migrations.RunPython.noop)]
