"""Flag chat rows written before replies were noted, so the console's "Didn't
understand" and "Error" also cover the last month. Dry run unless --apply."""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from whatsapp.models import WaMessageLog
from whatsapp.reply_facts import NOT_WRITTEN, is_error_reply

BATCH = 500
WINDOW = timedelta(days=31)
#: Rows newer than this may still be in a job that will flag them itself.
SETTLED = timedelta(minutes=10)
UNCLEAR = "Sorry, I didn't get that"


class Command(BaseCommand):
    help = "Flag the last 31 days' unclear customer messages and error replies."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the flags.")

    def handle(self, *args, apply=False, **options):
        now = timezone.now()
        rows = WaMessageLog.objects.filter(
            created__gte=now - WINDOW, created__lt=now - SETTLED)
        outbound = rows.filter(direction=WaMessageLog.OUT, sent_by_agent=False, flagged=False)
        last, unclear, errors = 0, 0, 0
        while True:
            batch = list(outbound.filter(pk__gt=last).order_by("pk")
                         .values_list("pk", "msisdn", "text", "created")[:BATCH])
            if not batch:
                break
            last = batch[-1][0]
            flag = []
            for pk, msisdn, text, created in batch:
                if is_error_reply(text):
                    flag.append(pk)
                    errors += 1
                if UNCLEAR in text:
                    asked = (rows.filter(msisdn=msisdn, direction=WaMessageLog.IN,
                                         created__lte=created)
                             .exclude(text__in=NOT_WRITTEN)
                             .exclude(wa_message_id__startswith="flowexec-")
                             .order_by("-created", "-pk")
                             .values_list("pk", "flagged").first())
                    if asked and not asked[1] and asked[0] not in flag:
                        flag.append(asked[0])
                        unclear += 1
            if apply and flag:
                WaMessageLog.objects.filter(pk__in=flag).update(flagged=True)
        self.stdout.write(f"{'Flagged' if apply else 'Would flag'}: {unclear} customer "
                          f"message{'' if unclear == 1 else 's'}, {errors} error "
                          f"repl{'y' if errors == 1 else 'ies'}.")
