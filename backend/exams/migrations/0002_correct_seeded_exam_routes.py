"""Correct the exam products older deploys seeded and re-seeded on every deploy.

* WAEC "Result Checker PIN" was routed to VTpass WAEC *registration*, so a
  purchase was refused on price or delivered a registration PIN instead.
* NECO ("neco-result") and NABTEB ("nabteb") are not sold by any rail Zitch uses,
  so every purchase was debited and refunded. They are switched off until an
  operator maps them.

Only rows still holding the old seed values are touched.
"""
from django.db import migrations


def forwards(apps, schema_editor):
    ExamProduct = apps.get_model("exams", "ExamProduct")
    ExamProduct.objects.filter(
        code="waec", service_id="waec-registration",
        description="Result Checker PIN",
    ).update(service_id="waec")
    ExamProduct.objects.filter(code="neco", service_id="neco-result").update(active=False)
    ExamProduct.objects.filter(code="nabteb", service_id="nabteb").update(active=False)


class Migration(migrations.Migration):
    dependencies = [("exams", "0001_initial")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
