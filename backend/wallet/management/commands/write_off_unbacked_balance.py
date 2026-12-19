"""Write off a test or staff balance that no bank account holds.

``settlement_report`` pages "customer balances with no Wema account behind them"
for every wallet holding money without a Wema account. When that money is real
customer money it is owed, and ``prepare_settlement_funding`` puts it into the
customer's new account. When the wallet belongs to a test or staff user (the
four wallets detached from the retired provider on 30 Oct 2026 were confirmed as such on
17 Nov 2026), nobody is owed it: the balance is a ledger entry with no money
behind it, and the only correct action is to take it off the ledger, on the
record, with who approved it.

This command does exactly that and nothing more:

* Only a wallet with NO Wema account and a positive balance qualifies. A wallet
  with an account is reconciled against its bank statement instead.
* ``--amount`` must equal the balance at the moment it runs, so a balance that
  moved since it was reviewed is not written off unseen.
* A wallet with a Pending transaction is refused until that settles.
* One audited debit for the whole balance, keyed so it posts once; the audit row
  names the operator reference and where the balance came from.

The operator console offers the same write-off (Transactions, "Balances with no
bank account"), held for a second finance operator to approve; both run
``wallet.unbacked.write_off_unbacked_balance``.

Without ``--user-id`` it lists every qualifying wallet and the exact command for
each. Dry run by default; ``--apply`` posts. Output carries user ids and amounts
only.

    python manage.py write_off_unbacked_balance
    python manage.py write_off_unbacked_balance --user-id 27 --amount 459.00 \\
        --operator-reference "test account, approved by <name>" --apply
"""
import json

from django.core.management.base import BaseCommand, CommandError

from wallet.unbacked import (WriteOffRefused, origins_text, unbacked_wallets,
                             write_off_amount, write_off_note, write_off_unbacked_balance)


class Command(BaseCommand):
    help = ("Write off a test/staff balance held in a wallet with no Wema account. "
            "Lists candidates without --user-id; dry run by default.")

    def add_arguments(self, parser):
        parser.add_argument("--user-id", type=int)
        parser.add_argument("--amount", default="",
                            help="The wallet's current balance, exactly, e.g. 459.00")
        parser.add_argument("--operator-reference", default="",
                            help="Why and who approved, e.g. 'test account, approved by <name>'")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **opts):
        if not opts["user_id"]:
            rows = {r["user_id"]: r for r in unbacked_wallets()}
            if not rows:
                self.stdout.write("No wallet holds a balance without a Wema account.")
            for user_id, entry in rows.items():
                self.stdout.write(json.dumps({
                    "user_id": user_id, "balance": str(entry["balance"]),
                    "origins": origins_text(entry),
                    "command": (f"python manage.py write_off_unbacked_balance --user-id {user_id} "
                                f"--amount {entry['balance']:.2f} --operator-reference "
                                "'test account, approved by <name>' --apply")}))
            return

        try:
            note = write_off_note(opts["operator_reference"])
        except WriteOffRefused as exc:
            raise CommandError("A bounded --operator-reference (who approved, and why) is "
                               "required; nothing changed") from exc
        try:
            amount = write_off_amount(opts["amount"])
        except WriteOffRefused as exc:
            raise CommandError("--amount must be the wallet's balance, e.g. 459.00; "
                               "nothing changed") from exc
        # The same function the console's second-operator approval runs, so the
        # two paths cannot drift apart on what they refuse.
        try:
            result = write_off_unbacked_balance(opts["user_id"], amount, note,
                                                apply=opts["apply"])
        except WriteOffRefused as exc:
            raise CommandError(str(exc)) from exc
        result.pop("next_step", None)
        self.stdout.write(json.dumps(result))
