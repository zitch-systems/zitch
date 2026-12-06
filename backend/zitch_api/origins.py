"""Browser origin allow-lists for CORS and CSRF.

Pure functions so the production rules can be tested without reloading
settings. The mobile app is native and sends no Origin header, so CORS does not
apply to it; the operator portal and console are served by the API host itself
(same origin). Only first-party web pages, the bank's hosted face verifier and
explicitly configured extra origins may call the API from a browser.
"""
from urllib.parse import urlsplit

# First-party web origins that may call the API from a browser in production.
# The marketing site (Cloudflare Pages) answers on both names.
FIRST_PARTY_WEB_ORIGINS = ("https://zitch.ng", "https://www.zitch.ng")


def normalize_origin(value: str, *, allow_http: bool) -> str | None:
    """Return ``scheme://host[:port]`` for an exact origin, else None.

    Rejected: wildcards, paths, queries, fragments, credentials, non-HTTP(S)
    schemes, and plain HTTP unless ``allow_http`` (local development only).
    """
    raw = (value or "").strip()
    if not raw or "*" in raw:
        return None
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme != "https" and not (allow_http and scheme == "http"):
        return None
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        return None
    host = parsed.hostname.lower()
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    return f"{scheme}://{host}" + (f":{port}" if port is not None else "")


def parse_origins(raw: str, *, allow_http: bool) -> tuple[list[str], list[str]]:
    """Split a comma-separated env value into (accepted, rejected) origins."""
    accepted: list[str] = []
    rejected: list[str] = []
    for item in (raw or "").split(","):
        if not item.strip():
            continue
        origin = normalize_origin(item, allow_http=allow_http)
        if origin:
            accepted.append(origin)
        else:
            rejected.append(item.strip())
    return accepted, rejected


def cors_allowed_origins(extra: str, *, debug: bool, face_origins=()) -> tuple[list[str], list[str]]:
    """Origins for django-cors-headers' CORS_ALLOWED_ORIGINS.

    Production: the first-party web origins, the face verifier origin(s) and
    exact HTTPS extras from the environment. HTTP extras (localhost dev
    servers) are accepted only with debug on, where CORS_ALLOW_ALL_ORIGINS is
    also on.
    """
    accepted, rejected = parse_origins(extra, allow_http=debug)
    return sorted({*FIRST_PARTY_WEB_ORIGINS, *accepted, *face_origins}), rejected


def csrf_trusted_origins(extra: str, *, debug: bool, render_host: str | None,
                         block_render_origin: bool) -> tuple[list[str], list[str]]:
    """Origins for Django's CSRF_TRUSTED_ORIGINS.

    Exact origins only: Django would otherwise honour ``https://*.example``
    wildcards here. The API's own Render hostname is trusted only while the
    origin guard lets traffic reach it; with the guard on, every non-probe
    request to it is refused before CSRF runs.
    """
    accepted, rejected = parse_origins(extra, allow_http=debug)
    if render_host and not block_render_origin:
        origin = normalize_origin(f"https://{render_host}", allow_http=False)
        if origin:
            accepted.append(origin)
    return sorted(set(accepted)), rejected
