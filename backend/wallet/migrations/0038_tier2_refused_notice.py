from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("wallet", "0037_whatsapp_delivery_confirmation")]

    operations = [
        migrations.AlterField(
            model_name="customernotice",
            name="kind",
            field=models.CharField(max_length=24, choices=[
                (kind, kind) for kind in ("account_ready", "dispute_resolved", "tier3_refused",
                                          "face_retry", "tier2_refused")]),
        ),
    ]
