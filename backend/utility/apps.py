from django.apps import AppConfig


class UtilityConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "utility"

    def ready(self):
        from django.core.signals import got_request_exception
        from django.db.models.signals import post_save

        from wallet.models import Transaction

        from . import customer_issues

        got_request_exception.connect(customer_issues.on_request_exception,
                                      dispatch_uid="customer_issue_request_crash")
        post_save.connect(customer_issues.on_transaction_saved, sender=Transaction,
                          dispatch_uid="customer_issue_payment_failed")
