"""The receipt is made while the bank is answering, not after.

A transfer waits about three seconds for the bank to confirm. Drawing the picture
and uploading it to WhatsApp only began after that, and added about three more
(1 January 2027: confirmed at 02:24:31.5, receipt sent from 02:24:34.9). The
picture is now made during the wait and sent only once the ledger says the
transfer succeeded.
"""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings

from wallet.models import Transaction

from . import router
from .models import PendingAction
from .test_flows import MSISDN, _make_user

ROWS = [("To", "ADA EXAMPLE"), ("Amount", "₦53.00"), ("Reference", "ZTCHAHEAD1")]


class ReceiptAheadTests(TestCase):
    def setUp(self):
        self.user = _make_user()
        router._ahead.clear()
        for target, value in (("whatsapp.providers.wa_live", True),
                              ("whatsapp.receipt.render_receipt", b"jpeg"),
                              ("whatsapp.providers.send_image_media", {"success": True}),
                              ("whatsapp.router.send_text", {"success": True}),
                              ("whatsapp.providers.send_text", {"success": True})):
            p = patch(target, return_value=value)
            self.addCleanup(p.stop)
            setattr(self, target.rsplit(".", 1)[1], p.start())
        p = patch("whatsapp.providers.upload_media", return_value="media-1")
        self.addCleanup(p.stop)
        self.upload = p.start()

    def _send(self, rows=ROWS):
        return router.reply_receipt(MSISDN, "Transfer receipt", list(rows),
                                    ref="ZTCHAHEAD1", user=self.user)

    def _prepare(self):
        router.prepare_receipt("Transfer receipt", list(ROWS), ref="ZTCHAHEAD1", user=self.user)
        router._ahead["ZTCHAHEAD1"].done.wait(5)

    def test_a_prepared_receipt_is_sent_without_being_made_again(self):
        self._prepare()
        self._send()
        self.assertEqual(self.upload.call_count, 1)
        self.send_image_media.assert_called_once_with(MSISDN, "media-1")

    def test_preparing_sends_nothing(self):
        self._prepare()
        self.send_image_media.assert_not_called()

    def test_a_receipt_that_says_something_else_is_made_afresh(self):
        self._prepare()
        self._send([("To", "ADA EXAMPLE"), ("Amount", "₦54.00"), ("Reference", "ZTCHAHEAD1")])
        self.assertEqual(self.upload.call_count, 2)
        self.assertEqual(self.render_receipt.call_args.args[1][-2], ("Amount", "₦54.00"))

    def test_a_failed_preparation_is_tried_again_when_sending(self):
        self.upload.side_effect = ["", "media-2"]
        self._prepare()
        self._send()
        self.send_image_media.assert_called_once_with(MSISDN, "media-2")

    def test_receipts_never_sent_do_not_pile_up(self):
        for n in range(router._AHEAD_MAX + 5):
            router.prepare_receipt("Transfer receipt", list(ROWS), ref=f"R{n}", user=self.user)
        self.assertLessEqual(len(router._ahead), router._AHEAD_MAX)

    def _transfer(self, settled):
        txn = Transaction.objects.create(
            user=self.user, amount=Decimal("53.00"), direction=Transaction.OUT,
            service="Transfer to ADA EXAMPLE", reference="ZTCHAHEAD1",
            transaction_status=Transaction.PENDING, meta={"channel": "whatsapp"})
        pa = PendingAction(user=self.user, msisdn=MSISDN, action_type="transfer", payload={
            "amount": "53.00", "name": "Ada Example", "bank_name": "Test Bank",
            "account": "0123456789", "bank_code": "000"})
        made_during_wait = []

        def bank(row, *_a):
            router._ahead["ZTCHAHEAD1"].done.wait(5)
            made_during_wait.append(self.upload.call_count)
            Transaction.objects.filter(pk=row.pk).update(transaction_status=settled)

        with patch("transfers.services.await_payout_settlement", side_effect=bank):
            router._finish_transfer(pa, self.user, MSISDN, txn)
        return made_during_wait

    @override_settings(PAYOUT_SETTLE_WAIT_SECONDS=10)
    def test_a_transfer_makes_its_receipt_during_the_bank_wait_and_sends_that_one(self):
        self.assertEqual(self._transfer(Transaction.SUCCESS), [1])
        self.assertEqual(self.upload.call_count, 1)
        self.send_image_media.assert_called_once_with(MSISDN, "media-1")

    @override_settings(PAYOUT_SETTLE_WAIT_SECONDS=10)
    def test_a_transfer_that_fails_sends_no_receipt(self):
        self._transfer(Transaction.FAILED)
        self.send_image_media.assert_not_called()

    @override_settings(PAYOUT_SETTLE_WAIT_SECONDS=10)
    def test_a_transfer_still_processing_sends_no_receipt(self):
        self._transfer(Transaction.PENDING)
        self.send_image_media.assert_not_called()
