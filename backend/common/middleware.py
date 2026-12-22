"""Production request-boundary middleware."""

from django.conf import settings
from django.http import JsonResponse


class RenderOriginGuardMiddleware:
    """Keep the public Render origin from bypassing the Cloudflare edge.

    Render must still reach the liveness/readiness endpoints on the service's
    ``*.onrender.com`` hostname. Every customer, webhook and operator route is
    expected on ``api.zitch.ng`` and is refused on the origin hostname.
    """

    HEALTH_PATHS = {"/healthz", "/readyz"}

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        host = (request.META.get("HTTP_HOST") or "").split(":", 1)[0].lower()
        if (
            getattr(settings, "BLOCK_RENDER_ORIGIN", False)
            and host.endswith(".onrender.com")
            and request.path not in self.HEALTH_PATHS
        ):
            response = JsonResponse({"detail": "not found"}, status=404)
            response["Cache-Control"] = "no-store"
            return response
        return self.get_response(request)


#: What a browser may do with a response whose view sets no policy: nothing. A new
#: page that needs scripts, styles or pictures has to ask for them by name.
DEFAULT_CSP = "default-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
#: Django admin loads its own files and uses inline style attributes, never inline script.
ADMIN_CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
             "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
NO_DEVICE_ACCESS = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"


class BrowserPolicyMiddleware:
    """Give every response a content policy and a permissions policy.

    The operator console keeps its login token in this origin's storage, so a page
    here that runs somebody else's script could act as that operator.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # Django's own error pages in local development are inline script and style.
        if not (settings.DEBUG and response.status_code >= 400):
            response.headers.setdefault(
                "Content-Security-Policy",
                ADMIN_CSP if request.path.startswith("/admin/") else DEFAULT_CSP)
        response.headers.setdefault("Permissions-Policy", NO_DEVICE_ACCESS)
        return response
