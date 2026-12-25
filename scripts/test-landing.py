#!/usr/bin/env python3
"""Browser checks for zitch.ng: every page, animation and interaction, with the site's real headers.

    python3 scripts/test-landing.py              everything, several groups at a time
    python3 scripts/test-landing.py chat fees    only these groups

Needs Python Playwright and Chrome. CHROMIUM_PATH names another browser, LANDING_URL tests a
site that is already running (a preview, or https://zitch.ng), and SHOTS is a folder for pictures.
Check out the version that site runs: its prices and pictures are compared with this folder's.
"""
import base64
import datetime
import hashlib
import html
import http.server
import json
import mimetypes
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import traceback
import types
from decimal import ROUND_HALF_UP, Decimal
from html.parser import HTMLParser
from urllib.parse import urlsplit

REPO = pathlib.Path(__file__).resolve().parent.parent
SITE = REPO / "landing"
PAGES = ("/", "/terms", "/privacy", "/partnership", "/pay", "/not-a-page")
GROUPS = {}


def group(fn):
    GROUPS[fn.__name__] = fn
    return fn


# ---- the site, served the way Cloudflare Pages serves it ----------------------------------------

def _rules(name):
    """[(pattern, [lines])] from _headers, or [(pattern, [target, code])] from _redirects."""
    found = []
    for line in (SITE / name).read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if name == "_redirects":
            source, *rest = line.split()
            found.append((source, rest))
        elif line[0].isspace():
            found[-1][1].append(line.strip())
        else:
            found.append((line.strip(), []))
    return [(re.compile(re.escape(p).replace(r"\*", "(.*)") + r"\Z"), rest) for p, rest in found]


#: Cloudflare Pages sends these by itself, unless _headers replaces or removes them.
USUAL = {"access-control-allow-origin": "*", "referrer-policy": "strict-origin-when-cross-origin",
         "x-content-type-options": "nosniff"}


def headers_for(path):
    usual, sent = dict(USUAL), {}
    for pattern, lines in _rules("_headers"):
        if not pattern.match(path):
            continue
        new = {}
        for line in lines:
            if line.startswith("! "):
                usual.pop(line[2:].lower(), None)
                sent.pop(line[2:].lower(), None)
            else:
                name, value = line.split(":", 1)
                new[name.lower()] = value.strip()
        for name, value in new.items():
            sent[name] = f"{sent[name]}, {value}" if name in sent else value
    return {**usual, **sent}


#: Every file of the site by its address. A request is looked up here; it never becomes a path.
FILES = {"/" + file.relative_to(SITE).as_posix(): file for file in SITE.rglob("*") if file.is_file()}


class Pages(http.server.BaseHTTPRequestHandler):
    """The parts of Cloudflare Pages this site uses: _headers, _redirects, /x for x.html and 404.html."""
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        url = urlsplit(self.path)
        path, query = url.path, f"?{url.query}" if url.query else ""
        if path.endswith(self.headers.get("X-Late") or "\n"):  # a slow line: see steady()
            time.sleep(0.4)
        for pattern, (target, code) in _rules("_redirects"):
            hit = pattern.match(path)
            if hit:
                return self.answer(int(code), location=target.replace(":splat", hit.group(1) if hit.groups() else ""))
        if path.endswith(".html") and path in FILES:
            return self.answer(308, location=(path[:-5] if path != "/index.html" else "/") + query)
        file = FILES.get("/index.html" if path == "/" else path) or FILES.get(path + ".html")
        if not file:
            return self.answer(404, FILES["/404.html"].read_bytes(), "text/html; charset=utf-8")
        kind = {".avif": "image/avif", ".webp": "image/webp", ".woff2": "font/woff2",
                ".js": "text/javascript"}.get(file.suffix) or mimetypes.guess_type(file.name)[0] or "text/plain"
        return self.answer(200, file.read_bytes(), kind + ("; charset=utf-8" if kind.startswith("text/") else ""))

    def answer(self, code, body=b"", kind="text/plain", location=None):
        self.send_response(code)
        for name, value in headers_for(urlsplit(self.path).path).items():
            self.send_header(name, value)
        if location:
            self.send_header("Location", location.replace("\r", "").replace("\n", ""))
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    def handle_error(self, *args):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # closing a page drops its connections
            super().handle_error(*args)


# ---- helpers -------------------------------------------------------------------------------------

def visit(browser, path, width=1440, height=900, wait="load", **options):
    """Open a page and note everything that goes wrong on it in page.problems."""
    context = browser.new_context(viewport={"width": width, "height": height}, **options)
    context.set_default_timeout(15000)
    context.add_init_script("""
      window.ran = new Set();
      for (const e of ['animationstart', 'transitionrun'])
        addEventListener(e, x => ran.add(x.animationName || x.propertyName), true);
      addEventListener('securitypolicyviolation', x => console.error('policy: ' + x.violatedDirective + ' ' + x.blockedURI
        + (x.blockedURI === 'inline' ? ' ' + (x.target.textContent || '').slice(0, 900) : '')));
      window.jumps = [];
      new PerformanceObserver(l => jumps.push(...l.getEntries().filter(e => !e.hadRecentInput).map(e => [e.value, Math.round(e.startTime),
        ...e.sources.map(s => s.node && (s.node.id || s.node.className || s.node.nodeName))]))).observe({ type: 'layout-shift', buffered: true });
    """)
    page = context.new_page()
    page.problems, page.strangers = [], []
    page.on("console", lambda m: page.problems.append(f"{m.text} {m.location.get('url', '')}") if m.type == "error" else None)
    page.on("pageerror", lambda e: page.problems.append(str(e)))
    page.on("requestfailed", lambda r: page.problems.append(f"failed: {r.url} {r.failure}"))
    page.on("request", lambda r: page.strangers.append(r.url)
            if not r.url.startswith((BASE, "data:", "blob:")) else None)
    page.answer = page.goto(BASE + path, wait_until=wait)
    page.evaluate("document.fonts.ready.then(() => 0)")
    return page


# On the real site Cloudflare adds a visitor counter, and a bot check that our policy refuses.
CLOUDFLARE = ("https://static.cloudflareinsights.com/beacon", "/cdn-cgi/")


def close(page, expected=()):
    # Chrome's own line about a refused inline script doesn't say which one. Our "policy:" line does.
    expected = (*expected, *CLOUDFLARE, "Executing inline script violates")
    problems = [p for p in page.problems if not any(e in p for e in expected)]
    assert not problems, problems
    strangers = [u for u in page.strangers if not any(c in u for c in CLOUDFLARE)]
    assert not strangers, f"asked another site for {strangers}"
    page.context.close()


def shot(page, name, **options):
    if os.environ.get("SHOTS"):
        pathlib.Path(os.environ["SHOTS"]).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=os.path.join(os.environ["SHOTS"], name + ".png"), **options)


def until(what, check, seconds=12):
    """Wait for a condition the page reaches on its own."""
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return
        time.sleep(0.04)
    raise AssertionError(f"timed out: {what}")


def fee_rules():
    """The backend's own numbers: [(up to, charge)], VAT rate, stamp duty and where it starts."""
    fees = (REPO / "backend/wallet/transfer_fees.py").read_text(encoding="utf-8")
    bands = re.findall(r'\((?:Decimal\("(\d+)"\)|None), Decimal\("(\d+)"\)\)', fees)
    assert len(bands) == 3, bands
    pick = lambda name: Decimal(re.search(name + r'", "([\d.]+)"', fees).group(1))  # noqa: E731
    return bands, pick("TRANSFER_FEE_VAT_RATE"), pick("TRANSFER_STAMP_DUTY"), pick("TRANSFER_STAMP_DUTY_THRESHOLD")


def fees_for(amount):
    bands, vat, duty, threshold = fee_rules()
    charge = next(Decimal(c) for up_to, c in bands if not up_to or amount <= int(up_to))
    return ((charge * (1 + vat)).quantize(Decimal("0.01"), ROUND_HALF_UP),
            duty if amount >= threshold else Decimal(0))


def naira(value):
    return f"₦{Decimal(value):,.2f}"


# ---- the checks ----------------------------------------------------------------------------------

class Tags(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.all, self.ids = [], []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.all.append((tag, attrs))
        if "id" in attrs:
            self.ids.append(attrs["id"])


def words(source):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", source))).strip()


@group
def files(_):
    """Without a browser: stamps, links, headings, structured data, and the fees against the backend."""
    stamps = subprocess.run([sys.executable, str(REPO / "scripts/stamp-landing.py"), "--check"],
                            capture_output=True, text=True)
    assert stamps.returncode == 0, stamps.stdout

    sources = {p.name: p.read_text(encoding="utf-8") for p in SITE.glob("*.html")}
    tags = {name: Tags(source) for name, source in sources.items()}
    allowed = ("https://wa.me/2349062831750", "https://wa.me/2348166938327", "https://instagram.com/zitchng",
               "https://www.ndpc.gov.ng", "mailto:support@zitch.ng", "https://zitch.ng/")
    for name, found in tags.items():
        if name == "prototype.html":
            continue
        kinds = [t for t, _ in found.all]
        assert kinds.count("h1") == 1 and kinds.count("title") == 1, name
        assert len(found.ids) == len(set(found.ids)), f"{name} repeats an id"
        for tag, attrs in found.all:
            assert "style" not in attrs and not [a for a in attrs if a.startswith("on")], (name, tag, attrs)
            assert tag != "style", name
            assert tag != "script" or "src" in attrs or attrs.get("type") == "application/ld+json", (name, attrs)
            if tag == "img":
                assert {"alt", "width", "height"} <= set(attrs), (name, attrs)
            if tag == "a" and attrs.get("target") == "_blank":
                assert "noopener" in attrs.get("rel", ""), (name, attrs)
            links = [attrs.get(a) for a in ("href", "src", "action") if attrs.get(a)]
            links += [s.split()[0] for s in attrs.get("srcset", "").split(",") if s.strip()]
            for link in links:
                if link.startswith(("http", "mailto:")):
                    assert link.startswith(allowed), (name, link)
                    continue
                path, _, target = link.partition("#")
                path = path.split("?")[0].lstrip("/")
                file = path or ("index.html" if link.startswith("/") else name)
                file = file if (SITE / file).is_file() else file + ".html"
                assert (SITE / file).is_file(), f"{name} links to {link}"
                assert not target or target in tags[file].ids, f"{name} links to {link}, which has no such part"

    home = sources["index.html"]
    data = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', home, re.S).group(1))
    told = {q["name"]: q["acceptedAnswer"]["text"] for part in data["@graph"] if part["@type"] == "FAQPage"
            for q in part["mainEntity"]}
    shown = {words(q): words(a) for q, a in re.findall(
        r'<details class="qa"[^>]*><summary>(.*?)</summary><div class="qa-a">(.*?)</div></details>',
        home.replace("</p><p>", "</p> <p>"), re.S)}
    assert told == shown, {k for k in told.keys() | shown.keys() if told.get(k) != shown.get(k)}

    for place in re.findall(r"<loc>https://zitch\.ng/(.*?)</loc>", (SITE / "sitemap.xml").read_text()):
        assert (SITE / (place + ".html" if place else "index.html")).is_file(), place
    ends = re.search(r"^Expires: (\S+)", (SITE / ".well-known/security.txt").read_text(), re.M).group(1)
    left = datetime.datetime.fromisoformat(ends.replace("Z", "+00:00")) - datetime.datetime.now(datetime.timezone.utc)
    if left.days < 60:
        print(f"  note: landing/.well-known/security.txt runs out in {left.days} days. Give it a new date.")

    inline = re.search(r"(?is)<script>(.*?)</script>", sources["prototype.html"]).group(1)
    mark = base64.b64encode(hashlib.sha256(inline.encode()).digest()).decode()
    assert mark in headers_for("/prototype")["content-security-policy"], f"_headers needs 'sha256-{mark}'"

    bands, _, duty, threshold = fee_rules()
    rows = [words(r) for r in re.findall(r"<td>(₦[\d.,]+)</td></tr>", home)]
    assert rows == [naira(fees_for(int(up_to or 10**9))[0]) for up_to, _ in bands], rows
    for text in (home, (SITE / "llms.txt").read_text(encoding="utf-8")):
        assert f"₦{threshold:,.0f} or more" in text and f"₦{duty:,.0f} stamp duty" in text

    # The TV packages in the chat are the ones on sale, at the same prices.
    seeds = (REPO / "backend/utility/management/commands/seed_plans.py").read_text(encoding="utf-8")
    on_sale = set(re.findall(r'\("([^"]+)", "[^"]*", "[^"]*", (\d+)\)', seeds[seeds.index("\nCABLE = "):seeds.index("\nRETIRED_CABLE")]))
    packs = " ".join(re.findall(r"packs: (.*)", (SITE / "chat.js").read_text(encoding="utf-8")))
    in_chat = set(re.findall(r"\['([^']+)', (\d+)\]", packs))
    assert len(in_chat) > 12 and in_chat <= on_sale, f"not on sale at this price: {in_chat - on_sale}"


def icons_fit(page, where):
    """An icon with no size of its own is drawn 150px tall, over whatever is below it."""
    big = page.evaluate("""[...document.querySelectorAll('svg')].filter(s => {
        const r = s.getBoundingClientRect(), b = s.parentElement.getBoundingClientRect();
        return r.width && getComputedStyle(s).position !== 'absolute' && (r.width > b.width + 1.5 || r.height > b.height + 1.5); })
      .map(s => s.parentElement.outerHTML.slice(0, 90))""")
    assert not big, (where, "an icon is larger than its button", big)


@group
def phones(browser):
    """Every page on phones and tablets: nothing broken, nothing blocked, nothing sticking out."""
    every_page(browser, (320, 640), (390, 844), (768, 1024))


@group
def desktops(browser):
    """The same on computers, and the old demo still opens."""
    every_page(browser, (1024, 768), (1366, 700), (1440, 900), (1920, 1080))
    page = visit(browser, "/prototype")
    until("the old demo opens", lambda: page.locator("#root *").count() > 20)
    close(page)


@group
def steady(browser):
    """Nothing jumps while a page opens, even when its scripts or its fonts arrive late."""
    # What moved, as a share of the screen. Up to 0.1 is what Google calls good.
    for late, most in ((".js", 0.01), (".woff2", 0.05)):
        for width, height in ((390, 844), (1366, 768), (1440, 900)):
            opened = [visit(browser, path, width, height, wait="commit", extra_http_headers={"X-Late": late}) for path in PAGES]
            for path, page in zip(PAGES, opened):
                page.wait_for_load_state()
                page.evaluate("document.fonts.ready.then(() => new Promise(r => setTimeout(r, 300)))")
                jumps = page.evaluate("jumps")
                assert sum(j[0] for j in jumps) < most, (path, width, f"{late} files late", jumps)
                close(page, expected=("status of 404",) if path == "/not-a-page" else ())


def every_page(browser, *sizes):
    for width, height in sizes:
        for path in PAGES:
            page = visit(browser, path, width, height, reduced_motion="reduce")
            page.evaluate("""async () => {
              document.querySelectorAll('[role=tabpanel][hidden]').forEach(p => p.hidden = false);
              for (let y = 0; y < document.body.scrollHeight; y += innerHeight) { scrollTo(0, y); await new Promise(r => setTimeout(r, 30)); }
              await Promise.all([...document.images].map(i => { i.loading = 'eager'; return i.decode().catch(() => 0); }));
            }""")
            where = f"{path} at {width}px"
            sent, due = page.answer.all_headers(), headers_for(path)
            assert due.items() <= sent.items(), (where, "should send", due.items() - sent.items())
            assert not (USUAL.keys() - due.keys()) & sent.keys(), (where, "should not send", sent)
            broken = page.evaluate("[...document.images].filter(i => !i.naturalWidth).map(i => i.src)")
            assert not broken, (where, broken)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"{where} scrolls sideways"
            small = page.evaluate("""[...document.querySelectorAll('button, input, summary, .btn, nav a')]
              .filter(e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
                return r.width && s.visibility !== 'hidden' && s.opacity !== '0' && !e.closest('.phone') && Math.min(r.width, r.height) < 24; })
              .map(e => e.outerHTML.slice(0, 90))""")
            assert not small, (where, small)
            spilled = page.evaluate("""[...document.querySelectorAll('body *')].filter(e => {
                const s = getComputedStyle(e), r = e.getBoundingClientRect();
                if (!r.width || !/static|relative/.test(s.position) || s.display === 'inline' || parseFloat(s.marginLeft) < 0 || parseFloat(s.marginRight) < 0
                  || e.closest('.strip, .stories, .phone, svg, #root')) return false;
                let box = e.parentElement;
                while (getComputedStyle(box).display === 'inline') box = box.parentElement;
                const b = box.getBoundingClientRect();
                return r.right > b.right + 1.5 || r.left < b.left - 1.5; })
              .map(e => e.outerHTML.slice(0, 90))""")
            assert not spilled, (where, "sticks out of its box", spilled)
            icons_fit(page, where)
            page.evaluate("scrollTo(0, 0)")
            shot(page, f"page{path.replace('/', '-').rstrip('-') or '-home'}-{width}", full_page=True)
            menu = page.locator(".menu-btn")
            if menu.is_visible():
                menu.click()
                assert page.locator("#menu").is_visible() and menu.get_attribute("aria-expanded") == "true", where
                shot(page, f"menu{path.replace('/', '-').rstrip('-') or '-home'}-{width}")
                page.keyboard.press("Escape")
                assert page.locator("#menu").is_hidden(), where
                assert page.evaluate("document.activeElement.className") == "menu-btn", where
                menu.click()
                page.locator("#menu a").first.click()
                until(f"{where}: the menu closes", lambda: page.locator("#menu").is_hidden())
            close(page, expected=("status of 404",) if path == "/not-a-page" else ())


class Chat:
    """The WhatsApp phone on the home page."""

    def __init__(self, page):
        self.page = page
        self.thread = page.locator(".wa-thread")
        self.sheet = page.locator(".sheet:not(.bye)")

    def last(self):
        return self.page.evaluate("""() => { const m = [...document.querySelectorAll('.wa-thread .msg, .wa-thread .tip')].pop();
          return !m || m.matches('.dots, .out') ? '' : m.innerText; }""")

    def hears(self, *wanted):
        try:
            until(f"a reply with {wanted}", lambda: all(w in self.last() for w in wanted))
        except AssertionError as e:
            raise AssertionError(f"{e}\nLast message: {self.last()!r}") from None

    def say(self, text, *wanted):
        self.page.fill(".wa-bar input", text)
        self.page.press(".wa-bar input", "Enter")
        self.hears(*wanted)

    def button(self, label):
        self.thread.locator(".bub-btn", has_text=label).last.click()

    def form(self, *wanted):
        """Wait for a form screen that shows these words."""
        text = lambda: " ".join(self.sheet.inner_text().split()) if self.sheet.count() else ""  # noqa: E731
        try:
            until(f"a form with {wanted}", lambda: all(w in text() for w in wanted))
        except AssertionError as e:
            raise AssertionError(f"{e}\nForm: {text()!r}") from None

    def go(self, *wanted):
        until("the form's button is ready", lambda: self.sheet.locator(".cta:not([aria-disabled=true])").count() == 1)
        self.sheet.locator(".cta").click()
        if wanted:
            self.form(*wanted)
        else:
            until("the form closes", lambda: self.page.locator(".sheet").count() == 0)

    def pick(self, title):
        self.sheet.locator(".opt", has_text=title).first.locator("input").check()

    def balance(self, amount):
        self.hears(f"Your Zitch balance is now {naira(amount)}.")
        until("the receipt is drawn", lambda: self.thread.locator("canvas").last.get_attribute("data-ready") == "1")

    def inked(self, height, *rows):
        """The last receipt has this height, and a value drawn on each of these rows."""
        drawn = self.page.evaluate("""rows => { const c = [...document.querySelectorAll('.wa-thread canvas')].pop(), g = c.getContext('2d');
          const dark = y => { const d = g.getImageData(700, y - 26, 302, 42).data; let n = 0;
            for (let i = 0; i < d.length; i += 4) if (d[i] + d[i + 1] + d[i + 2] < 330) n++; return n; };
          return [c.height, ...rows.map(dark)]; }""", rows)
        assert drawn[0] == height and min(drawn[1:]) > 150, f"receipt height and ink on rows {rows}: {drawn}"


@group
def chat(browser):
    """Everything a visitor can type, tap or fill in, with the bot's own answers."""
    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    c, money = Chat(page), Decimal("337797.87")
    c.balance(money)

    rows = {
        "send 5k to Ada": ("Confirm payment", "Send ₦5,000.00 to", "ADA OBI", "Bank fee ₦10.75", f"Available balance {naira(money)}"),
        "2k airtime": ("₦2,000.00 MTN airtime", "09062831750 (you)"),
        "data for 08030000000": ("MTN · 08030000000", "Which plan? For more, type a size, for example 3GB.", "Choose a plan"),
        "bill": ("Pay a bill", "electricity", "cable"),
        "balance": (f"💰 Your Zitch balance is {naira(money)}.",),
        "history": ("Your last 7 transactions", "Zitch-Statement-", "Transfer to ADA OBI", f"Balance: {naira(money)}"),
        "add money": ("Add money to your wallet", "8137025496", "Wema Bank"),
        "Hi": ("what would you like to do?", "11.", "My saved people"),
    }
    for text, wanted in rows.items():
        c.say(text, *wanted)

    # Pay with the PIN.
    c.say("send 5k to Ada", "Use PIN")
    c.button("Use PIN")
    c.form("Confirm payment", "₦5,000.00", "To: ADA OBI", "Account: GTBank · 0142867395", "Bank fee: ₦10.75", "Total: ₦5,010.75", "PIN")
    c.go("✅ Successful", "₦5,000.00 sent to ADA OBI · GTBank 0142867395. Receipt sent to your chat.")
    c.go()
    money -= Decimal("5010.75")
    c.balance(money)
    drawn = page.evaluate("""() => { const c = [...document.querySelectorAll('.wa-thread canvas')].pop();
      const d = c.getContext('2d').getImageData(150, 220, 800, 100).data; let dark = 0;
      for (let i = 0; i < d.length; i += 4) if (d[i] + d[i + 1] + d[i + 2] < 90) dark++; return dark; }""")
    assert drawn > 3000, f"the amount is missing from the receipt ({drawn})"
    # As on a phone: the button is used up, WhatsApp says the form was sent, and then the receipt and the balance arrive.
    end = page.locator(".wa-thread .msg").evaluate_all("m => m.slice(-4).map(x => x.innerText.replace(/\\s+/g, ' '))")
    assert ["Use PIN" in end[0], "Use PIN Response sent 9:41 AM View response" in end[1], "Transfer receipt ₦5,000.00 to ADA OBI" in end[2]] == [True] * 3, end
    used = page.locator(".wa-thread .bub-btn", has_text="Use PIN").last
    assert used.get_attribute("aria-disabled") == "true", "a paid request can be paid again"
    page.locator(".wa-thread .bub-view").last.click()
    c.form("✅ Successful", "₦5,000.00 sent to ADA OBI")
    c.go()
    assert c.last().startswith("💰 Your Zitch balance is now " + naira(money))
    # It is the same account as in the app: what is paid here shows there, and the other way round.
    shared = page.evaluate("[Zitch.account.balance, Zitch.account.past[1].what, Zitch.account.past[0].what]")
    assert shared == [float(money), "Transfer to ADA OBI", "Transfer fee"], shared
    page.evaluate("Zitch.account.pay({ kind: 'transfer', amount: 100, total: 100, lines: [[100, 'Transfer to TUNDE BELLO']] })")
    money -= 100
    c.say("balance", f"💰 Your Zitch balance is {naira(money)}.")

    # The PIN is the only way to pay in the chat.
    c.say("send 1k to Kemi Balogun", "KEMI BALOGUN", "Zenith Bank")
    card = c.thread.locator(".msg", has_text="KEMI BALOGUN").last
    assert card.get_by_role("button").all_inner_texts() == ["Use PIN"] and card.locator("a").count() == 0
    assert not re.search("fingerprint|face id", c.thread.inner_text(), re.I), "the chat offers a fingerprint"
    c.button("Use PIN")
    c.form("Confirm payment", "To: KEMI BALOGUN")
    c.go("✅ Successful")
    c.go()
    money -= Decimal("1010.75")
    c.balance(money)

    # Open the receipt, and close it with the keyboard.
    page.locator(".wa-thread .pic").last.click()
    until("the picture opens", lambda: page.locator('.viewer canvas[data-ready="1"]').count() == 1)
    icons_fit(page, "the receipt")
    shot(page, "chat-receipt-open")
    page.keyboard.press("Escape")
    assert page.locator(".viewer").count() == 0
    assert page.evaluate("document.activeElement.classList.contains('pic')"), "focus is lost after the picture"

    # Every form.
    c.say("2k airtime", "Use PIN")
    c.button("Use PIN")
    c.form("Airtime: MTN", "Phone: 09062831750 (you)", "Total (no fee): ₦2,000.00")
    c.go("✅ Successful", "₦2,000.00 MTN airtime sent to 09062831750. Receipt sent to your chat.")
    c.go()
    money -= 2000
    c.balance(money)
    c.say("data", "Airtime / Data")
    c.button("Buy airtime or data")
    c.form("Airtime or data?", "Phone number")
    c.sheet.locator("[name=phone]").fill("0805 123 4567")
    c.sheet.locator("[name=net]").select_option("2")
    c.go("GLO data plans", "10GB · 30 days", "₦3,000.00 · 8GB + 2GB Night")
    c.pick("10GB · 30 days")
    c.go("₦3,000.00", "Plan: 10GB (8GB + 2GB Night) · 30 days", "Network: GLO", "Phone: 08051234567", "Total (no fee): ₦3,000.00")
    c.go("✅ Successful", "10GB (8GB + 2GB Night) (GLO) sent to 08051234567 · ₦3,000.00. Receipt sent to your chat.")
    c.go()
    money -= 3000
    c.balance(money)
    c.inked(1456, 621, 697, 773, 849, 925)
    c.say("bill", "Pay a bill")
    c.button("Pay a bill")
    c.form("Which bill?")
    c.go("Your meter", "Ikeja Electric (IKEDC)")
    c.go("✓ Meter verified · WILLIAM ADEYEMI", "12 Unity Road, Ikeja", "How much?")
    c.go("₦5,000.00", "Biller: Ikeja Electric · Prepaid", "Meter: 45082716394 · WILLIAM ADEYEMI", "Bank fee: ₦100.00 Total: ₦5,100.00")
    c.go("✅ Successful", "₦5,000.00 paid to Ikeja Electric for meter 45082716394.",
         "Your token: 4821 0937 5520 1846 7713. Receipt sent to your chat.")
    c.go()
    money -= 5100
    c.balance(money)
    c.inked(1834, 733, 847, 923, 999, 1075, 1151, 1227, 1303)
    assert "🔑 Token: 4821 0937 5520 1846 7713" in c.thread.inner_text()
    c.say("dstv", "On this page, it carries on in the form. Tap Pay a bill.")
    c.button("Pay a bill")
    c.sheet.locator("[name=bill][value=cable]").check()
    c.go("Your decoder")
    c.go("✓ Smartcard verified · WILLIAM ADEYEMI", "DStv · Smartcard 7038452916", "DStv Starter", "₦6,000.00")
    c.go("Package: DStv Starter", "Bank fee: ₦100.00 Total: ₦6,100.00")
    c.go("✅ Successful", "₦6,000.00 paid to DStv Starter for smartcard 7038452916. Receipt sent to your chat.")
    c.go()
    money -= 6100
    c.balance(money)
    c.inked(1608, 697, 773, 849, 925, 1001, 1077)
    c.say("history", "－₦5,100.00  ·  Electricity - Ikeja", "－₦6,100.00  ·  Cable - DStv Starter", f"Balance: {naira(money)}")
    c.say("send money", "Send money", "secure form")
    c.button("Send money")
    c.form("Account number", "Bank", "Amount (₦)", "Note")
    c.sheet.locator("[name=account]").fill("123")
    c.go("⚠️ The account number should be exactly 10 digits.")
    c.sheet.locator("[name=account]").fill("0142867395")
    c.sheet.locator("[name=amount]").fill("20")
    c.go("⚠️ Minimum transfer is NGN 50.")
    c.sheet.locator("[name=amount]").fill("60000")
    c.go("⚠️ This exceeds your Tier 1 limit of ₦30,000. Upgrade your KYC to send more.")
    c.sheet.locator("[name=amount]").fill("500")
    c.sheet.locator("[name=note]").fill("<b>Lunch</b>")
    c.go("Note: <b>Lunch</b>", "Total: ₦510.75")
    page.keyboard.press("Escape")
    until("Escape closes the form", lambda: page.locator(".sheet").count() == 0)

    # The menu, typed and tapped.
    for item, wanted in {"1": "Your Zitch balance is", "2": "Send money", "3": "Airtime / Data", "4": "Pay a bill", "5": "Exam PINs aren’t on this page.",
                         "6": "Add money to your wallet", "7": "My account details", "8": "up to ₦30,000.00 a day", "9": "Balance: ",
                         "10": "Scan a payment code", "11": "My saved people"}.items():
        c.say(item, wanted)
    c.say("menu", "what would you like to do?")
    c.button("Menu")
    c.form("What would you like to do?", "My saved people")
    icons_fit(page, "a form")
    c.sheet.locator("[name=item][value='7']").check()
    c.go("👤 William Adeyemi", "🔢 8137025496")
    c.go()

    # Limits, mistakes and odd input. ₦27,300 has left the account today.
    c.say("send 15k to Tunde", "This would pass your bank account's daily limit of ₦30,000 — ₦2,700 left today.", "Reply 8")
    c.say("5k airtime", "This would pass your bank account's daily limit of ₦30,000 — ₦2,700 left today.")
    c.say("send 60k to Ada", "This exceeds your Tier 1 limit of ₦30,000.")
    c.say("send 20 to Ada", "Minimum transfer is ₦50.")
    c.say("482615", "That looks like a PIN or code")
    c.say("send 2k to Zainab", "This page knows four people: Ada, Chinedu, Kemi and Tunde.")
    c.say("what is love", "Sorry, I didn't get that.")
    c.say("cancel", "Okay, cancelled.")
    c.say("help", "Zitch help & information", "https://wa.me/2348166938327")
    c.say("<img src=x onerror=alert(1)>", "Sorry, I didn't get that.")
    assert page.locator('.wa-thread img[src="x"]').count() == 0
    c.say("send 1k to Ada", "Use PIN")
    c.say("2k airtime", "₦2,000.00 MTN airtime")
    assert "Okay - leaving that transfer." in c.thread.inner_text()
    shot(page, "chat-end")
    close(page)

    # On a phone the whole chat fits the screen, and typing in it does not zoom the page.
    page = visit(browser, "/", 390, 844, reduced_motion="reduce", has_touch=True, is_mobile=True)
    page.locator("#chat").scroll_into_view_if_needed()
    assert page.locator("#chat").bounding_box()["height"] < 844 - 64, "the phone is taller than the screen"
    page.locator(".wa-bar input").tap()
    size = page.locator(".wa-bar input").evaluate("e => parseFloat(getComputedStyle(e).fontSize)")
    assert size >= 16, f"typing would zoom the page ({size}px text)"
    close(page)


@group
def plans(browser):
    """Every list of data plans is the one the bot would show, and every way to choose from it works."""
    # The bot's own rule for what a short list shows. It only imports Django, so a stand-in will do.
    sys.modules.setdefault("django", types.ModuleType("django"))
    sys.modules.setdefault("django.db", types.SimpleNamespace(transaction=None))
    sys.path.insert(0, str(REPO / "backend/utility"))
    from data_bundles import short_list

    sold = {}
    for net, rows in re.findall(r"^    (\d): '(.*)'", (SITE / "chat.js").read_text(encoding="utf-8"), re.M):
        for i, row in enumerate(rows.split(";")):
            name, days, price, *_ = row.split("|")
            size = re.split(r" \+ | \(", name, maxsplit=1)[0]
            more = name[len(size):].strip()
            more = "plus " + more[1:].strip() if more.startswith("+") else more.replace("(", "").replace(")", "")
            lasts = f"{days} day{'' if days == '1' else 's'}"
            sold.setdefault(net, []).append(types.SimpleNamespace(
                pk=i, name=name, validity=lasts, price=Decimal(price),
                shown=[f"{size} · {lasts}", naira(price) + (f" · {more}" if more else "")]))
    assert [len(p) > 10 for p in sold.values()] == [True] * 4, sold.keys()

    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    c, money = Chat(page), Decimal("337797.87")
    c.balance(money)
    listed = lambda: [o.splitlines() for o in c.sheet.locator(".opt").all_inner_texts()]  # noqa: E731
    for net, (label, phone) in {"1": ("MTN", "08030000000"), "2": ("GLO", "08050000000"),
                                "3": ("Airtel", "08020000000"), "4": ("9mobile", "08090000000")}.items():
        c.say(f"data for {phone}", f"{label} · {phone}", "Which plan?")
        c.button("Choose a plan")
        c.form("Choose a plan")
        assert listed() == [p.shown for p in short_list(sold[net], 8)], (label, listed())
        assert c.sheet.locator(".sheet-logo").count() == 0 and c.sheet.locator(".sheet-by").is_hidden(), "a list is not a Zitch form"
        if net == "1":
            shot(page, "chat-plans")
        page.keyboard.press("Escape")
        c.say("data", "Airtime / Data")
        c.button("Buy airtime or data")
        c.form("Airtime or data?")
        assert c.sheet.locator("[name=kind][value=data]").is_checked()
        c.sheet.locator("[name=net]").select_option(net)
        c.go(f"{label} data plans")
        assert listed() == [p.shown for p in short_list(sold[net], 20)], (label, listed())
        page.keyboard.press("Escape")
        until("the form closes", lambda: page.locator(".sheet").count() == 0)

    # A long name goes over two lines of the receipt, and no line is wider than its place.
    wide = page.evaluate("""async plans => { await document.fonts.load('700 29.5px "Zitch Receipt"', 'Aa1 +()');
      const g = document.createElement('canvas').getContext('2d'); g.font = '700 29.5px "Zitch Receipt"';
      return plans.filter(lines => lines.some(l => g.measureText(l).width > 614)); }""",
      [[f"{name} · {days} days"[:int(cut)], f"{name} · {days} days"[int(cut) + 1:]] if cut else [f"{name} · {days} days"]
       for name, days, cut in re.findall(r"(?:'|;)([^|;']+)\|(\d+)\|\d+(?:\|(\d+))?(?=[;'])", (SITE / "chat.js").read_text(encoding="utf-8"))])
    assert not wide, f"too wide for the receipt: {wide}"

    # Tapped in the list, typed as a size, typed as a number, and typed as something else.
    ask = "data for 09062831750"
    c.say(ask, "Which plan?")
    c.button("Choose a plan")
    c.form("Choose a plan")
    c.pick("3GB · 30 days")
    c.go()
    c.hears("Confirm payment", "3GB · 30 days (MTN)", "09062831750 (you)", "₦2,000.00", "Use PIN")
    assert "3GB · 30 days\n₦2,000.00" in c.thread.locator(".msg.out").last.inner_text()
    c.say(ask, "Which plan?")
    assert "Okay - leaving that purchase." in c.thread.inner_text()
    c.say("1gb", "Which of these?", "1GB · 30 days - ₦1,000.00", "1GB · 1 day - ₦500.00")
    c.button("1GB · 1 day")
    c.hears("1GB · 1 day (MTN)", "₦500.00", "Use PIN")
    c.say(ask, "Which plan?")
    c.say("1gb for 30 days", "1GB · 30 days (MTN)", "₦1,000.00", "Use PIN")
    c.say(ask, "Which plan?")
    c.say("4", "3.5GB + 5mins + 2GB Night Streaming + 200MB YTMusic · 30 days (MTN)", "₦2,500.00")
    c.say(ask, "Which plan?")
    for odd in ("9", "77gb", "the good one"):
        c.say(odd, 'Reply with a plan number from the list, or "cancel".')
    c.say("balance", "Your Zitch balance is")
    assert "Okay - leaving that. Starting the new one." in c.thread.inner_text()
    c.say(ask, "Which plan?")
    c.say("cancel", "Okay, cancelled.")
    c.say("3", "Airtime / Data")

    # The receipt of a plan whose name takes two lines.
    c.say(ask, "Which plan?")
    c.say("2gb", "2GB + 2mins + 2GB Night Streaming + 200MB YTMusic · 30 days (MTN)", "₦1,500.00")
    c.button("Use PIN")
    c.form("Plan: 2GB + 2mins + 2GB Night Streaming + 200MB YTMusic · 30 days", "Total (no fee): ₦1,500.00")
    c.go("✅ Successful")
    c.go()
    c.balance(money - 1500)
    c.inked(1498, 697, 773, 815, 891, 967)
    shot(page, "chat-plan-receipt")

    # Bills have limits of their own. The chat says so before asking for a PIN, and the form ends there.
    once, today = "This exceeds your Tier 1 limit of ₦20,000.", "This would pass your daily bill payment limit of ₦20,000 (₦18,500 left today)."
    c.say(ask, "Which plan?")
    c.say("480gb", once, "Reply 8 to review your verification status.")
    c.say("data for 08050000000", "Which plan?")
    c.say("107gb", today)
    c.say("60k airtime", once)
    c.say("bill", "Pay a bill")
    c.button("Pay a bill")
    c.form("Which bill?")
    c.go("Your meter")
    c.sheet.locator("[name=meter]").fill("0412")
    c.go("⚠️ Enter a valid meter number.")
    c.sheet.locator("[name=meter]").fill("45082716394")
    c.go("How much?")
    c.sheet.locator("[name=amount]").fill("500")
    c.go("⚠️ Enter a valid amount, at least ₦1,000.")
    c.sheet.locator("[name=amount]").fill("18450")
    c.go("❌ Not completed", today)
    c.go()
    close(page)


@group
def film(browser):
    """The payment that plays by itself, from the first letter to the receipt, and its controls."""
    page = visit(browser, "/", 1440, 900)
    c = Chat(page)
    up = lambda: page.locator(".kb").evaluate_all("k => k.filter(e => e.getBoundingClientRect().top < e.closest('.screen').getBoundingClientRect().bottom - 60).map(e => e.dataset.kb)")  # noqa: E731
    until("the keyboard comes up", lambda: up() == ["abc"])
    until("its keys light up", lambda: page.locator(".kb .dn").count() == 1)
    until("the film types its message", lambda: page.input_value(".wa-bar input").startswith("send 5k"))
    until("the chat shows it is writing", lambda: page.locator(".msg.dots").count() == 1)
    until("the confirm card arrives", lambda: page.locator(".bub-btn").count() == 1)
    until("the keyboard goes away", lambda: up() == [])
    until("the PIN form opens", lambda: page.locator(".sheet .pin").count() == 1)
    until("the number pad comes up", lambda: up() == ["num"])
    until("the PIN fills in", lambda: page.locator(".pin i.on").count() == 6)
    until("the payment succeeds", lambda: "✅ Successful" in (page.locator(".sheet").inner_text() if page.locator(".sheet").count() else ""))
    c.balance("337797.87")
    until("the film ends", lambda: page.locator("[data-play] span").inner_text() == "Play again" and page.locator(".sheet").count() == 0)
    assert up() == [] and "Response sent" in c.thread.inner_text()
    assert page.evaluate("Zitch.account.balance") == 337797.87, "the app does not know about the payment"
    assert sum(j[0] for j in page.evaluate("jumps")) < 0.01, ("things jump while the payment plays", page.evaluate("jumps"))
    shot(page, "film-end")

    # Pause holds it, and so does scrolling away. Coming back lets it finish.
    messages = lambda: page.evaluate("document.querySelectorAll('.wa-thread .msg').length + '|' + document.querySelector('.wa-bar input').value")  # noqa: E731
    play = page.locator("[data-play]")
    play.click()
    until("it plays again", lambda: page.input_value(".wa-bar input") != "")
    play.click()
    assert play.inner_text().strip() == "Play"
    page.wait_for_timeout(150)
    before = messages()
    page.wait_for_timeout(900)
    assert messages() == before, "Pause does not pause"
    play.click()
    until("it carries on", lambda: messages() != before)
    page.evaluate("scrollTo({ top: document.body.scrollHeight, behavior: 'instant' })")
    until("it is held off screen", lambda: page.locator("#chat.held").count() == 1)
    page.wait_for_timeout(150)
    before = messages()
    page.wait_for_timeout(900)
    assert messages() == before, "the film plays where nobody can see it"
    page.evaluate("scrollTo({ top: 0, behavior: 'instant' })")
    until("it finishes", lambda: play.inner_text().strip() == "Play again", 25)
    close(page)


#: The WCAG contrast between a colour and a picture, at the worst tenth of the picture.
STANDS_OUT = """async ([png, colour]) => {
  const light = rgb => { const [r, g, b] = rgb.map(v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const image = await createImageBitmap(new Blob([Uint8Array.from(atob(png), c => c.charCodeAt(0))], { type: 'image/png' }));
  const g = Object.assign(document.createElement('canvas'), { width: image.width, height: image.height }).getContext('2d');
  g.drawImage(image, 0, 0);
  const d = g.getImageData(0, 0, image.width, image.height).data, own = light(colour.match(/[\\d.]+/g).slice(0, 3).map(Number)), all = [];
  for (let i = 0; i < d.length; i += 4) { const l = light([d[i], d[i + 1], d[i + 2]]); all.push((Math.max(l, own) + 0.05) / (Math.min(l, own) + 0.05)); }
  return all.sort((a, b) => a - b)[Math.floor(all.length / 10)];
}"""


#: The box around an element's own words, without the pictures beside them.
WORDS_BOX = """e => { const all = [], walk = document.createTreeWalker(e, 4);
  while (walk.nextNode()) if (walk.currentNode.data.trim()) { const r = document.createRange(); r.selectNodeContents(walk.currentNode); all.push(...r.getClientRects()); }
  const x = Math.min(...all.map(r => r.left)), y = Math.min(...all.map(r => r.top));
  return { x, y, width: Math.max(...all.map(r => r.right)) - x, height: Math.max(...all.map(r => r.bottom)) - y }; }"""


def contrast(page, selector):
    """How clearly words stand out from what is really behind them, photo included: 1 is not at all, 21 is black on white."""
    words = page.locator(selector).first
    colour = words.evaluate("e => { const c = getComputedStyle(e).color; e.style.setProperty('color', 'transparent', 'important'); return c; }")
    try:
        behind = page.screenshot(clip=words.evaluate(WORDS_BOX), animations="disabled")
    finally:
        words.evaluate("e => e.style.removeProperty('color')")
    return page.evaluate(STANDS_OUT, [base64.b64encode(behind).decode(), colour])


@group
def first(browser):
    """The first screen: the lagoon, the words, the videos and, on a computer, the whole phone. Nothing else is fetched."""
    for width, height in ((360, 640), (390, 844), (820, 1180), (1024, 768), (1280, 720), (1366, 768), (1440, 900), (1536, 864), (1920, 1080)):
        page = visit(browser, "/", width, height, device_scale_factor=1 if width > 999 else 2)
        where = f"{width}x{height}"
        until("the photo is there", lambda: page.evaluate("document.querySelector('.talk-pic img').naturalWidth") > 0)
        box = lambda selector: page.locator(selector).first.bounding_box()  # noqa: E731
        for part in ("#h1", ".hero .btn-wa"):
            assert box(part)["y"] >= 60 and box(part)["y"] + box(part)["height"] < height, (where, part, box(part))
        if height > 700:
            assert box(".story")["y"] + box(".story")["height"] < height, (where, "the videos are below the first screen", box(".story"))
        if width > 999:
            phone = box("#chat")
            assert phone["y"] >= 60 and phone["y"] + phone["height"] < height, (where, "the phone is cut off", phone)
            assert phone["x"] > box("#h1")["x"] + box("#h1")["width"], (where, "the phone covers the headline")
        photo = page.evaluate(r"""() => { const i = document.querySelector('.talk-pic img'), r = i.getBoundingClientRect();
          const file = i.currentSrc.split('/').pop(), shown = Math.max(r.width, r.height * i.naturalWidth / i.naturalHeight) * devicePixelRatio;
          return [file, +file.match(/-(\d+)\./)[1] / shown]; }""")
        assert "lagoon" in photo[0] and photo[1] > (0.95 if width > 999 else 0.7), (where, "the photo is not the lagoon, or is blurred", photo)
        got = page.evaluate("performance.getEntriesByType('resource').map(r => r.name.split('/').pop())")
        far = page.evaluate("""() => { const name = i => i.currentSrc.split('/').pop(), all = [...document.images].filter(i => i.currentSrc && !/ribbon/.test(i.src));
          const near = all.filter(i => i.getBoundingClientRect().top < innerHeight + 1400).map(name); return all.map(name).filter(n => !near.includes(n)); }""")
        extra = [n for n in got if ".mp4" in n or n in far]
        assert len([n for n in got if "lagoon" in n]) == 1 and not extra, (where, "pictures and videos nobody has reached yet", extra)
        # Every word on the photo can be read.
        for part, least in {"#h1": 3, ".lede": 4.5, ".hero-bank": 4.5, ".story": 4.5, ".ctl p": 4.5, ".top-nav a:nth-child(3)": 4.5, ".menu-btn": 4.5}.items():
            if page.locator(part).count() and page.locator(part).first.is_visible() and box(part)["y"] < height:
                assert contrast(page, part) >= least, (where, part, "is hard to read on the photo", round(contrast(page, part), 2))
        shot(page, f"first-{width}")
        page.evaluate("scrollTo({ top: 400, behavior: 'instant' })")
        until("the bar turns white over the page", lambda: page.evaluate("getComputedStyle(document.querySelector('.top')).backgroundColor") == "rgb(255, 255, 255)")
        close(page)


@group
def look(browser):
    """The chat is WhatsApp on an Android phone: the sizes, colours and type measured on a real one."""
    page = visit(browser, "/", 1440, 900, reduced_motion="reduce")
    c = Chat(page)
    c.balance("337797.87")
    dp = page.evaluate("document.querySelector('#chat .screen').getBoundingClientRect().width") / 360
    top = page.evaluate("document.querySelector('#chat .screen').getBoundingClientRect().top")

    def measures(sizes):
        for part, side, due in sizes:
            r = page.locator("#chat").locator(part).last.bounding_box()
            got = (r["y"] - top if side == "top" else r[side]) / dp
            assert abs(got - due) < 0.9, f"{part}: its {side} is {got:.1f}, WhatsApp's is {due}"

    def styles(wanted):
        for part, name, due in wanted:
            got = page.locator("#chat").locator(part).last.evaluate("(e, n) => getComputedStyle(e).getPropertyValue(n)", name)
            if isinstance(due, (int, float)):
                assert abs(float(got.replace("px", "")) / dp - due) < 0.3, f"{part}: {name} is {got}, WhatsApp's is {due} dp"
            else:
                assert got == due, f"{part}: {name} is {got}, WhatsApp's is {due}"

    c.say("send 1k to Ada", "Use PIN")
    measures([(".screen", "height", 800), (".wa-head", "top", 36), (".wa-head", "height", 56), (".wa-head img", "width", 36),
              (".wa-field", "height", 48.2), (".wa-send", "width", 48), (".bub-card", "width", 261.5), (".bub-btn", "height", 48.85),
              (".bub-pic", "width", 276), (".bub-sent", "width", 236.9), (".bub-view", "height", 45.5), (".msg.out .t", "height", 14)])
    styles([(".msg.in .bub", "font-size", 16), (".msg.in .bub", "line-height", 18.75), (".t", "font-size", 12), (".wa-head b", "font-size", 18),
            (".msg.out .bub", "background-color", "rgb(217, 253, 211)"), (".msg.in .bub", "background-color", "rgb(255, 255, 255)"),
            (".bub-btn", "color", "rgb(27, 135, 85)"), (".wa-send", "background-color", "rgb(29, 170, 97)"),
            (".wa", "background-color", "rgb(245, 241, 235)"), (".bub-view", "color", "rgb(13, 81, 204)")])
    assert page.evaluate("document.fonts.check('16px \"Zitch Chat\"', '₦5,000.00')"), "WhatsApp's own type did not load"
    assert re.fullmatch(r"\d\d?:\d\d [AP]M", page.locator(".t").last.inner_text().strip()), page.locator(".t").last.inner_text()
    # The tail is at the top, on the first message of a run only.
    tails = page.locator(".wa-thread .msg").evaluate_all("""m => m.map(x => [x.className.includes('out'),
      getComputedStyle(x.querySelector('.bub'), '::before').content !== 'none'])""")
    for (out, tail), (was, _) in zip(tails[1:], tails):
        assert tail == (out != was), f"tails: {tails}"
    # Emoji are pictures, so they look the same on every computer, and they are still text for a screen reader.
    emoji = page.locator(".wa-thread .em").last
    assert "emoji.webp" in emoji.evaluate("e => getComputedStyle(e).backgroundImage") and emoji.inner_text() == "💰"

    c.button("Use PIN")
    c.form("Confirm payment")
    measures([(".sheet", "top", 80), (".sheet .cta", "height", 40), (".sheet .pin", "height", 56), (".sheet-foot", "height", 121)])
    styles([(".sheet h3", "font-size", 23.4), (".sheet .txt", "font-size", 15.6), (".sheet .cta:not([aria-disabled=true])", "background-color", "rgb(29, 170, 97)")])
    shot(page, "look-form")
    c.go("Request status")
    shot(page, "look-done")
    # Back to the page before, as the arrow in the corner promises.
    c.go()
    c.say("bill", "Pay a bill")
    c.button("Pay a bill")
    c.form("Which bill?")
    c.go("Your meter")
    page.get_by_label("Back", exact=True).click()
    c.form("Which bill?")
    page.get_by_label("Close the form").click()
    until("the form closes", lambda: page.locator(".sheet").count() == 0)
    c.say("Hi", "what would you like to do?")
    missing = page.evaluate(r"""() => { const text = document.querySelector('.wa-thread').innerText.match(/\p{Extended_Pictographic}/gu) || [];
      return text.length - document.querySelectorAll('.wa-thread .em').length; }""")
    assert missing == 0, f"{missing} emoji are not drawn"
    shot(page, "look-menu")
    close(page)


@group
def keys(browser):
    """The keyboard in the phone: it answers a visitor on a computer, and stays away on a real phone."""
    page = visit(browser, "/", 1440, 900)
    c = Chat(page)
    board = page.locator(".kb[data-kb=abc]")
    is_up = lambda: page.locator(".wa.abc-up").count() == 1  # noqa: E731
    page.locator(".wa-bar input").click()
    until("the keyboard opens for a visitor", is_up)
    page.wait_for_timeout(400)
    page.keyboard.down("h")
    until("a key pressed on the computer lights up", lambda: board.locator(".dn").count() == 1)
    page.keyboard.up("h")
    until("and goes out when it is let go", lambda: board.locator(".dn").count() == 0)
    board.locator('[data-k="e"]').click()
    board.locator('[data-k="l"]').click()
    board.locator('[data-k="p"]').click()
    assert page.input_value(".wa-bar input") == "help" and page.evaluate("document.activeElement.name") == "message"
    board.locator('[data-k="del"]').click()
    assert page.input_value(".wa-bar input") == "hel"
    page.fill(".wa-bar input", "")
    board.locator(".words i", has_text="2k airtime").click()
    assert page.input_value(".wa-bar input") == "2k airtime"
    shot(page, "keys")
    board.locator('[data-k="ok"]').click()
    c.hears("₦2,000.00 MTN airtime", "Use PIN")
    until("it goes away after the message is sent", lambda: not is_up())
    # With the keyboard open, a button in the chat still takes the first click.
    page.keyboard.type("x")
    until("typing brings it back", is_up)
    page.wait_for_timeout(350)
    c.button("Use PIN")
    c.form("Airtime: MTN")
    assert not is_up()
    close(page)

    page = visit(browser, "/", 390, 844, has_touch=True, is_mobile=True)
    page.locator("#chat").scroll_into_view_if_needed()
    until("the film ends", lambda: page.locator("[data-play] span").inner_text() == "Play again", 30)
    assert sum(j[0] for j in page.evaluate("jumps")) < 0.01, ("things jump on a phone while the payment plays", page.evaluate("jumps"))
    page.locator(".wa-bar input").tap()
    page.keyboard.type("bill")
    page.wait_for_timeout(400)
    assert page.locator(".wa.abc-up").count() == 0, "a phone has a keyboard of its own"
    close(page)


@group
def motion(browser):
    """Every animation in the stylesheets has really run, and a visitor can cut in on the film."""
    page = visit(browser, "/", 1440, 900, wait="commit")
    c = Chat(page)
    page.wait_for_selector(".logo canvas", state="attached")
    frame = "() => document.querySelector('.logo canvas').toDataURL()"
    first = page.evaluate(frame)
    until("the logo's coil turns", lambda: page.evaluate(frame) != first)

    # Someone sends a message while it plays: their message is answered instead.
    page.wait_for_selector(".bub-btn", state="attached")
    page.locator(".wa-bar input").click()
    page.wait_for_timeout(700)  # nobody types at once
    c.say("balance", "💰 Your Zitch balance is ₦342,808.62.")
    assert page.locator(".wa-thread .msg.out:not(.old)").count() == 1, "the film left its messages behind"

    # The parts of the chat that move: the form and its PIN, and the receipt.
    c.say("2k airtime", "Use PIN")
    c.button("Use PIN")
    c.form("Airtime: MTN")
    c.go("✅ Successful")
    c.go()
    page.locator(".wa-thread .pic").last.click()
    until("the receipt grows as it opens", lambda: page.evaluate("ran.has('grow')"))
    page.keyboard.press("Escape")

    page.locator("#app").scroll_into_view_if_needed()
    page.locator(".shot.on .hot").first.click()
    until("the next button glows", lambda: page.locator(".shot").nth(1).get_attribute("aria-current") == "step"
          and page.evaluate("document.querySelectorAll('.shot')[1].querySelector('.hot').getAnimations({ subtree: true }).length > 0"))
    heights = page.evaluate("""async () => { const d = document.querySelector('.qa'), seen = new Set();
      d.querySelector('summary').click();
      for (let i = 0; i < 40; i++) { await new Promise(requestAnimationFrame); seen.add(Math.round(d.getBoundingClientRect().height)); }
      return seen.size; }""")
    assert heights > 5, f"answers jump open instead of sliding ({heights} steps)"

    named = set(re.findall(r"@keyframes ([\w-]+)", "".join((SITE / f).read_text(encoding="utf-8") for f in ("site.css", "home.css"))))
    ran = set(page.evaluate("[...ran]"))
    # "late" only runs when chat.js has not: it is the fallback that shows the finished chat.
    assert named - {"late"} <= ran, f"never ran: {named - ran - {'late'}}"
    close(page)


def swipe(page, strip, way):
    """The visitor's own hand on the app's screens, on (1) or back (-1): a finger on a phone, else a touchpad."""
    box = strip.bounding_box()
    x, y = box["x"] + box["width"] / 2, (max(box["y"], 80) + min(box["y"] + box["height"], page.viewport_size["height"])) / 2
    if not page.evaluate("navigator.maxTouchPoints"):
        page.mouse.move(x, y)
        return page.mouse.wheel(way * 5000, 0)
    finger = page.context.new_cdp_session(page)
    for step in range(9):
        finger.send("Input.dispatchTouchEvent", {"type": "touchMove" if step else "touchStart",
                                                 "touchPoints": [{"x": x - way * (40 * step - 160), "y": y}]})
        page.wait_for_timeout(16)
    finger.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    finger.detach()


@group
def app(browser):
    """The app's own screens: every step of every payment, by tap, button, swipe and keyboard."""
    for width, height in ((390, 844), (1280, 900)):
        page = visit(browser, "/", width, height, device_scale_factor=2, has_touch=width < 700)
        page.locator("#app").scroll_into_view_if_needed()
        for tab in ("send", "airtime", "light"):
            page.locator(f"#tab-{tab}").click()
            panel = page.locator(f"#flow-{tab}")
            assert page.locator("[role=tabpanel]:visible").count() == 1
            steps = panel.locator(".shot").count()
            current = lambda: panel.locator(".shot").evaluate_all("e => e.findIndex(s => s.classList.contains('on'))")  # noqa: E731
            for step in range(steps):
                until(f"{tab} reaches step {step + 1}", lambda: current() == step)
                hot = panel.locator(".shot.on .hot")
                hot.scroll_into_view_if_needed()
                until(f"{tab} step {step + 1} is in view", lambda: hot.evaluate("""e => { const r = e.getBoundingClientRect();
                  return r.left >= 0 && r.right <= innerWidth && r.width > 20 && r.height > 20; }"""))
                img = panel.locator(".shot.on img")
                until("its picture has loaded", lambda: img.evaluate("i => i.complete && i.naturalWidth > 0"))
                sharp = img.evaluate("i => (i.currentSrc.includes('1170') ? 1170 : 780) / (i.getBoundingClientRect().width * devicePixelRatio)")
                assert sharp >= 0.98, f"{tab} step {step + 1} is blurred at {width}px ({sharp:.2f})"
                assert hot.evaluate("""e => { const r = e.getBoundingClientRect();
                  return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === e; }"""), f"{tab} step {step + 1} is covered"
                if step == 1:
                    shot(page, f"app-{tab}-{width}")
                hot.click()
            until(f"{tab} starts again", lambda: current() == 0)
        back, forward = page.locator('[data-step="-1"]'), page.locator('[data-step="1"]')
        assert back.get_attribute("aria-disabled") == "true"
        forward.click()
        until("Next moves on", lambda: current() == 1)
        back.click()
        until("Previous goes back", lambda: current() == 0)
        # Whatever moves the strip, and whatever cuts a move short, the lit step is the one in view.
        strip, last = panel.locator(".strip"), panel.locator(".shot").last
        # True once the strip stands still with its lit step whole on the screen.
        settled = lambda: strip.evaluate("""e => new Promise(done => { const x = e.scrollLeft; setTimeout(() => {
          const r = e.querySelector('.on').getBoundingClientRect();
          done(x === e.scrollLeft && r.left >= -1 && r.right <= innerWidth + 1); }, 150); })""")  # noqa: E731
        until("the strip comes to rest", settled)
        swipe(page, strip, 1)
        until("a swipe moves the step", lambda: current() > 0 and settled())
        last.dispatch_event("click")
        strip.evaluate("e => new Promise(r => setTimeout(() => { e.scrollTo({ left: e.scrollLeft, behavior: 'instant' }); r(); }, 120))")
        until("a move that was stopped is finished", lambda: current() == steps - 1 and settled())
        for _ in range(2 * steps):
            if current() == 0:
                break
            swipe(page, strip, -1)
            until("each swipe ends on a step", settled)
        assert current() == 0, "swiping back never reached the first step"
        # A swipe right after a move, before the page has checked that the move arrived, is not undone.
        last.evaluate("""e => new Promise(r => { e.parentElement.addEventListener('scrollend', () => r(), { once: true }); e.click(); })""")
        swipe(page, strip, -1)
        page.wait_for_timeout(1000)
        until("the strip comes to rest again", settled)
        assert current() < steps - 1, "the page took the strip back from the visitor"
        page.locator("#tab-light").focus()
        page.keyboard.press("ArrowRight")
        assert page.evaluate("document.activeElement.id") == "tab-send"
        page.keyboard.press("Tab")
        page.keyboard.press("ArrowRight")
        panel = page.locator("#flow-send")
        until("an arrow key moves the step", lambda: current() == 1)
        close(page)


@group
def fees(browser):
    """The calculator gives the backend's fee for every band, however the amount is entered."""
    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    get = lambda name: page.locator(f'[data-fee="{name}"]').inner_text()  # noqa: E731
    for amount in (50, 5000, 5001, 9999, 10000, 50000, 50001, 5000000):
        page.fill("#fee-amount", str(amount))
        bank, duty = fees_for(amount)
        assert page.input_value("#fee-amount") == f"{amount:,}"
        assert [get(k) for k in ("get", "nip", "duty", "total")] == [
            naira(amount), naira(bank), naira(duty), naira(amount + bank + duty)], amount
    for where in ("wema", "zitch"):
        page.locator(f"#fee label:has([value={where}])").click()
        assert get("nip") == get("duty") == "₦0.00" and get("total") == "₦5,000,000.00", where
    page.locator("#fee label:has([value=bank])").click()
    for wrong, note in (("49", "smallest transfer is ₦50"), ("5000001", "most you can send in a day is ₦5,000,000")):
        page.fill("#fee-amount", wrong)
        assert note in page.locator("#fee-err").inner_text() and get("total") == "₦0.00", wrong
    page.locator(".ticket-range").focus()
    page.keyboard.press("Home")
    assert page.input_value("#fee-amount") == "50" and page.locator("#fee-err").inner_text() == ""
    page.keyboard.press("End")
    assert page.input_value("#fee-amount") == "5,000,000"
    page.fill("#fee-amount", "")
    page.keyboard.press("Tab")
    assert page.input_value("#fee-amount") == "50"
    close(page)


@group
def keyboard(browser):
    """Everything can be reached and seen with a keyboard, and nothing traps it."""
    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.className") == "skip"
    assert page.locator(".skip").bounding_box()["y"] >= 0, "the skip link stays hidden"
    seen, mark = [], """() => { const e = document.activeElement; if (e === document.body) return null;
          const s = getComputedStyle(e), r = e.getBoundingClientRect(), p = getComputedStyle(e.closest('label') || e.parentElement);
          return { what: (e.tagName + ' ' + (e.id || e.className.baseVal || e.className || e.textContent.trim().slice(0, 30))).trim(),
            ring: s.outlineStyle !== 'none' || s.boxShadow !== 'none' || p.outlineStyle !== 'none' || p.boxShadow !== 'none' || e.type === 'radio'
              || (parseFloat(p.borderBottomWidth) > 1 && p.borderBottomColor !== 'rgba(0, 0, 0, 0)')
              || !!(e.closest('.wa-bar') && e.closest('.abc-up')),  // the phone's own keyboard comes up
            on: r.bottom > 0 && r.top < innerHeight, last: !!e.closest('.foot') && e.textContent.includes('partnership') }; }"""
    for _ in range(90):
        page.keyboard.press("Tab")
        now = page.evaluate(mark)
        if now is None:
            break
        if not now["ring"]:  # some marks fade in
            page.wait_for_timeout(250)
            now = page.evaluate(mark)
        assert now["ring"], f"no focus mark on {now['what']}"
        assert now["on"], f"{now['what']} is off screen when it has the focus"
        seen.append(now["what"])
        if now["last"]:
            break
    assert seen and now and now["last"], f"the keyboard never reached the end: {seen[-3:]}"
    # Opening a form moves the focus into it, and closing it gives the focus back.
    c = Chat(page)
    c.say("2k airtime", "Use PIN")
    page.locator(".wa-thread .bub-btn").last.press("Enter")
    c.form("Airtime: MTN")
    assert page.evaluate("!!document.activeElement.closest('.sheet')")
    page.keyboard.press("Escape")
    until("the focus returns", lambda: page.evaluate("document.activeElement.textContent.trim()") == "Use PIN")
    page.locator(".qa summary").nth(3).press("Enter")
    assert page.locator(".qa").nth(3).get_attribute("open") is not None
    page.locator(".qa summary").nth(4).press("Enter")
    until("one answer at a time", lambda: page.locator(".qa[open]").count() == 1)
    close(page)
    page = visit(browser, "/terms#refunds", 1280, 900)
    until("a link to one part of a page goes there", lambda: abs(page.locator("#refunds").bounding_box()["y"]) < 200)
    close(page)
    page = visit(browser, "/app", 1280, 900)
    until("the bot's app link shows the app", lambda: abs(page.locator("#app").bounding_box()["y"]) < 200)
    close(page)
    page = visit(browser, "/pay?account=0123456789&phone=08030000000", 390, 844)
    shot(page, "pay-link-390")
    close(page)


@group
def quiet(browser):
    """With movement turned off nothing moves, and without JavaScript nothing is missing."""
    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    page.wait_for_timeout(400)
    moving = page.evaluate("document.getAnimations().filter(a => a.playState === 'running').map(a => a.animationName || a.transitionProperty)")
    assert not moving, moving
    assert page.locator(".logo canvas").count() == 0 and page.locator("[data-play]").is_hidden()
    Chat(page).balance("337797.87")
    close(page)
    with_script, plain = browser, browser.browser_type.launch(
        executable_path=os.environ.get("CHROMIUM_PATH"), channel=None if os.environ.get("CHROMIUM_PATH") else "chrome",
        args=["--blink-settings=scriptEnabled=false"])
    for width, height in ((390, 844), (1280, 900)):
        page = plain.new_page(viewport={"width": width, "height": height})
        page.goto(BASE + "/")
        for text in ("Confirm payment", "Your Zitch balance is now ₦337,797.87."):
            assert page.locator(".wa-thread").get_by_text(text).first.is_visible(), (width, text)
        for useless in ("[data-film]", ".tabs", ".menu-btn", ".strip-ctl"):
            assert page.locator(useless).first.is_hidden(), (width, useless)
        assert page.locator("[role=tabpanel]:visible").count() == 3, width
        page.locator(".qa summary").first.click()
        until("an answer opens", lambda: page.locator(".qa .qa-a").first.is_visible())
        shot(page, f"no-script-{width}", full_page=True)
    plain.close()
    # Scripts are on, but chat.js never arrives: the finished chat shows up by itself.
    context = with_script.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    page.route("**/chat.js*", lambda r: r.abort())
    page.goto(BASE + "/")
    assert not page.locator(".wa-thread").get_by_text("Confirm payment").first.is_visible()
    until("the chat appears without its script", lambda: page.locator(".wa-thread").get_by_text("Confirm payment").first.is_visible(), 7)
    context.close()


# ---- running ---------------------------------------------------------------------------------------

def work(name):
    if name == "files":
        return GROUPS[name](None)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        where = os.environ.get("CHROMIUM_PATH")
        browser = pw.chromium.launch(**({"executable_path": where} if where else {"channel": "chrome"}))
        try:
            return GROUPS[name](browser)
        finally:
            browser.close()


def main():
    global BASE
    BASE = os.environ.get("LANDING_URL", "").rstrip("/")
    if sys.argv[1:2] == ["--one"]:
        try:
            work(sys.argv[2])
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return 1
        return 0
    names = sys.argv[1:] or list(GROUPS)
    unknown = [n for n in names if n not in GROUPS]
    if unknown:
        print(f"No such group: {', '.join(unknown)}. Groups: {', '.join(GROUPS)}")
        return 2
    if not BASE:
        server = Server(("127.0.0.1", 0), Pages)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        BASE = f"http://127.0.0.1:{server.server_port}"
    env, waiting, running, failed = {**os.environ, "LANDING_URL": BASE}, list(names), {}, []
    while waiting or running:
        while waiting and len(running) < max(2, os.cpu_count() or 2):
            name = waiting.pop(0)
            running[name] = (time.time(), subprocess.Popen([sys.executable, __file__, "--one", name], env=env, text=True,
                                                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
        for name, (began, job) in list(running.items()):
            if job.poll() is None:
                continue
            print(f"{'ok  ' if job.returncode == 0 else 'FAIL'} {name:9} {time.time() - began:5.1f}s  {(GROUPS[name].__doc__ or '').splitlines()[0]}")
            text = job.stdout.read()
            if text.strip():
                print(text)
            if job.returncode:
                failed.append(name)
            del running[name]
        time.sleep(0.05)
    print(f"\n{len(names) - len(failed)} of {len(names)} groups passed." + (f" Failed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
