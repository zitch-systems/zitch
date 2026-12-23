"""Tests for the bank-code reconciliation command.

Our bank_codes were seeded from a NIBSS/Paystack mirror; the rail resolves in its
OWN code space, and a wrong code surfaces to the user as "account enquiry failed"
rather than as a bank problem. The command has to spot that, and must never guess
a code for a name that matches more than one bank on the rail.
"""
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase

from transfers.models import Bank
from transfers.services import normalize_bank_name as normalize

_GET_BANKS = "utility.wema.get_banks"


def _run(remote, *args):
    out = StringIO()
    code = 0
    with mock.patch(_GET_BANKS, return_value={"success": True, "banks": remote}):
        try:
            call_command("wema_banks_sync", *args, stdout=out, stderr=out)
        except SystemExit as exc:
            code = exc.code
    return out.getvalue(), code


class NormalizeTests(TestCase):
    def test_drops_generic_words_and_ordering(self):
        self.assertEqual(normalize("Moniepoint MFB"), normalize("Moniepoint Microfinance Bank"))
        self.assertEqual(normalize("GTBank Plc"), normalize("gtbank"))
        self.assertEqual(normalize("Bank of Africa Nigeria"), normalize("Africa of Bank"))

    def test_keeps_distinct_banks_distinct(self):
        self.assertNotEqual(normalize("First Bank"), normalize("Fidelity Bank"))
        self.assertNotEqual(normalize("Union Bank"), normalize("Unity Bank"))

    def test_a_wholly_generic_name_still_normalizes(self):
        # Every token is noise — fall back to the words rather than an empty key,
        # which would collide with every other all-noise name.
        self.assertEqual(normalize("Bank PLC"), "bank plc")


class BanksSyncTests(TestCase):
    def setUp(self):
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058")
        Bank.objects.create(code="kuda", name="Kuda", bank_code="50211")

    def test_matching_codes_pass(self):
        out, code = _run([{"bank_name": "GTBank", "bank_code": "058"},
                          {"bank_name": "Kuda Bank", "bank_code": "50211"}], "--all")
        self.assertEqual(code, 0)
        self.assertIn("2 agree", out)

    def test_a_differing_code_is_reported_and_fails(self):
        out, code = _run([{"bank_name": "GTBank", "bank_code": "000013"},
                          {"bank_name": "Kuda Bank", "bank_code": "50211"}])
        self.assertEqual(code, 1)
        self.assertIn("DIFF", out)
        self.assertIn("000013", out)
        # Read-only without --apply.
        self.assertEqual(Bank.objects.get(code="gtb").bank_code, "058")

    def test_apply_writes_the_rails_code(self):
        _, code = _run([{"bank_name": "GTBank", "bank_code": "000013"},
                        {"bank_name": "Kuda Bank", "bank_code": "50211"}], "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(Bank.objects.get(code="gtb").bank_code, "000013")

    def test_an_ambiguous_name_is_never_auto_applied(self):
        out, code = _run([{"bank_name": "GTBank Nigeria", "bank_code": "000013"},
                          {"bank_name": "GTBank Plc", "bank_code": "058999"},
                          {"bank_name": "Kuda Bank", "bank_code": "50211"}], "--apply")
        self.assertEqual(code, 1)
        self.assertIn("AMBIG", out)
        self.assertEqual(Bank.objects.get(code="gtb").bank_code, "058")

    def test_a_bank_the_rail_does_not_list_is_flagged(self):
        out, code = _run([{"bank_name": "GTBank", "bank_code": "058"}])
        self.assertEqual(code, 1)
        self.assertIn("MISS", out)
        self.assertIn("Kuda", out)

    def test_a_mock_rail_refuses_to_compare(self):
        # The mock rail answers with one stub bank; comparing against it would report
        # every other bank as missing and could --apply the stub's code.
        out = StringIO()
        code = 0
        stub = {"success": True, "mock": True, "banks": [{"bank_name": "Wema Bank", "bank_code": "035"}]}
        with mock.patch(_GET_BANKS, return_value=stub):
            try:
                call_command("wema_banks_sync", "--apply", stdout=out, stderr=out)
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, 1)
        self.assertIn("MOCK mode", out.getvalue())
        self.assertNotIn("MISS", out.getvalue())
        self.assertEqual(Bank.objects.get(code="gtb").bank_code, "058")

    def test_an_unreachable_rail_fails_rather_than_wiping_codes(self):
        out = StringIO()
        code = 0
        with mock.patch(_GET_BANKS, return_value={"success": False, "message": "gateway down"}):
            try:
                call_command("wema_banks_sync", "--apply", stdout=out, stderr=out)
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, 1)
        self.assertEqual(Bank.objects.get(code="gtb").bank_code, "058")


class TradeNameMatchingTests(TestCase):
    """The first live run left GTBank, First Bank, UBA and Citibank unmatched — the
    rail lists them under legal names that share few or no words with the trade
    names in our picker, so their (wrong) codes were left in place."""

    def _sync(self, ours, rail_name, rail_code):
        Bank.objects.all().delete()
        Bank.objects.create(code="x", name=ours, bank_code="OLD")
        _run([{"bank_name": rail_name, "bank_code": rail_code}], "--apply")
        return Bank.objects.get(code="x").bank_code

    def test_legal_name_variants_match(self):
        self.assertEqual(self._sync("First Bank", "First Bank of Nigeria", "011x"), "011x")
        self.assertEqual(self._sync("GTBank", "Guaranty Trust Bank", "058x"), "058x")
        self.assertEqual(self._sync("UBA", "United Bank for Africa", "033x"), "033x")
        self.assertEqual(self._sync("FCMB", "First City Monument Bank", "214x"), "214x")
        self.assertEqual(self._sync("V Bank (VFD MFB)", "VFD Microfinance Bank", "566x"), "566x")

    def test_one_word_vs_two_word_spellings_match(self):
        self.assertEqual(self._sync("PremiumTrust Bank", "Premium Trust Bank", "105x"), "105x")
        self.assertEqual(self._sync("Citibank Nigeria", "Citi Bank", "023x"), "023x")
        # Our picker name carries the parent brand the rail's legal name omits.
        self.assertEqual(
            self._sync("SmartCash PSB (Airtel)", "SmartCash Payment Service Bank", "120x"), "120x")
        self.assertEqual(
            self._sync("MoMo PSB (MTN)", "MoMo Payment Service Bank", "120y"), "120y")

    def test_an_unforeseen_spelling_is_left_for_a_human_not_guessed(self):
        # No subset rule: {first} is a subset of {first, city, monument}, so one
        # would route First Bank's payouts to FCMB. An unmatched pair surfaces in
        # rail_unmatched instead, to be mapped by hand or added to _ALIAS_GROUPS.
        self.assertEqual(self._sync("First Bank", "First City Monument Bank", "214x"), "OLD")

    def test_every_bank_the_first_live_run_missed_now_matches(self):
        """Pins the actual regression: these are the banks the live sync left
        unmatched, against the legal names a Nigerian bank list carries for them.
        Each one that stays unmatched keeps a wrong code and fails every transfer
        to that bank."""
        for ours, rail in (
            ("Citibank Nigeria", "Citibank Nigeria Limited"),
            ("First Bank", "First Bank of Nigeria"),
            ("GTBank", "Guaranty Trust Bank"),
            ("Mint MFB", "Mint Microfinance Bank"),
            ("MoMo PSB (MTN)", "MoMo Payment Service Bank"),
            ("Nova Bank", "Nova Merchant Bank"),
            ("PremiumTrust Bank", "Premium Trust Bank"),
            ("SmartCash PSB (Airtel)", "SmartCash Payment Service Bank"),
            ("UBA", "United Bank for Africa"),
            ("V Bank (VFD MFB)", "VFD Microfinance Bank"),
        ):
            with self.subTest(bank=ours):
                self.assertEqual(self._sync(ours, rail, "NEW"), "NEW")

    def test_distinct_banks_still_do_not_match(self):
        # The looser rules must not start matching banks that merely look alike.
        self.assertEqual(self._sync("Unity Bank", "Union Bank of Nigeria", "032x"), "OLD")
        self.assertEqual(self._sync("First Bank", "Fidelity Bank", "070x"), "OLD")
        self.assertEqual(self._sync("Sterling Bank", "Stanbic IBTC Bank", "221x"), "OLD")

    def test_an_exact_match_wins_over_a_looser_one(self):
        Bank.objects.all().delete()
        Bank.objects.create(code="citi", name="Citibank Nigeria", bank_code="OLD")
        _run([{"bank_name": "Citi Bank", "bank_code": "WRONG"},
              {"bank_name": "Citibank Nigeria", "bank_code": "RIGHT"}], "--apply")
        self.assertEqual(Bank.objects.get(code="citi").bank_code, "RIGHT")

    def test_mint_maps_to_the_licensed_entity_the_rail_lists(self):
        # The last unmatched bank of the live run: our picker says "Mint MFB", the
        # rail lists "MINT-FINEX MFB" (090281).
        self.assertEqual(self._sync("Mint MFB", "MINT-FINEX MFB", "090281"), "090281")

    def test_an_unmatched_bank_gets_a_shortlist_not_the_whole_rail(self):
        """The live rail returns ~1000 rows, nearly all microfinance banks we do not
        carry. Dumping them buried the one name that mattered, so each MISS now
        carries only the rail names that plausibly are it."""
        Bank.objects.all().delete()
        Bank.objects.create(code="sparkle", name="Sparkle MFB", bank_code="51310")
        noise = [{"bank_name": f"{n} MICROFINANCE BANK", "bank_code": f"0904{i:02d}"}
                 for i, n in enumerate(("ABBEY", "BOJI BOJI", "CANAAN", "DAYLIGHT", "EYOWO"))]
        out, code = _run(noise + [{"bank_name": "SPARKLEX MICROFINANCE BANK",
                                   "bank_code": "090999"}])
        self.assertEqual(code, 1)
        self.assertIn("MISS", out)
        # The plausible one is named…
        self.assertIn("SPARKLEX MICROFINANCE BANK", out)
        self.assertIn("090999", out)
        # …and the unrelated leftovers are counted, not listed. The count is 6, not
        # 5: the suggested row is itself unclaimed until a human maps it.
        self.assertNotIn("BOJI BOJI", out)
        self.assertIn("6 bank(s) on the rail matched nothing", out)

    def test_a_suggestion_is_never_applied_on_its_own(self):
        # "Plausibly the same bank" is not good enough to route money on: a
        # suggestion needs a human, unlike an alias someone has confirmed.
        Bank.objects.all().delete()
        Bank.objects.create(code="sparkle", name="Sparkle MFB", bank_code="51310")
        _run([{"bank_name": "SPARKLEX MICROFINANCE BANK", "bank_code": "090999"}], "--apply")
        self.assertEqual(Bank.objects.get(code="sparkle").bank_code, "51310")


class ReseedDoesNotUndoReconciliationTests(TestCase):
    """predeploy.sh runs seed_plans on EVERY deploy. It used to rewrite bank_code from
    its hardcoded NIBSS/Paystack table, so the next deploy would silently undo a
    sync against the rail and bring "account enquiry failed" back."""

    def test_a_reconciled_code_survives_a_reseed(self):
        call_command("seed_plans", stdout=StringIO())
        gtb = Bank.objects.get(code="gtb")
        seeded = gtb.bank_code
        gtb.bank_code = "000013"      # what a sync against the rail wrote
        gtb.save(update_fields=["bank_code"])

        call_command("seed_plans", stdout=StringIO())
        self.assertEqual(Bank.objects.get(code="gtb").bank_code, "000013",
                         f"the redeploy reset the reconciled code back to {seeded}")

    def test_a_blank_code_is_still_filled_in(self):
        call_command("seed_plans", stdout=StringIO())
        Bank.objects.filter(code="gtb").update(bank_code="")
        call_command("seed_plans", stdout=StringIO())
        self.assertTrue(Bank.objects.get(code="gtb").bank_code)

    def test_presentation_fields_stay_seed_authoritative(self):
        call_command("seed_plans", stdout=StringIO())
        Bank.objects.filter(code="gtb").update(name="Wrong", color="#000000", active=False)
        call_command("seed_plans", stdout=StringIO())
        gtb = Bank.objects.get(code="gtb")
        self.assertEqual(gtb.name, "GTBank")
        self.assertTrue(gtb.active)


class BankCodesInProbeTests(TestCase):
    """The same comparison, read-only, for a deploy whose operator has no shell."""

    def setUp(self):
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058")

    def _probe(self, banks):
        # Only the bank-list call matters here; the rest of the probe is stubbed so
        # the test doesn't depend on every other rail endpoint.
        with mock.patch(_GET_BANKS, return_value=banks), \
             mock.patch("utility.wema.wema_live", return_value=True), \
             mock.patch("utility.wema.get_data_plans", return_value={"success": True}):
            from utility.wema import wema_probe

            return wema_probe()

    def test_a_differing_code_is_reported_with_a_fix_hint(self):
        out = self._probe({"success": True, "banks": [{"bank_name": "GTBank", "bank_code": "000013"}]})
        self.assertFalse(out["bank_codes"]["ok"])
        self.assertEqual(out["bank_codes"]["differ"][0]["rail"], "000013")
        self.assertIn("account enquiry failed", out["bank_codes"]["hint"])

    def test_matching_codes_report_ok(self):
        out = self._probe({"success": True, "banks": [{"bank_name": "GTBank Plc", "bank_code": "058"}]})
        self.assertTrue(out["bank_codes"]["ok"])
        self.assertEqual(out["bank_codes"]["agree"], 1)

    def test_mock_mode_reports_no_comparison_at_all(self):
        out = self._probe({"success": True, "mock": True,
                           "banks": [{"bank_name": "Wema Bank", "bank_code": "035"}]})
        self.assertNotIn("bank_codes", out)


class BankAdminSyncTests(TestCase):
    """The browser path — same comparison, applied from the Bank changelist."""

    def setUp(self):
        from django.contrib.admin.sites import AdminSite

        from transfers.admin import BankAdmin

        Bank.objects.create(code="gtb", name="GTBank", bank_code="058")
        self.admin = BankAdmin(Bank, AdminSite())
        self.messages = []
        self.admin.message_user = lambda request, msg, level=None: self.messages.append(msg)

    def _run(self, banks):
        with mock.patch(_GET_BANKS, return_value=banks):
            self.admin.sync_bank_codes(None, Bank.objects.none())

    def test_applies_the_rails_code_ignoring_the_selection(self):
        # An empty selection still syncs: a partial sync would leave the picker half
        # in one code space and half in the other.
        self._run({"success": True, "banks": [{"bank_name": "GTBank", "bank_code": "000013"}]})
        self.assertEqual(Bank.objects.get(code="gtb").bank_code, "000013")
        self.assertIn("Updated 1 bank code(s)", " ".join(self.messages))

    def test_a_mock_rail_changes_nothing(self):
        self._run({"success": True, "mock": True,
                   "banks": [{"bank_name": "Wema Bank", "bank_code": "035"}]})
        self.assertEqual(Bank.objects.get(code="gtb").bank_code, "058")
        self.assertIn("MOCK mode", " ".join(self.messages))

    def test_an_unreachable_rail_changes_nothing(self):
        self._run({"success": False, "message": "gateway down"})
        self.assertEqual(Bank.objects.get(code="gtb").bank_code, "058")
        self.assertIn("Could not reach the payout rail", " ".join(self.messages))


class FlutterwaveMfbTests(TestCase):
    """OROKAM MFB is Flutterwave MFB (090567 on the rail, 19 Dec 2026)."""

    def test_the_renamed_row_agrees_with_the_rail(self):
        Bank.objects.create(code="orokam", name="Flutterwave MFB (Orokam)", bank_code="OLD")
        _run([{"bank_name": "FLUTTERWAVE MFB", "bank_code": "090567"}], "--apply")
        self.assertEqual(Bank.objects.get(code="orokam").bank_code, "090567")

    def test_the_migration_renames_orokam_and_retires_the_payments_company(self):
        import importlib

        from django.apps import apps

        Bank.objects.create(code="orokam", name="OROKAM MFB", bank_code="090567")
        Bank.objects.create(code="flw", name="Flutterwave Technology Solutions Limited",
                            bank_code="110002")
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058")
        step = importlib.import_module("transfers.migrations.0008_flutterwave_mfb_name")
        step.forwards(apps, None)
        self.assertEqual(Bank.objects.get(code="orokam").name, "Flutterwave MFB (Orokam)")
        self.assertFalse(Bank.objects.get(code="flw").active)
        self.assertTrue(Bank.objects.get(code="gtb").active)
        step.backwards(apps, None)
        self.assertEqual(Bank.objects.get(code="orokam").name, "OROKAM MFB")
        self.assertTrue(Bank.objects.get(code="flw").active)

    def test_typing_flutterwave_finds_the_bank(self):
        from transfers import bank_resolver

        Bank.objects.create(code="orokam", name="Flutterwave MFB (Orokam)", bank_code="090567")
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058")
        banks = list(Bank.objects.all())
        for said in ("send 10k to 9241084734 flutterwave mfb", "9241084734 flutterwave 10000",
                     "send 10k to 9241084734 orokam"):
            with self.subTest(said=said):
                res = bank_resolver.resolve(said, banks, account="9241084734")
                self.assertEqual(getattr(res.bank, "code", None), "orokam")


class SummaryAfterApplyTests(TestCase):

    def setUp(self):
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058")
        Bank.objects.create(code="kuda", name="Kuda", bank_code="50211")
        Bank.objects.create(code="nowhere", name="Nowhere MFB", bank_code="1")

    def test_updated_banks_count_as_agreeing_and_apply_is_not_suggested_again(self):
        out, code = _run([{"bank_name": "GTBank", "bank_code": "000013"},
                          {"bank_name": "Kuda Bank", "bank_code": "50211"}], "--apply")
        self.assertIn("3 active bank(s) here", out)
        self.assertIn("2 agree (0 under another name), 0 differ", out)
        self.assertNotIn("Re-run with --apply", out)
        self.assertIn("--apply --retire takes MISS rows out of the picker", out)
        self.assertEqual(code, 1)


class CodesTheRailCarriesTests(TestCase):
    """The first full review (19 Dec 2026): a code the rail carries is payable
    whatever the two lists call the bank."""

    def setUp(self):
        Bank.objects.all().delete()

    def _bank(self, code, name, bank_code, popular=False):
        return Bank.objects.create(code=code, name=name, bank_code=bank_code, popular=popular)

    def test_ours_among_the_rails_two_forms_agrees(self):
        self._bank("tt", "5TT MFB", "090832")
        out, code = _run([{"bank_name": "5TT MFB", "bank_code": "090832"},
                          {"bank_name": "5TT MFB", "bank_code": "90832"}])
        self.assertNotIn("AMBIG", out)
        self.assertEqual(code, 0)

    def test_fcmb_on_its_old_sort_code_stays_ambiguous(self):
        self._bank("fcmb", "FCMB", "214")
        out, code = _run([{"bank_name": "FCMB", "bank_code": "000003"},
                          {"bank_name": "FCMB", "bank_code": "090409"}])
        self.assertIn("AMBIG", out)
        self.assertEqual(code, 1)

    def test_a_code_on_the_rail_under_another_name_is_payable(self):
        self._bank("grant", "Grant Microfinance Bank", "090335")
        out, code = _run([{"bank_name": "GRANTS MICROFINANCE BANK", "bank_code": "090335"}], "--all")
        self.assertNotIn("MISS", out)
        self.assertIn("the rail calls it GRANTS MICROFINANCE BANK", out)
        self.assertEqual(code, 0)

    def test_the_same_number_without_its_leading_zero_is_taken(self):
        self._bank("jl", "JubileeLife", "90003")
        _, code = _run([{"bank_name": "JUBILEE-LIFE MORTGAGE BANK", "bank_code": "090003"}], "--apply")
        self.assertEqual(Bank.objects.get(code="jl").bank_code, "090003")
        self.assertEqual(code, 0)

    def test_a_three_digit_code_is_not_another_banks_nip_code(self):
        # 011 is First Bank's sort code and 000011 is Unity's NIP code: two
        # numberings, not one number. A list without First Bank on it (a rail
        # outage) must not send First Bank's transfers to Unity.
        self._bank("firstbank", "First Bank", "011", popular=True)
        self._bank("citi", "Citibank Nigeria", "023")
        out, _ = _run([{"bank_name": "UNITY BANK", "bank_code": "000011"},
                       {"bank_name": "PROVIDUS BANK", "bank_code": "000023"}], "--apply")
        self.assertEqual(Bank.objects.get(code="firstbank").bank_code, "011")
        self.assertEqual(Bank.objects.get(code="citi").bank_code, "023")
        self.assertEqual(out.count("  MISS  "), 2)

    def test_retire_needs_apply_and_never_takes_a_popular_bank(self):
        self._bank("heritage", "Heritage", "030")
        self._bank("gtb", "GTBank", "058", popular=True)
        rail = [{"bank_name": "ZENITH BANK", "bank_code": "057"}]
        out, _ = _run(rail, "--retire")
        self.assertIn("nothing was deactivated", out)
        self.assertTrue(Bank.objects.get(code="heritage").active)

        out, _ = _run(rail, "--apply", "--retire")
        self.assertIn("RETIRED Heritage", out)
        self.assertFalse(Bank.objects.get(code="heritage").active)
        self.assertTrue(Bank.objects.get(code="gtb").active)


class FcmbAndDuplicatesMigrationTests(TestCase):

    def test_fcmb_takes_the_rails_code_and_duplicates_leave_the_picker(self):
        import importlib

        from django.apps import apps

        Bank.objects.all().delete()
        Bank.objects.create(code="fcmb", name="FCMB", bank_code="214", popular=True)
        Bank.objects.create(code="opay", name="OPay", bank_code="100004", popular=True)
        Bank.objects.create(code="n9-a", name="Paycom(opay)", bank_code="100004")
        Bank.objects.create(code="n9-b", name="Amucha Microfinance Bank", bank_code="090645")
        Bank.objects.create(code="n9-c", name="NOMBANK MFB", bank_code="090645")
        step = importlib.import_module("transfers.migrations.0009_fcmb_code_and_duplicate_banks")
        step.forwards(apps, None)
        self.assertEqual(Bank.objects.get(code="fcmb").bank_code, "000003")
        self.assertFalse(Bank.objects.get(code="n9-a").active)
        self.assertFalse(Bank.objects.get(code="n9-b").active)
        self.assertTrue(Bank.objects.get(code="opay").active)
        self.assertTrue(Bank.objects.get(code="n9-c").active)
        step.backwards(apps, None)
        self.assertEqual(Bank.objects.get(code="fcmb").bank_code, "214")
        self.assertTrue(Bank.objects.get(code="n9-a").active)
