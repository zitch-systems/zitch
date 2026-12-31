"""Short-lived staff display of successful Wema reads, scoped to the account."""
from django.core.cache import cache
from django.utils import timezone
from django.utils.crypto import salted_hmac


def _key(account):
    return "wema:tier:v1:" + salted_hmac("wallet.tier_snapshot", account, algorithm="sha256").hexdigest()


def remember_tier(account, label):
    from wallet.address_verification import bank_tier_number

    tier = bank_tier_number(label)
    if account and tier in (1, 2, 3):
        cache.set(_key(account), (tier, int(timezone.now().timestamp() * 1000)), 3600)


def show_tiers(kyc, wallets):
    keys = {w.user_id: _key(w.account_number) for w in wallets if w.account_number}
    try:
        readings = cache.get_many(list(keys.values())) if keys else {}
    except Exception:
        readings = {}
    for uid, key in keys.items():
        row = kyc[uid]
        tier, at = readings.get(key, (0, None))
        label = f"Tier {tier}" if tier else "No bank reading in the past hour"
        row["steps"].append({"step": "Wema account", "state": "filled" if tier else "none",
                             "label": label, "at": at})
        if tier >= 2 and any(s["step"] == "Face check" and s["state"] != "verified"
                             for s in row["steps"]):
            row["note"] = f"Wema Tier {tier} · Review local face verification before requesting a retry"
