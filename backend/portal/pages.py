"""The public web surfaces: marketing landing, interactive prototype, and the
operator portal SPA. All three are the design-handoff references served from
templates/static (no build step) — the portal swaps the handoff's mock data
layer for the live /api/ops/ endpoints."""
from django.shortcuts import render
from django.views.decorators.http import require_safe


# GET and HEAD: uptime monitors (and curl -I) check a page with HEAD, and a 405
# there reads as "down" though the page is fine.
@require_safe
def landing(request):
    return render(request, "portal/landing.html")


@require_safe
def prototype(request):
    return render(request, "portal/prototype.html")


# The operator portal ships two data layers: the live one over /api/ops/, and the
# design-handoff mock that renders entirely from a fixture file. They used to be
# two separate URLs — /portal/ and /console/portal/ — with identical chrome and an
# identical twelve-item nav, and nothing on screen said which you were looking at.
# A fixture balance read exactly like a real one. One URL with an explicit mode
# makes that mistake impossible and keeps the demo bookmarkable.
DEMO_MODE = "demo"


# The console holds an operator's bearer token in localStorage, so a script
# injected into this page could act as that operator. Since the JSX is compiled
# ahead of time (scripts/build-admin-portal.cjs) and React is vendored, every
# script is a same-origin file: no CDN, no in-browser Babel, no eval. The policy
# can therefore refuse inline and third-party script outright. Inline style
# attributes are still allowed because the React views use them throughout.
ADMIN_PORTAL_CSP = "; ".join((
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com",
    "img-src 'self' data: blob:",
    "connect-src 'self'",
    "frame-ancestors 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "object-src 'none'",
))


@require_safe
def admin_portal(request):
    response = render(request, "portal/admin.html",
                      {"demo": request.GET.get("mode") == DEMO_MODE})
    response["Content-Security-Policy"] = ADMIN_PORTAL_CSP
    response["Referrer-Policy"] = "same-origin"
    return response
