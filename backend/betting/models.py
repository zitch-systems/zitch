from django.db import models


class BettingPlatform(models.Model):
    """A betting platform a user can fund (Bet9ja, SportyBet, ...)."""

    code = models.CharField(max_length=20, unique=True)   # e.g. "bet9ja"
    name = models.CharField(max_length=40)
    color = models.CharField(max_length=9, blank=True, default="")
    # VTU provider service code for this platform, used when live.
    service_id = models.CharField(max_length=40, blank=True, default="")
    active = models.BooleanField(default=True)

    @property
    def routing_service_id(self) -> str:
        """The service id the bill router can route: always ``<code>-betting``
        unless an operator mapped a different ``…-betting`` id. Older seeds wrote
        the bare platform code (``bet9ja``), which the router cannot resolve, so
        every funding was debited, refused by the bank and refunded."""
        sid = (self.service_id or "").strip()
        return sid if sid.endswith("-betting") else f"{self.code}-betting"

    def __str__(self):
        return self.name
