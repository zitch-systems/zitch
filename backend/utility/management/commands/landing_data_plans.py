"""Print the data plans on sale, for the example chat on zitch.ng.

The website's chat offers the same plans as the bot (PLANS in landing/chat.js). To
bring it up to date, run this in the API's Render shell and paste what it prints there:

    python manage.py landing_data_plans
"""
from django.core.management.base import BaseCommand

from utility.data_bundles import arrange
from utility.models import NETWORKS, DataPlan
from whatsapp import receipt


def chat_line(network: str) -> str:
    """name|days|price for every plan, in the bot's order. A name too long for one line
    of a receipt also carries the place where the receipt breaks it."""
    font = receipt._font(receipt._BOLD, 22)
    room = receipt._px(820) - 2 * receipt._px(34 + 44) - receipt._px(190) - receipt._px(20)
    rows = []
    for plan in arrange(DataPlan.available(network=network)):
        lines = receipt._wrap(f"{plan.name} · {plan.validity}", font, room)
        row = [plan.name, plan.validity.split()[0], f"{plan.price.normalize():f}"]
        rows.append("|".join(row + [str(len(lines[0]))] * (len(lines) > 1)))
    return f"    {network}: '{';'.join(rows)}'"


class Command(BaseCommand):
    help = "Print the data plans on sale, for the example chat on the website (PLANS in landing/chat.js)."

    def handle(self, *args, **options):
        self.stdout.write(",\n".join(chat_line(network) for network, _ in NETWORKS))
