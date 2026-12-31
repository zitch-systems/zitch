"""The console shows what each customer submitted for KYC and where it stands
with the bank: words and dates only, never a BVN, NIN or address."""
import json
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from accounts.kyc_steps import kyc_steps
from accounts.models import User, hash_identifier
from portal.views import _user_rows
from wallet.models import WemaProvisioningAttempt


class KycStepsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="k", phone="08011110001", first_name="Ada",
                                        last_name="Eze", tier=1)

    def states(self, **fields):
        for name, value in fields.items():
            setattr(self.user, name, value)
        self.user.save()
        return {row["step"]: row["label"] for row in kyc_steps([self.user])[self.user.pk]["steps"]}

    def test_nothing_submitted(self):
        self.assertEqual(self.states(), {
            "BVN": "Not submitted", "NIN": "Not submitted",
            "Face check": "Not submitted", "Address": "Not submitted"})

    def test_nin_and_face_sent_to_wema_and_waiting(self):
        got = self.states(bvn_verified=True, tier2_review="pending", tier2_review_at=timezone.now())
        self.assertEqual(got["BVN"], "Verified")
        self.assertEqual(got["NIN"], "Submitted, waiting for Wema")
        self.assertEqual(got["Face check"], "Submitted, waiting for Wema")

    def test_no_answer_after_a_day(self):
        got = self.states(tier2_review="pending", tier2_review_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(got["NIN"], "Submitted, no answer from Wema")

    def test_rejected(self):
        got = self.states(tier2_review="rejected", tier2_review_at=timezone.now())
        self.assertEqual(got["NIN"], "Rejected by Wema")
        self.assertEqual(got["Face check"], "Rejected by Wema")

    def test_a_nin_already_verified_stays_verified(self):
        got = self.states(nin_verified=True, tier2_review="rejected", tier2_review_at=timezone.now())
        self.assertEqual(got["NIN"], "Verified")
        self.assertEqual(got["Face check"], "Rejected by Wema")

    def test_address_states(self):
        now = timezone.now()
        address = "5 Ojo Road, Ojo, Lagos"
        self.assertEqual(self.states(address=address)["Address"], "Filled, not sent to Wema yet")
        self.assertEqual(self.states(tier3_review="pending", tier3_review_at=now)["Address"],
                         "Submitted, waiting for Wema")
        self.assertEqual(self.states(tier3_review="bank_ok", tier3_review_at=now)["Address"],
                         "Accepted by Wema, waiting for Tier 3")
        self.assertEqual(self.states(tier3_review="rejected")["Address"], "Rejected by Wema")
        self.assertEqual(self.states(address_verified=True)["Address"], "Verified")

    def test_a_bvn_started_but_not_finished(self):
        WemaProvisioningAttempt.objects.create(
            user=self.user, tracking_id="t1", identity_type="bvn", identity_hash="h",
            identity_last4="2222", expires_at=timezone.now() + timedelta(minutes=5))
        self.assertEqual(self.states()["BVN"], "Submitted, not finished")
        WemaProvisioningAttempt.objects.update(status="failed")
        self.assertEqual(self.states()["BVN"], "Not accepted")

    def test_the_note_explains_a_tier_that_has_not_moved(self):
        now = timezone.now()
        note = lambda: kyc_steps([self.user])[self.user.pk]["note"]  # noqa: E731
        self.states(phone_verified=True, bvn_verified=True, tier2_review="pending", tier2_review_at=now)
        self.assertEqual(note(), "Tier 2 waiting for Wema")
        self.states(tier2_review="", nin_verified=True, face_verified=True, phone_verified=False)
        self.assertEqual(note(), "Tier 2 checks passed, Tier 1 not finished")
        self.states(phone_verified=True, tier=2)
        self.assertEqual(note(), "")

    def test_no_numbers_or_address_in_the_row(self):
        self.states(address="5 Ojo Road, Ojo, Lagos", bvn_verified=True, nin_verified=True,
                    bvn_hash=hash_identifier("22222222222"), bvn_last4="2222",
                    nin_hash=hash_identifier("12345678901"), nin_last4="8901")
        row = _user_rows(User.objects.filter(pk=self.user.pk))[0]
        sent = json.dumps({"kycSteps": row["kycSteps"], "kycNote": row["kycNote"]})
        for secret in ("2222", "8901", "Ojo", self.user.bvn_hash):
            self.assertNotIn(secret, sent)

    def test_a_list_costs_the_same_few_queries_whatever_its_length(self):
        users = [User.objects.create(username=f"q{i}", phone=f"0802222{i:04d}") for i in range(5)]
        with self.assertNumQueries(2):
            kyc_steps(users)

    def test_bank_status_is_separate_from_face_proof_and_follows_account(self):
        from wallet.models import Wallet
        from wallet.tier_snapshot import remember_tier

        wallet, _ = Wallet.objects.update_or_create(user=self.user, defaults={"account_number": "0123498765"})
        remember_tier(wallet.account_number, "Tier 2 Partnership Account")
        row = _user_rows(User.objects.filter(pk=self.user.pk))[0]
        self.assertIn("Review local face", row["kycNote"])
        self.assertEqual(row["tier"], 1)
        self.assertNotEqual(row["kyc"], "face")
        wallet.account_number = "0123498766"
        wallet.save()
        row = _user_rows(User.objects.filter(pk=self.user.pk))[0]
        self.assertNotIn("Review local face", row["kycNote"])
