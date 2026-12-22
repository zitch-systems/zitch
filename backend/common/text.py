"""Text the database can hold."""


def storable(value):
    """`value` (a parsed JSON body) without the characters PostgreSQL refuses.

    Those are the NUL character and half an emoji. A customer's request holding one
    is refused (common.http.parse_json_object). A provider's callback is cleaned
    instead: the bank does not resend, so refusing it would lose what it reported.
    """
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")
    if isinstance(value, dict):
        return {storable(key): storable(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [storable(inner) for inner in value]
    return value
