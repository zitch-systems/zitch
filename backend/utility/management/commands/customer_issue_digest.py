"""Email the operator one summary of the problems customers ran into.

Run by ``run_schedule`` every 15 minutes. Takes every ``CustomerIssue`` not yet
reported, sends one email through ``utility.alerts.alert`` (Resend to
``OPS_ALERT_EMAILS``, and Sentry when it is set up), and marks them reported.
Nothing new means no email.
"""
from collections import Counter

from django.core.management.base import BaseCommand
from datetime import timedelta

from django.utils import timezone

from utility.alerts import alert
from utility.models import CustomerIssue

#: Issues listed one by one in the email; the rest are counted.
LISTED = 12
#: Issues taken in one run, so a flood cannot make one run too slow.
BATCH = 2000


class Command(BaseCommand):
    help = "Email one summary of customer issues not yet reported."

    def handle(self, *args, **options):
        issues = list(CustomerIssue.objects.filter(notified_at__isnull=True)
                      .order_by("id")[:BATCH])
        if not issues:
            self.stdout.write("customer_issue_digest: nothing new")
            return
        labels = dict(CustomerIssue.KINDS)
        by_kind = Counter(issue.kind for issue in issues)
        customers = {issue.user_id for issue in issues if issue.user_id is not None}
        context = {
            "issues": len(issues),
            "customers": len(customers),
            "by_kind": ", ".join(f"{labels.get(kind, kind)}: {count}"
                                 for kind, count in by_kind.most_common()),
        }
        for number, issue in enumerate(issues[-LISTED:], start=1):
            parts = [f"{issue.created:%H:%M} UTC", labels.get(issue.kind, issue.kind)]
            if issue.user_id is not None:
                parts.append(f"user {issue.user_id}")
            if issue.reference:
                parts.append(issue.reference)
            if issue.summary:
                parts.append(issue.summary)
            context[f"issue_{number}"] = " | ".join(parts)
        if len(issues) > LISTED:
            context["not_listed"] = (f"{len(issues) - LISTED} earlier issue(s); "
                                     "see the CustomerIssue table or the log (customer_issue)")
        alert(f"{len(issues)} customer problem(s) since the last summary",
              level="error", dedupe=f"customer-digest:{issues[-1].pk}", **context)
        CustomerIssue.objects.filter(pk__in=[issue.pk for issue in issues]).update(
            notified_at=timezone.now())
        CustomerIssue.objects.filter(
            notified_at__lt=timezone.now() - timedelta(days=30)).delete()
        self.stdout.write(f"customer_issue_digest: reported {len(issues)}")
