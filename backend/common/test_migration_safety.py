"""Every new NOT NULL column needs a database default.

predeploy.sh runs `migrate` while the previous release is still serving. That
release builds its INSERTs from the fields it knows, so a new NOT NULL column
with only a Python default (Django drops the temporary DB default once the
column is added) makes every insert from the old release fail until the switch.
`db_default=` keeps the default in the database, and old inserts land as before.

The migrations listed below predate this check and have already run everywhere.
Do not add to the list: give the new field db_default (or null=True) instead.
"""
import os

from django.apps import apps
from django.db import migrations
from django.db.migrations.loader import MigrationLoader
from django.db.models.fields import NOT_PROVIDED
from django.test import SimpleTestCase

GRANDFATHERED = frozenset({
    ("accounts", "0002_user_bvn_user_bvn_verified_user_face_verified_and_more"),
    ("accounts", "0003_otp_attempts"),
    ("accounts", "0004_user_pin_failed_attempts_user_pin_locked_until"),
    ("accounts", "0005_otp_purpose"),
    ("accounts", "0006_user_avatar"),
    ("accounts", "0009_hash_bvn_nin_at_rest"),
    ("accounts", "0010_user_address_user_address_verified_and_more"),
    ("accounts", "0011_accesstoken_scope"),
    ("accounts", "0012_hash_otp_codes_at_rest"),
    ("accounts", "0016_user_email_verified_user_onboarded_via_whatsapp_and_more"),
    ("accounts", "0017_user_phone_verified"),
    ("accounts", "0018_user_pin_reset_required"),
    ("accounts", "0020_encrypt_totp_bind_sessions"),
    ("accounts", "0021_user_pin_lockout_strikes"),
    ("accounts", "0027_user_privacy_consent_at_user_privacy_consent_version"),
    ("accounts", "0030_identityproof_verified_name"),
    ("accounts", "0031_user_address_verification_pending"),
    ("accounts", "0037_login_challenge_face_purpose"),
    ("accounts", "0038_user_tier_cap_and_tier2_review"),
    ("accounts", "0044_refreshtoken_replaced_by"),
    ("cards", "0002_virtualcard_balance_virtualcard_card_token"),
    ("transfers", "0002_bank_logo"),
    ("transfers", "0003_beneficiary_nickname_beneficiary_saved"),
    ("transfers", "0004_beneficiary_transfer_count"),
    ("transfers", "0005_beneficiary_save_offer_sent"),
    ("utility", "0002_cableplan_wema_code_dataplan_wema_code"),
    ("utility", "0004_wemabiller_meter_type_alter_wemabiller_service_id_and_more"),
    ("utility", "0006_bill_charges"),
    ("wallet", "0004_transaction_idempotency_key_and_more"),
    ("wallet", "0005_transaction_currency_fxquote_currencywallet"),
    ("wallet", "0007_wallet_reserved_account"),
    ("wallet", "0009_fundingintent_meta"),
    ("wallet", "0014_wallet_bank_tier"),
    ("wallet", "0018_wallet_pnd_lifted"),
    ("wallet", "0019_wallet_identity_upgrade_required"),
    ("wallet", "0020_face_account_outcome"),
    ("wallet", "0027_wemafacesession_is_account_recovery"),
    ("whatsapp", "0008_alter_whatsapplink_link_code"),
    ("whatsapp", "0009_whatsapp_durable_queue"),
    ("whatsapp", "0013_conversationstate_last_txn_at_and_more"),
    ("whatsapp", "0017_wa_message_sent_by_agent"),
})


class NewNotNullColumnsHaveDbDefaultTests(SimpleTestCase):
    def test_add_field_not_null_has_db_default(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        ours = {cfg.label: cfg.path for cfg in apps.get_app_configs()}
        offenders = []
        for (app, name), migration in loader.disk_migrations.items():
            path = ours.get(app)
            if not path or not os.path.exists(os.path.join(path, "migrations", f"{name}.py")):
                continue  # third-party / Django's own migrations
            if (app, name) in GRANDFATHERED:
                continue
            for op in migration.operations:
                if not isinstance(op, migrations.AddField):
                    continue
                field = op.field
                if field.null or field.many_to_many or field.db_default is not NOT_PROVIDED:
                    continue
                offenders.append(f"{app}.{name}: {op.model_name}.{op.name}")
        self.assertEqual(offenders, [], "Add db_default= (or null=True) to these new fields")
