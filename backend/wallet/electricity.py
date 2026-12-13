"""Meter receipt rules shared by app, WhatsApp and reconciliation."""


def is_postpaid(meter_type):
    # Older prepaid rows did not record the meter type.
    return str(meter_type or "").strip().casefold() == "postpaid"


def prepaid_token(meta):
    if not isinstance(meta, dict) or is_postpaid(meta.get("meter_type")):
        return ""
    token = meta.get("token")
    if not isinstance(token, (str, int)) or isinstance(token, bool):
        return ""
    return " ".join(str(token).split())[:256]
