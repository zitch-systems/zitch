"""Reading short messages the way people here type them, without the model.

"Mi AZA?", "Link has expired", "Like which time??", "Meni", "Can I use the bank
now?", "I speak Hausa" (28 Dec 2026): each had one clear meaning, and each got the
model's guess or "Sorry, I didn't get that".

No database and no network. Every reader takes the WHOLE message, without courtesy
words, or reads nothing: "send 5k to my aza" is a transfer, and "Mena" is somebody's
name. None of them reads an amount, a recipient or a "yes". What to do about a
reading, and when one may not be acted on, is whatsapp.router's.
"""
import re
import unicodedata

_COURTESY = frozenset((
    "abeg", "pls", "please", "plz", "plss", "biko", "jare", "jor", "o", "oo", "ooo", "na", "sir",
    "ma", "madam", "boss", "oga", "bro", "dear", "zitch", "ehn", "hi", "hello", "hey", "ok",
    "okay", "oya", "now", "sha"))


def _words(text) -> list:
    """The words in lower case without accents, tone marks or punctuation, and
    without courtesy words at either end."""
    low = unicodedata.normalize("NFKD", str(text or "").lower()).replace("’", "'").replace("`", "'")
    low = "".join(c for c in low if not unicodedata.combining(c))
    words = re.sub(r"[^\w']", " ", low).split()
    while words and words[0] in _COURTESY:
        words.pop(0)
    while words and words[-1] in _COURTESY:
        words.pop()
    return words


def _line(text, longest: int) -> str:
    """The message as one line of words, or "" when it is too long to be one short
    request. The patterns below may therefore rely on single spaces."""
    low = " ".join(_words(text))
    return low if len(low) <= longest else ""


# --------------------------------------------------------------------------- #
# commands, misspelt
#
# A guess here can drop what the customer is doing, so short words come from a list
# and only words of five letters or more are compared by their letters. "stop",
# "start", "send" and "data" are never guessed.
# --------------------------------------------------------------------------- #
_AS_TYPED = {
    **dict.fromkeys((
        "meni", "mene", "memi", "menue", "mennu", "manu", "meun", "mneu", "memu", "menyu", "menus",
        "mnu", "minu", "main menu", "the menu", "show menu", "show me menu", "show me the menu",
        "open menu", "back to menu", "go to menu", "see menu", "menu list"), "menu"),
    **dict.fromkeys((
        "cancel it", "cancel this", "cancel that", "cancel am", "cancle it", "leave it",
        "forget it", "comot"), "cancel"),
    **dict.fromkeys(("help me", "i need help", "need help", "helpp", "hlep", "halp"), "help"),
    **dict.fromkeys(("bal", "balnc", "blance", "balace"), "balance"),
    **dict.fromkeys(("trf", "tranfer"), "transfer"),
    **dict.fromkeys(("airtym", "aitime"), "airtime"),
    **dict.fromkeys(("data plan", "data plans", "show me data plans"), "data"),
}
#: A command by itself, one or two letters out.
_COMMANDS = {
    "cancel": "cancel", "balance": "balance", "transfer": "transfer", "airtime": "airtime",
    "recharge": "airtime", "history": "history", "transactions": "history", "support": "support",
    "account": "account number", "verify": "verify", "statement": "statement",
    "electricity": "electricity", "deposit": "add money"}
_PAIRS = {
    ("account", "number"): "account number", ("account", "details"): "account details",
    ("account", "balance"): "balance", ("check", "balance"): "balance",
    ("my", "balance"): "balance", ("send", "money"): "send money", ("add", "money"): "add money",
    ("transaction", "history"): "history", ("buy", "airtime"): "airtime", ("buy", "data"): "data",
    ("reset", "pin"): "reset pin", ("pay", "bill"): "bill", ("pay", "bills"): "bill",
    ("customer", "care"): "support"}
#: Other ways the short words of a pair are typed.
_SHORT_FORMS = {"money": ("mony", "moni", "monney"), "data": ("dta",), "pin": ("pn",),
                "number": ("no", "num", "numb", "numbr", "nomba", "nos"), "my": ("mi",),
                "send": ("snd", "semd", "sned"), "check": ("chek",)}
#: Real words and names a letter or two from a command, and words for something
#: already done: "deposited" is a report, not a request to add money.
_NOT_COMMANDS = frozenset((
    "accent", "account's", "airline", "airlines", "amount", "anytime", "balanced", "ballot",
    "bedtime", "cancels", "canceled", "cancer", "cannel", "chancel", "deposite", "deposited",
    "deposits", "historic", "mystery", "recharged", "recharges", "settlement", "supper",
    "supporter", "supports", "transfered", "transform", "transporter", "variety", "verity"))
_PLANS = re.compile(
    r"(?:which|what|wetin)(?: (?:be|are))?(?: the)?(?: data)? plans?"
    r"(?: (?:can i buy|do you have|are available|available|dey|una get))?(?: then)?")


def _letters_apart(a: str, b: str) -> int:
    """How many letters are wrong, missing, extra or swapped between two short words."""
    before, last = [], list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        row = [i]
        for j, y in enumerate(b, 1):
            cost = min(last[j] + 1, row[j - 1] + 1, last[j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                cost = min(cost, before[j - 2] + 1)
            row.append(cost)
        before, last = last, row
    return last[-1]


def _apart(word: str, command: str) -> int | None:
    """How far `word` is from `command` when it can only be that word misspelt."""
    if word == command:
        return 0
    if word in _NOT_COMMANDS or len(word) < 5 or not word.isalpha() or word[0] != command[0]:
        return None
    longer = max(len(word), len(command))
    if abs(len(word) - len(command)) > 2 or longer > 14:
        return None
    apart = _letters_apart(word, command)
    return apart if apart <= (1 if longer <= 7 else 2) else None


def command(text) -> str:
    """The command a short message means, as handle_inbound accepts it, or ""."""
    words = _words(text)
    low = " ".join(words)
    if not words or len(words) > 6 or len(low) > 36:
        return ""
    if low in _AS_TYPED:
        return _AS_TYPED[low]
    if re.sub(r"(.)\1+", r"\1", low) == "menu":
        return "menu"
    if _PLANS.fullmatch(low):
        return "data"
    if len(words) == 1:
        near = {}
        for word, name in _COMMANDS.items():
            apart = _apart(low, word)
            if apart is not None:
                near.setdefault(apart, set()).add(name)
        best = near[min(near)] if near else ()
        return next(iter(best)) if len(best) == 1 else ""
    if len(words) > 2:
        words = [w for w in words if w not in ("my", "mi", "me", "the", "i", "want", "to")]
    if len(words) != 2:
        return ""
    found = {name for pair, name in _PAIRS.items()
             if all(_apart(word, wanted) is not None or word in _SHORT_FORMS.get(wanted, ())
                    for word, wanted in zip(words, pair))}
    return found.pop() if len(found) == 1 else ""


def asks_to_open_account(text) -> bool:
    """"creat account", "create an accouny": the correct spellings are the router's
    CREATE_INTENT. For a number that is not connected yet."""
    words = [w for w in _words(text)
             if w not in ("i", "want", "wan", "to", "a", "an", "my", "new", "me", "the", "zitch")]
    if len(words) != 2:
        return False
    verb, noun = words
    return ((verb in ("open", "opne", "creating", "opening", "crate")
             or _apart(verb, "create") is not None)
            and (noun in ("acct", "acc", "acount") or _apart(noun, "account") is not None))


# --------------------------------------------------------------------------- #
# "Mi AZA?": the customer's own account number
# --------------------------------------------------------------------------- #
_ACCOUNT = r"(?:account|acount|accout|accnt|acct|acc|akaunti|akanti|akant)"
_NUMBER = r" (?:number|numbr|numb|num|no|nos|nomba|details|detail|info)"
_OWN_ACCOUNT = re.compile(
    r"(?:(?:can|could) (?:i|you|u) )?"
    r"(?:(?:send|drop|show|give|gimme|get|see|share|paste|bring|tell|check|i want|i need|i wan see) )?"
    r"(?:me )?(?:(?:wetin|what|whats|what's|which|wats) (?:(?:be|is|na|are) )?)?"
    rf"(?:(?:my|mi|mah) (?:own )?(?:zitch )?(?:aza(?:{_NUMBER})?|{_ACCOUNT}{_NUMBER})"
    rf"|(?:zitch )?aza(?:{_NUMBER})?"
    rf"|(?:my|mi) (?:zitch )?{_ACCOUNT} (?:be|is) (?:what|wetin))"
    r"(?: (?:na|be) wetin)?")
#: Hausa, then Yoruba and Igbo.
_OWN_ACCOUNT_LOCAL = re.compile(
    r"(?:(?:lamba|lambar|nambar) )?(?:asusuna|akawunt dina|akawun dina)"
    r"|(?:nomba )?(?:akaunti|akanti|akaunt) mi|(?:nomba )?(?:akauntu|akaunt|akaunti) m")


def asks_own_account(text) -> bool:
    low = _line(text, 60)
    return bool(_OWN_ACCOUNT.fullmatch(low) or _OWN_ACCOUNT_LOCAL.fullmatch(low))


# --------------------------------------------------------------------------- #
# "Link has expired"
# --------------------------------------------------------------------------- #
_LINK = r"(?:link|page|site|website|webpage|form|url|button)"
_DEAD = (r"(?:expire\w*|expiring|dead|closed|blank|error|unavailable|broken|don (?:die|spoil|close)|"
         r"(?:no|not|never|won't|wont|can't|cant|cannot|didn't|doesn't|don't|dont|isn't|isnt|refuse|"
         r"refused|refuses) (?:(?:gree|dey|to|even|want|wan|be) )*"
         r"(?:open|load|work|show|click|display)\w*)")
_LINK_DEAD = re.compile(rf"\b{_LINK}\b.*\b{_DEAD}|\b{_DEAD}\b.*\b{_LINK}\b")
_LINK_AGAIN = re.compile(
    r"(?:(?:can|could) (?:i|you|u) )?(?:(?:send|resend|give|get|need|want|i need|i want) )?(?:me )?"
    r"(?:(?:a|the|that|d|my) )?(?:(?:new|another|fresh|verification|sign up|signup) )*link(?: again)?"
    r"|(?:(?:send|resend) (?:me )?(?:the )?|(?:new|another|fresh) )page(?: again)?")
#: The same with nothing named: only a link that is open tells what "e" is.
_IT = r"(?:(?:e|it|its|it's|this|dis) )?"
_DEAD_ALONE = re.compile(
    rf"{_IT}(?:(?:has|have|don|is|says?|showing|dey show) )*(?:expire[ds]?|error|blank|invalid)"
    rf"|{_IT}(?:no|not|never|won't|wont|can't|cant|cannot|didn't|doesn't|refused?) "
    r"(?:(?:gree|dey|to|want|wan) )*(?:open|load)\w*"
    r"|i (?:can't|cant|cannot|no fit) open (?:it|am)")
#: "My card expired", "my data don expire": things Zitch sells, not a page.
_NOT_A_LINK = re.compile(
    r"\b(?:card|data|plan|token|meter|bundle|subscription|airtime|transfer|payment|money)\b"
    rf"(?! {_LINK})")
#: Money that moved, or is feared to have. "Error 404" is not an amount.
_MONEY_TALK = re.compile(
    r"\b(?:debit\w*|deduct\w*|charged|charge|charges|cash|sent|paid|naira|money"
    r"|\d+k|(?<!error )\d{3,})\b|\bdid (?:it|e) (?:still )?go\b")
#: "The link you sent" is about the link.
_SENT_LINK = re.compile(
    rf"\b(?:{_LINK} (?:(?:you|u|una|that was) )?sent(?: (?:me|to me))?"
    rf"|(?:you|u|una) sent (?:me )?(?:(?:a|the|this|that) )?{_LINK})\b")


def _money_talk(low: str) -> bool:
    return bool(_MONEY_TALK.search(_SENT_LINK.sub("link", low)))


def money_and_page(text) -> bool:
    """"I was debited but the page showed error": a complaint about money, never
    read as only a link that ran out."""
    low = _line(text, 120)
    return bool(_money_talk(low) and _LINK_DEAD.search(low))


def link_trouble(text) -> str:
    """"sure" when a link or page is named, "maybe" for "e no gree open", or ""."""
    low = _line(text, 120)
    if not low or _NOT_A_LINK.search(low) or _money_talk(low):
        return ""
    if _LINK_DEAD.search(low) or _LINK_AGAIN.fullmatch(low):
        return "sure"
    return "maybe" if _DEAD_ALONE.fullmatch(low) else ""


# --------------------------------------------------------------------------- #
# "Continue", "I'm stuck", "What next?" while signing up
# --------------------------------------------------------------------------- #
_SIGN_UP = r"(?:(?:my|the|with|it|am|this) )*(?:sign ?up|registration|account opening)"
_GO_ON = re.compile(
    r"(?:(?:i|i'd|let|make) (?:me |want |wan |would like |need )?(?:to )?|how (?:do|can|to) (?:i )?)?"
    rf"(?:continue|resume|proceed|go on|carry on|finish|complete)(?: {_SIGN_UP})"
    r"|(?:(?:i|i'd|let|make) (?:me |want |wan |would like |need )?(?:to )?|how (?:do|can|to) (?:i )?)?"
    r"(?:continue|resume|proceed|go on|carry on)(?: (?:it|from where i stopped))?"
    r"|(?:(?:i'm|im|i am|am|i|e|it|it's) )?(?:(?:dey|don|just|got|get|still|is) )*stuck(?: here)?"
    r"|where (?:did |do )?i (?:stop|stopped|reach|reached)"
    r"|(?:so )?(?:(?:what|whats|what's|what is|wetin|wetin be|which one) (?:the |be )?)?next(?: step)?"
    r"|what (?:do|should|must) i do(?: next)?")


def wants_to_go_on(text) -> bool:
    """Asks to carry on, naming nothing else. "My transfer is stuck" is not one."""
    return bool(_GO_ON.fullmatch(_line(text, 60)))


# --------------------------------------------------------------------------- #
# "Like which time??", "Does that mean my selfie failed?"
# --------------------------------------------------------------------------- #
_WHEN = re.compile(
    r"(?:(?:like|so|and|but|then|till|until|by|since) )*(?:"
    r"when(?: (?:exactly|be that|(?:will (?:it|this) |e go |go it )(?:be )?(?:ready|done|finish)))?"
    r"|(?:which|what) time(?: (?:again|exactly|will it be ready))?"
    r"|how (?:long|many (?:days|hours|minutes|mins))"
    r"(?: (?:again|more|remain|left|e go take|will it take|does it take|it go take|to wait))*"
    r"|how much (?:longer|more time)|how soon|e go take (?:how long|long)"
    r"|(?:(?:am|i'm|im|i am|i dey|still) )+wait(?:ing)?(?: (?:for (?:you|una|it)|still|since))?"
    r"|(?:(?:any|wetin be the|what's|what's the) )?(?:update|status)"
    r"|(?:what's|what is|wetin|wetin is) (?:dey )?(?:happen|happening|going on)"
    r"|(?:is it|isn't it|isnt it|e don|it don|it never|e never|not|not yet) ready(?: yet)?"
    r"|how far|how was my verification|my verification (?:how far|nko)"
    # "Okay" at the end has gone with the courtesy words: "was my selfie okay".
    r"|(?:(?:so|does|did|do|is|was|that|this|it|mean|means) )+my (?:selfie|photo|face(?: check)?)"
    r"|(?:(?:so|does|did|do|is|was|that|this|it|mean|means) )*(?:my|the) "
    r"(?:selfie|photo|face(?: check)?|verification) "
    r"(?:fail|failed|pass|passed|go through|went through|good|accepted|approved|rejected)"
    r")(?: (?:now|na|again|abeg|please|sir|ma))*")


def asks_when(text) -> bool:
    """How long, or how it went, about whatever is pending. It names nothing."""
    return bool(_WHEN.fullmatch(_line(text, 60)))


def bare_how_far(text) -> bool:
    """"How far" alone, which is also how people here say hello."""
    return _line(text, 40) == "how far"


#: "How is my Tier 2 verification?", "address check still pending".
_CHECK = (r"(?:(?:my|the) )?(?:tier ?[123]|verification|identity|address|bvn|nin)"
          r"(?: (?:verification|check|upgrade))?")
_HOW_CHECK = re.compile(
    r"(?:(?:"
    r"(?:how (?:is|was|far|about)|how far with|what about|status of"
    r"|(?:what's|what is|wetin dey) happen(?:ing)? (?:with|to)|any (?:update|news) (?:on|about|for))"
    rf" {_CHECK}(?: going)?"
    rf"|(?:is|isn't|was|has|have|did) {_CHECK} (?:(?:been|still) )?"
    r"(?:done|completed?|finish(?:ed)?|ready|approved|accepted|verified|successful|pending|ongoing"
    r"|processing|pass(?:ed)?|fail(?:ed)?|rejected|go through|gone through)"
    rf"|{_CHECK} (?:status|update|nko|how far|(?:is )?still (?:pending|ongoing|processing)"
    r"|(?:don|never|no) (?:complete|finish|ready|done))"
    r")(?: (?:now|yet|already|again|na|abeg|please))*)")


def asks_checks(text) -> bool:
    """How a check the customer names is going."""
    return bool(_HOW_CHECK.fullmatch(_line(text, 80)))


# --------------------------------------------------------------------------- #
# "Can I use the bank now?"
#
# A closed list. The answer can be "yes, your account is ready", and that is a wrong
# answer, sometimes an unsafe one, to "can I use my sister's account".
# --------------------------------------------------------------------------- #
_SOON = r"(?: (?:now|today|yet|already))*"
#: "Can I use Zitch": the name at the end has gone with the courtesy words.
_USE = (r"(?:use|start using|start to use)(?: (?:(?:the|this|my|mi|d) )?(?:zitch )?"
        r"(?:bank|account|acct|acc|aza|wallet|service|zitch|it|am))?")
_DO = (r"(?:start )?(?:(?:send|sending|receive|receiving|transfer|transferring)(?: money)?"
       r"|transact|transacting)")
_READY = re.compile(
    r"(?:(?:so|and|but|ok|now) )*(?:"
    rf"(?:can|could|fit|may) i (?:now |already )?(?:{_USE}|{_DO}){_SOON}"
    r"(?: for (?:transactions?|transfers?|banking|payments?)(?: or (?:something|anything)(?: else)?)?)?"
    rf"|i (?:can|fit) (?:now )?(?:{_USE}|transact)"
    r"|(?:is|isn't|isnt) (?:my|mi|the) (?:zitch )?(?:account|acct|acc|aza|wallet) (?:now )?"
    r"(?:ready|active|activated|open|opened|working|ok|okay|good|verified)"
    r"|(?:my|mi|the) (?:zitch )?(?:account|acct|acc|aza) (?:(?:is it|don|e don|is|dey|never|no) )?"
    r"(?:ready|active|activated|open)"
    r"|how far (?:(?:with|for) )?(?:my|mi) (?:zitch )?(?:account|acct|acc|aza)"
    r"|(?:am i|i don) (?:verified|ready|good to go)"
    r"|(?:account|acct|aza) (?:don )?ready"
    rf"){_SOON}")


def asks_ready(text) -> bool:
    return bool(_READY.fullmatch(_line(text, 90)))


# --------------------------------------------------------------------------- #
# "I speak Hausa"
# --------------------------------------------------------------------------- #
LANGUAGES = {"ha": "Hausa", "yo": "Yoruba", "ig": "Igbo", "pcm": "Pidgin", "en": "English"}
_LANGUAGE_WORDS = {"hausa": "ha", "yoruba": "yo", "igbo": "ig", "ibo": "ig", "pidgin": "pcm",
                   "pigin": "pcm", "pijin": "pcm", "english": "en"}
_BEFORE_A_LANGUAGE = frozenset((
    "i", "me", "we", "can", "could", "will", "do", "you", "u", "una", "only", "just", "dey", "want",
    "wan", "prefer", "like", "to", "speak", "understand", "hear", "sabi", "talk", "chat", "reply",
    "return", "back",
    "yarn", "write", "use", "switch", "change", "language", "with", "in", "abeg", "so"))
_AFTER_A_LANGUAGE = frozenset(("language", "only", "please", "abeg", "i", "dey", "speak", "sabi"))
_NO_ENGLISH = re.compile(
    r"(?:(?:i|me) )?(?:no|don't|dont|do not|can't|cant|cannot|not) "
    r"(?:(?:sabi|speak|understand|hear|dey|know|good|in|too|well) )*english(?: (?:well|language))?")
_IN_THE_LANGUAGE = (
    ("ha", re.compile(
        r"(?:(?:ina|kana|kuna) (?:jin|son)|ina so|a|da|yi|yi min|mu yi|ka yi|ina|"
        r"(?:(?:yi|ina|mu yi) )?magana (?:da|a))(?: harshen)? hausa"
        r"|hausa (?:nake ji|nake so|kawai|za a yi|zaa yi)"
        r"|(?:bana|ba na) jin turanci|(?:ban|bana|ba na) iya turanci(?: ba)?")),
    ("yo", re.compile(
        r"mo (?:n )?(?:gbo|so|fe) (?:ede )?yoruba|(?:e so|ba mi so) yoruba"
        r"|(?:mi o|mio) gbo (?:oyinbo|geesi|english)|(?:ni )?(?:ede )?yoruba ni mo (?:n )?(?:gbo|so)")),
    ("ig", re.compile(
        r"asusu igbo|(?:(?:a na m|ana m) )?(?:asu|ekwu|na asu) igbo|(?:kwuo|suo|su o|su)(?: na)? igbo"
        r"|(?:a na ghi m|anaghi m) (?:asu|anu) (?:bekee|english)")),
)


#: "Stop Hausa", "no more pidgin": back to English.
_LEAVE_A_LANGUAGE = re.compile(
    r"(?:(?:stop|no|no more|remove|comot|off) )(?:(?:the|this|speaking|using) )?"
    r"(?:hausa|yoruba|igbo|ibo|pidgin|pigin|pijin)(?: (?:again|language))?")


def language_request(text) -> str:
    """The language asked for (a key of LANGUAGES), "ask" for "no English", or ""."""
    low = _line(text, 60)
    if not low:
        return ""
    if _NO_ENGLISH.fullmatch(low):
        return "ask"
    if _LEAVE_A_LANGUAGE.fullmatch(low):
        return "en"
    for code, pattern in _IN_THE_LANGUAGE:
        if pattern.fullmatch(low):
            return code
    words = low.replace("pidgin english", "pidgin").replace("broken english", "pidgin").split()
    at = [i for i, word in enumerate(words) if word in _LANGUAGE_WORDS]
    if (len(at) != 1 or not _BEFORE_A_LANGUAGE.issuperset(words[:at[0]])
            or not _AFTER_A_LANGUAGE.issuperset(words[at[0] + 1:])):
        return ""
    return _LANGUAGE_WORDS[words[at[0]]]


def language_named_alone(text) -> bool:
    """Only the name: while a payment waits, "Yoruba" may be "Yoruba Fashion"."""
    return _line(text, 60) in _LANGUAGE_WORDS


# --------------------------------------------------------------------------- #
# greetings
# --------------------------------------------------------------------------- #
_GREETINGS = frozenset((
    "sannu", "ina kwana", "ina wuni", "ina yini", "barka da safiya", "barka",
    "bawo ni", "bawo", "e kaaro", "ekaaro", "e kaasan", "ekaasan", "e kaale", "ekaale", "e nle",
    "kedu", "ututu oma", "nno", "nnoo",
    "how far", "how you dey", "how una dey", "wetin sup", "wetin dey", "wassup", "what's up"))


def is_greeting(text) -> bool:
    # "ẹ káàárọ̀" is typed with two or three of the same letter.
    return re.sub(r"(.)\1{2,}", r"\1\1", _line(text, 40)) in _GREETINGS


# --------------------------------------------------------------------------- #
# small questions with one approved answer (whatsapp.router._small_answer)
# --------------------------------------------------------------------------- #
_ID = r"\b(?:bvn|nin)\b"
_NO = r"(?:don't|dont|do not|no|never|didn't)"
_REFUSES = (r"(?:(?:won't|wont|will not|don't want|dont want|do not want|not|no) (?:(?:want|wan|go|going|"
            r"ready|to) )*(?:give|send|share|drop|type|enter|put|tell)|(?:can't|cant|cannot|no fit) "
            r"(?:give|send|share|drop|tell))")
#: Zitch's own app: "opay app" and "my bank app" are not it.
_APP = r"(?:zitch )?(?:mobile |phone )?app(?:s|lication)?(?! form)"
_THE = r"(?:(?:the|d|your|una|this|zitch) )?"
_STORE = r"(?:the )?(?:play ?store|google play|app ?store|ios|iphone|android|my phone|phone)"
_GET_APP = re.compile(
    rf"(?:(?:how|where) (?:(?:do|can|will|fit) )?(?:(?:i|we) |to )?(?:fit )?|i (?:want|wan|need) to "
    rf"|(?:i )?(?:can i|can't|cant|cannot|no fit) |let me )?(?:download|install|get|find|see) {_THE}{_APP}"
    rf"(?: (?:on|from|in|for) {_STORE})?"
    rf"|(?:(?:send|give|drop|share)(?: me| us)? )?{_THE}{_APP} (?:download )?link"
    rf"|(?:(?:send|give)(?: me| us)?) (?:the|your) {_APP}"
    rf"|(?:(?:what's|whats|what is|where is|send me|give me) )?(?:(?:the|a) )?(?:download )?link "
    rf"(?:to|for) (?:(?:download|get|install) )?{_THE}{_APP}")
_HAS_APP = re.compile(
    rf"(?:(?:i (?:want|wan|need) to (?:know|ask) )?(?:if|whether) |so |and |but )?(?:"
    rf"(?:(?:do|does|did) )?(?:you|u|una|zitch|it)(?: (?:guys|people))? (?:have|has|get|got) "
    rf"(?:(?:an?|any|your|una) )?(?:own )?(?:website (?:or|and) )?{_APP}"
    rf"(?: or .{{1,30}}| (?:for|on) (?:{_STORE}|this|it)| too| yet)?"
    rf"|(?:is|are) there (?:(?:an?|any) )?{_APP}(?: (?:for|on) (?:{_STORE}|this|it))?"
    rf"|(?:is|be) (?:zitch|it|this) an? {_APP}"
    rf"|(?:(?:any|the|your|una|get) )?{_APP}(?: (?:dey|available))?"      # "Zitch get app?"
    rf"|(?:what's|whats|what is|wetin be) (?:the name of )?(?:your|una|the) {_APP}(?: name)?"
    rf"|(?:is|are) (?:the|your|una) {_APP} (?:out|ready|live|available|(?:on|in|for) {_STORE})"
    rf"|why (?:didn't|didnt|did not|don't|dont|no) (?:you|una|it) (?:say|tell me) (?:that )?"
    rf"(?:you|una|zitch|there) (?:have|has|get|is) an? {_APP}"
    rf"|can (?:i|we) (?:(?:also|still) )?use (?:the|your|an) {_APP}(?: (?:too|also|instead|as well))?)")
_SMALL = (
    # Only what the writer says they did: "send my WAEC pin here" asks for one.
    ("pin_typed", re.compile(
        r"(?<!can )(?<!could )(?<!should )(?<!may )(?<!make )(?<!fit )\b(?:i|i've|ive|we) "
        r"(?:(?:have|had|don|just|already|mistakenly|accidentally|also|even) )*"
        r"(?:typed|sent|send|wrote|put|dropped|shared|entered)\b.*\bpin\b"
        r".*\b(?:here|chat|whatsapp)\b")),
    ("lost_number", re.compile(
        r"\b(?:lost|lose|misplaced)\b.*\b(?:my|the|that|d) (?:(?:old|former|bvn) )?(?:phone )?"
        r"(?:number|line)\b|\bmy (?:old|former) (?:phone )?(?:number|line) (?:is |don )?"
        r"(?:lost|gone|blocked|missing)\b"
        rf"|\b(?:no longer have|no longer use|{_NO} (?:have|get|use)|can't access|cannot access) "
        r"(?:my|the|that|d) (?:(?:old|former) )?(?:phone )?(?:number|line)\b"
        r".*\b(?:bvn|nin|verify|code|otp)\b"
        r"|\b(?:no longer have|no longer use) (?:my|the|that|d) (?:old|former) (?:number|line)\b")),
    ("only_one", re.compile(
        rf"\b(?:only|just) (?:(?:my|the) )?{_ID}|{_ID} (?:only|alone)\b"
        rf"|\b(?:without|instead of) (?:(?:my|the|a) )?{_ID}")),
    ("no_bvn", re.compile(rf"\b{_NO} (?:have|get)\b.*{_ID}")),
    ("private", re.compile(
        rf"\b{_REFUSES}\b.*{_ID}|^why\b.*{_ID}|\b(?:safe|secure|trust|afraid|scared)\b.*{_ID}")),
    ("email", re.compile(
        r"\b(?:confirm|verify)\b.*\be ?mail\b|\be ?mail\b.*\b(?:unconfirmed|not confirmed|not verified)\b")),
    ("referral", re.compile(
        r"^(?:(?:any|is there(?: any| a)?|do (?:you|u|una) (?:have|get)(?: any| a)?|una get) )?"
        r"(?:(?:referral|refer and earn|sign up|signup|welcome) )?"
        r"(?:referral|bonus|promo|promotion)$")),
)


#: The whole message, so "I have an account with GTBank" is not one.
_HAS_ACCOUNT = re.compile(
    r"(?:(?:hi|hello|please|pls) )?(?:(?:i|we) (?:already )?(?:have|get) (?:an? |my )?(?:zitch )?"
    r"(?:account|acct|wallet)(?: already)?|(?:existing|old) (?:zitch )?(?:account|acct)"
    r"|(?:i|we) (?:have )?(?:already )?(?:registered|signed up)(?: already)?"
    r"|log ?in|sign ?in|(?:link|connect) (?:my )?(?:zitch )?(?:account|whatsapp))")


def says_has_account(text) -> bool:
    return bool(_HAS_ACCOUNT.fullmatch(_line(text, 60)))


def small_question(text) -> str:
    """"pin_typed", "private" (will not give a BVN or NIN), "only_one", "no_bvn",
    "lost_number", "email" (how to confirm it), "referral", "app" (is there one),
    "get_app" (where to download it), or ""."""
    low = _line(text, 120)
    if not low or re.search(r"\d|\bverified already\b|\balready verified\b", low):
        return ""
    if re.search(r"\bapp", low):
        if _HAS_APP.fullmatch(low):
            return "app"
        if _GET_APP.fullmatch(low):
            return "get_app"
    return next((topic for topic, pattern in _SMALL if pattern.search(low)), "")


# --------------------------------------------------------------------------- #
# "I don't understand"
# --------------------------------------------------------------------------- #
_NOT_FOLLOWING = re.compile(
    r"(?:(?:sorry|me|i) )*(?:still )?(?:don't|dont|do not|didn't|didnt|did not|can't|cant|cannot|no) "
    r"(?:really )?(?:understand|get)(?: (?:it|this|that|you|am|one|at all|what you mean))*")


def not_following(text) -> bool:
    """Lost, not saying no: "don't" alone reads as a cancel under a payment card."""
    return bool(_NOT_FOLLOWING.fullmatch(_line(text, 60)))


# --------------------------------------------------------------------------- #
# short requests with one fixed answer (whatsapp.answers)
#
# Whole messages only: one with an amount, a name or a number in it is not one.
# --------------------------------------------------------------------------- #
_I_WANT = r"(?:(?:i (?:want|wan|need|would like)(?: to)?|let me|make i|can i|how can i) )?"
_REQUESTS = (
    ("urgent", re.compile(
        r"(?:my|d) phone (?:(?:was|is|has been|have been|don|got) )?stolen"
        r"|(?:they|someone|somebody|thief) (?:stole|don steal|snatched) my phone"
        r"|(?:someone|somebody|they) (?:(?:has|have|don) )?hacked (?:into )?my (?:account|acct)"
        r"|my (?:account|acct) (?:(?:was|is|has been|have been|don|got) )?hacked"
        rf"|{_I_WANT}(?:block|freeze|lock) my (?:account|acct)"
        rf"|{_I_WANT}(?:report (?:a )?)?fraud")),
    ("pin", re.compile(
        r"my (?:transaction )?pin (?:is )?(?:not working|no dey work|no work|dey not work"
        r"|doesn't work|does not work|isn't working|isnt working|no gree work)")),
    ("support", re.compile(
        rf"{_I_WANT}(?:talk|speak|chat) (?:to|with) (?:(?:a|an|your) )?"
        r"(?:person|human|someone|somebody|agent|representative|customer care|support)"
        r"|(?:(?:i (?:want|wan|need)|give me|connect me to) )?(?:(?:a|an) )?(?:human )?agent"
        r"|(?:(?:what is|wetin be|send|send me|give me|i need) )?(?:(?:the|your) )?"
        r"customer (?:care|service)(?: (?:number|line|contact|phone number))?"
        rf"|{_I_WANT}(?:complain|make a complaint|lodge a complaint)")),
    ("thanks", re.compile(
        r"(?:thank you|thank u|thanks)(?: (?:so|very) much)?|god bless(?: (?:you|u))?"
        r"|na ?gode|daalu|dalu")),
    ("verify", re.compile(
        rf"{_I_WANT}(?:verify my (?:identity|account)|upgrade(?: my (?:account|acct|tier))?"
        r"(?: to tier [23])|upgrade my (?:account|acct|tier))"
        r"|(?:i (?:want|wan|need|would like)(?: to)?|let me|make i|how can i) "
        r"(?:verify my (?:identity|account)|upgrade)")),
)


def fixed_request(text) -> str:
    """"urgent" (stolen, hacked, fraud), "pin", "support", "thanks", "verify" or ""."""
    low = _line(text, 60)
    return next((kind for kind, pattern in _REQUESTS if low and pattern.fullmatch(low)), "")
