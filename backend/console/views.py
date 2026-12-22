"""The /console/ addresses that people still have bookmarked.

/console/ and /console/app/ showed an old copy of the public site and of the app
demo; both open the real ones on zitch.ng (see ``portal.pages``). The files under
``pages/`` are no longer served. ``static/console/portal`` still is needed: it is
the source of the portal's demo bundle (scripts/build-admin-portal.cjs).
"""
from django.shortcuts import redirect


def portal(_request):
    # This compatibility route must open the canonical LIVE portal. Demo data
    # is available only through the explicit /portal/?mode=demo URL; silently
    # sending an operator here to fixture data makes the console appear broken
    # and can make test balances look like production.
    return redirect("/portal/")
