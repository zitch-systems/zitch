"""The short guiding lines in Pidgin, Hausa, Yoruba and Igbo (28 Dec 2026).

Only these lines are ever translated. Buttons, amounts, confirm cards, receipts, limits
and refusals stay in English, so what a customer agrees to is what was checked.

The owner approved all four on 28 Dec 2026, so they are on. The ``wa_guidance_languages``
setting narrows them ("pcm, ha") or turns them off ("off"); for a language that is off the
choice is remembered and the customer is told plainly that replies are in English.
"""
from . import understanding

SETTING = "wa_guidance_languages"
ENGLISH_ONLY = "I can only reply in English for now."
CHOOSE_BELOW = " Please choose an option below."
WHICH = "Which language would you like? Reply "
ENGLISH = "Okay, we'll use English."
SWITCH_BACK = "Reply *English* to switch back."

#: Approved wording: a changed line needs the owner's approval again.
TEXTS = {
    "pcm": {
        "switched": (
            "Okay, we go dey use Pidgin. Money messages go still dey for English so "
            "everything go clear."),
        "welcome": (
            "Welcome to *Zitch*. You fit bank right here for WhatsApp. Choose one "
            "option below."),
        "menu": "Wetin you wan do?",
        "signup": "Your sign-up never finish. Tap Continue make you finish am.",
        "not_understood": "Sorry, I no understand. Abeg talk am another way, or reply *menu*.",
        "link": "That link don expire. Tap the button below for new one.",
        "waiting": (
            "E still dey process. We go message you here once e ready. You no need "
            "do anything."),
        "handover": (
            "Sorry, I still no understand. Choose from the menu, or message our "
            "support team."),
    },
    "ha": {
        "switched": (
            "To, za mu ci gaba da Hausa. Saƙonnin kuɗi za su kasance da Turanci "
            "domin komai ya fito fili."),
        "welcome": (
            "Barka da zuwa *Zitch*. Kuna iya yin harkokin banki a nan WhatsApp. Zaɓi "
            "ɗaya daga ƙasa."),
        "menu": "Me kuke so ku yi?",
        "signup": "Ba ku gama buɗe asusu ba. Danna Continue domin ku kammala.",
        "not_understood": (
            "Yi haƙuri, ban fahimta ba. Ku sake rubutawa ta wata hanya, ko ku rubuta "
            "*menu*."),
        "link": "Wannan hanyar haɗi ta ƙare. Danna maɓallin da ke ƙasa don samun sabuwa.",
        "waiting": (
            "Ana kan aiki a kai. Za mu aiko muku saƙo a nan da zarar ya kammala. Ba "
            "sai kun yi komai ba."),
        "handover": (
            "Yi haƙuri, har yanzu ban fahimta ba. Zaɓi daga menu, ko ku rubuta wa "
            "tawagar taimako."),
    },
    "yo": {
        "switched": (
            "Ó dáa, a ó máa lo Yorùbá. Àwọn ìfiránṣẹ́ nípa owó yóò wà ní Gẹ̀ẹ́sì kí "
            "ohun gbogbo lè ṣe kedere."),
        "welcome": (
            "Ẹ káàbọ̀ sí *Zitch*. Ẹ lè ṣe ètò báńkì yín níbí lórí WhatsApp. Ẹ yan "
            "ọ̀kan nísàlẹ̀."),
        "menu": "Kí ni ẹ fẹ́ ṣe?",
        "signup": "Ẹ kò tíì parí ìforúkọsílẹ̀ yín. Ẹ tẹ Continue láti parí rẹ̀.",
        "not_understood": "Ẹ jọ̀ọ́, kò yé mi. Ẹ tún un kọ ní ọ̀nà míì, tàbí kí ẹ kọ *menu*.",
        "link": "Líǹkì yẹn ti parí àkókò rẹ̀. Ẹ tẹ bọ́tìnì ìsàlẹ̀ fún tuntun.",
        "waiting": (
            "Ó ṣì ń lọ lọ́wọ́. A ó fi ìfiránṣẹ́ ránṣẹ́ sí yín níbí nígbà tí ó bá "
            "parí. Ẹ kò ní láti ṣe ohunkóhun."),
        "handover": (
            "Ẹ jọ̀ọ́, kò tíì yé mi. Ẹ yan láti inú menu, tàbí kí ẹ kọ̀wé sí ẹgbẹ́ "
            "ìrànlọ́wọ́ wa."),
    },
    "ig": {
        "switched": (
            "Ọ dị mma, anyị ga-eji Igbo. Ozi gbasara ego ga-anọ na Bekee ka ihe "
            "niile doo anya."),
        "welcome": (
            "Nnọọ na *Zitch*. Ị nwere ike ime ihe banyere ụlọ akụ ebe a na WhatsApp. "
            "Họrọ otu n'ime ndị dị n'okpuru."),
        "menu": "Gịnị ka ị chọrọ ime?",
        "signup": "Ị mechabeghị ndebanye aha gị. Pịa Continue ka i mechaa ya.",
        "not_understood": "Ndo, aghọtaghị m. Biko dee ya n'ụzọ ọzọ, ma ọ bụ dee *menu*.",
        "link": "Njikọ ahụ emechaala. Pịa bọtịnụ dị n'okpuru maka nke ọhụrụ.",
        "waiting": (
            "A ka na-arụ ya. Anyị ga-ezitere gị ozi ebe a mgbe ọ dị njikere. Ọ dịghị "
            "ihe ị ga-eme."),
        "handover": "Ndo, aghọtabeghị m. Họrọ site na menu, ma ọ bụ zigara ndị enyemaka anyị ozi.",
    },
}


def switched_on() -> list:
    from .models import SystemSetting

    asked = SystemSetting.get(SETTING, " ".join(TEXTS)).replace(",", " ").split()
    return [code for code in TEXTS if code in asked]


def say(msisdn: str, key: str, english: str) -> str:
    """The line for `key` in the language this number chose, or `english`."""
    from .models import ConversationState

    on = switched_on()
    if not on:
        return english
    chosen = (ConversationState.objects.filter(msisdn=msisdn)
              .values_list("language", flat=True).first())
    return TEXTS[chosen][key] if chosen in on else english


def answer(msisdn: str, text: str, *, naming_someone: bool = False) -> str:
    """Remember the language this message asks for and return what to say, or "" when
    it asks for none. While a step is open (`naming_someone`) a language's name alone
    may be a person or a shop ("Yoruba Fashion"), and is left to that step."""
    code = understanding.language_request(text)
    if not code or (naming_someone and code != "en" and understanding.language_named_alone(text)):
        return ""
    on = switched_on()
    if code == "ask":
        names = [f"*{understanding.LANGUAGES[c]}*" for c in on]
        if not names:
            return ENGLISH_ONLY
        return WHICH + (", ".join(names[:-1]) + " or " if names[1:] else "") + names[-1] + "."
    return choose(msisdn, code)


def choose(msisdn: str, code: str) -> str:
    """Remember this language for the number, and what to say about it."""
    from .models import ConversationState

    convo = ConversationState.for_msisdn(msisdn)
    if convo.language != code:
        convo.language = code
        convo.save(update_fields=["language", "updated"])
    if code == "en":
        return ENGLISH
    return f"{TEXTS[code]['switched']}\n{SWITCH_BACK}" if code in switched_on() else ENGLISH_ONLY
