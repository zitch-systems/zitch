"""Recognising "reset my PIN", and a PIN typed in the chat, however they are worded.

Only the exact words "reset pin" used to work without the AI. "I don't remember
my pin" typed under a payment card was read as "don't": it cancelled the payment
and said nothing about the PIN.
"""
import re
import unicodedata

from .ai import _CODE_DIGITS, _LONG_IDENTIFIER, _SHORT_CODE, BARE_CODE

#: The one warning for a PIN typed in the chat; the step that needed it follows.
PIN_IN_CHAT = "⚠️ Please don't type your PIN here. Delete that message."
#: The same where a code is (or may be) what is being waited for.
PIN_OR_CODE_IN_CHAT = "⚠️ Please don't type your PIN or code here. Delete that message."
BVN_IN_CHAT = "Please don't send your BVN in chat. Enter it on the secure form."

_NOT_WORDS = re.compile(r"[^a-z0-9]+")
#: Next to "pin", either side: "reset my pin", "my pin is locked".
_ASKS = frozenset((
    "reset", "resets", "resetting", "reseting", "rest", "change", "changing", "update", "replace",
    "recover", "unlock", "unblock", "forgot", "forget", "forgotten", "forgetting", "fogot",
    "lost", "locked", "blocked", "set", "create"))
#: "I don't remember my pin", "I no know my pin".
_KNOWS = frozenset(("remember", "recall", "know"))
_NOT = frozenset(("dont", "cant", "cannot", "not", "no", "didnt", "never", "couldnt"))
#: Someone else's PIN product, or a report that needs a person rather than a reset.
_OTHER = frozenset((
    "exam", "waec", "neco", "jamb", "nabteb", "card", "atm", "sim", "scratch", "token",
    "someone", "somebody", "hacked", "stolen", "stole", "scammed", "fraud"))
_NEAR = 5
_MAX_WORDS = 20


def asks_pin_reset(text: str) -> bool:
    low = (text or "").lower().replace("'", "").replace("’", "")
    words = _NOT_WORDS.sub(" ", low).split()
    if "pin" not in words or len(words) > _MAX_WORDS or _OTHER.intersection(words):
        return False
    if any(len(w) >= 10 and w.isdigit() for w in words):
        return False            # an account or phone number: a payment, not a reset
    at = words.index("pin")
    if at and words[at - 1] == "new":
        return True
    for i, word in enumerate(words):
        if abs(i - at) > _NEAR:
            continue
        denied = bool(_NOT.intersection(words[max(0, i - 2):i]))
        if (word in _ASKS and not denied) or (word in _KNOWS and denied):
            return True
    return False


# --------------------------------------------------------------------------- #
# a PIN or code typed in the chat
#
# "send Ada 5000 pin 482915" holds an amount and a PIN of the same shape. Taking
# the wrong one out would send 482,915, so the digits after the word are the PIN,
# and digits before it only when none follow.
# --------------------------------------------------------------------------- #
#: Not \b: "pin482915" is one word to it.
_WORD = r"(?<![a-z])(?:pin|otp|password|passcode|passwd)(?![a-z])"
#: "code" is also a bank's, a promo's and a dial code's word: six digits only.
_CODE_WORD = r"(?<![a-z])code(?![a-z])"
_OTHER_CODES = re.compile(
    r"bank|\b(?:promo|sort|swift|ussd|referral|invite|discount|coupon|voucher|product|country|"
    r"area|zip|postal|post|qr|dial|service|short|meter|agent)\W+code\b")
#: What stands between the word and its digits. Four or five digits after a comma,
#: a full stop or a new line are the next thing said: "I don set my pin. 5000 to Ada".
_JOIN = (r"(?:[ \t:=*_~`'\"()-]|(?<![a-z])(?:is|na|be|to|my|code|number|no|now|the|as|it|its|was|"
         r"will|should|would)(?![a-z]))*")
_LOOSE_JOIN = _JOIN.replace(r"[ \t:", r"[\s,.;:").replace(
    "(?:is|", "(?:i|got|get|receive|received|see|saw|sent|dey|not|work|working|wrong|correct|is|")
_STRONG = re.compile(r"[:=-]|\b(?:is|na|be|to)\b")
_END = r"(?![\d*#]|[.,]\d|\s*(?:k|naira|ngn)\b)"
_START = r"(?<![\d₦*#.,_])"
_SIX_TOGETHER = r"\d{6}"
_SIX = _CODE_DIGITS + "{5}"
_FEWER_TOGETHER = r"\d{4,5}"
_FEWER = _CODE_DIGITS + "{3,4}"
# Each is written out, not built in a loop, so common.test_slow_patterns can read it.
_AFTER = (
    re.compile(f"(?P<word>{_WORD})(?P<join>{_LOOSE_JOIN})(?P<code>{_SIX_TOGETHER}){_END}"),
    re.compile(f"(?P<word>{_WORD})(?P<join>{_LOOSE_JOIN})(?P<code>{_SIX}){_END}"),
    re.compile(f"(?P<word>{_WORD})(?P<join>{_JOIN})(?P<code>{_FEWER_TOGETHER}){_END}"),
    re.compile(f"(?P<word>{_WORD})(?P<join>{_JOIN})(?P<code>{_FEWER}){_END}"),
    re.compile(f"(?P<word>{_CODE_WORD})(?P<join>{_LOOSE_JOIN})(?P<code>{_SIX_TOGETHER}){_END}"),
    re.compile(f"(?P<word>{_CODE_WORD})(?P<join>{_LOOSE_JOIN})(?P<code>{_SIX}){_END}"))
_WHOSE = (r"(?:[\s:=*_~`'\"()-]|(?<![a-z])(?:my|the|your|zitch|bvn|nin|verification|confirmation|"
          r"im|be|transaction|secret|email|login|sign|in|whatsapp|reset|new|old|code|pin)(?![a-z]))*?")
_BACK_JOIN = rf"(?P<join>[\s:=-]*(?:(?:is|na|be)\b)?{_WHOSE})"
_BEFORE = (
    re.compile(f"{_START}(?P<code>{_SIX_TOGETHER}){_BACK_JOIN}(?P<word>{_WORD})"),
    re.compile(f"{_START}(?P<code>{_SIX}){_BACK_JOIN}(?P<word>{_WORD})"),
    re.compile(f"{_START}(?P<code>{_FEWER_TOGETHER}){_BACK_JOIN}(?P<word>{_WORD})"),
    re.compile(f"{_START}(?P<code>{_FEWER}){_BACK_JOIN}(?P<word>{_WORD})"),
    re.compile(f"{_START}(?P<code>{_SIX_TOGETHER}){_BACK_JOIN}(?P<word>{_CODE_WORD})"),
    re.compile(f"{_START}(?P<code>{_SIX}){_BACK_JOIN}(?P<word>{_CODE_WORD})"))
_NEXT_CODE = re.compile(rf"\s*(?:/|\bor\b)\s*(?P<code>\d{{6}}){_END}")
#: "with my pin", "and my new pin": gone with the PIN they lead to.
_LEAD = re.compile(r"(?:(?<![a-z])(?:with|use|using|and|then|here|this|is|na|be|my|the|enter|put|new|"
                   r"old|zitch|transaction|secret|abeg|please)[\s,.;:]+)+$")
#: Left on their own, these ask for nothing.
_FILLER = frozenset((
    "my", "is", "this", "here", "the", "na", "be", "it", "its", "that", "please", "pls", "plz",
    "abeg", "sir", "ma", "zitch", "transaction", "ok", "okay", "yes", "sure", "alright", "oya",
    "and", "a", "of", "for", "to", "thanks", "thank", "you", "o", "oo", "im"))
#: The SMS itself, pasted whole.
_OUR_SMS = re.compile(r"\bexpires? in\b|\bnever share\b")
#: What is wrong is the message, and it needs the word.
_TROUBLE = frozenset((
    "work", "working", "wrong", "correct",
    "someone", "somebody", "hacked", "stolen", "stole", "scammed", "fraud"))
#: "2 waec pin 5000" buys something; only a plain "my pin is 482915" beside one is a PIN.
_PRODUCT = _OTHER - _TROUBLE
_MY_PIN = re.compile(r"(?<![a-z])my\s+pin(?![a-z])\W*(?:(?:is|na|be)\b\W*)?\d{6}(?!\d)")
_EMAIL_THEN_CODE = re.compile(rf"\S@[^\s@]{{3,250}}\s+(?P<code>\d{{6}}){_END}\s*$")


def _only_filler(text: str) -> bool:
    return _FILLER.issuperset(_NOT_WORDS.sub(" ", text.lower().replace("'", "")).split())


_AIRTIME = frozenset(("recharge", "airtime", "topup", "vtu", "mtn", "glo", "airtel", "etisalat", "mobile"))
_MINE = re.compile(r"(?<![a-z])my\s+pin(?![a-z])")
_JUST_ASKED = re.compile(r"(?<![a-z])(?:send|pay|transfer|give|buy|recharge|load|withdraw)\s+$")
#: "250000 to Ada", but not "482915 to login".
_TO_DO = (r"(?!(?:pay|send|transfer|buy|confirm|approve|complete|finish|authori[sz]e|log|login|sign|"
          r"signin|open|enter|unlock|verify|reset|change|continue|proceed|do|use|get)\b)")
_TO_SOMEONE = re.compile(rf"\s*(?:to|for|give)\s+{_TO_DO}[a-z\d]")


#: How far before a number its "₦" or "send" is looked for. Reading from the start of the
#: message again for each number took half a second on a long list of them.
_BACK = 80


def _just_before(pattern, low: str, start: int) -> bool:
    return bool(pattern.search(low, max(0, start - _BACK), start))


def _the_amount(low: str, start: int, end: int) -> bool:
    """Whether these digits, the only short number in a message about a PIN, are what is
    being paid: "recharge pin 5000 mtn", "I got my pin 250000 to Ada". Six digits are
    only when they are a round sum."""
    said = low[start:end]
    if not re.fullmatch(r"\d{3,5}|\d{3}000", said) or re.search(
            r"\d", _LONG_IDENTIFIER.sub(" ", low[:start] + " " + low[end:])):
        return False
    return bool(_TO_SOMEONE.match(low, end) or _just_before(_JUST_ASKED, low, start)
                or len(said) < 6 and not _MINE.search(low)
                and _AIRTIME.intersection(re.findall(r"[a-z]+", low)))


def _said_with_word(low: str) -> list:
    """[(cut from, cut to, word at, [code spans])] for each code said beside its word."""
    words = set(_NOT_WORDS.sub(" ", low).split())
    if _PRODUCT.intersection(words) and not _MY_PIN.search(low):
        return []
    other_code = bool(_OTHER_CODES.search(low))
    found, free = [], low

    def take(start, end, word, codes):
        nonlocal free
        found.append((start, end, word, codes))
        free = free[:start] + "\x00" * (end - start) + free[end:]

    for pattern in _AFTER:
        for m in list(pattern.finditer(free)):
            if m["word"] == "code" and other_code:
                continue
            digits = re.sub(r"\D", "", m["code"])
            run = re.match(r"\d(?:[ -]?\d)*", low[m.start("code"):]).group(0)
            if re.fullmatch(r"0\d{10}", re.sub(r"\D", "", run)):
                continue            # a phone number typed in groups
            if not _STRONG.search(m["join"]) and (
                    len(digits) < 6 and re.match(r"(?:to|for)\b", low[m.end():].lstrip())
                    or _the_amount(low, *m.span("code"))):
                continue            # "use pin 5000 to Ada": an amount
            end, codes = m.end(), [m.span("code")]
            while (more := _NEXT_CODE.match(low, end)):
                codes.append(more.span("code"))
                end = more.end()
            take(m.start("word"), end, m.span("word"), codes)
    if not found:
        for pattern in _BEFORE:
            m = pattern.search(low)
            if m is None or (m["word"] == "code" and other_code):
                continue
            strong = (re.match(r"[\s:=-]*(?:is|na|be)\b|\s*[:=]", m["join"])
                      or re.match(r"\d{6}(?!\d)", low) and not m.start())
            if strong or _only_filler(low[:m.start()] + " " + low[m.end():]):
                take(m.start(), m.end(), m.span("word"), [m.span("code")])
                break
    # The same six digits again elsewhere in the message are the same PIN.
    for start, end in [span for hit in found for span in hit[3]]:
        for m in list(re.finditer(r"(?<!\d)\d{6}(?!\d)", free)):
            if m.group() == low[start:end]:
                take(m.start(), m.end(), None, [m.span()])
    return sorted(found, key=lambda hit: hit[0])


def _beside_open_page(low: str) -> list:
    """With a secure page waiting for a PIN or code, digits on a line of their own (or
    after an email address, or with only filler) are that. Anywhere else they are an
    amount: pasted bank details often end with one."""
    if (m := re.search(rf"(?<!\d){_SIX}{_END}", low)) and _only_filler(
            low[:m.start()] + " " + low[m.end():]):
        return [(0, len(low), None, [m.span()])]
    if m := _EMAIL_THEN_CODE.search(low):
        return [(*m.span("code"), None, [m.span("code")])]
    found, at = [], 0
    for line in low.split("\n"):
        if BARE_CODE.fullmatch(line) and "\n" in low.strip():
            found.append((at, at + len(line), None, [(at, at + len(line))]))
        at += len(line) + 1
    return found


def _codes(text: str, form_open: bool) -> list:
    # Same length as the original, so a position in one is a position in the other.
    low = "".join(c.lower() if len(c.lower()) == 1 else c for c in text).replace("9mobile", "_mobile")
    return _said_with_word(low) or (_beside_open_page(low) if form_open else [])


def carries_code(text: str, *, form_open: bool = False) -> str:
    """How this message holds a PIN or one-time code: "bare" (nothing else in it),
    "worded" (beside "pin", "otp"...), "line" (digits on their own line, only when
    `form_open`: a secure page is waiting for them) or "" for not at all."""
    text = text or ""
    if BARE_CODE.fullmatch(text):
        return "bare"
    found = _codes(text, form_open)
    if not found:
        return ""
    if any(word for _, _, word, _ in found):
        return "worded"
    return "bare" if found[0][:2] == (0, len(text)) else "line"


def without_code(text: str, *, form_open: bool = False) -> str:
    """The message with its PIN taken out, or "" when nothing is asked beside it."""
    text = text or ""
    if BARE_CODE.fullmatch(text):
        return ""
    found = _codes(text, form_open)
    if not found:
        return text
    low = text.lower()
    if _OUR_SMS.search(low):
        return ""
    trouble = _TROUBLE.intersection(_NOT_WORDS.sub(" ", low).split())
    left, at = "", 0
    for start, end, word, codes in found:
        before = text[at:start]
        if word and trouble:
            before = (text[at:codes[0][0]] if word[0] < codes[0][0]
                      else before + text[codes[-1][1]:word[1]])
        elif word and (lead := _LEAD.search(before.lower())):
            before = before[:lead.start()]
        left, at = left + before + " ", max(end, at)
    left += text[at:]
    left = re.sub(r"\s+(?=[,.;:])", "", re.sub(r"[ \t]+", " ", left))
    left = re.sub(r" *\n[\s]*", "\n", left).strip(" \n\t,.;:=/-")
    left = re.sub(r"(?i)^(?:and|then)\s+", "", left)
    return "" if _only_filler(left) else left


def code_alone(text: str) -> str:
    """The six digits, when the message is a code and nothing else: "otp is 482 915"."""
    if without_code(text, form_open=True):
        return ""
    digits = re.sub(r"\D", "", re.split(r"(?i)\bexpires? in\b", text or "")[0])
    return digits if len(digits) == 6 else ""


def _put(mark: str, spans: list, text: str) -> str:
    """`mark` in place of each span; spans that overlap are one."""
    joined: list = []
    for start, end in sorted(spans):
        if joined and start < joined[-1][1]:
            joined[-1][1] = max(end, joined[-1][1])
        else:
            joined.append([start, end])
    for start, end in reversed(joined):
        gap = " " if text[start:end].endswith(" ") else ""
        text = text[:start] + mark + gap + text[end:]
    return text


def mask_codes(text: str, mark: str, *, form_open: bool = False) -> str:
    """The message with only its PIN or code replaced; amounts beside it stay."""
    text = text or ""
    if BARE_CODE.fullmatch(text):
        return mark
    return _put(mark, [span for hit in _codes(text, form_open) for span in hit[3]], text)


# --------------------------------------------------------------------------- #
# the support log and the model's text
# --------------------------------------------------------------------------- #
_SECRET_WORD = re.compile(
    r"(?<![a-z])(?:pin|otp|code|password|passcode|passwd|cvv|cvc|secret)(?![a-z])")
#: The "n" of "p i n 482915" is not the naira's.
_CURRENCY_BEFORE = re.compile(
    r"(?:₦|(?<![a-z])(?<!p i )(?<!p\.i\.)(?<!p-i-)(?:n|ngn))\s*$|\d,$")
_UNIT = re.compile(r"(?:k|naira|ngn|mb|gb)\b")
_THOUSANDS = re.compile(r",\d{3}")
_ASKED_FOR = re.compile(
    r"(?<![a-z])(?:send|pay|transfer|give|buy|recharge|load|withdraw|borrow|save|make|change|"
    r"reduce|increase)(?:\s+[a-z]+){0,2}\s+$")
#: A phone or account number, then a code beside it.
_NUMBER_THEN_CODE = re.compile(
    rf"(?<!\d)(?P<number>0(?:[ -]?\d){{10}}|\d(?:[ -]?\d){{9}})[\s-]+{_CODE_DIGITS}{{3,5}}(?!\d)")
_TWICE = re.compile(r"(?<!\d)(\d{4,6})[\s,/-]+\1(?!\d)")
_ANY_DIGITS = re.compile(r"(?<![\d…])\d(?:[ .,/:*_\n-]{0,2}\d){2,}")
_DIGIT_WORD = r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine|double|triple)"
_SPELLED = re.compile(rf"(?i)(?<![a-z]){_DIGIT_WORD}(?:\W{{1,3}}{_DIGIT_WORD}){{3,}}(?![a-z])")


def _currency_after(low: str, end: int) -> bool:
    return bool(_THOUSANDS.match(low, end) or _UNIT.match(low[end:].lstrip()))


def _an_amount(low: str, start: int, end: int, *, waiting: bool) -> bool:
    """Whether these digits are plainly money rather than one more PIN."""
    if _just_before(_CURRENCY_BEFORE, low, start) or _currency_after(low, end):
        return True
    said = low[start:end]
    if not re.fullmatch(r"\d+|\d{1,3}(?:,\d{3})+", said):
        return False
    asked = _just_before(_ASKED_FOR, low, start)
    round_sum = said.endswith("00")
    return (asked and round_sum) if waiting else (len(said) < 6 or asked or round_sum)


# --------------------------------------------------------------------------- #
# numbers in words, and digits spread out
#
# "four eight two nine one five", "hudu takwas biyu tara", "48 and 29 and 15": a PIN
# is also said, or typed so that it does not look like one. Each digit and each number
# word counts as one, in English, Pidgin, Yoruba, Hausa and Igbo; an amount, a phone
# number and an account number count for nothing.
# --------------------------------------------------------------------------- #
#: This many left over are a PIN, a code or a BVN.
SECRET_LENGTH = 4
_NUMBER_WORDS = frozenset((
    "zero nought naught nil one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen twenty thirty forty fourty fifty sixty "
    "seventy eighty ninety double triple tri faiv fife siks sevun sevin eit nain "
    "odo okan ikan eeji eji meji eeta eta meta eerin erin merin aarun arun marun eefa efa mefa eeje "
    "meje eejo mejo eesan esan mesan eewa mewa "
    "sifili sifiri daya biyu uku hudu biyar shida bakwai takwas tara goma "
    "abuo ato ano isii asaa asato itoolu iteghete iri").split())
#: Everyday words as well ("I wan send", "e jo", "eni"): numbers only beside a real one.
_MAYBE_NUMBERS = frozenset("oh wan tu fo kan eni eje ejo ewa ise isi asa otu efu".split())
#: Between two of them, or at the end: "forty eight and twenty nine", "one to five o".
_BETWEEN = frozenset("and then a o to for da na".split())
#: "five hundred", "twenty five thousand": the one or two before it are an amount.
_SUM_AFTER = frozenset("hundred thousand million k grand naira ngn mb gb".split())
#: "dubu biyar", "puku ise", "egberun marun": the one or two after it are.
_SUM_BEFORE = frozenset("dubu dari puku nari egberun egbeerun ogorun".split())
_WORD_OR_NUMBER = re.compile(r"num_ref_\d+|…\d+|[a-z\x00]+|\d[\d\x00]*")
_SECRET_NAMES = frozenset(("pin", "otp", "password", "passcode", "passwd", "cvv", "cvc", "secret",
                           "bvn", "nin"))
_CLOCK = re.compile(r"(?<![\d:])\d{1,2}:\d{2}(?![\d:])")
_DIALLED = re.compile(r"[*#]\d")
#: How many other words may stand between a number and the word that makes it a secret.
_BESIDE = 4


def _plain(text: str) -> str:
    """Lower case without accents or keycaps, every character still at its place: a
    mark that stands on its own ("4️⃣", "ọ́") leaves a NUL, which no message holds."""
    if text.isascii():
        return text.lower()
    out = []
    for char in text:
        low = "".join(c for c in unicodedata.normalize("NFKD", char.lower())
                      if unicodedata.category(c) not in ("Mn", "Me", "Cf"))
        out.append("\x00" if not low else low if len(low) == 1 else char)
    return "".join(out).replace("ɗ", "d")


def _numbers(text: str, *, waiting: bool) -> tuple[list, list]:
    """([(start, end, how many digits and number words, whether any is a word, first
    and last place among the words)] for each unbroken run, [(place, start, word)])."""
    low = _plain(text)
    known = [m.span() for m in _LONG_IDENTIFIER.finditer(low)]
    if not waiting:
        known += [m.span() for m in _CLOCK.finditer(low)]
    runs, run, words, ahead = [], [], [], 0

    def close():
        if any(sure for *_, sure, _ in run) or len(run) > 2:
            runs.append((run[0][1], run[-1][2], sum(n for _, _, _, n, _, _ in run),
                         any(is_word for *_, is_word in run), run[0][0], run[-1][0]))
        run.clear()

    for at, m in enumerate(_WORD_OR_NUMBER.finditer(low)):
        start, end = m.span()
        word = m.group().replace("\x00", "")
        if word[:1].isdigit():
            money = (_an_amount(low, start, end, waiting=True)
                     or not waiting and len(word) > 2 and word.endswith("00"))
            if money or ahead or any(a <= start and end <= b for a, b in known):
                close()
            else:
                run.append((at, start, end, len(word), True, False))
        elif word in _NUMBER_WORDS or word in _MAYBE_NUMBERS:
            if not ahead:
                run.append((at, start, end, 1, word in _NUMBER_WORDS, True))
            ahead = max(0, ahead - 1)
            continue
        elif word in _SUM_AFTER:
            del run[-2:]
            close()
        elif word in _SUM_BEFORE:
            close()
            ahead = 2
            continue
        elif word and word not in _BETWEEN:
            close()
            words.append((at, start, word))
        ahead = 0
    close()
    return runs, words


def numbers_left(text: str) -> int:
    """For the log while a PIN, code or BVN is awaited: how many digits and number
    words are left that no amount, phone or account number accounts for."""
    return sum(run[2] for run in _numbers(text or "", waiting=True)[0])


def said_in_numbers(text: str) -> bool:
    """Whether a PIN or code is said here in words, or in digits spread out: "four eight
    two nine one five", "48 and 29 and 15". "3550" and "one or two" are not."""
    return any(count >= SECRET_LENGTH and (in_words or len(re.findall(r"\d+", text[start:end])) > 2)
               for start, end, count, in_words, _, _ in _numbers(text or "", waiting=True)[0])


def _in_words(text: str) -> tuple[list, set]:
    """(spans, where the words "pin", "bvn"... that they belong to start) of secrets
    said in words, or in digits no other rule here reads as one."""
    low = _plain(text)
    runs, words = _numbers(text, waiting=False)
    if not any(run[2] >= SECRET_LENGTH for run in runs):
        return [], set()
    names = {at: (start, word) for at, start, word in words if word in _SECRET_NAMES}
    if not _OTHER_CODES.search(low):
        names.update((at, (start, word)) for at, start, word in words if word == "code")
    for (at, start, a), (_, _, b), (last, _, c) in zip(words, words[1:], words[2:]):
        if a + b + c == "pin" and last == at + 2:
            names[last] = (start, "p i n")
    product = _PRODUCT.intersection(word for _, _, word in words)
    spans, used = [], set()
    for start, end, count, in_words, first, last in runs:
        near = [names[at] for at in names if first - _BESIDE <= at + 1 and at - 1 <= last + _BESIDE]
        digits = re.sub(r"\D", "", low[start:end])
        if count < SECRET_LENGTH or not near or not in_words and (product or _DIALLED.search(low)):
            continue
        if digits == low[start:end] and (
                not {"bvn", "nin", "p i n"}.intersection(word for _, word in near)
                or re.fullmatch(r"(?:19|20)\d\d", digits)):
            continue                    # one plain number: read by _said_with_word, or a year
        spans.append((start, end))
        used.update(at for at, _ in near)
    return spans, used


def mask_secrets(text: str, mark: str, *, form_open: bool = False) -> tuple[str, set]:
    """(the message with its PINs and codes replaced, the secret words in it that had
    no digits of their own). An amount said beside a PIN stays; with such a word left
    over, any short number may be what it means, and the caller masks them all."""
    text = text or ""
    if BARE_CODE.fullmatch(text):
        return mark, set()
    hits = _codes(text, form_open)
    spans, used = _in_words(text)
    left_over = {m.group() for m in _SECRET_WORD.finditer(text.lower())
                 if m.start() not in used
                 and not any(start <= m.start() < end for start, end, _, _ in hits)}
    text = _TWICE.sub(mark, _put(mark, spans + [span for hit in hits for span in hit[3]], text))
    low = text.lower().replace("9mobile", "_mobile")
    if left_over and not (hits or spans) and any(
            _the_amount(low, *m.span()) for m in _SHORT_CODE.finditer(low)):
        left_over = set()       # the one number in it is what is being paid
    if (hits or spans) and not left_over:
        low = text.lower()
        text = _SHORT_CODE.sub(
            lambda m: m.group() if low[:m.start()].endswith("…") or _an_amount(
                low, m.start(), m.end(), waiting=False) else mark, text)
    return text, left_over


def mask_while_waiting(text: str, mark: str) -> str:
    """For the log while a page waits for a PIN or code: every short number goes,
    however it is typed or spelled out, but a plain amount in an instruction. A
    phone or account number is reduced to its own last digits first, by the caller."""
    text = _SPELLED.sub(mark, text)
    low = text.lower()
    return _ANY_DIGITS.sub(
        lambda m: m.group() if _an_amount(low, m.start(), m.end(), waiting=True) else mark, text)


#: Six digits typed together, or in halves or pairs.
_SIX_DIGITS = re.compile(r"(?<!\d)(?:\d{6}|\d{3}[ -]\d{3}|\d\d[ -]\d\d[ -]\d\d)(?!\d)")
#: What a sum of money, or a number with a name of its own, is said with.
_MONEY_WORDS = frozenset((
    "send sending sent pay paying paid payment transfer transaction trf give buy recharge load topup withdraw "
    "withdrawal borrow save fund deposit credit credited debit debited charge charged refund loan "
    "repay price cost amount balance limit money cash naira bill total budget "
    "airtime data electricity light token meter cable mtn glo airtel 9mobile mobile etisalat "
    "bank mfb account acct aza ref reference ticket order receipt session id "
    "street road avenue close crescent estate house "
    "fi firanse ranse sanwo owo tura aika biya kudi ziga zigara zipu kwuo ego").split())
_AMOUNT_ASKED = re.compile(r"\b(?:how much|amount|price|budget|sum|elo|nawa|ego ole)\b")


def asks_amount(question: str) -> bool:
    """Whether this question of the assistant's is answered with an amount."""
    return bool(_AMOUNT_ASKED.search(str(question or "").lower()))


def hide_lone_code(text: str, mark: str) -> str:
    """"abeg use 482915": six digits that are the only number in the message, with no
    word or sign of money, a bank or an account, are far more often a PIN. A round sum
    ("I need 250000") is left alone."""
    text = text or ""
    low = _plain(text)
    m = _SIX_DIGITS.search(low)
    if m is None or len(re.findall(r"\d", low)) != 6 or m.group().endswith("000"):
        return text
    if ("@" in low or "[email" in low or "*" in low or "#" in low or _OTHER_CODES.search(low)
            or _just_before(_CURRENCY_BEFORE, low, m.start()) or _currency_after(low, m.end())
            or _TO_SOMEONE.match(low, m.end())):
        return text
    from transfers.bank_resolver import NICKNAMES

    words = set(re.findall(r"[a-z]+", low.replace("\x00", "")))
    if not words.isdisjoint(_MONEY_WORDS) or not words.isdisjoint(NICKNAMES):
        return text
    return _put(mark, [m.span()], text)


def split_number_and_code(text: str, mark: str) -> str:
    """"08030000000 482915" typed as one run: the number, and the code masked."""
    return _NUMBER_THEN_CODE.sub(lambda m: f"{m['number']} {mark}", text)
