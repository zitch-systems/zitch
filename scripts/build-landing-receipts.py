"""Build the blank receipts the landing page's chat fills in.

The page shows the receipt Zitch really sends on WhatsApp. That receipt is drawn
by the backend (backend/whatsapp/receipt.py), so its artwork is taken from there
rather than redrawn: each receipt is rendered with the values left out, and the
place, size and colour of every value is written beside it. landing/chat.js
draws the values for the payment being shown.

Run it again after the backend's receipt design changes, from backend/, with the
backend's own environment:

    DJANGO_ALLOW_SQLITE=true DJANGO_DEBUG=true DJANGO_SECRET_KEY=local python ../scripts/build-landing-receipts.py ../landing/assets/landing-v6

A changed drawing needs a new assets folder: files under /assets/ are cached for
a year (see landing/README.md).
"""
import io
import json
import os
import sys

sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "zitch_api.settings")
# Without the bot's number the backend leaves the code to scan off the receipt.
os.environ.setdefault("WHATSAPP_BUSINESS_NUMBER", "2349062831750")

import django  # noqa: E402

django.setup()

from PIL import Image  # noqa: E402

from whatsapp import receipt  # noqa: E402

WIDTH = 1107  # half the size the backend sends: three times a phone's chat width

PARTIES = [("From", "WILLIAM ADEYEMI"), ("Sender", "Wema Bank · 0123****89")]
RECEIPTS = {
    "transfer": ("Transfer receipt", [
        ("Amount", "₦5,000.00"), ("To", "ADA OBI"), ("Bank", "GTBank"), ("Account", "0123456789"),
        *PARTIES, ("Bank fee", "₦10.75"), ("Total debited", "₦5,010.75")]),
    "airtime": ("Airtime receipt", [
        ("Amount", "₦2,000.00"), *PARTIES, ("Network", "MTN"), ("Phone", "08030000000")]),
    "data": ("Data receipt", [
        ("Amount", "₦2,000.00"), *PARTIES, ("Network", "MTN"), ("Plan", "3GB · 30 days"),
        ("Phone", "08030000000")]),
    # A plan's name can be long enough to need a second line.
    "data2": ("Data receipt", [
        ("Amount", "₦1,500.00"), *PARTIES, ("Network", "MTN"),
        ("Plan", "2GB + 2mins + 2GB Night Streaming + 200MB YTMusic · 30 days"), ("Phone", "08030000000")]),
    "cable": ("Cable receipt", [
        ("Amount", "₦6,000.00"), *PARTIES, ("Provider", "DStv"), ("Package", "DStv Starter"),
        ("Smartcard", "7012345678"), ("Bank fee", "₦100.00"), ("Total", "₦6,100.00")]),
    "electricity": ("Electricity receipt", [
        ("Amount", "₦5,000.00"), *PARTIES, ("Token", "4821 0937 5520 1846 7713"),
        ("Disco", "Ikeja"), ("Meter", "04123456789 (prepaid)"), ("Customer", "ADEYEMI WILLIAM"),
        ("Address", "12 Marina Road, Lagos"), ("Bank fee", "₦100.00"), ("Total", "₦5,100.00")]),
    "postpaid": ("Electricity receipt", [
        ("Amount", "₦5,000.00"), *PARTIES,
        ("Disco", "Ikeja"), ("Meter", "04123456789 (postpaid)"), ("Customer", "ADEYEMI WILLIAM"),
        ("Address", "12 Marina Road, Lagos"), ("Bank fee", "₦100.00"), ("Total", "₦5,100.00")]),
}

#: Words that are the same on every receipt stay in the artwork.
FIXED = {"Successful", "zitch.ng"}


def build(out: str) -> dict:
    layout = {}
    real_draw = receipt._draw_text
    for key, (title, rows) in RECEIPTS.items():
        values = []

        def record(d, x, baseline, text, font, fill, _values=values):
            if text in FIXED:
                return real_draw(d, x, baseline, text, font, fill)
            _values.append({"x": x, "y": baseline, "w": receipt._text_width(text, font),
                            "size": font.size, "text": text, "font": font.getname()[1],
                            "fill": "#%02x%02x%02x" % tuple(fill[:3])})
            return x + receipt._text_width(text, font)

        receipt._draw_text = record
        try:
            data = receipt._draw_receipt(title, rows, "ZTCH873FDF7ED421")
        finally:
            receipt._draw_text = real_draw
        sheet = Image.open(io.BytesIO(data)).convert("RGB")
        scale = WIDTH / sheet.width
        height = round(sheet.height * scale)
        sheet.resize((WIDTH, height), Image.LANCZOS).save(
            os.path.join(out, f"receipt-{key}.webp"), quality=88, method=6)
        middle = sheet.width / 2
        for v in values:
            centred = abs(v["x"] + v["w"] / 2 - middle) < 4
            anchor = "center" if centred else ("right" if v["x"] > middle * 0.6 else "left")
            v["x"] = {"center": middle, "right": v["x"] + v["w"], "left": v["x"]}[anchor]
            v["align"] = anchor
            del v["w"]
            for k in ("x", "y", "size"):
                v[k] = round(v[k] * scale, 1)
        layout[key] = {"width": WIDTH, "height": height, "values": values}
    return layout


if __name__ == "__main__":
    print(json.dumps(build(sys.argv[1]), ensure_ascii=False, indent=1))
