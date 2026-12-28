"""The short messages whatsapp.understanding reads without the model.

One line per message, one subTest each, so a failure names the exact words. All
the wording is invented.
"""
from django.test import SimpleTestCase

from whatsapp import understanding as u

COMMANDS = {
    "menu": ("Meni", "menuu", "mennu", "manu", "Menue", "Mene", "memi", "MENUUU", "mneu",
             "show me menu", "go to menu", "abeg menu", "Meni pls"),
    "cancel": ("cancle", "cance", "camcel", "cancell", "cansel", "cancle it", "cancel it"),
    "balance": ("balence", "ballance", "balnc", "balanse", "my balence", "check balnace",
                "chek balance", "my balance o"),
    "account number": ("acount", "acount number", "account numbr", "my acount number",
                       "accont number", "account no"),
    "transfer": ("trasfer", "tranfer", "transfar", "trnsfer"),
    "airtime": ("airtme", "airtym", "aitime", "buy airtme"),
    "history": ("histroy", "hisotry", "transaction histroy"),
    "statement": ("statment",),
    "support": ("suport", "suppport"),
    "help": ("help me", "i need help"),
    "send money": ("send mony", "snd money", "semd money", "I want to send money"),
    "reset pin": ("reset pn", "resett pin"),
    "data": ("Which plans can I buy then?", "what data plans do you have"),
    "account details": ("acount details", "my account detials"),
}
OWN_ACCOUNT = (
    "Mi AZA?", "aza", "my aza", "send aza", "drop aza", "wetin be my aza", "my acct no", "my aza abeg?",
    "send me my account number", "what's mi account number", "mi account no", "drop my aza",
    "abeg send my aza", "aza number", "show me my account no", "my aza na wetin",
    "what is my acct number", "pls send my account details", "gimme my aza", "asusuna",
    "lambar asusuna", "nomba akanti mi", "nọmba akaụntụ m", "can i get my account number",
    "send me aza", "wetin be my account number", "my zitch aza", "zitch aza", "my account number")
LINK_SURE = (
    "Link has expired", "This link don expire.", "the link don expire", "page not opening",
    "the page no gree open", "The link expire", "link not working", "send me another link",
    "new link", "resend link", "the site is not loading", "website unavailable",
    "my link has expired", "the link you sent is not opening", "page no dey load", "link abeg",
    "send link again", "The link is showing error", "i can't open the link",
    "i cannot open the page", "the link no work", "error on the page", "the page is blank",
    "the link no dey open")
LINK_MAYBE = (
    "e no gree open", "expired", "it has expired", "e don expire", "showing error",
    "it's not opening", "e no dey open", "i can't open it", "not loading", "it no gree load")
WHEN = (
    "Like which time??", "when?", "how long?", "till when", "How long again?", "which time",
    "how long e go take", "when e go ready", "isn't it ready?", "still waiting",
    "am waiting for you", "any update", "ok what's happening", "how far",
    "how was my verification???", "what time", "by when", "is it ready", "e never ready",
    "wetin dey happen", "how many hours", "Does that mean my selfie failed?",
    "did my selfie fail", "was my face check okay")
READY = (
    "Can I use the bank now for transactions or something else??", "Can I use the bank now?",
    "is my account ready", "My account is it ready", "can I receive money", "can I transfer now",
    "how far my account", "Can I transact now?", "account don ready?", "my account don ready",
    "is my account active", "can i send money now", "can i start using it", "am i verified",
    "i fit use am now", "my aza don ready", "can i use zitch now", "can i use my account yet",
    "can i start sending money today")
LANGUAGE = {
    "ha": ("I speak Hausa", "hausa", "ina jin hausa", "speak hausa", "I only speak hausa",
           "can you speak hausa", "bana jin turanci", "reply me in hausa", "yi magana da hausa",
           "kana jin hausa", "kuna jin hausa", "ina magana da hausa", "hausa nake so",
           "ban iya turanci ba", "do you speak hausa"),
    "yo": ("speak yoruba", "yoruba", "mo gbo yoruba", "so yoruba", "i want yoruba",
           "mi o gbo oyinbo", "can we chat in yoruba"),
    "ig": ("asụsụ igbo", "igbo", "speak igbo", "asusu igbo", "kwuo igbo", "i understand igbo", "ibo"),
    "pcm": ("abeg yarn pidgin", "pidgin", "speak pidgin", "talk pidgin", "use pidgin",
            "I dey speak pidgin"),
    "en": ("English", "speak english", "change to english", "english please", "use english"),
    "ask": ("No English", "i no sabi english", "i don't understand english",
            "i don't speak english well", "i no dey hear english"),
}
WORRY = {
    "only_one": ("Can it be only nin", "can I use just NIN?", "can i use only bvn", "nin only",
                 "can i do it without bvn"),
    "no_bvn": ("I don't have bank verification BVN", "i no get bvn", "i don't have nin",
               "i dont have bvn number"),
    "private": ("I can't give you my BVN", "I no want send BVN for chat.",
                "why do you need my bvn", "is it safe to give my nin", "i won't give my nin",
                "i don't want to send my bvn"),
    "lost_number": ("I don't have the number to verify my bvn", "I lost access to my old number.",
                    "i no longer have the number on my bvn", "my old number is lost",
                    "i don lose my old number"),
    "email": ("How do I confirm my email?", "how can i verify my email", "confirm my email",
              "my email is unconfirmed"),
    "referral": ("Any referral bonus?", "do you have referral bonus", "referral", "is there any bonus"),
}
GREETINGS = ("sannu", "ina kwana", "Ina kwana?", "bawo ni", "Bawo ni o", "e kaaro", "ẹ káàárọ̀",
             "e kaasan", "kedu", "Kedu?", "how far", "how you dey", "wetin sup")

#: Nothing here is one of the requests above. A wrong reading would answer a
#: different question, or drop what the customer is doing.
ORDINARY = (
    "send 5k to my aza", "Ada aza is 0123456789", "send Ada aza", "0123456789 opay",
    "this is Ada's account number 0123456789", "what is Ada's aza", "drop 5k for Bola aza",
    "fund my aza", "send it to my account number", "send money to my account", "how much dey my aza",
    "wetin dey my account", "Mena", "Emeni", "Menna", "Mene Okon", "Manu Bala", "send 5k to Manu",
    "send 2k to Mena", "amount", "airline ticket", "I need a loan", "my card expired",
    "my data don expire", "airtime expired", "the token has expired", "my transfer never open",
    "when did I send Ada money", "when was my last transfer", "how long does tier 2 take",
    "how much can I send", "can I transfer 50k now", "can I get a loan", "can I use my card",
    "can i send to opay", "Hausa Traders Ltd", "igbo okon", "send 2k to igbo", "yoruba nation",
    "send money to hausa", "my person is hausa", "cancer donation", "hell", "date",
    "Dada", "Bala", "Victory", "Emmanuel", "Verity", "Chioma", "Balogun",
    "what is the status of my transfer", "page 2", "link my account",
    "link account", "I want to link my card", "website", "form", "my bvn is verified already",
    "bvn", "verify my nin", "nin", "i want to verify nin", "access bank", "moni point",
    "first bank", "zenith", "opay", "thanks", "yes", "no", "later", "he sent me 5k", "report it",
    "i didn't get the token", "reply me", "speak to agent", "talk to customer care",
    "i want to speak to someone", "the transfer is not working", "money never enter",
    "Hello! Can I get more info on this?", "account officer",
    "change my account name", "deposit slip", "how do I open account", "can i use usd",
    "I received 5k", "Supa", "can i send money to Ada", "can i pay for dstv",
    "can I withdraw my savings", "can i receive dollars", "is it safe", "Bolanle", "Hassan",
    "Statement of account", "menu please send 5k",
    # A message about something already done is not a request to start it.
    "transfered", "deposited", "deposite", "recharges", "historic", "supports", "cannel", "chancel",
    # "Can I ..." questions a "yes, your account is ready" would answer wrongly.
    "can i use my sister's account", "can i use another person's number", "can i send my passport",
    "can i transfer without verification", "can i spend more than my limit",
    "can i collect my refund", "can i use fingerprint", "can i use it now that i lost my phone",
    "i can't use my account", "i can't use it", "i can't transfer", "can i use my account in ghana",
    # Never guessed, whatever they are close to.
    "stop", "stp", "sop", "start", "stat", "data", "dat", "send", "sent", "money", "mango",
)
#: Someone who cannot find or verify the number is not refusing to give it.
NOT_PRIVATE = ("i can't find my nin", "i can't remember my bvn", "i cannot verify my nin",
               "can't verify bvn", "it is not my nin", "i forgot my bvn")
#: Common names, and banks: typed alone they are usually the answer to a question.
NAMES = (
    "Ada Adaeze Adamu Adebayo Adebola Adekunle Adeola Aisha Akin Alabi Aliyu Amaka Amina Aminu "
    "Anita Asabe Ayo Azeez Bala Balogun Bashir Blessing Bola Bolanle Bolaji Bukola Bello Benjamin "
    "Candace Candice Caleb Chidi Chika Chinedu Chioma Collins Comfort Damilola Daniel Danladi "
    "Dayo Deborah Dele Ebere Efe Ejike Elizabeth Emeka Emeni Emmanuel Esther Eze Fatima Femi "
    "Folake Funke Garba Gbenga Gloria Grace Habiba Halima Hamza Hassan Helen Henry Hillary "
    "Ibrahim Idris Ifeanyi Ifeoma Imran Isa Isaac Ismail Jamila Janet Jide Joy Kabiru Kehinde "
    "Kelechi Kemi Kunle Lawal Mama Manny Manuel Maryam Mena Menna Mercy Mfon Mina Mohammed "
    "Monday Musa Mustapha Nana Ngozi Nkechi Nneka Nnamdi Obi Obinna Ola Olamide Osas Paul Peter "
    "Praise Precious Rasheed Rebecca Rita Ruth Sade Sadiq Samuel Sani Segun Seun Shade Suleiman "
    "Sunday Tayo Temitope Tobi Toyin Tunde Uche Umar Usman Verity Vera Victor Victoria Wale "
    "Yakubu Yemi Yetunde Yusuf Zainab Access Opay Palmpay Kuda Moniepoint Zenith Fidelity "
    "Sterling Polaris Union Keystone Stanbic Providus Globus Jaiz Alat Fairmoney").split()


def read(text: str) -> str:
    """The first reader that recognises `text`, or ""."""
    if u.asks_own_account(text):
        return "own_account"
    for name, found in (("command", u.command(text)), ("link", u.link_trouble(text)),
                        ("when", u.asks_when(text)), ("checks", u.asks_checks(text)),
                        ("ready", u.asks_ready(text)),
                        ("language", u.language_request(text)), ("worry", u.small_question(text))):
        if found:
            return f"{name}:{found}" if isinstance(found, str) else name
    return ""


ASKS_APP = (
    "Do you have any app", "do you have an app", "do you guys have an app?", "una get app?",
    "you get app", "is there an app", "is there a mobile app for this", "does zitch have an app",
    "Zitch get app?", "any app?", "app?", "zitch app", "mobile app", "app dey?", "is zitch an app",
    "is it an app", "what is the name of your app", "so you have an app", "why didn't you say you have an app",
    "do you have an app or only WhatsApp", "do you have app for iphone", "is your app on play store",
    "is the zitch app on ios", "can i use the app too", "is your app out", "do you have a website or app",
    "abeg una get mobile app", "I want to know if you have an app")
GETS_APP = (
    "download app", "how do I download the app", "how can i download your app", "download zitch app",
    "send me the app link", "app link", "link to download the app", "where can I get the app",
    "how do i get the zitch app", "where can i find your app", "I want to install the app",
    "send me your app", "I can't find your app on play store", "what's the link to your app")
#: Another company's app, or trouble with something else.
NOT_THE_APP = (
    "I sent it from my opay app", "I sent it with my bank app", "download my statement",
    "how do I download my receipt", "send me the link", "it was sent from another app",
    "do you have an application form", "the app debited me twice", "pay for app store with my card",
    "transfer from my kuda app to zitch", "what happened to my money in the app",
    "I applied for a loan", "whatsapp", "is this whatsapp secure", "do you have opay app",
    "I have the palmpay app", "send 5k to app developer")


class ReaderTests(SimpleTestCase):
    def check(self, wanted: str, messages) -> None:
        for text in messages:
            with self.subTest(text=text):
                self.assertEqual(read(text), wanted)

    def test_misspelt_commands(self):
        for name, messages in COMMANDS.items():
            for text in messages:
                with self.subTest(text=text):
                    self.assertEqual(u.command(text), name)

    def test_own_account_wording(self):
        self.check("own_account", OWN_ACCOUNT)

    def test_link_trouble(self):
        self.check("link:sure", LINK_SURE)
        self.check("link:maybe", LINK_MAYBE)

    def test_when(self):
        self.check("when", WHEN)

    def test_a_check_asked_about_by_name(self):
        self.check("checks", (
            "How is my Tier 2 verification?", "tier 2 status", "is my tier 2 approved?",
            "has my bvn been verified", "what about my address check", "tier 3 nko",
            "my tier 2 never complete", "status of my verification", "is my NIN accepted yet",
            "how far with my verification", "any update on my tier 3", "tier2 still pending"))
        self.check("", (
            "what is tier 2", "is tier 2 required", "how do I get tier 2", "upgrade to tier 2",
            "what is your address", "change my address", "my bvn is not mine", "tier 2 limit",
            "is my address safe", "how is my brother", "is my transfer approved"))

    def test_ready(self):
        self.check("ready", READY)

    def test_language(self):
        for code, messages in LANGUAGE.items():
            self.check(f"language:{code}", messages)

    def test_small_questions(self):
        for topic, messages in WORRY.items():
            self.check(f"worry:{topic}", messages)

    def test_the_app(self):
        self.check("worry:app", ASKS_APP)
        self.check("worry:get_app", GETS_APP)
        for text in NOT_THE_APP:
            with self.subTest(text=text):
                self.assertNotIn(u.small_question(text), ("app", "get_app"))

    def test_a_number_that_cannot_be_found_is_not_a_refusal(self):
        for text in NOT_PRIVATE:
            with self.subTest(text=text):
                self.assertNotEqual(u.small_question(text), "private")

    def test_everyday_greetings(self):
        for text in GREETINGS:
            with self.subTest(text=text):
                self.assertTrue(u.is_greeting(text))
        for text in ("kedu ego m", "how far my account", "sannu send 5k", "Kemi", "Barkat"):
            with self.subTest(text=text):
                self.assertFalse(u.is_greeting(text))

    def test_ordinary_messages_are_left_alone(self):
        self.check("", ORDINARY)

    def test_names_and_banks_are_not_commands(self):
        self.check("", NAMES)

    def test_a_language_name_alone_can_be_told_from_a_request(self):
        self.assertTrue(u.language_named_alone("Hausa"))
        self.assertTrue(u.language_named_alone("yoruba pls"))
        self.assertFalse(u.language_named_alone("speak hausa"))


class OpenAnAccountTests(SimpleTestCase):

    def test_misspelt_requests_to_open_an_account(self):
        for text in ("creat account", "create an accouny", "crate account", "opne account",
                     "I want to creat an acount", "open acct", "creating account"):
            with self.subTest(text=text):
                self.assertTrue(u.asks_to_open_account(text))

    def test_not_a_request_to_open_one(self):
        for text in ("my account", "i have an account", "create", "account", "great account",
                     "close my account", "open the link", "creat a new pin", "send 5k to my account"):
            with self.subTest(text=text):
                self.assertFalse(u.asks_to_open_account(text))


class MoneyAndPinReaderTests(SimpleTestCase):

    def test_a_money_complaint_is_not_a_link_that_expired(self):
        for text in ("I was debited but the page showed error",
                     "my account was debited and the form closed",
                     "the site debit me and e dey show error", "I closed the page, did the 5k go?",
                     "the page showed error after I sent it", "link expired and you deduct my cash",
                     "website blank, una charge me", "page error, did ₦5,000 go?",
                     "I closed the page, did it go?"):
            with self.subTest(text=text):
                self.assertEqual(u.link_trouble(text), "")

    def test_a_link_that_was_sent_to_them_is_still_a_link(self):
        for text in ("the link you sent is not opening", "the link you sent me has expired",
                     "you sent me a link and e no open", "page shows error 404"):
            with self.subTest(text=text):
                self.assertEqual(u.link_trouble(text), "sure")

    def test_the_pin_warning_is_only_for_a_pin_they_typed(self):
        for text in ("I typed my details and PIN here. What now?", "I have sent my pin here",
                     "i don send my pin for this chat", "I mistakenly put my PIN on WhatsApp",
                     "did i send my pin here"):
            with self.subTest(text=text):
                self.assertEqual(u.small_question(text), "pin_typed")
        for text in ("please send my WAEC pin to this chat", "you sent me the wrong pin here",
                     "can i send my exam pin here", "I want to send my pin here",
                     "make i send my pin here", "when will the pin be sent to this chat"):
            with self.subTest(text=text):
                self.assertEqual(u.small_question(text), "")
