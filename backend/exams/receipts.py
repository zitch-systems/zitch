"""Only purchased exam codes belong on a customer receipt."""


def purchased_pins(result):
    if not isinstance(result, dict):
        return []
    values = result.get("pins") or result.get("Pin") or []
    if not isinstance(values, (list, tuple)):
        values = [values]
    return [str(value).strip() for value in values[:10]
            if type(value) in (str, int) and 0 < len(str(value).strip()) <= 256]
