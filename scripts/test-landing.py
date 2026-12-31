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
PAGES = ("/", "/whatsapp-banking", "/send-money-on-whatsapp", "/pay-bills-on-whatsapp",
         "/terms", "/privacy", "/partnership", "/pay", "/not-a-page")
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


#: What Safari on iOS 15 does not know in our styles, so it skips it. The iPhone 6s and 7 stay on that version.
NEWER = ((r"overflow:(?=\s*(clip\b|\w+\s+\w+))", "x-overflow:"), (r"@container|@starting-style", "@x-new"), (r"container-type:", "x-type:"),
         (r"cqi\b", "xqi"), (r"\bscripting:", "x-scripting:"), (r"allow-discrete", "x-discrete"), (r"image/avif", "image/x-avif"),
         (r'rel="expect"', 'rel="x-expect"'))


class Pages(http.server.BaseHTTPRequestHandler):
    """The parts of Cloudflare Pages this site uses: _headers, _redirects, /x for x.html, 404.html and parts of a file."""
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
        kind = {".avif": "image/avif", ".webp": "image/webp", ".woff2": "font/woff2", ".js": "text/javascript",
                ".mp4": "video/mp4", ".vtt": "text/vtt"}.get(file.suffix) or mimetypes.guess_type(file.name)[0] or "text/plain"
        kind, body = kind + ("; charset=utf-8" if kind.startswith("text/") else ""), file.read_bytes()
        if self.headers.get("X-Old") and file.suffix in (".css", ".html"):  # as an old phone reads it: see old()
            for word, unknown in NEWER:
                body = re.sub(word.encode(), unknown.encode(), body)
        # Part of a file: from-to, from- (the rest) or -count (the end). Browsers fetch videos this way.
        part = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if not part or part.group() == "bytes=-":
            return self.answer(200, body, kind)
        size, (start, end) = len(body), part.groups()
        first = int(start) if start else max(0, size - int(end))
        last = min(int(end), size - 1) if start and end else size - 1
        if first > last:
            return self.answer(416, span=f"bytes */{size}")
        return self.answer(206, body[first:last + 1], kind, span=f"bytes {first}-{last}/{size}")

    def answer(self, code, body=b"", kind="text/plain", location=None, span=None):
        self.send_response(code)
        for name, value in headers_for(urlsplit(self.path).path).items():
            self.send_header(name, value)
        if location:
            self.send_header("Location", location.replace("\r", "").replace("\n", ""))
        if span:
            self.send_header("Content-Range", span)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        cut = body.find((self.headers.get("X-Halves") or "\0").encode()) if "html" in kind else -1
        if cut > 0:  # a slow line again: the page itself comes in two parts, see steady()
            self.wfile.write(body[:cut])
            self.wfile.flush()
            time.sleep(0.6)
        self.wfile.write(body[max(cut, 0):])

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
    page.opened = page.evaluate("document.fonts.ready.then(() => performance.now())")
    return page


def jumped(page):
    """What has jumped since the page was open, each with its share of the screen. What jumps before that is for "steady"."""
    return [j for j in page.evaluate("jumps") if j[1] > page.opened]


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
    """Without a browser: stamps, links, headings, and structured data."""
    stamps = subprocess.run([sys.executable, str(REPO / "scripts/stamp-landing.py"), "--check"],
                            capture_output=True, text=True)
    assert stamps.returncode == 0, stamps.stdout

    sources = {p.name: p.read_text(encoding="utf-8") for p in SITE.glob("*.html")}
    assert "Demo only" not in sources["index.html"]
    assert "December 2026 prices" not in sources["index.html"]
    tags = {name: Tags(source) for name, source in sources.items()}
    allowed = ("https://wa.me/2349062831750", "https://wa.me/2348166938327", "https://instagram.com/zitchng", "https://facebook.com/zitchng",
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
                assert not path.endswith(".html"), f"{name} links to {link}: that address answers with a redirect"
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

    for font in SITE.glob("assets/*/*.woff2"):
        assert list(font.parent.glob("OFL*.txt")), f"{font.parent.name} has fonts without their licence"
    assert "Microsoft" in "".join(p.read_text() for p in SITE.glob("assets/landing-v5/LICENSE*.txt")), "the emoji come without their licence"

    for place in re.findall(r"<loc>https://zitch\.ng/(.*?)</loc>", (SITE / "sitemap.xml").read_text()):
        assert (SITE / (place + ".html" if place else "index.html")).is_file(), place
    ends = re.search(r"^Expires: (\S+)", (SITE / ".well-known/security.txt").read_text(), re.M).group(1)
    left = datetime.datetime.fromisoformat(ends.replace("Z", "+00:00")) - datetime.datetime.now(datetime.timezone.utc)
    if left.days < 60:
        print(f"  note: landing/.well-known/security.txt runs out in {left.days} days. Give it a new date.")

    inline = re.search(r"(?is)<script>(.*?)</script>", sources["prototype.html"]).group(1)
    mark = base64.b64encode(hashlib.sha256(inline.encode()).digest()).decode()
    assert mark in headers_for("/prototype")["content-security-policy"], f"_headers needs 'sha256-{mark}'"

    # The page itself says nothing about fees. The payments in the two phones show the bank's charge, as the real ones do.
    for text in (re.sub(r"<br />Bank fee ₦10\.75(?=</span>)", "", home), (SITE / "llms.txt").read_text(encoding="utf-8")):
        said = re.findall(r"(?i).{0,40}(?:\bfees?\b|stamp duty|\bVAT\b|does it cost).{0,40}", text)
        assert not said, said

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


def fitting(browser):
    """A tablet shows both photos of "Or send a picture" next to each other, and fetches the files for that size."""
    page = visit(browser, "/", 820, 1180, device_scale_factor=2, reduced_motion="reduce")
    page.locator(".snap").scroll_into_view_if_needed()
    until("both photos are there", lambda: page.evaluate("[...document.querySelectorAll('.snap-pic > img')].every(i => i.complete && i.naturalWidth)"))
    for photo in page.evaluate(r"""() => [...document.querySelectorAll('.snap-pic > img')].map(i => { const r = i.getBoundingClientRect(), file = i.currentSrc.split('/').pop();
          return [file, +file.match(/-(\d+)\./)[1] / (Math.max(r.width, r.height * i.naturalWidth / i.naturalHeight) * devicePixelRatio)]; })"""):
        assert 0.95 < photo[1] < 1.6, ("the file is too small or too large for a tablet", photo)
    close(page)


@group
def phones(browser):
    """Every page on phones and tablets: nothing broken, nothing blocked, nothing sticking out."""
    fitting(browser)
    every_page(browser, (320, 640), (390, 844), (768, 1024))


@group
def desktops(browser):
    """The same on computers, and the old demo still opens."""
    every_page(browser, (1024, 768), (1366, 700), (1440, 900), (1920, 1080))
    page = visit(browser, "/prototype")
    until("the old demo opens", lambda: page.locator("#root *").count() > 20)
    close(page)
    close(visit(browser, "/#%", 1280, 720))
    for width, touch in ((768, True), (932, True), (1024, False), (1180, True), (1440, False), (2560, False)):
        page = visit(browser, "/", width, 900, has_touch=touch, is_mobile=touch)
        ends = page.locator(".snap figure").evaluate_all("f => f.map(e => e.getBoundingClientRect().bottom)")
        assert abs(ends[0] - ends[1]) < 2, (width, "the two pictures and their words end at different heights", ends)
        assert page.locator(".end-scan").is_visible() is not touch, (width, "the code to scan is for people at a computer", touch)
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
    # And when the page itself arrives in parts. A browser that doesn't know rel="expect" shows the first part right away:
    # the words wait until they are all there, and the phone and the row under it have their places before they are there.
    for width, height in ((390, 844), (820, 1180), (1440, 900)):
        for part, more in (('class="hero-bank"', {}), ('class="hero-act"', {"X-Old": "1"}), ('class="hero-bank"', {"X-Old": "1"}),
                           ('id="chat"', {"X-Old": "1"}), ('class="ctl"', {"X-Old": "1"})):
            page = visit(browser, "/", width, height, extra_http_headers={"X-Halves": part, **more})
            page.wait_for_timeout(300)
            jumps = page.evaluate("jumps")
            assert sum(j[0] for j in jumps) < 0.002, (width, "a page in two parts", part, jumps)
            close(page)


@group
def old(browser):
    """A phone that gets no updates any more skips the newer words in our styles. The page holds together without them."""
    page = visit(browser, "/", 375, 667, reduced_motion="reduce", has_touch=True, is_mobile=True, extra_http_headers={"X-Old": "1"})
    c, wide = Chat(page), lambda: page.evaluate("Math.max(document.documentElement.scrollWidth, document.body.scrollWidth, innerWidth)")  # noqa: E731
    assert wide() == 375, f"the page is {wide()}px wide on a screen of 375px"
    def scrolls(part, way="overflowY"):
        found = page.locator(part).evaluate_all("(all, way) => all.map(e => getComputedStyle(e)[way])", way)
        assert found and set(found) == {"auto"}, f"{part} does not scroll: {found}"
    page.set_viewport_size({"width": 375, "height": 812})  # so that the whole phone fits
    a = App(page)
    a.on("home")
    assert page.locator("#app .app-steps li:visible").count() == 1, "all the steps show at once"
    scrolls(".wa-thread")
    scrolls(".za-roll")
    a.tap("Electricity")
    a.on("light")
    scrolls(".za-body")
    scrolls(".za-side", "overflowX")
    c.say("send 5k to Ada", "Confirm payment")
    c.button("Use PIN")
    c.form("Confirm payment", "To: ADA OBI")
    scrolls(".sheet-body")
    c.go("✅ Successful")
    c.go()
    page.evaluate("""async () => { for (let y = 0; y < document.body.scrollHeight; y += innerHeight) { scrollTo(0, y); await new Promise(r => setTimeout(r, 60)); } }""")
    until("every picture is there", lambda: page.evaluate("[...document.images].every(i => i.loading === 'lazy' && !i.currentSrc || i.complete && i.naturalWidth)"))
    assert not page.evaluate("[...document.images].map(i => i.currentSrc).filter(s => s.endsWith('.avif'))"), "an old phone was given AVIF pictures"
    assert wide() == 375, f"the page is {wide()}px wide after a payment"
    shot(page, "old-phone", full_page=True)
    close(page)
    # Until the chat's script is here, the payment it is going to play is not shown.
    page, held = visit(browser, "/", 390, 844, extra_http_headers={"X-Old": "1"}), []
    page.route("**/chat.js*", lambda route: held.append(route))
    page.reload(wait_until="commit")
    page.wait_for_selector(".wa-thread .msg:last-child", state="attached")
    until("the chat's script is asked for", lambda: page.wait_for_timeout(50) or held)
    early = page.evaluate("[...document.querySelectorAll('.wa-thread .msg:not(.old)')].filter(e => getComputedStyle(e).visibility === 'visible').length")
    assert early == 0, f"{early} messages of the film show before it starts, and then go away again"
    held[0].continue_()
    until("the film starts", lambda: page.locator(".wa-thread.live").count() == 1)
    close(page)


@group
def scroll(browser):
    """The page moves on under a finger and under a wheel, also over the parts that have a list of their own."""
    def moved(page, part, finger):
        page.locator(part).first.evaluate("e => scrollTo({ top: e.getBoundingClientRect().top + scrollY - 120, behavior: 'instant' })")
        box, at = page.locator(part).first.bounding_box(), page.evaluate("scrollY")
        x, y = box["x"] + box["width"] / 2, min(box["y"] + box["height"] * 0.6, page.viewport_size["height"] - 40)
        for _ in range(4):  # the part's own list may move first
            if finger:
                swipe(page, x, y)
            else:
                page.mouse.move(x, y)
                page.mouse.wheel(0, 240)
            page.wait_for_timeout(350)
        return page.evaluate("scrollY") - at

    for finger, size, how in ((True, (390, 844), {"has_touch": True, "is_mobile": True}), (False, (1280, 720), {})):
        page = visit(browser, "/", *size, reduced_motion="reduce", **how)
        c = Chat(page)
        far = {part: moved(page, part, finger) for part in ("h1", ".wa-thread", "#app .za", ".stories")}
        c.say("send money", "Send money", "secure form")
        c.button("Send money")
        c.form("Account number")
        far["an open form"] = moved(page, ".sheet-body", finger)
        assert min(far.values()) > 100, f"the page is stuck under a {'finger' if finger else 'wheel'}; it moved by {far}"
        close(page)
    # What stands still in the phones cannot be moved at all. A browser moves it by itself to show what has the focus.
    page = visit(browser, "/", 1280, 800, reduced_motion="reduce")
    c = Chat(page)
    loose = """() => [...document.querySelectorAll('.phone .screen, .phone .screen *')].filter(e => {
      const s = getComputedStyle(e), hidden = [s.overflowX === 'hidden', s.overflowY === 'hidden'], was = [e.scrollLeft, e.scrollTop];
      if (!hidden.some(Boolean) || !e.querySelector('button, input, a')) return false;
      e.scrollLeft = e.scrollTop = 60;
      const moved = hidden[0] && e.scrollLeft !== was[0] || hidden[1] && e.scrollTop !== was[1];
      [e.scrollLeft, e.scrollTop] = was;
      return moved; }).map(e => e.className)"""
    c.say("bill", "Pay a bill")
    c.button("Pay a bill")
    c.form("Which bill?")
    c.go("Your meter")
    found = page.evaluate(loose)
    page.keyboard.press("Escape")
    App(page).tap("Electricity")
    assert not found + page.evaluate(loose), ("these can slip out of place", found, page.evaluate(loose))
    close(page)
    page = visit(browser, "/terms", 1280, 720)
    far = moved(page, ".doc-nav", False)
    assert far > 100, f"the page is stuck under a wheel over the list on the terms page; it moved by {far}"
    close(page)


def swipe(page, x, y, up=240):
    """One finger that moves up by this much."""
    touch = page.context.new_cdp_session(page)
    send = lambda kind, *at: touch.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": x, "y": v} for v in at]})  # noqa: E731
    send("touchStart", y)
    for i in range(1, 9):
        send("touchMove", y - up * i / 8)
        page.wait_for_timeout(16)
    send("touchEnd")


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
                  || e.closest('.stories, .phone, svg, #root')) return false;
                let box = e.parentElement;
                while (getComputedStyle(box).display === 'inline') box = box.parentElement;
                const b = box.getBoundingClientRect();
                return r.right > b.right + 1.5 || r.left < b.left - 1.5; })
              .map(e => e.outerHTML.slice(0, 90))""")
            assert not spilled, (where, "sticks out of its box", spilled)
            lead = page.evaluate("""() => { const s = e => getComputedStyle(e), p = document.querySelector('main .lede');
              return p && [parseFloat(s(p).fontSize) / parseFloat(s(document.body).fontSize), parseFloat(s(p).marginTop)]; }""")
            assert not lead or lead[0] > 1 and lead[1] > 10, (where, "the first paragraph looks like any other: its size and the space above it", lead)
            touching = page.evaluate("""[...document.querySelectorAll('.btn + .btn')].filter(b => {
              const a = b.previousElementSibling.getBoundingClientRect(), r = b.getBoundingClientRect();
              return a.width && r.width && r.left - a.right < 8 && r.top - a.bottom < 8; }).map(b => b.textContent.trim())""")
            assert not touching, (where, "two buttons touch", touching)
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


PIXELS = """const read = async png => {
    const i = await createImageBitmap(new Blob([Uint8Array.from(atob(png), c => c.charCodeAt(0))], { type: 'image/png' }));
    const g = Object.assign(document.createElement('canvas'), { width: i.width, height: i.height }).getContext('2d');
    g.drawImage(i, 0, 0);
    return g.getImageData(0, 0, i.width, i.height); };
"""
#: How well a focus ring stands out: every point it changes, against the same point without it. The middle one counts.
RING = "async pair => { " + PIXELS + """
  const light = (d, i) => { const [r, g, b] = [0, 1, 2].map(k => { const v = d[i + k] / 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const [x, y] = (await Promise.all(pair.map(read))).map(i => i.data), all = [];
  for (let i = 0; i < x.length; i += 4) if ([0, 1, 2].some(k => Math.abs(x[i + k] - y[i + k]) > 8)) {
    const [p, q] = [light(x, i), light(y, i)];
    all.push((Math.max(p, q) + 0.05) / (Math.min(p, q) + 0.05));
  }
  return all.length < 40 ? 1 : all.sort((a, b) => a - b)[all.length >> 1];
}"""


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

    def add_money(self, text):
        """The account details, then the number on its own, to copy."""
        def answered():
            said = [" ".join(m.split()) for m in self.thread.locator(".msg:not(.dots)").all_inner_texts()[-2:]]
            return (len(said) == 2 and all(w in said[0] for w in ("Add money to your wallet", "8137025496", "Wema Bank"))
                    and re.fullmatch(r"(Zitch: )?8137025496 \d+:\d\d [AP]M", said[1]))
        self.page.fill(".wa-bar input", text)
        self.page.press(".wa-bar input", "Enter")
        until(f"the account details and then the number, for {text!r}", answered)

    def button(self, label):
        # Not while the chat still glides: Playwright would then scroll the page itself to get at the button.
        self.page.evaluate("""async () => { const wa = document.querySelector('#chat .wa');
          const place = () => { const r = [...wa.querySelectorAll('.wa-thread .msg')].pop().getBoundingClientRect(); return [r.top, r.bottom, wa.className].join(); };
          for (let was = '', still = 0; still < 4;) { await new Promise(r => setTimeout(r, 40)); still = place() === was ? still + 1 : 0; was = place(); } }""")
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
        self.page.wait_for_timeout(400)  # a person reads first: a faster press is the second one of a double tap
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
        drawn = self.page.evaluate("""rows => { const c = [...document.querySelectorAll('.wa-thread canvas')].pop(), g = c.getContext('2d'), k = c.width / 1107;
          const dark = y => { const d = g.getImageData(700 * k, (y - 26) * k, 302 * k, 42 * k).data; let n = 0;
            for (let i = 0; i < d.length; i += 4) if (d[i] + d[i + 1] + d[i + 2] < 330) n++; return n / k / k; };
          return [c.height / k, ...rows.map(dark)]; }""", rows)
        assert abs(drawn[0] - height) < 3 and min(drawn[1:]) > 150, f"receipt height and ink on rows {rows}: {drawn}"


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
        "account details": ("My account details",),
        "help": ("Zitch help & information", "customer support 24/7: https://wa.me/2349062831750"),
        "Hi": ("what would you like to do?", "10.", "My saved people", "11.", "Reset PIN"),
    }
    for text, wanted in rows.items():
        c.say(text, *wanted)
    for text in ("add money", "account", "account number"):
        c.add_money(text)
    support = set(re.findall(r"customer support 24/7: https://wa\.me/(\d+)", c.thread.inner_text()))
    assert support == {"2349062831750"}, ("the bot has one number for customer support", support)
    links = {tuple(x) for x in c.thread.locator("a.lnk").evaluate_all("a => a.map(e => [e.textContent, e.getAttribute('href')])")}
    assert links == {("https://zitch.ng", "#top"), ("https://wa.me/2349062831750",) * 2}, links
    # A button under a message is an answer: WhatsApp sends its words, and quotes the message.
    c.say("limits", "Your verification", "Later")
    c.button("Later")
    until("an answer that quotes the message", lambda: page.locator(".msg.out .q").count() == 1)
    c.hears("No problem. Reply 8 whenever you want to continue upgrading.")
    answer = c.thread.locator(".msg.out").last.inner_text()
    assert "Your verification" in answer and "Later" in answer and "Tier 1" in answer, answer

    # Pay with the PIN.
    c.say("send 5k to Ada", "Use PIN")
    c.button("Use PIN")
    c.form("Confirm payment", "₦5,000.00", "To: ADA OBI", "Account: GTBank · 0142867395", "Bank fee: ₦10.75", "Total: ₦5,010.75", "PIN")
    c.go("✅ Successful", "₦5,000.00 sent to ADA OBI · GTBank 0142867395. Receipt sent to your chat.")
    c.go()
    money -= Decimal("5010.75")
    c.balance(money)
    drawn = page.evaluate("""() => { const c = [...document.querySelectorAll('.wa-thread canvas')].pop();
      const k = c.width / 1107, d = c.getContext('2d').getImageData(150 * k, 220 * k, 800 * k, 100 * k).data; let dark = 0;
      for (let i = 0; i < d.length; i += 4) if (d[i] + d[i + 1] + d[i + 2] < 90) dark++; return dark / k / k; }""")
    assert drawn > 3000, f"the amount is missing from the receipt ({drawn})"
    # As on a phone: the button is used up, WhatsApp says the form was sent, and then the receipt and the balance arrive.
    end = page.locator(".wa-thread .msg").evaluate_all("m => m.slice(-4).map(x => x.innerText.replace(/\\s+/g, ' '))")
    assert ["Use PIN" in end[0], "Use PIN Response sent 9:41 AM View response" in end[1], "Transfer receipt ₦5,000.00 to ADA OBI" in end[2]] == [True] * 3, end
    used = page.locator(".wa-thread .bub-btn", has_text="Use PIN").last
    assert used.get_attribute("aria-disabled") == "true", "a paid request can be paid again"
    page.locator(".wa-thread .bub-view").last.click()
    c.form("✅ Successful", "₦5,000.00 sent to ADA OBI")
    c.go()
    assert re.match(r"Zitch:\s*💰 Your Zitch balance is now " + naira(money), c.last()), c.last()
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
    for wrong in ("5k", "5.5.5", "-50"):
        c.sheet.locator("[name=amount]").fill(wrong)
        c.go("⚠️ Enter the amount as a number, e.g. 5000.")
        c.sheet.locator("[name=amount]").fill("20.50")
        c.go("⚠️ Minimum transfer is NGN 50.")
    c.sheet.locator("[name=amount]").fill("60000")
    c.go("⚠️ This exceeds your Tier 1 limit of ₦30,000. Upgrade your KYC to send more.")
    c.sheet.locator("[name=amount]").fill("500")
    c.sheet.locator("[name=note]").fill("<b>Lunch</b>")
    c.go("Note: <b>Lunch</b>", "Total: ₦510.75")
    page.keyboard.press("Escape")
    until("Escape closes the form", lambda: page.locator(".sheet").count() == 0)

    # The menu, typed and tapped.
    for item, wanted in {"1": "Your Zitch balance is", "2": "Send money", "3": "Airtime / Data", "4": "Pay a bill", "5": "Exam PINs are not available right now.",
                         "7": "My account details", "8": "up to ₦30,000.00 a day", "9": "Balance: ",
                         "scan": "Scan a payment code", "10": "My saved people", "11": "Reset your PIN", "I forgot my pin": "Reset your PIN"}.items():
        c.say("menu", "what would you like to do?")  # with a card open, a number is an answer to that card
        c.say(item, wanted)
    c.say("menu", "what would you like to do?")
    c.add_money("6")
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
    c.say("482615", "Please don't type your PIN here. Delete that message.")
    c.say("send 2k to Zainab", "This page knows four people: Ada, Chinedu, Kemi and Tunde.")
    c.say("what is love", "Sorry, I didn't get that.")
    c.say("cancel", "Okay, cancelled.")
    c.say("help", "Zitch help & information", "https://wa.me/2349062831750")
    c.say("<img src=x onerror=alert(1)>", "Sorry, I didn't get that.")
    assert page.locator('.wa-thread img[src="x"]').count() == 0
    c.say("send 1k to Ada", "Use PIN")
    c.say("2k airtime", "₦2,000.00 MTN airtime")
    shot(page, "chat-end")
    close(page)

    # A double tap is one press. It never presses the button of the page that comes next as well, least of all the one that pays.
    for motion in ("no-preference", "reduce"):
        page = visit(browser, "/", 1280, 900, reduced_motion=motion)
        c = Chat(page)
        c.say("send money", "Send money", "secure form")
        c.button("Send money")
        c.form("Account number")
        had = page.evaluate("Zitch.account.balance")
        page.wait_for_timeout(400)
        c.sheet.locator(".cta").dblclick()
        c.form("Confirm payment", "To: ADA OBI")
        until("the PIN is filled in", lambda: c.sheet.locator(".cta:not([aria-disabled=true])").count() == 1)
        page.wait_for_timeout(700)
        assert "Confirm payment" in c.sheet.inner_text() and page.evaluate("Zitch.account.balance") == had, f"a double tap paid (motion: {motion})"
        c.go("✅ Successful")
        assert round(had - page.evaluate("Zitch.account.balance"), 2) == 5010.75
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
def talk(browser):
    """What was said before counts, as with the real bot: an open payment, a list to choose from, half an answer to a card."""
    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    c = Chat(page)
    c.balance("337797.87")
    before = lambda: c.thread.locator(".msg.in").nth(-2).inner_text()  # noqa: E731  what the bot said just before its last message

    # A payment on its card is still open until it is paid, cancelled or left.
    waits = ("🔐 Your payment is still waiting. Tap Use PIN on the secure screen I sent to enter your PIN - it stays private and never appears in this chat.",
             'Reply "cancel" to drop it, or send different account details to pay someone else.')
    c.say("send 5k to Ada", "Use PIN")
    for text in ("yes", "👍", "ok thanks"):
        c.say(text, *waits)
    c.say("482615", "Confirm payment", "Please don't type your PIN here. Delete that message.", "₦5,000.00", "ADA OBI", "Use PIN")
    c.say("go ahead", "Confirm payment", "₦5,000.00", "ADA OBI")
    c.say("no", "Okay - I've cancelled that payment. Nothing was sent.")
    c.button("Use PIN")
    c.form("Done", "This request has ended. Check the chat for its outcome, or start again there.")
    c.go()
    c.say("send 1k to Ada", "Use PIN")
    c.say("2k airtime", "₦2,000.00 MTN airtime")
    assert "Okay - leaving that payment unconfirmed." in before(), before()
    c.thread.locator(".bub-btn", has_text="Use PIN").nth(-2).click()
    c.form("This request has ended.")
    c.go()
    c.button("Use PIN")
    c.form("Confirm payment", "₦2,000.00", "Airtime: MTN")
    c.go("✅ Successful")
    c.go()
    c.balance("335797.87")
    c.say("cancel", "Okay, cancelled.")

    # Small talk, and codes.
    for text in ("ok", "👍", "thanks!", "Thank you", "cool"):
        c.say(text, '👍 Reply "menu" whenever you need anything.')
    for text in ("good morning", "Hello!", "hey there", "start"):
        c.say(text, "what would you like to do?")
    for text in ("482615", "48 26 15", "*4826*"):
        c.say(text, "Please don't type your PIN here. Delete that message.")
    c.say("stop", "Done - you're unsubscribed from Zitch promotions.")
    c.say("5", "Exam PINs are not available right now. Your wallet has not been debited.")
    c.say("example", "Sorry, I didn't get that.")
    c.say("I want to go to lagos", "Sorry, I didn't get that.")
    c.say("send 2k to Zainab", "This page knows four people: Ada, Chinedu, Kemi and Tunde. Try “3k to Kemi”.")
    for text in ("3k to Kemi", "2186540397 zenith 3000"):
        c.say(text, "Confirm payment", "KEMI BALOGUN", "₦3,000.00")
        c.say("cancel", "Okay, cancelled.")
    c.say("send 5k to Ada and 2k to Kemi", "One person at a time on this page.")
    c.say("1k airtme", "₦1,000.00 MTN airtime")
    c.say("cancel", "Okay, cancelled.")
    c.say("upgrade", "Your verification", "Upgrade to Tier 2")
    c.say("change my pin", "Reset your PIN", "Confirm it's you, then choose your new PIN - all on the secure screen.")
    c.button("Reset PIN")
    c.hears("In a real chat, this opens a secure screen for your new PIN.")
    c.say("مرحبا 5000", "Sorry, I didn't get that.")
    way = c.thread.locator(".msg.out .tx").last.evaluate("e => getComputedStyle(e).direction")
    assert way == "rtl", f"an Arabic message runs {way}"

    # An answer in pieces.
    c.say("send money", "Send money", "secure form")
    c.say("0142867395", "💸 Got it. Now send the amount", 'fill the secure Send money form above. Reply "cancel" to stop.')
    c.say("5k", "Confirm payment", "Send ₦5,000.00 to", "ADA OBI")
    c.say("cancel", "Okay, cancelled.")
    c.say("airtime", "Airtime / Data", "secure form")
    c.say("ok", "📱 Got it. Tell me the amount and the phone number")
    c.say("500", "₦500.00 MTN airtime", "09062831750 (you)")
    c.say("cancel", "Okay, cancelled.")
    c.say("send money", "secure form")
    c.say("balance", "Your Zitch balance is ₦335,797.87.")
    assert "Okay - leaving that transfer." in before(), before()
    c.say("10", "My saved people")
    c.say("2", "In a real chat, this renames or removes someone.")
    c.say("menu", "what would you like to do?")
    c.say("data", "Airtime / Data")
    c.say("data for me", "Which plan?")
    c.say("yes", 'Reply with a plan number from the list, or "cancel".')
    c.say("send 1k to Ada", "Confirm payment", "ADA OBI")
    assert "Okay - leaving that. Starting the new one." in before(), before()
    c.say("cancel", "Okay, cancelled.")

    # The bot reads a message before it answers, and then every message before it has been read as well.
    until("every message is read", lambda: page.evaluate("[...document.querySelectorAll('.wa-thread .msg.out .tk')].every(t => t.classList.contains('read'))"))
    # Somebody who hears the chat is told who says what.
    said = page.locator(".wa-thread .msg").evaluate_all("m => m.map(x => [x.classList.contains('out'), x.textContent.slice(0, 7)])")
    assert all(text.startswith("You: " if out else "Zitch: ") for out, text in said), said

    # Forms: the network a number belongs to, the bank an account is with, and the quick amounts.
    c.say("airtime", "Airtime / Data")
    c.button("Buy airtime or data")
    c.form("Phone number")
    field = lambda name: c.sheet.locator(f"[name={name}]")  # noqa: E731
    field("amount").fill("2000")
    assert field("quick").evaluate_all("q => q.filter(r => r.checked).map(r => r.value)") == ["2000"], "the amount is typed, and its button is not marked"
    field("amount").fill("700")
    assert field("quick").evaluate_all("q => q.filter(r => r.checked).length") == 0, "another amount than the one typed is marked"
    field("amount").fill("5k")
    c.go("⚠️ Enter the amount as a number, e.g. 500.")
    field("amount").fill("700")
    field("phone").fill("08051234567")
    c.go("⚠️ 08051234567 looks like a GLO number, but MTN is selected. Change the network, or tap Continue again to keep MTN.")
    c.go("Confirm payment", "Airtime: MTN", "Phone: 08051234567")
    page.keyboard.press("Escape")
    until("the form closes", lambda: page.locator(".sheet").count() == 0)
    c.say("send money", "secure form")
    c.button("Send money")
    c.form("Account number")
    field("account").fill("1047382956")
    assert field("bank").input_value() == "Access Bank", field("bank").input_value()
    field("account").fill("1234567890")
    assert field("bank").input_value() == "", "a bank is named for an account nobody knows"
    c.go("This page knows four accounts, for example 0142867395 (Ada) and 1047382956 (Chinedu).")
    field("account").fill("1047382956")
    c.go("Confirm payment", "To: CHINEDU EZE", "Access Bank · 1047382956")
    corner = c.sheet.locator(".sheet-top button")
    assert corner.get_attribute("aria-label") == "Back"
    c.go("✅ Successful")
    assert corner.get_attribute("aria-label") == "Close the form", "nothing is left to go back to"
    c.go()
    close(page)

    # Electricity or cable TV: the form opens on what was asked for.
    page = visit(browser, "/", 390, 844, reduced_motion="reduce", has_touch=True, is_mobile=True)
    c = Chat(page)
    c.say("dstv", "On this page, it carries on in the form. Tap Pay a bill.")
    c.button("Pay a bill")
    c.form("Which bill?")
    assert c.sheet.locator("[name=bill]:checked").get_attribute("value") == "cable"
    page.keyboard.press("Escape")
    until("the form closes", lambda: page.locator(".sheet").count() == 0)
    # Somebody who is reading further up keeps their place when the phone is turned. At the end, the end stays in sight.
    at = lambda: page.locator(".wa-thread").evaluate("e => [e.scrollTop, e.scrollHeight - e.clientHeight - e.scrollTop]")  # noqa: E731
    for up in (400, 0):
        page.locator(".wa-thread").evaluate("(e, up) => { e.scrollTop = e.scrollHeight - e.clientHeight - up; }", up)
        page.wait_for_timeout(200)
        page.set_viewport_size({"width": 844, "height": 390})
        page.wait_for_timeout(400)
        assert (at()[1] > 100) == (up > 0) and (up or at()[1] < 2), (up, "when the phone is turned, the chat jumps", at())
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(400)
    close(page)

    # Words typed before the chat's script has arrived stay in the box.
    page, held = visit(browser, "/", 1280, 900, reduced_motion="reduce"), []
    page.route("**/chat.js*", lambda route: held.append(route))
    page.reload(wait_until="commit")
    page.fill(".wa-bar input", "balance")
    until("the chat's script is asked for", lambda: held)
    assert not page.locator(".wa-thread.live").count(), "the script was not held back"
    held[0].continue_()
    until("the chat works", lambda: page.locator(".wa-thread.live").count() == 1)
    assert page.locator(".wa-bar input").input_value() == "balance", "what was typed early is gone"
    page.press(".wa-bar input", "Enter")
    c = Chat(page)
    c.hears("Your Zitch balance is ₦337,797.87.")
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
        if net != "1":
            c.go(f"looks like an MTN number, but {label} is selected.", f"tap Continue again to keep {label}.")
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
    assert "Okay - leaving that payment unconfirmed." in c.thread.inner_text()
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
    c.sheet.locator("[name=amount]").fill("18450.75")
    c.go("❌ Not completed", today)
    c.go()
    close(page)


#: Two rows of the app's Recent transfers.
ADA, KEMI = "ADA OBI GTBank · 0142867395", "KEMI BALOGUN Zenith Bank · 2186540397"


def both(browser, width=1280, height=900, at="/", **options):
    """The page with both of its phones."""
    page = visit(browser, at, width, height, **{"reduced_motion": "reduce", **options})
    return page, Chat(page), App(page)


@group
def together(browser):
    """The two phones on one account: one pays while the other is in the middle of something."""
    # ---- the chat pays while the app's PIN sheet is open: the day's limit is asked again, and nothing more is paid
    page, c, a = both(browser)
    a.tap("Transfer")
    a.tap(KEMI)
    a.fill("Amount", "20000")
    page.keyboard.press("Enter")
    a.tap("Continue")
    a.tap("Pay ₦20,076.88")
    c.say("send 15k to Ada", "Use PIN")
    c.button("Use PIN")
    c.go("✅ Successful")
    c.go()
    had = a.balance()
    a.stand()
    a.pin()
    a.on("note", "Error", "₦10,000 left today")
    assert a.balance() == had, "a payment that was refused took money"
    a.tap(a.lit("OK"))
    a.on("send")
    close(page)

    # ---- a payment made in the app stays when the visitor then takes over from the chat's film
    page, c, a = both(browser, reduced_motion="no-preference")
    page.wait_for_timeout(700)  # the film has begun, and stands still while the chat is out of sight
    a.stand()
    for name in ("Airtime", "₦2,000", "Continue", "Pay ₦2,000"):
        a.tap(name)
    a.pin()
    a.on("receipt")
    a.tap("Back to home")
    had = a.balance()
    page.evaluate("scrollTo({ top: 0, behavior: 'instant' })")
    c.say("balance", f"Your Zitch balance is {naira(had)}.")
    assert a.balance() == had and a.recent()[0].startswith("Airtime - MTN"), ("the payment made in the app is gone", a.balance(), had, a.recent())
    close(page)

    # ---- the app uses up the day's limit before the film has paid: the film says so, the chat still answers, and nothing is wiped
    page, c, a = both(browser, at="/#app", reduced_motion="no-preference")
    page.wait_for_timeout(500)
    a.stand()
    a.tap("Transfer")
    a.tap(KEMI)
    a.fill("Amount", "28000")
    page.keyboard.press("Enter")
    a.tap("Continue")
    a.tap("Pay ₦28,076.88")
    a.pin()
    a.on("receipt")
    a.tap("Back to home")
    had = a.balance()
    page.evaluate("scrollTo({ top: 0, behavior: 'instant' })")
    until("the film says that the limit is used up", lambda: "₦2,000 left today" in c.last(), 20)
    until("the film is over", lambda: page.locator("[data-play] span").inner_text() == "Play again")
    c.say("balance", f"Your Zitch balance is {naira(had)}.")
    close(page)

    # ---- a payment that the visitor leaves while it goes through is not made
    page, c, a = both(browser, reduced_motion="no-preference")
    had = a.balance()
    for name in ("Airtime", "₦500", "Continue", "Pay ₦500"):
        a.tap(name)
    a.pin()
    until("the payment goes through", lambda: "Authorizing" in a.text())
    page.locator("#tab-send").click()
    page.wait_for_timeout(2300)
    a.on("home")
    assert a.balance() == had, "a payment that was left went through"
    close(page)

    # ---- what the chat pays reaches the screen that is open; a hidden balance stays hidden; a note is only text
    page, c, a = both(browser)
    had = a.balance()
    a.tap("Hide balance")
    a.tap("Transfer")
    a.tap(ADA)
    a.tap("Add a note")
    a.fill("Note (optional)", "Rent <b>x</b>")
    page.keyboard.press("Enter")
    c.say("bill", "Pay a bill")
    c.button("Pay a bill")
    c.form("Which bill?")
    for then in ("Your meter", "How much?", "Total: ₦5,100.00", "✅ Successful"):
        c.go(then)
    c.go()
    a.stand()
    a.on("send", f"Balance: {naira(had - 5100)}")
    a.tap("Continue")
    a.on("confirm", f"Available {naira(had - 5100)}")
    a.tap("Pay ₦5,010.75")
    a.pin()
    a.on("receipt", "Note Rent <b>x</b>")
    says = lambda: a.top.locator(".za-tell").inner_text()  # noqa: E731
    paid = says()
    a.tap("Back to home")
    a.on("home")
    assert a.za.locator(".za-bal").inner_text().strip() == "₦ ••••••", "paying shows the balance that was hidden"
    a.tap("Show balance")
    assert a.balance() == had - 5100 - Decimal("5010.75")
    # Opened from Home, the receipt says the same as right after paying.
    a.tap(a.top.locator(".za-txn").first)
    a.on("receipt")
    assert says() == paid, f"one payment has two receipts: {paid!r} {says()!r}"
    # And a payment from the chat has the chat's own token and reference in the app.
    a.tap("Go back")
    a.tap(a.top.locator(".za-txn", has_text="Electricity").first)
    a.on("receipt", "TOKEN 4821 0937 5520 1846 7713", page.evaluate("Zitch.account.past.find(p => p.kind === 'electricity').of.receipt.slice(-1)[0]"))
    close(page)


@group
def anyhow(browser):
    """The app phone in other hands: quicker than its answers, with pasted numbers, a press on small words, a keyboard."""
    # ---- somebody is picked while the name of a typed account number is still on its way: the money goes to the one on the card
    page, c, a = both(browser)
    for number in ("2186540397", "1234567890"):
        a.tap("Transfer")
        a.fill("Account number", number)
        page.keyboard.press("Enter")
        a.tap(ADA)
        page.wait_for_timeout(1000)
        a.on("send", "ADA OBI")
        a.tap("Continue")
        a.on("confirm", "To ADA OBI", "Account 0142867395")
        page.keyboard.press("Escape")
        a.tap("Go back")
        a.on("home")

    # ---- searching, the saved people, a bank from the long list, and what is pasted the way it was written down
    a.tap("Transfer")
    a.tap("Search by name or account")
    a.fill("Search by name or account", "kemi")
    names = a.top.locator(".za-list:visible button b")
    assert names.all_inner_texts() == ["KEMI BALOGUN"], names.all_inner_texts()
    page.keyboard.press("Enter")
    a.tap("Saved beneficiaries")
    a.on("send", "No saved beneficiaries yet")
    a.fill("Account number", "2186540397")
    page.keyboard.press("Enter")
    a.on("send", "✓ KEMI BALOGUN")
    for bank, says in (("GTBank", "Couldn't verify this account at that bank."), ("Zenith Bank", "✓ KEMI BALOGUN")):
        a.tap("Select bank")
        a.tap(bank)
        a.on("send", says)
        assert a.field("Bank").get_attribute("placeholder") == bank or a.field("Bank").input_value() == bank, bank

    def paste(name, text):
        box = a.field(name)
        a.tap(box)
        box.press("Control+a")
        page.evaluate("text => document.execCommand('insertText', false, text)", text)
        page.keyboard.press("Enter")
        return box.input_value()

    for text, sum_ in (("₦5,000", "5000"), ("NGN 12,500.50", "12500.50"), (" 5000 ", "5000"), ("₦ 1,000,000", "1000000")):
        got = paste("Amount", text)
        assert got.replace(",", "") == sum_, (text, got)
    a.tap("To Zitch")
    a.fill("Zitch tag or phone", "constructor")
    page.keyboard.press("Enter")
    a.tap("Confirm recipient")
    a.on("note", "Not found", "No Zitch user with that detail.")
    a.tap("OK")
    a.tap("Go back")
    a.tap("Airtime")
    a.tap("Recent numbers")
    a.on("airtime", "Use another number")
    a.tap("Use another number")
    for text in ("+234 805 123 4567", "2348051234567", "08051234567", "8051234567", "(0805) 123-4567"):
        got = paste("Phone number", text)
        assert got.replace(" ", "") == "08051234567", (text, got)
    a.tap("Go back")

    # ---- a meter's bad news comes over the meter's own screen only
    a.tap("Electricity")
    a.on("light", "WILLIAM ADEYEMI")
    a.fill("Meter number", "12345678901")
    page.keyboard.press("Enter")
    a.tap("Go back")
    page.wait_for_timeout(1500)
    a.on("home")
    a.tap("Electricity")
    side = a.top.locator(".za-side").first
    a.tap("Scroll to see more discos")
    until("the row of discos moves on", lambda: side.evaluate("e => e.scrollLeft") > 50)
    a.tap("Go back")

    # ---- one press is enough on a small button in the line under the amount, also while the cursor is still in another box
    for way, box, text, amount in ((("Electricity", "Eko (EKEDC)"), "Meter number", "1234", "Amount"), (("Transfer",), "Account number", "1234", "Amount"),
                                   (("Airtime",), "Phone number", "0803", "Or enter amount")):
        for name in way:
            a.tap(name)
        a.fill(amount, "400000")
        page.keyboard.press("Enter")
        a.on(a.top.get_attribute("data-screen"), "Insufficient balance")
        a.fill(box, text)
        page.wait_for_timeout(450)
        link = a.top.get_by_role("button", name="Add money")
        link.evaluate("e => e.scrollIntoView({ block: 'center', behavior: 'instant' })")
        page.wait_for_timeout(80)
        r = link.bounding_box()
        assert page.evaluate("([x, y]) => !!document.elementFromPoint(x, y).closest('.za-link')", [r["x"] + r["width"] / 2, r["y"] - 5]), "the small words have no wider place to press"
        page.mouse.move(r["x"] + r["width"] / 2, r["y"] + r["height"] / 2)
        page.mouse.down()
        page.wait_for_timeout(90)
        page.mouse.up()
        a.on("add")
        a.tap("Go back")
        a.tap("Go back")
        a.on("home")
    close(page)

    # ---- the keyboard stays in the phone, and brings the pad back
    page, c, a = both(browser)
    where = lambda: page.evaluate("""() => { const e = document.activeElement;
      return [!!e.closest('.za [data-screen]:not([inert])'), e.getAttribute('aria-label') || e.innerText || e.className]; }""")  # noqa: E731
    a.top.locator(".za-txn").first.press("Enter")
    a.on("receipt")
    page.keyboard.press("Escape")
    a.on("home")
    assert where()[0], ("after a receipt from Home", where())
    a.top.get_by_role("button", name="History", exact=True).press("Enter")
    a.on("history")
    a.top.get_by_role("button", name="Home", exact=True).press("Enter")
    a.on("home")
    assert where()[0], ("after Home in the bar", where())
    a.tap("Transfer")
    box, pad = a.field("Account number"), a.za.locator(".za-pad:not([inert])")
    a.fill("Account number", "123")
    page.keyboard.press("Enter")
    assert where() == [True, "Account number"], ("after Enter in a box while Continue is not ready", where())
    until("the pad has gone", lambda: pad.count() == 0)
    a.tap(box)
    until("a press on the box brings the pad back", lambda: pad.count() == 1)
    page.keyboard.press("Enter")
    # Choices have a name, and arrow keys go through them, as in any app.
    groups = a.top.locator("[role=radiogroup]")
    assert all(groups.evaluate_all("l => l.map(e => e.getAttribute('aria-label') || e.getAttribute('aria-labelledby'))")), "a group of choices without a name"
    a.top.get_by_role("radio", name="To Bank").focus()
    page.keyboard.press("ArrowRight")
    assert where() == [True, "To Zitch"] and a.top.get_by_role("radio", name="To Zitch").get_attribute("aria-checked") == "true", where()
    page.keyboard.press("ArrowRight")
    assert a.top.get_by_role("radio", name="To Bank").get_attribute("aria-checked") == "true", where()
    a.tap(ADA)
    a.tap("Continue")
    # What lies around the phone can still be used, so nothing may say that it cannot.
    assert not page.locator("#app [aria-modal]").count(), "a sheet in the phone says that the rest of the page is closed"
    a.tap("Pay ₦5,010.75")
    assert a.top.locator(".za-sub").get_attribute("aria-live") == "polite", "a screen reader does not hear that the payment goes through"
    close(page)


@group
def anywhere(browser):
    """The app phone on other screens: narrow, low, in high contrast, with very large letters, or without its script."""
    # ---- the visitor's own colours (Windows high contrast): a screen hides the one below, and what is chosen is marked
    page, c, a = both(browser, forced_colors="active")
    ground = "e => getComputedStyle(e).backgroundColor"
    a.tap("Transfer")
    assert not a.top.evaluate(ground).endswith(", 0)"), "Home shows through the screen above it"
    ways = a.top.get_by_role("radio")
    marked = "e => { const s = getComputedStyle(e); return [s.backgroundColor, s.borderTopWidth, s.borderTopColor, s.outlineStyle].join(); }"
    assert ways.nth(0).evaluate(marked) != ways.nth(1).evaluate(marked), "nothing marks the way that is chosen"
    a.tap(ADA)
    a.tap("Continue")
    a.tap("Pay ₦5,010.75")
    a.pin("12")
    dots = a.top.locator(".za-dots i")
    assert dots.nth(0).evaluate(ground) != dots.nth(5).evaluate(ground), "nothing shows how many digits are in"
    close(page)

    # ---- on every screen all of the text is on the phone's screen, and choosing another payment moves nothing on the page
    past = """() => { const za = document.querySelector('#app .za'), z = za.getBoundingClientRect(), s = [...za.querySelectorAll(':scope > [data-screen]:not([inert])')].pop();
      return [...s.querySelectorAll('b, p, small, h3, button, input')].filter(e => { const r = e.getBoundingClientRect();
        return r.width && !e.closest('.za-side') && (r.left < z.left - 1 || r.right > z.right + 1); }).map(e => e.textContent.slice(0, 40)); }"""
    for width, height in ((320, 640), (768, 1024), (1280, 900)):
        page, c, a = both(browser, width, height, has_touch=width < 700)
        place = lambda: page.locator("#app, #app h2, #app .tabs, #app .phone-in").evaluate_all(  # noqa: B023, E731
            "l => l.map(e => { const r = e.getBoundingClientRect(); return [r.top + scrollY, r.height].map(Math.round); })")
        was = place()
        for tab in ("airtime", "light", "send"):
            page.locator(f"#tab-{tab}").click()
            page.wait_for_timeout(60)
            assert place() == was, f"choosing {tab} moves the page at {width}px: {was} {place()}"
        a.stand()
        for name in (None, "Add Money", "Go back", "History", "Go back", "Airtime", "₦5,000", "Continue", "Pay ₦5,000", "Close", "Close", "Go back", "Electricity",
                     "Ikeja (IKEDC)", "₦10,000", "Continue", "Close", "Go back", "Transfer", "Select bank", "Close", KEMI, "Continue", "Pay ₦5,010.75", "pin", "Back to home"):
            if name == "pin":
                a.pin()
                a.on("receipt")
            elif name:
                a.tap(name)
            page.wait_for_timeout(40)
            assert not page.evaluate(past), (width, "after", name, "sticks out:", page.evaluate(past))
        # With the browser's letters set to twice their size everything stays inside the page.
        page.context.new_cdp_session(page).send("Page.setFontSizes", {"fontSizes": {"standard": 32, "fixed": 32}})
        page.wait_for_timeout(150)
        out = page.evaluate("""() => { const w = document.documentElement.clientWidth, wide = [...document.querySelectorAll('main :is(.btn, dd, dt, h2, h3, p), .tabs button, header :is(a, button)')]
            .filter(e => e.getClientRects().length && !e.closest('.phone, .stories') && getComputedStyle(e).visibility !== 'hidden' && e.getBoundingClientRect().right > w + 1);
          return [document.documentElement.scrollWidth - w, ...wide.map(e => e.textContent.trim().slice(0, 30))]; }""")
        assert out == [0], (width, "large letters stick out of the page", out)
        close(page)

    # ---- a low window: the phone never gets so small that nobody can read it
    for height in (500, 585, 900):
        page = visit(browser, "/", 1024, height, reduced_motion="reduce")
        wide = page.evaluate("document.querySelector('#app .phone-in').getBoundingClientRect().width")
        assert wide >= 239, (height, wide)
        close(page)

    # ---- a script that cannot be had: the section reads as it does without JavaScript
    for gone in ("app.js", "account.js"):
        for width, height in ((390, 844), (1280, 900)):
            context = browser.new_context(viewport={"width": width, "height": height}, reduced_motion="reduce")
            page = context.new_page()
            page.route(f"**/{gone}*", lambda r: r.abort())
            page.goto(BASE + "/")
            until(f"without {gone} all steps can be read at {width}px", lambda: page.locator("#app .app-steps li:visible").count() == 17)  # noqa: B023
            assert page.locator("#app .tabs").is_hidden() and not page.get_by_text("Tap the phone to try it.").is_visible(), (gone, width)
            context.close()


@group
def film(browser):
    """The payment that plays by itself, from the first letter to the receipt, and its controls."""
    page = visit(browser, "/", 1440, 900)
    c = Chat(page)
    up = lambda: page.locator(".kb").evaluate_all("k => k.filter(e => e.getBoundingClientRect().top < e.closest('.screen').getBoundingClientRect().bottom - 60).map(e => e.dataset.kb)")  # noqa: E731
    until("the keyboard comes up", lambda: up() == ["abc"])
    until("its keys light up", lambda: page.locator(".kb .dn").count() == 1)
    until("the film types its message", lambda: page.input_value(".wa-bar input").startswith("Send 5k"))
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
    assert not page.locator(".bub-sent .read").count(), "the bot does not mark a form's answer as read, until it reads a message after it"
    assert page.evaluate("Zitch.account.balance") == 337797.87, "the app does not know about the payment"
    assert sum(j[0] for j in jumped(page)) < 0.01, ("things jump while the payment plays", jumped(page))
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
    page.locator(".story").first.click()
    until("a short video opens", lambda: page.locator(".vid[open]").count() == 1)
    page.wait_for_timeout(150)
    before = messages()
    page.wait_for_timeout(900)
    assert messages() == before, "the film plays on behind a video"
    page.keyboard.press("Escape")
    until("the video closes", lambda: page.locator(".vid[open]").count() == 0)
    page.evaluate("scrollTo({ top: document.body.scrollHeight, behavior: 'instant' })")
    until("it is held off screen", lambda: page.locator("#chat.held").count() == 1)
    page.wait_for_timeout(150)
    before = messages()
    ticks = page.evaluate("""async () => { const real = window.setTimeout; let n = 0;
      window.setTimeout = (...a) => { n++; return real(...a); }; await new Promise(r => real(r, 900)); window.setTimeout = real; return n; }""")
    assert messages() == before, "the film plays where nobody can see it"
    assert ticks < 8, f"the film's clock keeps running where nobody can see it: {ticks} times in 0.9 seconds"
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
    colour = words.evaluate("e => { const c = getComputedStyle(e).color; e.style.setProperty('-webkit-text-fill-color', 'transparent', 'important'); return c; }")
    try:
        behind = page.screenshot(clip=words.evaluate(WORDS_BOX), animations="disabled")
    finally:
        words.evaluate("e => e.style.removeProperty('-webkit-text-fill-color')")
    return page.evaluate(STANDS_OUT, [base64.b64encode(behind).decode(), colour])


@group
def first(browser):
    """The first screen: the lagoon, the words, the videos and, on a computer, the whole phone. Nothing else is fetched."""
    # Laptops as people have them: about 130 pixels of the screen go to the browser and the taskbar.
    for width, height in ((360, 712), (412, 760), (390, 844), (700, 360), (844, 390), (932, 430), (820, 1180), (1024, 600), (1024, 768), (1280, 585), (1280, 720), (1366, 633),
                          (1440, 900), (1536, 730), (1920, 945), (2560, 1300)):
        page = visit(browser, "/", width, height, device_scale_factor=1 if width > 999 else 2)
        where = f"{width}x{height}"
        until("the photo is there", lambda: page.evaluate("document.querySelector('.talk-pic img').naturalWidth") > 0)
        box = lambda selector: page.locator(selector).first.bounding_box()  # noqa: E731
        for part in ("#h1", ".hero .btn-wa") if height > 380 else ():
            assert box(part)["y"] >= 60 and box(part)["y"] + box(part)["height"] < height, (where, part, box(part))
        caption, photo = box(".ctl"), box(".talk")
        below = [b for b in page.locator(".story").evaluate_all("s => s.map(e => { const r = e.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom]; })")
                 if b[0] < caption["x"] + caption["width"] and b[2] > caption["x"] and b[1] < caption["y"] + caption["height"] and b[3] > caption["y"]]
        assert not below, (where, "the words under the phone lie on the videos", caption, below)
        assert caption["y"] + caption["height"] <= photo["y"] + photo["height"] - 6, (where, "the words under the phone run off the photo", caption, photo)
        if width > 699:
            edge = page.evaluate("innerWidth - parseFloat(getComputedStyle(document.querySelector('.talk')).paddingRight)")
            assert caption["x"] + caption["width"] <= edge + 1, (where, "the words under the phone stick out past the margin", caption, edge)
        if height <= 600 and width < 1200:  # the photo is dark up to the edge here
            assert page.evaluate("getComputedStyle(document.querySelector('.top')).backgroundColor") == "rgb(255, 255, 255)", (where, "a grey band lies behind the menu")
        if height > 700:
            assert box(".story")["y"] + box(".story")["height"] < height, (where, "the videos are below the first screen", box(".story"))
        if width > 999:
            phone = box("#chat")
            assert phone["y"] >= 60 and phone["y"] + phone["height"] < height, (where, "the phone is cut off", phone)
            assert phone["x"] > box("#h1")["x"] + box("#h1")["width"], (where, "the phone covers the headline")
        photo = page.evaluate(r"""() => { const i = document.querySelector('.talk-pic img'), r = i.getBoundingClientRect();
          const file = i.currentSrc.split('/').pop(), shown = Math.max(r.width, r.height * i.naturalWidth / i.naturalHeight) * devicePixelRatio;
          return [file, +file.match(/-(\d+)\./)[1] / shown]; }""")
        assert "lagoon" in photo[0] and photo[1] > (0.9 if width > 999 else 0.7), (where, "the photo is not the lagoon, or is blurred", photo)
        assert width > 412 or height > 780 or "840" in photo[0], (where, "a small phone fetches a photo that is larger than it can show", photo)
        assert width not in (1536, 1920) or photo[1] < 1.1, (where, "a common computer screen fetches a photo that is larger than it can show", photo)
        got = page.evaluate("performance.getEntriesByType('resource').map(r => r.name.split('/').pop())")
        far = page.evaluate("""() => { const name = i => i.currentSrc.split('/').pop(), all = [...document.images].filter(i => i.currentSrc && !/ribbon/.test(i.src));
          const near = all.filter(i => i.getBoundingClientRect().top < innerHeight + 1400).map(name); return all.map(name).filter(n => !near.includes(n)); }""")
        extra = [n for n in got if ".mp4" in n or n in far]
        assert len([n for n in got if "lagoon" in n]) == 1 and not extra, (where, "pictures and videos nobody has reached yet", extra)
        # Every word on the photo can be read.
        for part, least in {"#h1": 3, ".lede": 4.5, ".hero-bank": 4.5, ".story": 4.5, ".ctl p": 4.5, ".ctl small": 4.5, ".top-nav a:nth-child(3)": 4.5, ".menu-btn": 4.5}.items():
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

    def measures(sizes):
        # Without movement a form still spends its first frame where it would have come from.
        page.evaluate("Promise.all(document.querySelector('#chat').getAnimations({ subtree: true }).map(a => a.finished.catch(() => 0))).then(() => 0)")
        for part, side, due in sizes:
            got = page.locator("#chat").locator(part).last.evaluate("""(e, side) => { const r = e.getBoundingClientRect();
              return side === 'top' ? r.top - e.closest('.screen').getBoundingClientRect().top : r[side]; }""", side) / dp
            assert abs(got - due) < 0.9, f"{part}: its {side} is {got:.1f}, WhatsApp's is {due}"

    def styles(wanted):
        for part, name, due in wanted:
            got = page.locator("#chat").locator(part).last.evaluate("(e, n) => getComputedStyle(e).getPropertyValue(n)", name)
            if isinstance(due, (int, float)):
                assert abs(float(got.replace("px", "")) / dp - due) < 0.3, f"{part}: {name} is {got}, WhatsApp's is {due} dp"
            else:
                assert got == due, f"{part}: {name} is {got}, WhatsApp's is {due}"

    # The box for a message has its green cursor, also while nobody types in it. With the real cursor in the box there is one, not two.
    cursor = lambda: page.locator(".wa-field").evaluate("e => getComputedStyle(e, '::after').content !== 'none'")  # noqa: E731
    assert cursor(), "the message box at rest has no cursor"
    page.focus(".wa-bar input")
    assert not cursor(), "two cursors in one box"
    # The small print of a receipt breaks up when the picture is shrunk by more than half.
    drawn, shown = page.locator(".wa-thread canvas").last.evaluate("c => [c.width, c.getBoundingClientRect().width * devicePixelRatio]")
    assert 1.9 < drawn / shown < 2.2 or drawn == 1107 < 2.2 * shown, f"the receipt is drawn {drawn} px wide and shown {shown:.0f} px wide"
    c.say("send 1k to Ada", "Use PIN")
    measures([(".screen", "height", 800), (".wa-head", "top", 36), (".wa-head", "height", 56), (".wa-head img", "width", 36),
              (".wa-field", "height", 48.2), (".wa-send", "width", 48), (".bub-card", "width", 261.5), (".bub-btn", "height", 48.85),
              (".bub-pic", "width", 276), (".bub-sent", "width", 249), (".sent", "height", 56), (".bub-view", "height", 45.5), (".msg.out .t", "height", 14)])
    styles([(".msg.in .bub", "font-size", 16), (".msg.in .bub", "line-height", 18.75), (".t", "font-size", 12), (".wa-head b", "font-size", 18),
            (".msg.out .bub", "background-color", "rgb(217, 253, 211)"), (".msg.in .bub", "background-color", "rgb(255, 255, 255)"),
            (".bub-f", "font-size", 16), (".bub-f", "line-height", 18.75), (".sent-w", "font-size", 16), (".sent-w", "line-height", 18.75),
            (".bub-btn", "color", "rgb(27, 135, 85)"), (".wa-send", "background-color", "rgb(29, 170, 97)"),
            (".wa", "background-color", "rgb(245, 241, 235)"), (".bub-view", "color", "rgb(13, 81, 204)")])
    assert page.evaluate("document.fonts.check('16px \"Zitch Chat\"', '₦5,000.00')"), "WhatsApp's own type did not load"
    assert re.fullmatch(r"\d\d?:\d\d [AP]M", page.locator(".t").last.inner_text().strip()), page.locator(".t").last.inner_text()
    assert page.locator(".in > .bub-pic").last.evaluate("e => getComputedStyle(e, '::before').backgroundColor") == "rgb(15, 163, 148)", "the tail of a receipt is not the receipt's colour"
    read = lambda: page.locator(".bub-sent").evaluate_all("a => a.map(b => !!b.querySelector('.read'))")  # noqa: E731
    assert read() == [True], ("once the bot has read a later message, a form's answer before it has been read as well", read())
    assert len(page.evaluate("""async () => { const i = new Image();
      i.src = getComputedStyle(document.querySelector('.wa')).backgroundImage.slice(5, -2); await i.decode();
      const g = Object.assign(document.createElement('canvas'), { width: i.naturalWidth, height: i.naturalHeight }).getContext('2d');
      g.drawImage(i, 0, 0);
      return [...new Set(new Uint32Array(g.getImageData(0, 0, i.naturalWidth, i.naturalHeight).data.buffer))]; }""")) == 2, "the wallpaper is one flat colour with lines of one other"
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
    page.mouse.move(5, 5)  # a button under the mouse has another colour
    measures([(".sheet", "top", 80), (".sheet .cta", "height", 40), (".sheet .pin", "height", 56), (".sheet-foot", "height", 121)])
    styles([(".sheet h3", "font-size", 23.4), (".sheet .txt", "font-size", 15.6), (".sheet .txt", "letter-spacing", 0.4),
            (".sheet .cap", "letter-spacing", "normal"), (".sheet .cta", "letter-spacing", "normal"), (".sheet .cta:not([aria-disabled=true])", "background-color", "rgb(29, 170, 97)")])
    shot(page, "look-form")
    c.go("Request status")
    assert page.locator(".sheet .learn svg").count() == 1, "the link out of the form has its small picture"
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
    assert "1.  💰  Check balance" in c.last(), ("the spaces the bot sends are lost", c.last())
    shot(page, "look-menu")
    # What is answered is quoted at its own size, with its lines and its bold words.
    c.say("data for me", "Which plan?")
    c.button("Choose a plan")
    c.form("Choose a plan")
    c.go()
    quote = page.locator(".q > span").last
    assert "\n" in quote.inner_text() and quote.locator("b").count() == 1, ("the quoted message lost its lines or its bold words", quote.inner_text())
    styles([(".q", "font-size", 16), (".q", "line-height", 18.75)])
    shot(page, "look-quote")
    # A tapped answer quotes the message it stands under.
    c.say("cancel", "Okay, cancelled.")
    c.say("8", "Your verification", "Tier 3 · Address")
    c.button("Later")
    c.hears("No problem.")  # a new message brings the chat to its end again
    line = quote.evaluate("q => [q.querySelector('.em'), q.querySelector('b')].map(e => { const r = e.getBoundingClientRect(); return r.top + r.height / 2; })")
    assert abs(line[0] - line[1]) / dp < 4, ("in the quoted message, the picture and the words after it are not on one line", line)
    # The round button that WhatsApp shows when the chat is scrolled up.
    down = page.get_by_role("button", name="Go to the last message")
    assert not down.is_visible(), "the button to the last message shows at the last message"
    page.locator(".wa-thread").evaluate("e => { e.scrollTop -= 300; }")
    until("a button to the last message", down.is_visible)
    spot, bar = down.bounding_box(), page.locator(".wa-field").bounding_box()
    assert abs((bar["y"] - spot["y"] - spot["height"]) / dp - 19) < 3, ("its place above the message box", spot, bar)
    down.click()
    until("it goes there", lambda: page.locator(".wa-thread").evaluate("e => e.scrollHeight - e.clientHeight - e.scrollTop < 2"))
    until("and leaves", lambda: not down.is_visible())
    close(page)
    # The clock and the icons beside it stand on one line, as wide as the phone is drawn.
    for width, height in ((390, 844), (820, 1180), (1280, 800), (1440, 900), (1920, 1080)):
        page = visit(browser, "/", width, height, reduced_motion="reduce", device_scale_factor=3)
        phone = page.locator("#chat .screen")
        phone.scroll_into_view_if_needed()
        box, middles = phone.bounding_box(), []
        for left, right in ((0.03, 0.2), (0.76, 0.98)):
            clip = {"x": box["x"] + box["width"] * left, "y": box["y"] + 2, "width": box["width"] * (right - left), "height": box["width"] * 34 / 360}
            middles.append(page.evaluate("async png => { " + PIXELS + """ const { data: d, width } = await read(png), rows = [];
              for (let i = 0; i < d.length; i += 4) if (d[i] + d[i + 1] + d[i + 2] < 330) rows.push(Math.floor(i / 4 / width));
              return [Math.min(...rows), Math.max(...rows)]; }""", base64.b64encode(page.screenshot(clip=clip)).decode()))
        apart = abs(sum(middles[0]) - sum(middles[1])) / 2 / 3 / (box["width"] / 360)
        assert apart < 1.3, f"at {width}px the icons of the phone hang {apart:.1f} dp from the line of its clock: {middles}"
        close(page)


#: How the form looked in the last moment before its number pad went down again.
PAD = """async () => {
  const wa = document.querySelector('#chat .wa'), frame = () => new Promise(r => requestAnimationFrame(r)), end = performance.now() + 9000;
  while (!wa.classList.contains('num-up')) { if (performance.now() > end) return null; await frame(); }
  let last;
  while (wa.classList.contains('num-up')) {
    const box = e => e.getBoundingClientRect(), dp = box(wa).width / 360, body = [...wa.querySelectorAll('.sheet-body')].pop(), top = box(body).top;
    const all = [...body.children].map(box).filter(r => r.height), pin = body.querySelector('.pin'), foot = box(wa.querySelector('.sheet-foot'));
    const button = wa.querySelector('.sheet .cta'), b = box(button), there = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2), mark = getComputedStyle(pin, '::before');
    last = { cut: all.filter(r => r.top < top - 0.5 && r.bottom > top + 1).length, air: (Math.min(...all.filter(r => r.bottom > top + 1).map(r => r.top)) - top) / dp,
      pin: (foot.top - box(pin).bottom) / dp, button: !!there && button.contains(there), filled: pin.querySelectorAll('.on').length,
      after: mark.content === 'none' ? null : (box(pin).left + parseFloat(mark.left) - box([...pin.querySelectorAll('i')].pop()).right) / dp };
    await frame();
  }
  return last;
}"""


def corners(page):
    """The phone's frame just outside the round lower corners of its screen: every pixel's brightness."""
    x, y, width, height, r = page.evaluate("""() => { const s = document.querySelector('#chat .screen'), b = s.getBoundingClientRect();
      return [b.x, b.y, b.width, b.height, parseFloat(getComputedStyle(s).borderTopLeftRadius)]; }""")
    clip = {"x": x, "y": y + height - r, "width": width, "height": r}
    return page.evaluate("""async ([png, w, r]) => { const i = new Image(); i.src = 'data:image/png;base64,' + png; await i.decode();
      const c = document.createElement('canvas'); c.width = i.width; c.height = i.height; const x = c.getContext('2d'); x.drawImage(i, 0, 0);
      const k = i.width / w, d = x.getImageData(0, 0, c.width, c.height).data, all = [];
      for (let py = 0; py < c.height; py++) for (let px = 0; px < c.width; px++) {
        const X = (px + .5) / k, side = X < w / 2 ? r - X : X - (w - r), n = 4 * (py * c.width + px);
        if (side > 0 && Math.hypot(side, (py + .5) / k) > r + 1.2) all.push(Math.round((d[n] + d[n + 1] + d[n + 2]) / 3)); }
      return all; }""", [base64.b64encode(page.screenshot(clip=clip)).decode(), width, r])


@group
def pad(browser):
    """The number pad leaves the whole of the amount, the PIN with its cursor, and the button in sight."""
    page = visit(browser, "/", 1440, 900)
    c = Chat(page)

    def pad_of(what, open_the_page):
        page.evaluate(f"() => {{ window.padded = ({PAD})(); }}")
        open_the_page()
        got = page.evaluate("padded")
        assert got and got["filled"] == 6, (what, "the PIN is not filled in on the number pad", got)
        assert got["cut"] == 0 and got["air"] > 5, (what, "the top line runs into the green line above it", got)
        assert got["pin"] >= 0, (what, "the button covers the PIN", got)
        assert got["button"], (what, "the button is gone while the number pad is up", got)
        assert got["after"] is not None and abs(got["after"]) < 1.5, (what, "the cursor is not behind the last dot", got)
        shot(page, "pad-" + what)
        c.go("Successful")
        c.go()
        c.hears("Your Zitch balance is now")

    c.say("send 1k to Ada", "Use PIN")
    pad_of("transfer", lambda: c.button("Use PIN"))
    c.say("2k airtime", "Use PIN")
    pad_of("airtime", lambda: c.button("Use PIN"))
    c.say("bill", "Pay a bill")
    c.button("Pay a bill")
    c.form("Which bill?")
    c.go("Your meter")
    c.go("How much?")
    pad_of("electricity", lambda: c.go("Total:"))
    close(page)
    # The keyboards end where the screen does. In some windows Chrome let the photo through the phone's frame beside them.
    for width, height in ((1280, 585), (1686, 967)):
        page = visit(browser, "/", width, height)
        until("the payment starts by itself", lambda: len(page.input_value(".wa-bar input")) > 4, 20)
        rest = corners(page)
        until("the PIN is being typed", lambda: page.locator("#chat .num-up .pin .on").count() > 0, 20)
        now = corners(page)
        changed = sum(abs(a - b) > 12 for a, b in zip(rest, now))
        assert len(rest) == len(now) > 150 and changed < 4, (width, "something shines through the phone's frame", changed, "of", len(rest))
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
    capitals = lambda: page.locator(".kb.caps").count() == 1  # noqa: E731
    assert capitals(), "a phone starts a message with a capital letter"
    board.locator('[data-k="h"]').click()
    assert page.input_value(".wa-bar input") == "H" and not capitals(), "the first letter is a capital, the next is not"
    board.locator('[data-k="del"]').click()
    assert page.input_value(".wa-bar input") == "" and capitals(), "an empty message starts with a capital again"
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
    assert sum(j[0] for j in jumped(page)) < 0.01, ("things jump on a phone while the payment plays", jumped(page))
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

    until("the app marks what the chat paid", lambda: page.evaluate("ran.has('za-new')"))
    page.evaluate("document.addEventListener('animationstart', e => { if (e.animationName === 'za-glow') window.glows = e.target.closest('[data-screen]')?.dataset.screen; })")
    App(page).tap("Transfer")  # with the whole phone in view: its lights rest while less than half of it can be seen
    until("the next screen opens, and what to press there glows", lambda: page.evaluate("window.glows") == "send")
    # Then it rests. Whatever moves by itself stops within five seconds, so that nobody has to read beside it.
    # Only the small logo goes on: the owner wants it to. See "logo".
    page.wait_for_timeout(5000)
    still = "document.getAnimations().filter(a => a.playState === 'running').map(a => a.animationName || a.transitionProperty)"
    assert page.evaluate(still) == [], f"still moving after five seconds: {page.evaluate(still)}"
    page.locator(".story").first.click()
    until("a video shows that it is loading", lambda: page.evaluate("ran.has('vid-turn')"))
    page.keyboard.press("Escape")
    heights = page.evaluate("""async () => { const d = document.querySelector('.qa'), seen = new Set();
      d.querySelector('summary').click();
      for (let i = 0; i < 40; i++) { await new Promise(requestAnimationFrame); seen.add(Math.round(d.getBoundingClientRect().height)); }
      return seen.size; }""")
    assert heights > 2, f"answers jump open instead of sliding ({heights} heights)"  # closed, open, and something between them

    styles = "".join((SITE / f).read_text(encoding="utf-8") for f in ("site.css", "home.css", "app.css", "stories.css"))
    named, steps = set(re.findall(r"@keyframes ([\w-]+)", styles)), "".join(re.findall(r"@keyframes [\w-]+ \{((?:[^{}]*\{[^{}]*\})*)", styles))
    drawn = set(re.findall(r"([\w-]+):", steps)) - {"opacity", "transform", "rotate", "visibility"}
    assert not drawn, f"a slow phone has to draw every step of an animation of {drawn}"
    ran = set(page.evaluate("[...ran]"))
    # "late" only runs when chat.js has not: it is the fallback that shows the finished chat.
    assert named - {"late"} <= ran, f"never ran: {named - ran - {'late'}}"
    close(page, expected=(".mp4 net::ERR_ABORTED",))


@group
def logo(browser):
    """The logo on every page: the light one at the top and the dark one at the end, whole, sharp and in its own shape."""
    for path in PAGES:
        for width in (1440, 1024, 390, 360, 320):
            page = visit(browser, path, width, 800, reduced_motion="reduce")
            page.locator(".foot .logo").scroll_into_view_if_needed()
            until("both logos are there", lambda: page.locator(".logo img").evaluate_all("i => i.length === 2 && i.every(x => x.complete && x.naturalWidth > 0)"))  # noqa: B023
            seen = page.evaluate("""() => { const box = e => e.getBoundingClientRect(), row = [...document.querySelector('.top-row').children].map(box).filter(r => r.width);
              return { files: [...document.querySelectorAll('.logo img')].map(i => i.src.split('/').pop()),
                shapes: [...document.querySelectorAll('.logo img')].map(i => box(i).width / box(i).height),
                wide: box(document.querySelector('.top .logo img')).width,
                gaps: row.slice(1).map((r, i) => r.left - row[i].right), right: innerWidth - row[row.length - 1].right, over: document.documentElement.scrollWidth - innerWidth }; }""")
            assert seen["files"] == ["zitch-whatsapp-light-2.svg", "zitch-whatsapp-dark-2.svg"], (path, width, seen)
            assert all(abs(s - 598 / 220) < .02 for s in seen["shapes"]), ("the logo is squeezed", path, width, seen)
            assert seen["wide"] >= 97, ("the logo is smaller than the owner chose", path, width, seen)
            assert min(seen["gaps"]) >= 6 and seen["right"] >= 16 and seen["over"] <= 0, ("the header is too full", path, width, seen)
            words = page.locator(".top-row > .btn").inner_text().strip()
            assert words == ("Chat" if width < 480 else "Start a chat"), (path, width, words)
            if path == "/":
                shot(page, f"logo-foot-{width}")
                page.evaluate("scrollTo({ top: 0, behavior: 'instant' })")
                page.wait_for_timeout(250)
                shot(page, f"logo-top-{width}")
            assert "Zitch, Banking on WhatsApp" in page.locator(".top .logo").get_attribute("aria-label")
            close(page, expected=("status of 404",) if path == "/not-a-page" else ())

    # The coil turns and rests as the picture shows it, the message is sent anew, and its blue ticks are drawn again and again, for as long as the logo can be seen.
    # Compared in squares of 4 by 4 dots, because the edges of a drawing and of a picture are smoothed differently.
    unlike = "async pair => { " + PIXELS + """const a = await read(pair[0]), b = await read(pair[1]), w = a.width, h = a.height, n = [0, 0];
      for (let y = 0; y + 4 <= h; y += 4) for (let x = 0; x + 4 <= w; x += 4) { const sum = [0, 0, 0];
        for (let i = 0; i < 16; i++) for (let k = 0; k < 3; k++) { const at = ((y + (i >> 2)) * w + x + i % 4) * 4 + k; sum[k] += a.data[at] - b.data[at]; }
        if (sum.some(v => Math.abs(v) / 16 > 60)) n[x < w * .27 ? 0 : 1]++; }
      return n; }"""
    for where in (".top", ".foot"):
        page = visit(browser, "/terms", 1440, 900, device_scale_factor=2, reduced_motion="reduce")
        page.locator(f"{where} .logo").scroll_into_view_if_needed()
        until("the logo is there", lambda: page.locator(f"{where} .logo img").evaluate("i => i.complete && i.naturalWidth > 0"))  # noqa: B023
        take = lambda: base64.b64encode(page.locator(f"{where} .logo").screenshot()).decode()  # noqa: B023, E731
        picture = take()
        assert page.locator(".logo canvas").count() == 0, "the logo moves for someone who asked for no movement"
        page.emulate_media(reduced_motion="no-preference")
        page.wait_for_selector(f"{where} .logo.moves canvas")
        page.wait_for_timeout(5000)  # past the first message: this is about the ones after it
        seen = []
        for what, check in (("the coil turns", lambda: max(a for a, b in seen) > 130), ("the message is sent again", lambda: max(b for a, b in seen) > 60),  # noqa: B023
                            ("the logo then rests as in the picture", lambda: sum(seen[-1]) <= 30)):  # noqa: B023
            until(f"{what} ({where})", lambda: seen.append(page.evaluate(unlike, [picture, take()])) or check(), 40)  # noqa: B023
        ticks = page.evaluate("""async c => { const seen = [], k = c.width / 598, x = Math.round(k * 549), y = Math.round(k * 188), w = Math.round(k * 45), h = Math.round(k * 42);
          for (let i = 0; i < 540; i++) { await new Promise(requestAnimationFrame);
            const d = c.getContext('2d').getImageData(x, y, w, h).data, on = [];
            for (let at = 0; at < d.length; at += 4) if (d[at + 2] - d[at] > 90 && d[at + 3] > 200) on.push(at / 4);
            const xs = on.map(p => p % w), ys = on.map(p => Math.floor(p / w));
            seen.push([on.length / k / k, on.length ? (Math.max(...xs) - Math.min(...xs)) / k : 0, on.length ? Math.max(...ys) / k : 0]); }
          return seen; }""", page.locator(f"{where} .logo canvas").element_handle())
        most = max(n for n, _, _ in ticks)
        times = sum(a[0] < most * .5 <= b[0] for a, b in zip(ticks, ticks[1:]))
        assert most > 40 and min(n for n, _, _ in ticks) < most * .1 and times >= 2, f"the blue ticks are not drawn again and again: {most}, {times} times"
        assert 24 <= max(w for _, w, _ in ticks) <= 30, f"the blue ticks are not as wide as in the picture: {max(w for _, w, _ in ticks)}"
        full = [low for n, _, low in ticks if n > most * .9]
        assert max(full) - min(full) < 1, "the blue ticks move up and down"
        dots = page.evaluate(f"(c => c.width / c.getBoundingClientRect().width)(document.querySelector('{where} .logo canvas'))")
        assert dots >= 2.95, f"the drawn logo has only {dots:.1f} dots for each point, and is not sharp"
        page.emulate_media(reduced_motion="reduce")
        until("the picture is back", lambda: page.locator(f"{where} .logo canvas").count() == 0)  # noqa: B023
        close(page)

    # The files hold their letters as shapes: nothing in them may ask for a font, a script or another file.
    for name in ("light-2", "dark-2"):
        svg = (SITE / f"assets/brand/zitch-whatsapp-{name}.svg").read_text(encoding="utf-8")
        assert not re.search(r"<(text|image|style|script|use)|href|https?://(?!www\.w3\.org/2000/svg)", svg), f"{name} is not complete in itself"


class App:
    """The app phone, used the way a visitor uses it."""

    def __init__(self, page):
        self.page, self.za, self.finger = page, page.locator("#app .za"), page.evaluate("navigator.maxTouchPoints > 0")
        self.stand()

    def stand(self):
        """The whole phone in view, so that no button has to be scrolled to."""
        self.page.locator("#app .phone-in").evaluate("""e => scrollTo({ behavior: 'instant',
          top: e.getBoundingClientRect().bottom + scrollY - innerHeight + 10 })""")

    @property
    def top(self):
        """The screen or sheet that lies on top."""
        return self.za.locator("> [data-screen]:not([inert])").last

    def text(self):
        return " ".join(self.top.inner_text().split())

    def on(self, name, *wanted):
        """Wait for this screen, with these words on it."""
        try:
            until(f"{name} with {wanted}", lambda: self.top.get_attribute("data-screen") == name and all(w in self.text() for w in wanted), 6)
        except AssertionError as e:
            raise AssertionError(f"{e}\nOn top: {self.top.get_attribute('data-screen')}, {self.text()!r}") from None

    def tap(self, target, times=1):
        """Press a button by its name, or something found already, the way a person does: scroll the phone's own screen to it, wait
        until it has stopped moving and nothing lies over it, and press that spot. (The browser driver's own click scrolls the page
        when a button is not at rest.) The page around the phone must not move at all. A double tap is two presses on one spot."""
        if isinstance(target, str):
            target = self.top.get_by_role("button", name=target, exact=True).or_(self.top.get_by_role("radio", name=target, exact=True))
        spot = []
        until(f"{target} can be pressed", lambda: spot.extend(target.evaluate("""e => new Promise(done => {
          const za = e.closest('.za'), room = e.closest('.za-body, .za-roll, .za-pick'), pad = za.querySelector('.za-pad'), box = () => e.getBoundingClientRect();
          if (room) {
            const b = room.getBoundingClientRect(), end = pad ? pad.getBoundingClientRect().top : b.bottom;
            if (box().top < b.top || box().bottom > end) room.scrollTo({ top: room.scrollTop + (box().top + box().bottom - b.top - end) / 2, behavior: 'instant' });
          }
          const was = JSON.stringify(box());
          setTimeout(() => {
            const r = box(), x = r.x + r.width / 2, y = r.y + r.height / 2;
            done(JSON.stringify(r) === was && !e.disabled && e.contains(document.elementFromPoint(x, y))
              && za.getAnimations({ subtree: true }).every(a => a.animationName) ? [x, y] : []);  // the lights have names, what moves has none
          }, 50); })""")) or spot)
        at = self.page.evaluate("scrollY")
        for i in range(times):
            self.page.wait_for_timeout(90 if i else 0)
            if self.finger:
                self.page.touchscreen.tap(*spot)
            else:
                self.page.mouse.click(*spot, delay=60)  # as long as a person holds it: what is under it must not be drawn anew meanwhile
        now = self.page.evaluate("scrollY")
        assert now == at, f"the page moved by {now - at}px on this press: {target}"

    def lit(self, name=""):
        """The one control that is lit. It has this name, and all of it can be seen: nothing that scrolls cuts it off."""
        lit = self.za.locator(".za-next:visible")
        whole = """e => { const r = e.getBoundingClientRect();
          for (let p = e.parentElement; ; p = p.parentElement) {
            const b = p.getBoundingClientRect(), cuts = getComputedStyle(p).overflow !== 'visible';
            if (cuts && (r.left < b.left - 1 || r.right > b.right + 1 || r.top < b.top - 1 || r.bottom > b.bottom + 1)) return false;
            if (p.matches('.za')) return true;
          } }"""
        try:
            until(f"{name!r} is lit", lambda: lit.count() == 1 and name in " ".join(lit.inner_text().split()) and lit.evaluate(whole), 5)
        except AssertionError as e:
            raise AssertionError(f"{e}\nLit: {lit.all_inner_texts()}") from None
        return lit

    def step(self):
        """The step beside the phone that is the current one."""
        return self.page.locator("#app [role=tabpanel]:visible [aria-current=step]").inner_text()

    def pin(self, digits="258036"):
        for digit in digits:
            self.tap(f"Digit {digit}")

    def balance(self):
        return Decimal(re.sub(r"[₦,\s]", "", self.za.locator(".za-bal").text_content()))

    def recent(self):
        """The first lines of Recent activity on Home."""
        return [" ".join(t.split()) for t in self.za.locator("[data-screen=home] .za-txn").all_inner_texts()]

    def field(self, name):
        return self.top.get_by_role("textbox", name=name, exact=True)

    def fill(self, name, text):
        """Empty a box and type into it with the computer's keyboard."""
        box = self.field(name)
        self.tap(box)
        box.press("Control+a")
        box.press("Backspace")
        self.page.keyboard.type(text)
        return box.input_value()


#: The app phone's three payments: the steps beside it, each press with the step it brings, and the words that must be right.
GUIDES = {
    "send": {
        "steps": ("Tap Transfer.", "Pick someone you’ve paid before, or type an account number.", "Check the amount, or change it. A note is optional.",
                  "Check the name and the total.", "Enter your PIN. Here, any six digits will do.", "Your receipt is ready to save or share."),
        "press": (("Transfer", 1), ("ADA OBI", 2), ("Continue", 3), ("Pay ₦5,010.75", 4)),
        "sheet": ("Confirm transfer", "To ADA OBI", "Account 0142867395", "Bank GTBank", "Amount ₦5,000", "Bank fee ₦10.75", "Total ₦5,010.75"),
        "pin": "Confirm transfer of ₦5,000 + ₦10.75 bank fee",
        "receipt": ("Money sent", "₦5,000 Successful", "09:41 AM", "₦5,000 sent to ADA OBI.", "Recipient ADA OBI GTBank · 0142867395",
                    "Sender WILLIAM ADEYEMI Wema Bank · 8137****96", "Bank fee ₦10.75", "Total debited ₦5,010.75", "Reference ZTCH"),
        "rows": (("Transfer to ADA OBI", "-₦5,000"), ("Transfer fee", "-₦10.75")), "cost": 5000 + sum(fees_for(5000)),
    },
    "airtime": {
        "steps": ("Tap Airtime.", "Your number and network are filled in. Choose an amount.", "The total is the amount you chose.",
                  "Enter your PIN. Here, any six digits will do.", "Topped up. Your receipt is ready."),
        "press": (("Airtime", 1), ("₦2,000", 1), ("Continue", 2), ("Pay ₦2,000", 3)),
        "sheet": ("Confirm airtime", "Network MTN", "Phone 09062831750", "Amount ₦2,000", "Total ₦2,000"),
        "pin": "Confirm payment of ₦2,000",
        "receipt": ("₦2,000 Successful", "Your airtime purchase to 09062831750 was successful.", "Type Airtime top-up", "Network MTN",
                    "Phone 09062831750", "Fee ₦0", "Reference ZTCH"),
        "rows": (("Airtime - MTN", "-₦2,000"),), "cost": Decimal(2000),
    },
    "light": {
        "steps": ("Tap Electricity.", "Your last disco and meter number are filled in.", "The name on the meter comes back. Check it’s the right one.",
                  "Check the meter and the total.", "Enter your PIN. Here, any six digits will do.", "Your token is on the receipt."),
        "press": (("Electricity", 1), ("₦10,000", 2), ("Continue", 3), ("Pay ₦10,100", 4)),
        "sheet": ("Confirm payment", "Customer WILLIAM ADEYEMI", "Disco Ikeja (IKEDC)", "Meter 45082716394", "Type Prepaid", "Amount ₦10,000",
                  "Bank fee ₦100", "Total ₦10,100"),
        "pin": "Confirm payment of ₦10,100",
        "receipt": ("Token generated", "₦10,000 Successful", "Your Ikeja (IKEDC) prepaid purchase was successful.", "TOKEN 4821 0937 5520 1846 7713",
                    "Customer WILLIAM ADEYEMI", "Meter 45082716394", "Bank fee ₦100", "Total ₦10,100", "Reference ZTCH"),
        "rows": (("Electricity - Ikeja", "-₦10,100"),), "cost": Decimal(10100),
    },
}


def follow(a, tab):
    """One whole payment, pressing only the control that is lit. The new balance and rows are Home's."""
    guide, page, before = GUIDES[tab], a.page, a.balance()
    phone, steps = page.viewport_size["width"] < 700, page.locator(f"#flow-{tab} li")
    a.on("home", "Good morning", "William Adeyemi")
    assert a.step() == guide["steps"][0], (tab, a.step())
    assert steps.locator("visible=true").count() == (1 if phone else len(guide["steps"])), f"{tab}: a phone shows the current step only"
    for name, step in guide["press"]:
        a.tap(a.lit(name))
        until(f"{tab}: after {name!r} comes {guide['steps'][step]!r}", lambda: a.step() == guide["steps"][step])  # noqa: B023
        if name == "Continue":
            a.on("confirm", *guide["sheet"], f"Available {naira(before)}")
    a.on("pin", "Enter your PIN", guide["pin"])
    for _ in range(6):
        a.tap(a.lit())
    a.on("receipt", *guide["receipt"], datetime.date.today().strftime("%-d %b %Y"))
    assert a.step() == guide["steps"][-1], (tab, a.step())
    shot(page, f"app-{tab}-{page.viewport_size['width']}")
    a.tap(a.lit("Back to home"))
    a.on("home")
    assert a.balance() == before - guide["cost"], (tab, a.balance(), before)
    now = a.recent()
    for row, (what, amount) in zip(now, guide["rows"]):
        assert row.startswith(what) and "Today · 9:41am" in row and amount in row, (tab, now)
    seen = """([first, bal]) => { const [r, b, z, bar] = [first, bal, bal.closest('.za'), bal.closest('.za').querySelector('.za-foot')].map(e => e.getBoundingClientRect());
      return r.top > b.bottom && r.bottom <= bar.top + 24 && b.top > z.top; }"""
    until(f"{tab}: the new payment and the new balance are both in view", lambda: a.page.evaluate(
        seen, [a.top.locator(".za-txn").first.element_handle(), a.top.locator(".za-bal").element_handle()]))
    assert a.step() == guide["steps"][0], f"{tab} does not start again"


@group
def app(browser):
    """The app phone: the three payments by pressing only what is lit, on one account with the chat."""
    for width, height in ((390, 844), (1280, 900)):
        page = visit(browser, "/", width, height, device_scale_factor=2, has_touch=width < 700)
        assert page.locator("#app .phone").count() == 1 and page.locator("#app img").count() == 0, "one phone, drawn by the page itself"
        size = page.locator("#app").evaluate("""e => { const p = e.querySelector('.phone-in').getBoundingClientRect();
          return [p.width, p.height, e.getBoundingClientRect().height]; }""")
        if width < 700:
            assert 290 <= size[0] <= 320 and size[2] < size[1] + 460, f"the section is a long page at {width}px: {size}"
        else:
            assert 330 <= size[0] <= 350 and size[1] < height - 72 and size[2] < size[1] + 130, f"the section should be as tall as the phone: {size}"
        a = App(page)
        for tab in GUIDES:
            page.locator(f"#tab-{tab}").click()
            a.stand()
            assert page.locator("[role=tabpanel]:visible").count() == 1
            follow(a, tab)
        # Going your own way moves the tabs and the steps along; choosing a tab goes back to Home.
        a.tap("Airtime")
        a.on("airtime")
        assert page.locator("#tab-airtime").get_attribute("aria-selected") == "true" and a.step() == GUIDES["airtime"]["steps"][1]
        page.locator("#tab-send").click()
        a.on("home")
        a.lit("Transfer")
        close(page)

    # One account: what the chat pays shows in the app, and what the app pays counts in the chat.
    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    c, a, money = Chat(page), App(page), Decimal("337797.87")
    c.balance(money)  # the chat's own payment to Ada
    paid = ["Transfer to ADA OBI Today · 9:41am -₦5,000 Successful", "Transfer fee Today · 9:41am -₦10.75 Successful"]  # as after one made in the app
    assert a.balance() == money and a.recent()[:2] == paid, (a.balance(), a.recent())
    a.tap("History")
    a.on("history")
    assert a.top.locator(".za-txn").evaluate_all("e => e.slice(0, 2).map(x => x.innerText.replace(/\\s+/g, ' '))") == paid, a.text()
    # The token of an earlier electricity payment can still be found, with the meter it is for.
    a.tap(a.top.locator(".za-txn", has_text="Electricity - Ikeja"))
    a.on("receipt", "₦10,100 paid · Electricity - Ikeja TOKEN", "Description Electricity - Ikeja Meter 45082716394 Meter type prepaid Customer WILLIAM ADEYEMI Address 12 Unity Road, Ikeja Reference")
    a.tap("Copy electricity token")
    a.on("note", "Copied", "Electricity token copied.")
    a.tap("OK")
    a.tap("Go back")
    a.on("history")
    a.tap("Go back")
    c.say("2k airtime", "Use PIN")
    c.button("Use PIN")
    c.form("Airtime: MTN")
    c.go("✅ Successful")
    c.go()
    money -= 2000
    until("the app shows what the chat paid", lambda: a.balance() == money and a.recent()[0].startswith("Airtime - MTN"))
    a.stand()
    page.locator("#tab-light").click()
    follow(a, "light")
    money -= 10100
    c.say("balance", f"💰 Your Zitch balance is {naira(money)}.")
    # ₦17,100 has gone today, ₦12,100 of it on bills, from both phones together.
    a.stand()
    page.locator("#tab-light").click()
    for name in ("Electricity", "₦10,000", "Continue", "Pay ₦10,100"):
        a.tap(a.lit(name))
    a.on("note", "Error", "This would pass your daily bill payment limit of ₦20,000 (₦7,900 left today).")
    a.tap(a.lit("OK"))
    a.on("light")
    page.locator("#tab-send").click()
    a.tap("Transfer")
    a.tap(a.lit("ADA OBI"))
    for amount, why in (("20000", "This would pass your bank account's daily limit of ₦30,000 — ₦12,900 left today."),
                        ("60000", "This exceeds your Tier 1 limit of ₦30,000.")):
        a.fill("Amount", amount)
        a.tap("Continue")
        a.on("confirm", f"Amount ₦{int(amount):,}", f"Bank fee ₦{sum(fees_for(int(amount)))}")
        a.tap(a.lit("Pay"))
        a.on("note", "Error", why)
        a.tap("OK")
        a.on("send")
    assert a.balance() == money, "a payment that was refused took money"
    # In the chat the same limits count what the app paid.
    c.say("send 20k to Ada", "₦12,900 left today")
    close(page)


@group
def tryout(browser):
    """The rest of the app phone: odd input, going back at every step, the keyboard alone, and every other button."""
    page = visit(browser, "/", 1280, 900)
    a = App(page)
    start = a.balance()

    # ---- the balance card
    a.tap("Hide balance")
    assert a.za.locator(".za-bal").inner_text().strip() == "₦ ••••••"
    a.tap("Show balance")
    assert a.balance() == start
    a.tap("Copy account number 8137025496")
    until("the app's own bubble says it is copied", lambda: a.za.get_by_text("Account number copied").is_visible())
    until("and goes away", lambda: a.za.get_by_text("Account number copied").count() == 0)
    page.locator(".za-home .za-roll").evaluate("e => e.scrollTop = 999")
    assert len(a.recent()) == 4 and a.top.locator(".za-txn").last.is_visible() and "Wallet funding" in " ".join(a.recent()) and "+₦35,000" in " ".join(a.recent())

    # ---- every other button says where it opens, or that it does not yet (as the app itself does)
    for button, words in (("Your profile", "Your profile opens"), ("Scan a QR code", "The QR scanner opens"), ("Notifications", "Notifications open"),
                          ("Account options", "Account options open"), ("Wallet", "Wallet opens"), ("Statement", "Statement opens"), ("Data", "Data opens"),
                          ("Betting", "Betting opens"), ("Cable TV", "Cable TV opens"), ("Save", "Saving is not open yet."), ("Exams", "Exams open"),
                          ("More", "More opens"), ("Pay a bill: See all", "All bills open"), ("Cards", "Cards are coming soon."), ("Me", "Your profile opens"),
                          ("Bank on WhatsApp", "WhatsApp banking opens")):
        a.tap(a.top.get_by_role("button", name=button, exact=True).first)
        until(f"{button} says where it opens", lambda: a.za.locator("[role=status]").inner_text() == (words if words[-1] == "." else words + " in the app."))  # noqa: B023
        assert a.top.get_attribute("data-screen") == "home", button
    until("the notice goes away", lambda: a.za.locator("[role=status]").inner_text() == "")

    # ---- History and Add money
    a.tap("History")
    a.on("history", "Transactions", "In: ₦35,000", "Airtime - GLO", "Transfer to ADA OBI", "Yesterday · 1:45pm")
    shown = a.top.locator(".za-txn").count()
    assert shown == 5, f"History shows {shown} payments, not all five"
    a.tap(a.top.locator(".za-txn", has_text="Transfer to ADA OBI").first)
    a.on("receipt", "Recipient ADA OBI", "Sender WILLIAM ADEYEMI", "Fee ₦", "Total debited ₦", "Reference")
    assert a.top.locator(".za-foot .za-at").inner_text().strip() == "Wallet", "a receipt opened from the list has the app's bar under it"
    a.tap("Go back")
    a.on("history")
    a.tap("Go back")
    a.on("home")
    a.tap("Recent activity: See all")
    a.on("history")
    a.tap("Cards")
    until("the bar works on History too", lambda: a.za.locator("[role=status]").inner_text() == "Cards are coming soon.")
    a.tap("Home")
    a.on("home")
    a.tap("History")
    page.keyboard.press("Escape")
    a.on("home")
    a.tap("Add Money")
    a.on("add", "Fund by bank transfer", "Wema Bank", "813 702 5496", "WILLIAM ADEYEMI")
    a.tap("Copy account number")
    a.on("note", "Copied", "Account number copied to clipboard")
    a.tap("OK")
    a.tap("Go back")

    # ---- Send money: an account number typed by hand, wrong ones, and Zitch tags
    a.tap("Transfer")
    a.on("send")
    assert a.fill("Account number", "abc12-3") == "123" and a.field("Account number").get_attribute("inputmode") == "none"
    assert a.fill("Account number", "999999999900") == "9999999999"
    a.on("send", "Couldn't detect the bank — tap “Bank” to pick it.")
    a.fill("Bank", "zzz")
    a.on("send", "No bank matches “zzz”.")
    for typed, bank in (("gt bank", "GTBank"), ("palm pay", "PalmPay"), ("guaranty", "GTBank"), ("ECO", "Ecobank"), ("bank", "Access Bank")):  # as people write them
        a.fill("Bank", typed)
        until(f"{bank} comes first for {typed!r}", lambda: a.top.locator(".za-sug button").first.inner_text().strip() == bank)  # noqa: B023
    gap = a.top.evaluate("""e => { const box = p => e.querySelector(p).getBoundingClientRect(), dp = box('.za-body').width / 360;
      return (box('.za-sug + .za-status').top - box('.za-sug').bottom) / dp; }""")
    assert 7 < gap < 9, f"what the bank said stands {gap:.1f} dp under the list of banks, not 8 as in the app"
    a.fill("Bank", "zen")
    a.tap("Zenith Bank")
    a.on("send", "Couldn't verify this account at that bank.")
    a.tap("Select bank")
    a.on("banks", "Select bank", "Access Bank", "Wema Bank")
    until("every bank has its own logo", lambda: a.top.locator(".za-pick button img").evaluate_all("i => i.length === 16 && i.every(x => x.complete && x.naturalWidth > 0)"))
    page.keyboard.press("Escape")
    a.on("send")
    a.fill("Account number", "2186540397")
    a.on("send", "✓ KEMI BALOGUN")
    assert a.field("Bank").input_value() == "Zenith Bank"
    go = a.top.get_by_role("button", name="Continue", exact=True)
    for typed, kept, says, ready in (
            ("0", "0", "Balance:", False), ("49", "49", "Minimum amount is ₦50", False), ("50", "50", "Balance:", True), ("1e5", "15", "Minimum", False),
            ("-500", "500", "Balance:", True), ("5,000", "5000", "Balance:", True), ("00070", "70", "Balance:", True), ("12.345", "12.34", "Minimum", False),
            ("abc", "", "Balance:", False), ("999999999", "999999999", "Insufficient balance", False)):
        assert a.fill("Amount", typed) == kept, (typed, a.field("Amount").input_value())
        a.on("send", says)
        assert go.is_enabled() == ready, f"Continue with {typed!r}"
    a.tap("Add money")
    a.on("add")
    a.tap("Go back")
    a.fill("Amount", str(int(start)))  # all of it, but not the fee
    page.keyboard.press("Enter")  # leaves the box, and must not press Continue as well
    a.on("send")
    a.tap("Continue")
    a.on("note", "Error", "plus the ₦103.75 bank fee. Your balance is " + naira(start))
    a.tap("OK")
    a.fill("Amount", "1500")
    a.tap("Add a note")
    a.fill("Note (optional)", "Lunch <b>for</b> two & more than the forty characters it takes")
    assert len(a.field("Note (optional)").input_value()) <= 60
    a.tap("Continue")
    a.on("confirm", "To KEMI BALOGUN", "Bank Zenith Bank", "Amount ₦1,500", "Total ₦1,510.75")
    page.keyboard.press("Escape")
    a.tap("To Zitch")
    a.on("send", "Recent transfers", "KEMI BALOGUN")  # the people paid before stay in sight, and they are paid at their bank
    a.tap(a.top.locator("button", has_text="CHINEDU EZE"))
    a.on("send", "CHINEDU EZE", "1047382956 · Access Bank")
    a.tap("Continue")
    a.on("confirm", "To CHINEDU EZE", "Bank Access Bank", "Bank fee")
    page.keyboard.press("Escape")
    a.tap("Change")
    a.tap("To Zitch")
    for tag, says in (("@a", "Enter the recipient phone number."), ("@nobody", "No Zitch user with that detail.")):
        a.fill("Zitch tag or phone", tag)
        a.tap("Confirm recipient")
        a.on("note", says)
        a.tap("OK")
    a.fill("Zitch tag or phone", "@ada")
    a.tap("Confirm recipient")
    a.on("send", "✓ ADA OBI")
    a.fill("Amount", "700")
    a.tap("Continue")
    a.on("confirm", "To ADA OBI", "Total ₦700")
    assert "fee" not in a.text(), "sending to Zitch has no fee"
    a.tap("Pay ₦700")
    a.pin()
    a.on("receipt", "₦700 sent to ADA OBI.")
    page.keyboard.press("Escape")
    a.on("home")
    assert a.balance() == start - 700 and a.recent()[0].startswith("Transfer to ADA OBI")

    # ---- Airtime: another number, another network
    a.tap("Airtime")
    assert a.fill("Phone number", "0805 000 0000 9") == "08050000000"
    assert a.top.get_by_role("radio", name="Glo", exact=True).get_attribute("aria-checked") == "true", "the network does not follow the number"
    a.tap("MTN")
    a.on("airtime", "Check the network. This number suggests GLO.")
    a.tap("Glo")
    assert "Check the network" not in a.text()
    a.fill("Phone number", "0123")
    assert a.top.get_by_role("button", name="Continue", exact=True).is_disabled()
    a.fill("Phone number", "08050000000")
    a.fill("Or enter amount", "49")
    a.on("airtime", "Minimum amount is ₦50")
    a.tap("₦500")
    a.tap("Continue")
    a.on("confirm", "Network GLO", "Phone 08050000000", "Total ₦500")
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")

    # ---- Electricity: a meter nobody knows, and postpaid, which has no token
    a.tap("Electricity")
    a.on("light", "WILLIAM ADEYEMI", "12 Unity Road, Ikeja")
    a.tap("Eko (EKEDC)")
    until("the meter leaves with its own disco", lambda: "ADEYEMI" not in a.text() and page.get_by_label("Meter number").input_value() == "")
    a.tap("Ikeja (IKEDC)")
    a.on("light", "WILLIAM ADEYEMI", "12 Unity Road, Ikeja")
    assert a.fill("Meter number", "1234567x") == "1234567" and "ADEYEMI" not in a.text()
    a.fill("Meter number", "12345678901234")
    a.on("note", "Error", "Could not verify meter number.")
    a.tap("OK")
    a.fill("Meter number", "45082716394")
    a.on("light", "WILLIAM ADEYEMI")
    a.tap("Postpaid")
    until("the meter is checked again", lambda: "ADEYEMI" not in a.text())
    a.on("light", "WILLIAM ADEYEMI")
    a.fill("Amount", "999")
    a.on("light", "Minimum amount is ₦1,000")
    a.tap("₦1,000")
    a.on("light", "Bank fee ₦100 · Total ₦1,100")
    a.tap("Continue")
    a.tap("Pay ₦1,100")
    a.pin()
    a.on("receipt", "Payment successful", "Ikeja (IKEDC) postpaid", "Type Postpaid")
    assert "TOKEN" not in a.text()
    for button in ("Save", "Share"):
        a.tap(button)
        until(f"{button} on a receipt says where", lambda: a.za.locator("[role=status]").inner_text() == f"{button} it in the app.")  # noqa: B023
    a.tap("Copy ref")
    a.on("note", "Copied", "Reference copied")
    a.on("receipt")
    a.tap("Back to home")
    assert a.recent()[0].startswith("Electricity - Ikeja")
    # An old payment opens its receipt too.
    a.tap(a.top.locator(".za-txn").nth(1))
    a.on("receipt", "₦700", "Reference")
    page.keyboard.press("Escape")
    kept = page.evaluate("[document.cookie, localStorage.length, sessionStorage.length].join()")
    assert kept == ",0,0", f"the page stored something: {kept}"
    close(page)

    # ---- back, close, the dark area and Escape: each goes back one step and loses nothing
    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    a = App(page)

    def dark():
        page.wait_for_timeout(400)  # a faster press is the second half of a double tap
        page.mouse.click(*[a.za.bounding_box()[k] + d for k, d in (("x", 60), ("y", 50))])

    ways = {"close": lambda: a.tap("Close"), "the dark area": dark, "Escape": lambda: page.keyboard.press("Escape")}
    for tab, there in (("send", ("Transfer", "ADA OBI")), ("airtime", ("Airtime", "₦2,000")), ("light", ("Electricity", "₦10,000"))):
        page.locator(f"#tab-{tab}").click()
        a.stand()
        for name in there:
            a.tap(a.lit(name))
        total = GUIDES[tab]["press"][-1][0]
        for way, back in ways.items():
            a.tap(a.lit("Continue"))
            a.on("confirm")
            assert a.za.locator("> [inert]").count() == 2, "what lies under the sheet can still be pressed"
            a.tap(a.lit(total))
            a.on("pin")
            a.pin("25")
            back()
            a.on("confirm", total)
            back()
            a.on(tab)
            assert a.lit("Continue").is_enabled(), f"{way} lost what was filled in"
            assert page.evaluate("!!document.activeElement.closest('.za')"), f"{way} lost the focus"
        a.tap("Go back")
        a.on("home")
        a.tap(a.lit(there[0]))
        page.keyboard.press("Escape")
        a.on("home")
        page.keyboard.press("Escape")
        a.on("home")
    a.tap("Transfer")
    a.tap(a.lit("ADA OBI"))
    a.tap("Change")
    a.on("send", "Account number", "Recent transfers")

    # ---- a whole transfer with the keyboard only
    page.locator("#tab-send").click()
    before = a.balance()
    mark = """() => { const e = document.activeElement, s = getComputedStyle(e);
      return { name: e.getAttribute('aria-label') || e.innerText.trim() || e.id, ring: s.outlineStyle !== 'none' || s.boxShadow !== 'none' || e.matches('input'),
        off: !!e.closest('[inert]'), top: !!e.closest('.za') }; }"""

    def tab_to(name):
        for _ in range(45):
            page.keyboard.press("Tab")
            here = page.evaluate(mark)
            assert not here["off"] and here["top"], f"the keyboard left the phone on the way to {name}: {here}"
            assert here["ring"], f"no focus mark on {here}"
            if name in here["name"]:
                return
        raise AssertionError(f"the keyboard never reached {name}")

    for name, then in (("Transfer", "send"), ("ADA OBI", "send"), ("Continue", "confirm"), ("Pay", "pin")):
        tab_to(name)
        page.keyboard.press("Enter")
        a.on(then)
        assert page.evaluate("!!document.activeElement.closest('[data-screen]:not([inert])')"), f"after {name} the focus is lost"
    page.keyboard.type("12x")
    page.keyboard.press("Backspace")
    dots = lambda: a.top.locator(".za-dots .za-on").count()  # noqa: E731
    assert dots() == 1, "a digit key fills a dot and Backspace empties it"
    looks = a.top.evaluate("e => e.innerHTML")
    page.keyboard.press("Backspace")
    page.keyboard.type("9")
    assert a.top.evaluate("e => e.innerHTML") == looks and a.top.locator("input").count() == 0, "the PIN sheet knows which digit was pressed"
    page.keyboard.type("13579")
    a.on("receipt", "Money sent")
    tab_to("Back to home")
    page.keyboard.press("Enter")
    a.on("home")
    assert a.balance() == before - GUIDES["send"]["cost"]
    moving = page.evaluate("document.getAnimations().filter(x => x.effect.getComputedTiming().duration > 1).map(x => x.animationName || x.transitionProperty)")
    assert not moving, f"movement is turned off, but {moving} moves"
    close(page)

    # ---- a finger: the phone's own number pad, and text big enough not to zoom an iPhone
    page = visit(browser, "/", 390, 844, has_touch=True, device_scale_factor=2)
    a = App(page)
    a.tap("Transfer")
    a.tap(a.lit("ADA OBI"))
    a.tap(a.field("Amount"))
    pad = a.za.locator(".za-pad")
    until("the number pad slides up", lambda: pad.is_visible() and pad.evaluate("e => e.getAnimations().length") == 0)
    look = pad.evaluate("""e => { const k = [...e.querySelectorAll('button')].map(b => { const s = getComputedStyle(b); return s.backgroundColor; });
      const b = e.querySelector('button').getBoundingClientRect(); return [getComputedStyle(e).backgroundColor, k[0], [...new Set(k)].length, b.height / b.width]; }""")
    assert look[:3] == ["rgb(241, 244, 251)", "rgb(255, 255, 255)", 3], look
    box = a.field("Amount")
    assert box.evaluate("e => parseFloat(getComputedStyle(e).fontSize)") >= 16, "an iPhone would zoom the page"
    for key in ("Delete", "Delete", "Delete", "Delete", "7", "5", ".", "5", "0", "0"):
        a.tap(pad.get_by_role("button", name=key, exact=True))
    assert box.input_value() == "75.50" and page.evaluate("document.activeElement.getAttribute('aria-label')") == "Amount"
    assert box.evaluate("""e => { const p = e.closest('.za').querySelector('.za-pad').getBoundingClientRect();
      return e.getBoundingClientRect().bottom < p.top; }"""), "the number pad covers the box it types in"
    a.tap(pad.get_by_role("button", name="Done", exact=True))
    until("the number pad slides away", lambda: pad.count() == 0)
    small = page.evaluate("[...document.querySelectorAll('.za input')].filter(i => parseFloat(getComputedStyle(i).fontSize) < 16).length")
    assert not small, "text boxes smaller than 16px make an iPhone zoom the page"
    close(page)

    # ---- a double tap is one press: its second half must not press what has just come under the finger
    for width, height, motion in ((390, 844, "no-preference"), (1280, 900, "reduce")):
        page = visit(browser, "/", width, height, reduced_motion=motion, has_touch=width < 700)
        a = App(page)
        where, said = (width, motion), a.za.locator(".za-toast")
        keys = lambda: a.za.locator(".za-pad:not([inert])").count()  # noqa: B023, E731
        a.tap("Transfer", 2)
        a.on("send", "Account number")
        page.wait_for_timeout(500)
        assert not keys() and a.step() == GUIDES["send"]["steps"][1], (where, "also pressed what the next screen has there")
        a.tap(a.field("Account number"), 2)
        page.wait_for_timeout(500)
        assert keys() and page.evaluate("document.activeElement.ariaLabel") == "Account number", (where, "the number pad does not stay")
        a.tap(a.za.locator(".za-pad").get_by_role("button", name="Done", exact=True), 2)
        page.wait_for_timeout(500)
        a.on("send", "Account number", "Recent transfers")
        assert not keys(), where
        a.tap("Go back", 2)
        page.wait_for_timeout(500)
        a.on("home")
        assert said.inner_text() == "", (where, "also pressed", said.inner_text())
        a.tap("Airtime", 2)
        page.wait_for_timeout(500)
        a.on("airtime", "Balance:")
        assert a.field("Or enter amount").input_value() == "", (where, "also chose an amount")
        a.tap(a.field("Or enter amount"), 2)
        page.wait_for_timeout(500)
        assert a.field("Or enter amount").input_value() == "" and keys(), (where, "also typed", a.field("Or enter amount").input_value())
        a.tap("₦2,000")
        a.tap("Continue", 2)
        a.on("confirm")
        a.tap("Pay ₦2,000", 2)
        a.on("pin")
        page.wait_for_timeout(500)
        assert a.top.locator(".za-dots .za-on").count() == 0, (where, "also pressed a digit")
        a.pin("12345")
        a.tap("Digit 0", 2)
        a.on("receipt")
        page.wait_for_timeout(500)
        a.on("receipt")
        a.tap("Back to home", 2)
        page.wait_for_timeout(500)
        a.on("home")
        assert said.inner_text() == "", (where, "also pressed", said.inner_text())
        assert a.recent()[0].startswith("Airtime - MTN") and not a.recent()[1].startswith("Airtime - MTN"), (where, "paid twice", a.recent())
        close(page)

    # ---- before its script the phone shows Home, and the script changes nothing you can see
    plain = browser.browser_type.launch(executable_path=os.environ.get("CHROMIUM_PATH"), channel=None if os.environ.get("CHROMIUM_PATH") else "chrome",
                                        args=["--blink-settings=scriptEnabled=false"])
    for width, height in ((390, 844), (1280, 900)):
        boxes = []
        for who in (plain, browser):
            context = who.new_context(viewport={"width": width, "height": height}, reduced_motion="reduce")
            page = context.new_page()
            page.goto(BASE + "/")
            assert page.locator("#app").get_by_text("Recent activity").is_visible(), "Home is missing without its script"
            if who is plain:
                assert page.locator("#app [role=tabpanel]:visible").count() == 3 and page.locator("#app .app-steps li:visible").count() == 17, width
                assert page.locator("#app .tabs").is_hidden() and page.locator("#app .za > [inert]").count() == 1
            else:
                until("the script arrives", lambda: page.locator("#app .za-next").count() == 1)
                page.wait_for_function("document.fonts.ready.then(() => true)")
            boxes.append(page.evaluate("""() => { const p = document.querySelector('#app .za').getBoundingClientRect();
              return [...document.querySelectorAll('.za-home > *, .za-home button, .za-home svg, .za-home h3, .za-bal *')].filter(e => !e.closest('.za-act')).map(e => {
                const r = e.getBoundingClientRect(); return [e.getAttribute('class') || e.tagName, r.x - p.x, r.y - p.y, r.width, r.height]; }); }"""))
            context.close()
        moved = [(b[0], b[1:], n[1:]) for b, n in zip(*boxes) if any(abs(x - y) > 0.6 for x, y in zip(b[1:], n[1:]))]
        assert len(boxes[0]) == len(boxes[1]) > 40 and not moved, f"the script moves parts of Home at {width}px: {moved[:4]}"
    plain.close()


@group
def fees(browser):
    """The two phones charge what the backend charges, in every band."""
    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    for amount in (50, 5000, 5001, 9999, 10000, 50000, 50001, 5000000):
        got = page.evaluate("n => (f => [f.bank, f.duty, f.total])(Zitch.fee(n))", amount)
        bank, duty = fees_for(amount)
        assert got == [float(bank), float(duty), float(bank + duty)], (amount, got)
    close(page)


def ring(page):
    """The contrast of the ring around what has the focus. A mark of another kind does not count here: None."""
    clip = page.evaluate("""async () => { const a = document.activeElement, e = getComputedStyle(a).opacity === '0' ? a.nextElementSibling : a, box = () => JSON.stringify(e.getBoundingClientRect());
      window.ringed = e;  // a radio button that cannot be seen shows its ring on what stands for it
      if (getComputedStyle(e).outlineStyle === 'none') return null;
      for (let was = ''; was !== box();) { was = box(); await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))); }  // what has just opened moves for a moment
      const r = e.getBoundingClientRect(), x = Math.max(0, r.x - 9), y = Math.max(0, r.y - 9);
      return { x, y, width: Math.min(innerWidth, r.right + 9) - x, height: Math.min(innerHeight, r.bottom + 9) - y }; }""")
    if not clip:
        return None
    pair = []
    for colour in ("", "transparent"):
        page.evaluate("c => { ringed.style.outlineColor = c; }", colour)
        pair.append(base64.b64encode(page.screenshot(clip=clip)).decode())
    page.evaluate("ringed.style.outlineColor = ''")
    return page.evaluate(RING, pair)


@group
def keyboard(browser):
    """Everything can be reached and seen with a keyboard, and nothing traps it."""
    page = visit(browser, "/", 1280, 900, reduced_motion="reduce")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.className") == "skip"
    until("the skip link comes into view", lambda: page.locator(".skip").bounding_box()["y"] >= 0)
    seen, mark = [], """() => { const e = document.activeElement; if (e === document.body) return null;
          const s = getComputedStyle(e), r = e.getBoundingClientRect(), p = getComputedStyle(e.closest('label') || e.parentElement);
          return { what: (e.tagName + ' ' + (e.id || e.className.baseVal || e.className || e.textContent.trim().slice(0, 30))).trim(),
            ring: s.outlineStyle !== 'none' || s.boxShadow !== 'none' || p.outlineStyle !== 'none' || p.boxShadow !== 'none' || e.type === 'radio'
              || (parseFloat(p.borderBottomWidth) > 1 && p.borderBottomColor !== 'rgba(0, 0, 0, 0)')
              || !!(e.closest('.wa-bar') && e.closest('.abc-up')),  // the phone's own keyboard comes up
            on: r.bottom > 0 && r.top < innerHeight, last: !!e.closest('.foot') && e.textContent.includes('partnership') }; }"""
    faint = []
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
        shown = ring(page)
        if shown is not None and shown < 3:
            faint.append((now["what"], round(shown, 2)))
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
    for name in ("Close the form", "Pay"):
        page.keyboard.press("Tab")
        assert name in page.evaluate("document.activeElement.getAttribute('aria-label') || document.activeElement.textContent"), name
        faint.append((name, round(ring(page), 2)))
    page.keyboard.press("Escape")
    until("the focus returns", lambda: page.evaluate("document.activeElement.textContent.trim()") == "Use PIN")
    faint.append(("Use PIN", round(ring(page), 2)))
    faint = [f for f in faint if f[1] < 3]
    assert not faint, f"the ring that shows where the keyboard is hardly shows: {faint}"
    page.locator(".qa summary").nth(3).press("Enter")
    assert page.locator(".qa").nth(3).get_attribute("open") is not None
    close(page)
    # Someone quick presses Tab while the form still slides in: what has the focus ends up in the window, and the page only moves if it must.
    page, c, a = both(browser, reduced_motion="no-preference")
    c.say("2k airtime", "Use PIN")
    a.stand()
    for name in ("Transfer", ADA):
        a.tap(name)
    cdp = page.context.new_cdp_session(page)
    cdp.send("Animation.enable")
    place = """e => { const r = document.activeElement.getBoundingClientRect(); return [Math.round(scrollY), r.top >= 0 && r.bottom <= innerHeight]; }"""
    for where, press, shut in (("the chat", page.locator(".wa-thread .bub-btn").last, "Close the form"), ("the app", page.locator("#app .za button:visible", has_text="Continue"), "Close")):
        for top in (60, -370):
            press.evaluate("(e, top) => scrollTo({ top: scrollY + e.closest('.phone-in').getBoundingClientRect().top - top, behavior: 'instant' })", top)
            press.evaluate("e => e.focus({ preventScroll: true })")
            page.wait_for_timeout(300)
            before = page.evaluate("Math.round(scrollY)")
            cdp.send("Animation.setPlaybackRate", {"playbackRate": .02})
            page.keyboard.press("Enter")
            until(f"{where}: the form opens", lambda: page.locator(f'[aria-label="{shut}"]').count())
            page.keyboard.press("Tab")
            cdp.send("Animation.setPlaybackRate", {"playbackRate": 1})
            page.wait_for_timeout(700)
            assert page.evaluate("document.activeElement.getAttribute('aria-label')") == shut, (where, top)
            now, seen = page.evaluate(place)
            assert seen and (top < 0 or now == before), f"{where}, phone at {top}: Tab during the slide moved the page from {before} to {now}, in the window: {seen}"
            page.keyboard.press("Escape")
            page.wait_for_timeout(500)
    close(page)
    page = visit(browser, "/", 390, 844)
    ask = page.locator(".qa summary")
    ask.nth(3).click()
    ask.nth(4).evaluate("e => e.scrollIntoView({ block: 'center', behavior: 'instant' })")
    page.wait_for_timeout(500)
    before = ask.nth(4).bounding_box()["y"]
    ask.nth(4).click()
    page.wait_for_timeout(600)
    assert abs(ask.nth(4).bounding_box()["y"] - before) < 1, ("the question you tap moves away", before, ask.nth(4).bounding_box()["y"])
    assert page.locator(".qa[open]").count() == 2, "the answer you were reading stays open"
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
    moving = page.evaluate("document.getAnimations().filter(a => a.effect.getComputedTiming().duration > 1).map(a => a.animationName || a.transitionProperty)")
    assert not moving, moving
    assert page.locator(".logo canvas").count() == 0 and page.locator("[data-play]").is_hidden()
    late = page.evaluate("""() => { document.querySelector('#tab-light').click(); return getComputedStyle(document.querySelector('#flow-light li')).visibility; }""")
    assert late == "visible", "without movement, what is chosen shows a moment late"
    assert page.get_by_text("Tap the phone to try it.").is_visible()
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
        for useless in (".ctl", ".tabs", ".menu-btn"):
            assert page.locator(useless).first.is_hidden(), (width, useless)
        assert page.locator("#app .za-bal").text_content() == "₦337,797.87", (width, "the two phones do not show one balance")
        assert page.get_by_text("Tap the phone to try it.").is_hidden(), (width, "asks for something that does not answer without JavaScript")
        used = page.locator(".bub-btn").first.evaluate("e => getComputedStyle(e).color")
        assert used == "rgb(158, 158, 158)", (width, "its answer stands below it, so the button is used up", used)
        assert page.locator("[role=tabpanel]:visible").count() == 3, width
        page.mouse.move(width / 2, 400)
        page.mouse.wheel(0, 900)
        until("the page moves", lambda: page.locator("main").bounding_box()["y"] < -300)
        bar = page.locator(".top").bounding_box()
        assert bar["y"] + bar["height"] <= 0, (width, "the see-through header lies on the words", bar)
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


class Viewer:
    """The short videos: the row of circles, and the viewer they open in."""
    NAMES = {"send": "Send money", "screenshot": "Screenshot", "voice": "Voice note", "pos": "POS", "electricity": "Electricity", "join": "Sign up"}

    def __init__(self, page):
        self.page, self.box = page, page.locator(".vid")
        self.tools = page.context.new_cdp_session(page)  # the browser's own: fingers, the notch of an iPhone, what is painted on a video
        self.asked = []  # every file of the videos this page asks for from now on
        page.on("request", lambda r: self.asked.append(r.url.split("/video/")[1]) if "/video/" in r.url else None)

    def now(self):
        """The state it is in, what the video itself says, and how full each bar is."""
        return self.page.evaluate("""() => { const b = document.querySelector('.vid'), v = b && b.querySelector('video');
          if (!b || !b.open) return { state: 'closed', src: v && v.getAttribute('src') };
          return { state: b.dataset.state, file: (v.currentSrc.match(/(\\w+)\\.mp4$/) || [])[1], at: v.currentTime, long: v.duration, high: v.videoHeight,
            paused: v.paused, muted: v.muted, heard: v.webkitAudioDecodedByteCount, captions: v.textTracks[0].mode, title: b.querySelector('.vid-name').textContent,
            bars: [...b.querySelectorAll('.vid-bars i')].map(i => +(i.firstChild.getBoundingClientRect().width / i.getBoundingClientRect().width).toFixed(3)) }; }""")

    def reaches(self, state, file=None, seconds=12):
        try:
            until("", lambda: (lambda n: n["state"] == state and file in (None, n.get("file")))(self.now()), seconds)
        except AssertionError:
            raise AssertionError(f"the viewer never got to {state!r} with {file}: {self.now()}") from None
        return self.now()

    def plays(self, file, after=0.0):
        """The picture and the sound of this video are really running."""
        self.reaches("play", file)
        until(f"{file} runs", lambda: self.now()["at"] > after + 0.25)
        n = self.now()
        assert n["high"] == 1280 and not n["paused"], n
        at = list(self.NAMES).index(file)
        assert n["bars"][:at] == [1] * at and 0 < n["bars"][at] < 1 and not any(n["bars"][at + 1:]), (file, n["bars"])
        assert n["title"] == self.NAMES[file], n
        return n

    def open(self, file):
        self.page.locator(f'.story[data-video="{file}"]').click()
        return self.plays(file, 0.4)  # for 0.6 seconds a second click in the same place does nothing

    def press(self, name):
        self.box.get_by_role("button", name=name, exact=True).click()

    def caption(self):
        """The words that are really painted on the video."""
        def words(n, cue=False):
            cue = cue or "cue" in n.get("attributes", [])
            return [n["nodeValue"]] * (cue and n["nodeName"] == "#text") + [w for k in n.get("children", []) + n.get("shadowRoots", []) for w in words(k, cue)]
        return " ".join(words(self.tools.send("DOM.getDocument", {"depth": -1, "pierce": True})["root"]))

    def spot(self, across, down=0.4):
        """A point of the video, as shares of its width and height."""
        b = self.box.locator("video").bounding_box()
        return b["x"] + b["width"] * across, b["y"] + b["height"] * down

    def tap(self, across):
        (self.page.touchscreen.tap if self.page.evaluate("navigator.maxTouchPoints") else self.page.mouse.click)(*self.spot(across))

    def touch(self, kind, fingers={}, **more):
        """What a touch screen says: these fingers, {number: (x, y)}, come down, move or lift. An end without any lifts them all."""
        self.tools.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"id": n, "x": x, "y": y} for n, (x, y) in fingers.items()], **more})

    def finger(self, kind, dx=0, dy=0):
        """One step of a finger that comes down on the right side of the video."""
        if kind == "touchStart":
            self.start = self.spot(0.7)
        self.touch(kind, {} if kind == "touchEnd" else {0: (self.start[0] + dx, self.start[1] + dy)})

    def swipe(self, dx, dy):
        self.finger("touchStart")
        for step in range(1, 9):
            self.finger("touchMove", dx * step / 8, dy * step / 8)
            self.page.wait_for_timeout(16)
        self.finger("touchEnd")

    def pinch(self, start, end):
        """Two fingers, one above the other, move from so far apart to so far."""
        for step in range(9):
            half = (start + (end - start) * step / 8) / 2
            self.touch("touchMove" if step else "touchStart", {0: (195, 420 - half), 1: (195, 420 + half)})
            self.page.wait_for_timeout(16)
        self.touch("touchEnd")

    def keep_down(self, key):
        """A key kept down: the keyboard says it again and again."""
        for _ in range(4):
            self.page.keyboard.down(key)
            self.page.wait_for_timeout(60)
        self.page.keyboard.up(key)

    def watch_page(self):
        """Count the clicks that reach the page behind from now on, and let none of them do anything."""
        self.page.evaluate("window.stray = 0; addEventListener('click', e => { if (!e.target.closest('.vid')) { stray++; e.preventDefault(); } })")

    def resize(self, width, height):
        """Another size of window. The browser needs up to four pictures until the circles and the video lie right in it: wait for ten without a change."""
        self.page.set_viewport_size({"width": width, "height": height})
        self.page.evaluate("""() => new Promise(done => { let was, same = 0;
          const look = () => { const now = [...document.querySelectorAll('.story, .vid-film')].map(e => Object.values(e.getBoundingClientRect().toJSON())).join();
            same = now === was ? same + 1 : 0; was = now; if (same < 10) requestAnimationFrame(look); else done(); }; look(); })""")

    def skip_to(self, left):
        """Go to this many seconds before the end."""
        self.page.evaluate("left => { const v = document.querySelector('.vid video'); v.currentTime = v.duration - left; }", left)

    def fits(self, up=0, side=0, down=0):
        """The whole video in the window, upright 9 to 16, with every button beside it and big enough for a finger.
        On an iPhone some of the window lies under the notch (up or side) and the home bar (down)."""
        until("the viewer has opened, or found its new size", lambda: not self.page.evaluate("""() => document.querySelector('.vid').getAnimations({ subtree: true })
          .some(a => a.playState === 'running' && a.animationName !== 'vid-turn')"""))
        r = self.page.evaluate("""() => { const b = document.querySelector('.vid'), box = e => { const r = e.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom].map(n => +n.toFixed(1)); };
          const shown = e => e.checkVisibility({ opacityProperty: true, visibilityProperty: true });
          return { film: box(b.querySelector('video')), size: [innerWidth, innerHeight], back: getComputedStyle(b).backgroundColor, round: ['.vid-bars', '.vid-head', '.vid-chat'].map(q => box(b.querySelector(q))),
            taps: [...b.querySelectorAll('button:not([aria-hidden]), a')].filter(shown).map(e => [e.getAttribute('aria-label') || e.textContent, ...box(e)]) }; }""")
        left, top, right, bottom = r["film"]
        width, height = r["size"]
        assert r["back"].startswith("rgb("), ("the page behind shines through", r["back"])
        assert left >= side and top >= up and right <= width - side and bottom <= height - down and abs((bottom - top) * 9 / 16 - (right - left)) < 1.5, ("the video is cut", r)
        assert (bottom - top) / (height - up - down) > (0.9 if width / height >= 4 / 3 else 0.76) or right - left > width - 1, ("the video could be bigger", r)
        for a, b, c, d in r["round"]:
            assert c <= left + 1 or a >= right - 1 or d <= top + 1 or b >= bottom - 1, ("something lies on the video", r)
        for name, a, b, c, d in r["taps"]:
            assert name and a >= side and b >= up and c <= width - side and d <= height - down and min(c - a, d - b) > 43.8, (name, "is cut or too small", r)

    def closed(self, opener):
        until("the viewer closes", lambda: self.now()["state"] == "closed")
        until("the video is let go, so the download stops", lambda: self.now()["src"] is None, 2)
        assert self.page.evaluate("document.activeElement.dataset.video") == opener, "the focus is not back on what opened the viewer"


@group
def settings(browser):
    """People with their own settings and screens: larger text, a zoomed page, a dark theme, high contrast, a camera in the screen."""
    ends = lambda page, part: (lambda b: b["x"] + b["width"])(page.locator(part).first.bounding_box())  # noqa: E731
    large = browser.browser_type.launch(executable_path=os.environ.get("CHROMIUM_PATH"), channel=None if os.environ.get("CHROMIUM_PATH") else "chrome",
                                        args=["--blink-settings=defaultFontSize=24"])
    for who, size, zoom in ((browser, 16, (240, 280, 320, 360, 390)), (large, 24, (360, 390))):
        for width in zoom:
            page = visit(who, "/", width, 640, has_touch=True, is_mobile=True)
            assert page.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)") == size
            assert page.evaluate("innerWidth") == width, (width, size, "something makes the page wider than the screen", page.evaluate("innerWidth"))
            edge, tab = ends(page, ".menu-btn"), ends(page, "#app [role=tab]:last-child")
            assert width - 24 < edge <= width - 8, (width, size, "the Menu button is not at the edge of the screen", edge)
            assert tab <= width, (width, size, "the last tab of the app is cut off", tab)
            page.locator(".menu-btn").click()
            assert page.locator("#menu a").first.is_visible(), (width, size)
            close(page)
    large.close()
    # On the first screen the headline stays below the header, the last line is not cut off, and all of it can be read on the photo.
    for size, width, height in ((20, 320, 568), (24, 360, 640), (20, 700, 1000), (24, 820, 1180), (24, 1024, 600), (24, 1280, 600), (20, 1366, 768), (32, 1366, 768), (24, 1920, 945)):
        page = visit(browser, "/", width, height, reduced_motion="reduce")
        page.context.new_cdp_session(page).send("Page.setFontSizes", {"fontSizes": {"standard": size, "fixed": size}})
        until("the letters are larger", lambda: page.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)") == size)  # noqa: B023
        bar, head, last, end = page.evaluate("""() => { const box = e => e.getBoundingClientRect(), all = [...document.querySelectorAll('.hero *')].map(e => box(e).bottom);
          return [box(document.querySelector('.top')).bottom, box(document.querySelector('#h1')).top, Math.max(...all), box(document.querySelector('.talk')).bottom]; }""")
        assert head >= bar - 1 and last <= end + 1, (width, height, size, "the words of the first screen do not fit in it", dict(header=bar, headline=head, last=last, end=end))
        for part, least in (("#h1", 3), (".lede", 4.5)):
            b = page.locator(part).first.bounding_box()
            if b["y"] + b["height"] < height:
                assert contrast(page, part) >= least, (width, height, size, part, "is hard to read on the photo", round(contrast(page, part), 2))
        crossed = page.evaluate("""() => { const box = e => e.getBoundingClientRect(), b = box(document.querySelector('.hero-bank'));
          return b.width > 0 && [...document.querySelectorAll('.story')].some(e => box(e).bottom > b.top && box(e).top < b.bottom); }""")
        assert not crossed, (width, height, size, "the names of the videos lie on the line about the bank")
        close(page)
    # A small phone on its side is too low for the whole menu. The menu moves under a finger, and the page behind it does not.
    page = visit(browser, "/", 568, 232, has_touch=True, is_mobile=True, reduced_motion="reduce")
    page.locator(".menu-btn").click()
    assert page.locator("#menu").evaluate("m => m.scrollHeight > m.clientHeight + 40"), "this screen is not too low for the menu, so it checks nothing"
    swipe(page, 300, 210)
    page.wait_for_timeout(300)
    last = page.locator("#menu a").last.bounding_box()
    assert last["y"] + last["height"] <= 232, ("the end of the menu cannot be reached", last)
    assert page.evaluate("scrollY") == 0, "the page moves behind the open menu"
    close(page)

    # Chrome and Samsung Internet can darken every site that does not say it is a light one. WhatsApp's screen would be spoilt.
    page = visit(browser, "/", 390, 844, reduced_motion="reduce", color_scheme="dark")
    page.locator(".wa-head").evaluate("e => scrollTo({ top: e.getBoundingClientRect().top + scrollY - 200, behavior: 'instant' })")
    seen = lambda: page.evaluate("async png => { " + PIXELS + "const d = (await read(png)).data; return [...d.slice(0, 3)]; }",  # noqa: E731
                                 base64.b64encode(page.locator(".wa-head").screenshot()).decode())
    light = seen()
    page.context.new_cdp_session(page).send("Emulation.setAutoDarkModeOverride", {"enabled": True})
    page.wait_for_timeout(200)
    assert seen() == light, ("a phone with a dark theme changes the colours", light, seen())
    close(page)

    # Windows' high contrast: what is drawn with a background has to stay.
    page = visit(browser, "/", 1280, 900, forced_colors="active", color_scheme="dark", reduced_motion="reduce")
    page.locator(".qa summary").first.scroll_into_view_if_needed()
    plus = page.locator(".qa summary").first.evaluate("e => { const r = e.getBoundingClientRect(); return { x: r.right - 34, y: r.top, width: 34, height: r.height }; }")
    ink = page.evaluate("async png => { " + PIXELS + """const { data: d } = await read(png); let n = 0;
      for (let i = 4; i < d.length; i += 4) if (Math.abs(d[i] - d[0]) + Math.abs(d[i + 1] - d[1]) + Math.abs(d[i + 2] - d[2]) > 90) n++; return n; }""",
                        base64.b64encode(page.screenshot(clip=plus)).decode())
    assert ink > 20, ("the plus of a question cannot be seen in high contrast", ink)
    close(page)

    # An iPhone on its side has the camera 59 pixels into the page.
    page = visit(browser, "/", 852, 393, has_touch=True, is_mobile=True, reduced_motion="reduce")
    page.context.new_cdp_session(page).send("Emulation.setSafeAreaInsetsOverride", {"insets": {"left": 59, "leftMax": 59, "right": 59, "rightMax": 59, "bottom": 21, "bottomMax": 21}})
    page.wait_for_timeout(200)
    under = page.evaluate("""[...document.querySelectorAll('h1, h2, h3, p, dt, dd, summary, .logo, .btn, .foot a, td, th')].filter(e => {
      if (e.closest('.phone, .menu, .stories, .skip, dialog') || !e.textContent.trim()) return false;
      const r = document.createRange(); r.selectNodeContents(e);
      return [...r.getClientRects()].some(b => b.width > 1 && (b.left < 59 || b.right > innerWidth - 59)); }).map(e => e.outerHTML.slice(0, 80))""")
    assert not under, ("words lie under the camera", under[:6])
    close(page)


@group
def videos(browser):
    """The short videos: the row of circles, and the viewer they open, by finger, mouse and keyboard."""
    names, rounds = Viewer.NAMES, sorted(f"{n}-round.webp" for n in Viewer.NAMES)
    dropped = (".mp4 net::ERR_ABORTED",)  # what the browser says when a video is let go

    # iPhones ask for a video in parts, and play nothing if the whole file comes back.
    size = (SITE / "assets/landing-v5/video/send.mp4").stat().st_size
    asks = browser.new_context().request
    for part, code, span, length in (("bytes=0-1", 206, f"bytes 0-1/{size}", 2), (f"bytes={size - 9}-", 206, f"bytes {size - 9}-{size - 1}/{size}", 9),
                                     ("bytes=-5", 206, f"bytes {size - 5}-{size - 1}/{size}", 5), (f"bytes=7-{size + 9}", 206, f"bytes 7-{size - 1}/{size}", size - 7),
                                     (f"bytes={size}-", 416, f"bytes */{size}", None)):
        got = asks.get(BASE + "/assets/landing-v5/video/send.mp4", headers={"Range": part})
        assert (got.status, got.headers.get("content-range")) == (code, span), (part, got.status, got.headers)
        assert length in (None, len(got.body())), (part, len(got.body()))
    for file, kind in (("send.mp4", "video/mp4"), ("send.vtt", "text/vtt")):
        got = asks.get(BASE + "/assets/landing-v5/video/" + file)
        assert got.status == 200 and got.headers["content-type"].startswith(kind), (file, got.status, got.headers)

    # The row: six, in this order, and nothing is fetched but the round pictures.
    page = visit(browser, "/", 320, 900, reduced_motion="reduce")
    v = Viewer(page)
    for width in (320, 360, 390, 430, 600, 820, 1000, 1280, 1920):
        v.resize(width, 900)
        row = page.evaluate("""() => { const list = document.querySelector('ul.stories'), box = e => { const b = e.getBoundingClientRect(); return [b.left, b.right, b.width, b.height]; };
          const text = a => { const r = document.createRange(); r.selectNodeContents(a.lastChild); return [...r.getClientRects()].map(b => [b.left, b.right, b.width]); };
          const all = [...list.querySelectorAll('li > a.story')];
          return { name: list.getAttribute('aria-label'), links: all.map(a => [a.dataset.video, a.textContent.trim(), a.getAttribute('href')]), taps: all.map(box),
            rings: all.map(a => box(a.querySelector('.story-ring'))), pics: all.map(a => box(a.querySelector('img'))), words: all.map(text), size: parseFloat(getComputedStyle(all[0]).fontSize),
            edge: Math.min(list.getBoundingClientRect().right, innerWidth), bar: getComputedStyle(list).scrollbarWidth, moves: list.scrollWidth > list.clientWidth + 1 }; }""")
        assert row["name"] == "Short videos" and row["links"] == [[n, t, f"assets/landing-v5/video/{n}.mp4"] for n, t in names.items()], row["links"]
        got = page.evaluate("performance.getEntriesByType('resource').map(r => r.name).filter(n => n.includes('/video/')).map(n => n.split('/').pop())")
        assert sorted(got) == rounds, (width, "fetched before anybody pressed", got)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"the row makes the page scroll sideways at {width}px"
        assert all(62 <= p[2] <= 68 and abs(p[2] - p[3]) < 0.6 for p in row["pics"]), (width, row["pics"])
        assert all(min(t[2:]) >= 44 for t in row["taps"]) and 13 <= row["size"] <= 14, (width, row["taps"], row["size"])
        assert all(len(w) == 1 for w in row["words"]), (width, "a label takes two lines", row["words"])
        gaps = [b[0][0] - a[0][1] for a, b in zip(row["words"], row["words"][1:])]
        assert min(gaps) >= 8, (width, "two labels are so close that they read as one", gaps)
        half = [round((row["edge"] - r[0]) / r[2], 2) for r in row["rings"] if r[0] < row["edge"] < r[1]]
        assert half and 0.3 <= half[0] <= 0.75 if row["moves"] else not half, (width, "the last circle should be cut, so people see there is more", half)
        assert row["bar"] == "none", "the row shows a scroll bar"
        page.locator(".stories").screenshot(path=os.path.join(os.environ["SHOTS"], f"row-{width}.png")) if os.environ.get("SHOTS") else None
    # By keyboard each circle comes in whole, with its focus ring, and the page stays where it is.
    v.resize(390, 900)
    page.locator(".story").first.focus()
    for key in ["Tab"] * 5 + ["Shift+Tab"] * 5:
        high = page.evaluate("scrollY")
        page.keyboard.press(key)
        file, left, right = page.evaluate("(a => { const r = a.getBoundingClientRect(); return [a.dataset.video, r.left, r.right]; })(document.activeElement)")
        assert left >= 6 and right <= 384 and page.evaluate("scrollY") == high, (file, "is cut when the keyboard reaches it", left, right)
    # Older iPhones (iOS 15) know no container queries, and only one word after "overflow".
    old = re.sub(r"overflow: \w+ \w+;", "", (SITE / "stories.css").read_text(encoding="utf-8")).replace("cqi", "zz").replace("@container", "@none")
    page.route("**/stories.css*", lambda r: r.fulfill(content_type="text/css", body=old))
    page.reload()
    page.evaluate("document.fonts.ready.then(() => 1)")
    for width in (320, 375, 414, 1280):
        v.resize(width, 900)
        gaps, side = page.evaluate("""() => { const words = [...document.querySelectorAll('.story')].map(a => { const r = document.createRange(); r.selectNodeContents(a.lastChild); return r.getBoundingClientRect(); });
          return [words.slice(1).map((w, i) => w.left - words[i].right), document.documentElement.scrollWidth - innerWidth]; }""")
        assert min(gaps) >= 5 and side <= 0, (width, "in an older browser two labels touch, or the page scrolls sideways", gaps, side)
    # Each video starts on the picture of its cover. One that fades in from black would flash when the cover makes way for it.
    apart = page.evaluate("""names => Promise.all(names.map(async n => { const file = `assets/landing-v5/video/${n}`, g = new OffscreenCanvas(9, 16).getContext('2d');
      const film = Object.assign(document.createElement('video'), { muted: true, preload: 'auto', src: file + '.mp4' }), cover = Object.assign(new Image(), { src: file + '.webp' });
      await Promise.all([cover.decode(), new Promise(done => film.addEventListener('loadeddata', done))]);
      const [a, b] = [film, cover].map(x => { g.drawImage(x, 0, 0, 9, 16); return g.getImageData(0, 0, 9, 16).data; });
      return [n, Math.round(a.reduce((sum, x, i) => sum + Math.abs(x - b[i]), 0) / a.length)]; }))""", list(names))
    assert max(n for _, n in apart) < 60, ("a video starts on another picture than its cover", apart)
    close(page, expected=dropped)

    # Without JavaScript a circle is a link to the video.
    page = browser.new_context(java_script_enabled=False).new_page()
    page.goto(BASE + "/")
    page.locator('.story[data-video="voice"]').click()
    page.wait_for_url("**/voice.mp4")
    page.context.close()

    # Each circle opens its own video, playing with sound, and only that one is fetched.
    page = visit(browser, "/", 1280, 800)
    v = Viewer(page)
    for file in names:
        v.asked.clear()
        n = v.open(file)
        assert not n["muted"] and n["heard"] and n["captions"] == "disabled", (file, "should start with sound and without captions", n)
        assert set(v.asked) <= {f"{file}.mp4", f"{file}.webp", f"{file}-round.webp"}, (file, "also fetched", v.asked)
        page.keyboard.press("Escape")
        v.closed(file)
    for file in ("send", "join"):  # many people double-click everything: the second click is not meant for the viewer
        page.locator(f'.story[data-video="{file}"]').dblclick()
        page.wait_for_timeout(300)
        v.plays(file)
        page.keyboard.press("Escape")
        v.closed(file)
    seen = page.locator(".story").evaluate_all("all => all.map(a => getComputedStyle(a.querySelector('.story-ring'), '::before').borderTopColor)")
    assert len(set(seen)) == 1 and seen[0] != "rgb(37, 211, 102)", f"the rings of opened videos stay green: {seen}"
    close(page, expected=dropped)
    page = visit(browser, "/", 1280, 800, reduced_motion="reduce")
    ring = page.locator(".story-ring").first.evaluate("e => getComputedStyle(e, '::before').borderTopColor")
    assert ring == "rgb(37, 211, 102)", f"a new page should have green rings again, not {ring}"
    close(page)

    # On a phone: tap right and left, press and hold, swipe down. The picture is whole, and nothing lies on it.
    page = visit(browser, "/", 390, 844, has_touch=True, is_mobile=True, device_scale_factor=2)
    v = Viewer(page)
    tint = lambda: page.evaluate("document.querySelector('meta[name=theme-color]').content")
    light = tint()
    # Two quick taps on a slow phone: the second one is handled when the viewer is already open. On the cross it closes it. In the same
    # place it does nothing: that was a double tap on the circle. What counts is when the finger came down.
    page.locator(".stories").scroll_into_view_if_needed()
    ring = page.locator('.story[data-video="screenshot"]').bounding_box()
    circle = ring["x"] + 34, ring["y"] + 34
    for second, state in (((362, 36), "closed"), (circle, "play")):
        now = time.time()
        for spot, later in ((circle, 0), (second, 0.15)):
            v.touch("touchStart", {0: spot}, timestamp=now + later)
            v.touch("touchEnd", timestamp=now + later + 0.05)
            if not later:
                v.reaches("play", "screenshot")
            page.wait_for_timeout(500)
        n = v.now()
        assert (n["state"], n.get("file", "screenshot")) == (state, "screenshot"), ("two quick taps, the second one at", second, "should lead to", state, n)
    v.plays("screenshot")
    v.fits()
    assert v.box.locator("video").bounding_box()["width"] == 390, "the video should fill the width of a 390 px phone"
    assert tint() == "#04110f", "the phone's own bar should be as dark as the viewer"
    shot(page, "video-phone")
    v.tap(0.8)
    v.plays("voice")
    v.tap(0.1)
    v.plays("screenshot")  # the left side of a video that has just started: the one before
    until("two seconds have played", lambda: v.now()["at"] > 2.1)
    v.tap(0.1)
    until("the left side goes back to the start", lambda: v.now()["at"] < 1.5)
    v.plays("screenshot")
    v.finger("touchStart")
    v.reaches("hold", "screenshot")
    page.wait_for_timeout(600)
    held = v.now()
    assert held["paused"] and page.evaluate("getComputedStyle(document.querySelector('.vid-head')).opacity") == "0", ("holding should pause, and hide the buttons", held)
    page.wait_for_timeout(200)
    assert v.now()["at"] == held["at"], "the video runs on under a finger"
    v.finger("touchEnd")
    v.plays("screenshot", held["at"])
    page.evaluate("Object.defineProperty(document, 'hidden', { value: true, configurable: true }); document.dispatchEvent(new Event('visibilitychange'))")
    v.reaches("pause", "screenshot")  # the visitor went to another tab
    page.evaluate("delete document.hidden")
    v.press("Play")
    v.plays("screenshot")
    v.swipe(0, 60)
    v.plays("screenshot")  # too short: it springs back
    v.swipe(-120, 0)
    v.plays("voice")
    v.swipe(120, 0)
    v.plays("screenshot")
    v.swipe(0, 260)
    v.closed("screenshot")
    # A thumb rests on the phone while another finger taps: the viewer stays where it is, and the video waits for the thumb.
    v.open("voice")
    thumb, place = {0: (24, 520)}, v.box.bounding_box()
    for kind, fingers in (("touchStart", thumb), ("touchStart", {**thumb, 1: (120, 700)}), ("touchMove", {**thumb, 1: (120, 703)}), ("touchEnd", {1: (120, 703)})):
        v.touch(kind, fingers)
        page.wait_for_timeout(60)
        assert (v.now()["state"], v.box.bounding_box()) == ("hold", place), ("the thumb rests, but another finger says", kind, v.now(), v.box.bounding_box())
    v.touch("touchEnd")
    v.plays("voice")
    # Made larger with two fingers, one finger moves the picture about, as everywhere else. At the normal size it closes the viewer again.
    view = lambda: page.evaluate("[visualViewport.scale, visualViewport.offsetTop]")
    v.pinch(80, 280)
    until("two fingers make it larger", lambda: view()[0] > 1.5)
    seen = []
    for way in (-200, 200):
        v.swipe(0, way)
        page.wait_for_timeout(500)
        seen.append(view()[1])
    n = v.now()
    assert n["state"] == "play" and seen[0] > seen[1] + 40, ("made larger, one finger should move the picture about", seen, n)
    v.touch("touchStart", {0: (195, 420)})
    v.reaches("hold", "voice")
    page.wait_for_timeout(300)
    v.touch("touchEnd")
    n = v.plays("voice")
    page.touchscreen.tap(195, 420)
    until("holding and tapping work as before: here, near the left edge of the video, back to the start", lambda: v.now()["at"] < n["at"])
    v.pinch(500, 60)
    until("and smaller again", lambda: view()[0] == 1)
    v.swipe(0, 260)
    v.closed("voice")
    # Tapping through to the end, and once more: that tap is not meant for the page behind.
    v.open("join")
    v.watch_page()
    page.evaluate("document.querySelectorAll('.story').forEach(a => a.classList.add('seen'))")
    spot = v.spot(0.8, 0.5)
    for _ in range(2):
        page.touchscreen.tap(*spot)
        page.wait_for_timeout(80)
    page.wait_for_timeout(300)
    assert page.evaluate("stray") == 0, "one tap too many after the last video goes to the page behind"
    v.closed("join")
    # The phone's Back button closes the viewer, and the page is still there.
    v.open("pos")
    page.go_back()
    v.closed("pos")
    assert (page.url, tint()) == (BASE + "/", light), (page.url, tint())
    close(page, expected=dropped)

    # Sound and captions, the keys, the end of a video, and what it offers then.
    page = visit(browser, "/", 1280, 800)
    v = Viewer(page)
    page.locator('.story[data-video="screenshot"]').focus()
    v.asked.clear()
    v.keep_down("Enter")  # it opens the video, and doesn't stop and start it again and again
    v.plays("screenshot")
    v.fits()
    assert page.get_by_role("dialog", name="Screenshot").count() == 1, "the viewer has no name"
    assert page.evaluate("document.querySelector('.vid-name').ariaLive") == "polite", "the next title is not read out"
    assert page.evaluate("getComputedStyle(document.activeElement).outlineStyle") == "solid", "no focus ring in the viewer"
    page.keyboard.press("m")
    until("captions while the sound is off", lambda: page.evaluate("[...document.querySelector('.vid video').textTracks[0].activeCues || []].map(c => c.text).join()") != "")
    n = v.now()
    assert n["muted"] and n["captions"] == "showing", n
    v.press("Turn sound on")
    n = v.now()
    assert not n["muted"] and n["captions"] == "disabled", n
    page.keyboard.press("Space")
    v.reaches("pause", "screenshot")
    v.press("Play")
    v.plays("screenshot")
    v.skip_to(0.4)
    n = v.reaches("end", "screenshot")
    assert n["paused"] and n["bars"] == [1, 1, 0, 0, 0, 0], n
    shot(page, "video-end")
    page.wait_for_timeout(300)
    assert set(v.asked) == {f"screenshot{e}" for e in (".mp4", ".webp", ".vtt")}, ("at the end of a video nothing else is fetched", v.asked)
    # Whatever comes next, the buttons lie below the words of the closing card. Where only one has room there, it is "Next".
    for width, height in ((390, 844), (320, 568), (360, 560), (320, 460), (640, 320), (844, 390), (932, 430), (1280, 800)):
        v.resize(width, height)
        tops = page.evaluate("""titles => { const film = document.querySelector('.vid-film').getBoundingClientRect(), next = document.querySelector('.vid-next'), was = next.textContent;
          const all = titles.map(t => { next.textContent = 'Next: ' + t;
            return [t, next.checkVisibility(), Math.min(...[...next.parentNode.children].filter(b => b.checkVisibility()).map(b => +((b.getBoundingClientRect().top - film.top) / film.height).toFixed(2)))]; });
          next.textContent = was; return all; }""", list(names.values()))
        assert all(shown and top > 0.78 for _, shown, top in tops), (width, height, "a button lies on the words of the closing card", tops)
    v.press("Watch again")
    assert v.plays("screenshot")["at"] < 3
    v.skip_to(0.4)
    v.reaches("end", "screenshot")
    v.press("Next: Voice note")
    v.plays("voice")
    page.keyboard.press("ArrowRight")
    v.plays("pos")
    page.keyboard.press("ArrowLeft")
    v.plays("voice")
    v.press("Next")
    v.plays("pos")
    v.press("Back")
    v.plays("voice")
    chat = v.box.get_by_role("link", name="Start a chat")
    assert [chat.get_attribute(a) for a in ("href", "target", "rel")] == ["https://wa.me/2349062831750?text=Hi", "_blank", "noopener"]
    page.mouse.click(*v.spot(-0.6))  # the dark space beside the video
    v.closed("screenshot")
    # The last video offers one that was not opened yet, and when all were, the way out.
    v.open("join")
    v.skip_to(0.4)
    v.reaches("end", "join")
    v.press("Next: Send money")
    v.plays("send")
    v.box.get_by_role("button", name="Close").focus()
    v.keep_down("Enter")  # it closes the viewer, and doesn't open it again: Firefox presses a link too for as long as the key is down
    v.closed("join")
    assert not page.evaluate("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', repeat: true, bubbles: true, cancelable: true }))"), "Enter kept down opens the viewer again"
    # The cross lies over "Start a chat" at the top of the page. The second click of a double click is not meant for that.
    v.resize(1280, 720)
    v.open("voice")
    v.watch_page()
    v.box.get_by_role("button", name="Close").dblclick(delay=20)
    page.wait_for_timeout(500)
    assert page.evaluate("stray") == 0, "a double click on the cross goes on to the page behind"
    v.closed("voice")
    # Forward leads to a step without a viewer, and so does loading the page again with a video open. It goes back by itself, or the next Back would seem dead.
    page.evaluate("window.steps = 0; addEventListener('popstate', () => steps++); history.forward()")
    until("Forward goes back by itself", lambda: page.evaluate("[steps, history.state]") == [2, None], 3)
    page.evaluate("document.querySelector('#security').scrollIntoView({ behavior: 'instant' })")
    high = page.evaluate("scrollY")
    page.evaluate("document.querySelector('.story').click()")
    v.reaches("play")
    page.reload()
    until("a page loaded again with a video open goes back by itself", lambda: page.evaluate("history.state") is None, 3)
    page.wait_for_timeout(300)
    assert high > 900 and abs(page.evaluate("scrollY") - high) < 3, ("the page loaded again has lost its place", high, page.evaluate("scrollY"))
    v.resize(1280, 800)
    # Opened and closed ten times, also faster than the browser takes its steps back: nothing is left behind.
    steps = page.evaluate("history.length")
    for i in range(10):
        page.locator('.story[data-video="electricity"]').click()
        v.reaches("play", "electricity")
        page.go_back() if i % 2 else page.keyboard.press("Escape")
        v.closed("electricity")
    page.evaluate("for (let i = 0; i < 10; i++) { document.querySelector('.story').click(); document.querySelector('.vid').close(); }")
    page.evaluate("for (let i = 0; i < 10; i++) { document.querySelector('.vid').close(); document.querySelector('.story').click(); }")
    v.plays("send")
    page.go_back()
    v.closed("send")
    assert page.evaluate("history.length") <= steps, "opening the viewer leaves steps behind the Back button"
    assert page.evaluate("[history.state, localStorage.length, sessionStorage.length, document.cookie]") == [None, 0, 0, ""], "something was kept"
    close(page, expected=dropped)

    # The button on a photo opens its video. The page behind stays where it is, also for somebody who used the menu before.
    page = visit(browser, "/", 1280, 800)  # a new page: the browser jumps to the place in the address only once
    v = Viewer(page)
    page.locator('.top a[href="#security"]:visible').click()
    page.wait_for_timeout(1200)
    watch = page.locator("a.watch").first
    watch.scroll_into_view_if_needed()
    page.wait_for_timeout(600)
    behind = lambda: page.evaluate("(b => [location.hash, scrollY, b.left, b.top, b.width, b.height])(document.querySelector('main').getBoundingClientRect())")
    before = behind()
    for scroll, shut in ((0, lambda: page.keyboard.press("Escape")), (700, page.go_back)):
        watch.click()
        v.plays(watch.get_attribute("data-video"))
        page.mouse.wheel(0, scroll)
        shut()
        v.closed(watch.get_attribute("data-video"))
        page.wait_for_timeout(300)
        assert behind() == before and before[0] == "#security", ("the page behind the viewer moved", before, behind())
    close(page, expected=dropped)

    # A slow line: the cover, and a spinner after half a second. No line: say so, and try again.
    page = visit(browser, "/", 390, 844, has_touch=True, is_mobile=True)
    v, late = Viewer(page), []
    page.route("**/voice.mp4", lambda r: late.append(r))
    page.route("**/electricity.mp4", lambda r: r.abort())
    page.locator('.story[data-video="voice"]').tap()
    v.reaches("wait")
    assert v.box.get_by_role("button", name="Pause").count() == 1, "while it loads, the button at the top should say what it does"
    spin = lambda: page.evaluate("getComputedStyle(document.querySelector('.vid-spin')).opacity")
    assert spin() == "0", "the spinner should wait half a second"
    until("the spinner", lambda: spin() == "1", 2)
    assert v.box.locator("video").get_attribute("poster").endswith("/voice.webp")
    page.unroute("**/voice.mp4")
    late[0].continue_()
    v.plays("voice")
    v.press("Turn sound off")
    until("a caption on the video", lambda: v.caption() == "Send money with a voice note.")
    page.route("**/pos.mp4", lambda r: late.append(r))
    v.tap(0.8)
    v.reaches("wait", "pos")
    assert v.caption() == "", ("the next video still shows the last caption", v.caption())
    late[1].continue_()
    until("a caption on the next video", lambda: v.caption() != "")
    page.keyboard.press("Escape")
    v.closed("voice")
    page.wait_for_timeout(400)
    page.locator('.story[data-video="electricity"]').tap()
    v.reaches("fail")
    assert v.caption() == "", ("opened again it still shows the last caption", v.caption())
    assert v.box.get_by_text("This video didn’t load. Check your connection, then try again.").is_visible()
    shot(page, "video-fail")
    page.wait_for_timeout(400)
    v.press("Turn sound on")
    page.unroute("**/electricity.mp4")
    v.press("Try again")
    v.plays("electricity")
    # The line dies in the middle of a video without saying so. After 20 seconds (here one) the viewer says it, and goes on from there.
    page.evaluate("(wait => { window.limit = 1000; window.setTimeout = (f, ms, ...a) => wait(f, ms === 20000 ? limit : ms, ...a); })(setTimeout.bind(window))")
    film, held = (SITE / "assets/landing-v5/video/pos.mp4").read_bytes(), []
    def part(r):
        held.append(r)
        if len(held) == 1:  # the first 5 seconds arrive, and then nothing
            r.fulfill(status=206, body=film[:450000], headers={"content-type": "video/mp4", "accept-ranges": "bytes", "content-range": f"bytes 0-449999/{len(film)}"})
    page.route("**/pos.mp4", part)
    v.tap(0.1)  # the one before
    n = v.reaches("fail", "pos", 30)
    for r in held[1:]:
        r.abort()
    page.unroute("**/pos.mp4")
    page.evaluate("window.limit = 20000")
    v.box.get_by_role("alert").get_by_role("button", name="Try again").click()
    assert n["at"] > 1 and v.reaches("play", "pos")["at"] > n["at"] - 0.1, "'Try again' should go on where the video stopped"
    v.plays("pos", n["at"])
    v.tap(0.8)
    v.plays("electricity")
    # A browser that allows no sound: it plays without, the button says so, and one press brings the sound.
    page.evaluate("""() => { const play = HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play = function () { return this.muted ? play.call(this) : Promise.reject(new DOMException('', 'NotAllowedError')); }; }""")
    v.tap(0.8)
    n = v.plays("join")
    assert n["muted"] and n["captions"] == "showing", n
    v.press("Turn sound on")
    assert not v.now()["muted"]
    close(page, expected=dropped + ("net::ERR_FAILED",))

    # Less movement: the cover and a play button, and no video before that is pressed.
    page = visit(browser, "/", 390, 844, reduced_motion="reduce")
    v = Viewer(page)
    page.locator('.story[data-video="send"]').click()
    v.reaches("pause", "send")
    page.wait_for_timeout(400)
    v.tap(0.8)
    v.reaches("pause", "screenshot")
    page.wait_for_timeout(300)
    assert not [f for f in v.asked if f.endswith(".mp4")], ("with less movement nothing plays by itself", v.asked)
    shot(page, "video-calm")
    for width, height in ((320, 568), (360, 640), (390, 664), (412, 915), (820, 1180), (1000, 900), (844, 390), (667, 375), (1024, 768), (1280, 800), (1920, 1080)):
        v.resize(width, height)
        v.fits()
    for width, height, up, side, down in ((390, 844, 47, 0, 34), (844, 390, 0, 47, 21)):  # an iPhone, with its notch
        v.tools.send("Emulation.setSafeAreaInsetsOverride", {"insets": {"top": up, "left": side, "right": side, "bottom": down}})
        v.resize(width, height)
        v.fits(up, side, down)
    page.route("**/screenshot.mp4", lambda r: r.abort())
    v.press("Play")
    v.reaches("fail", "screenshot")
    page.unroute("**/screenshot.mp4")
    v.press("Play")  # does the same as "Try again"
    v.plays("screenshot")
    # With the contrast themes of Windows the page has only their few colours. The play marks and the bars are still there.
    page.emulate_media(forced_colors="active", color_scheme="dark", reduced_motion="reduce")
    colours = lambda: page.evaluate("[['.story-ring', '::after'], ['.vid-bars b'], ['.vid']].map(([q, part]) => getComputedStyle(document.querySelector(q), part).backgroundColor)")
    until("with forced colours the play marks are white and the bars can be seen", lambda: (lambda mark, bar, back: mark == "rgb(255, 255, 255)" and bar != back)(*colours()), 3)
    close(page, expected=dropped + ("net::ERR_FAILED",))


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
