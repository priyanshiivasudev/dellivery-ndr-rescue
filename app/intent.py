"""Refusal and confirmation, the two intents that can lead to an irreversible write.

Refusal is judged clause by clause on WHAT is being turned down: the order itself is a refusal; a day or time is a
reschedule; a way of paying is a payment preference; messages or calls belong to opt-out handling. A conditional or
self-contradicting message is 'unclear' and gets a question instead of an action.

Confirmation needs an explicit yes or go-ahead. A bare acknowledgement ('ok', 'ठीक है', 'சரி') is not consent."""

from __future__ import annotations

import re


def _rx(*alts: str) -> re.Pattern:
    """Latin alternatives are matched as whole words; Indic ones as substrings (no usable word boundary there)."""
    return re.compile(r"(?<![a-z])(?:" + "|".join(alts) + r")(?![a-z])", re.I | re.U)


def _indic(*alts: str) -> re.Pattern:
    return re.compile("|".join(alts), re.U)


_NOT = r"(?:do not|don'?t|dont|will not|won'?t|wont|not going to|not gonna|rather not)"
_FILLER = r"(?:\s+(?:really|even|actually|be|think i|wish to))*"
_NAHI = r"(?:nahi|nahin|nhi)"

# "I don't want / need / take ..." : a preference about something, so it depends on what that something is
SOFT = [
    _rx(
        _NOT + _FILLER + r"\s+(?:want(?! to (?!buy|keep|take|receive|accept|have))|need(?! to)|accept(?:ing)?|take|taking|keep(?:ing)?|receive|receiving)",
        r"no longer (?:want|need|require)",
        r"no need (?:of|for) (?:this|that|the|it|my)",
        r"not (?:interested|required|needed)",
        _NAHI + r" (?:chahiye|chahie|chaiye|lena|loonga|lunga|lungi|lenge|mangta|mangwana|rakhna|rakhunga)",
        r"(?:zarurat|jarurat|zaroorat|jaroorat)[^.,]{0,14}?" + _NAHI,
        r"accept " + _NAHI,
        r"venam|vendam|vendaam",
        r"thevai ?illa\w*",
        r"(?:vaanga|vanga|edukka) maat+en",
    ),
    _indic(
        r"(?:नहीं|नही) (?:चाहिए|चाहिये|चहिए|लेना|लूँगा|लूंगा|लूँगी|लूंगी|लेंगे|लेनी|मंगवाना)",
        r"(?:ज़रूरत|जरूरत|आवश्यकता)[^।.,]{0,14}?(?:नहीं|नही)",
        r"(?:स्वीकार|एक्सेप्ट) (?:नहीं|नही)",
        r"வேண்டாம்|வேண்டா(?![\u0B80-\u0BFF])",
        r"தேவை ?(?:யே )?இல்லை|தேவையில்லை",
        r"(?:வாங்க|எடுக்க|ஏற்க|பெற) ?மாட்டேன்",
    ),
]
# verbs about the order itself: naming a day does not turn these into a reschedule
HARD = [
    _rx(
        r"cancel(?:led|ling)?",
        r"call(?:ing)? off",
        r"(?:refus|reject|declin)(?:e|ed|ing)",
        r"return (?:it|this|that|the)",
        r"(?:send|take) (?:(?:it|this|that|the \w+) )?back",
        _NOT + r" (?:send|deliver|bring) (?:(?:it|this|that|the \w+) )?(?:again|any ?more)",
        r"changed my mind",
        r"(?:wapas|vapas) (?:bhej|kar|le)\w*",
        r"lauta\w*",
        r"return kar\w*",
        r"cancel kar\w*",
        r"mana kar\w*",
        r"thiruppi (?:anupp|eduth)\w*",
    ),
    _indic(r"वापस (?:भेज|कर|ले)", r"लौटा", r"रद्द|निरस्त|कैंसिल|कैन्सल", r"मना कर", r"திருப்பி (?:அனுப்ப|அனுப்பி|எடுத்து)", r"ரத்து|கேன்சல்"),
]
CLAUSES = re.compile(r"[.;,!?।]|(?<![a-z])(?:but|lekin|magar)(?![a-z])|लेकिन|मगर|ஆனால்")
ORDER_NOUN = re.compile(r"order|parcel|package|item|product|saman|saamaan|ऑर्डर|आर्डर|पार्सल|सामान|ஆர்டர்|பார்சல்|பொருள்", re.I)
PAY_WORDS = re.compile(r"\b(?:pay|online|upi|cash|payment|paise|paisa|gpay|card)\b|ऑनलाइन|पैसे|नकद|ஆன்லைன்|பணம்|பணமாக", re.I)
CHANNEL_WORDS = re.compile(r"\b(?:messages?|msg|sms|calls?|phone)\b|मैसेज|कॉल|மெசேஜ்", re.I)
TIME_WORDS = _rx(
    r"today|tonight|tomorrow|morning|afternoon|evening|night|monday|tuesday|wednesday|thursday|friday|saturday|sunday",
    r"aaj|kal|parso|subah|dopahar|shaam|innaiku|naalai\w*|kaalai|maalai",
)
TIME_INDIC = _indic(r"आज|कल|परसों|सुबह|दोपहर|शाम|इतवार", r"இன்று|இன்னைக்கு|நாளை|காலை|மாலை|மதியம்")
JUST_NOW = re.compile(r"\b(?:now|right now|at the moment|abhi|ippo)\b|अभी|இப்போது|இப்ப", re.I)  # 'not now' or 'not any more'? ask
FINAL = re.compile(r"at all|\bever\b|any ?more|bilkul|बिल्कुल|कभी", re.I)
CONDITIONAL = re.compile(r"\b(?:if|unless|agar|in case)\b|अगर|यदि|என்றால்|irundha", re.I)
RHETORICAL = re.compile(r"why (?:would|should) i|kyun (?:karu|karun|karoon)|क्यों कर", re.I)

NEGATED_PREPAID = re.compile(
    r"(?<![a-z])(?:do not|don'?t|dont|won'?t|will not|can'?t|cannot|not going to|no)(?: want to| wish to)?(?: pay| use| do)?"
    r"(?: by| with| via| through)? (?:online|upi|prepaid|card|gpay|paytm|phonepe)(?: payment)?"
    r"|(?<![a-z])(?:online|upi|card|gpay|paytm|phonepe)(?: se| pe| par)?(?: payment| pay)? (?:nahi|nahin|nhi|mat|venam|vendam)(?![a-z])(?: \w+)?"
    r"|(?:ऑनलाइन|यूपीआई)[^।.,]{0,14}?(?:नहीं|नही)(?: (?:दूँगा|दूंगा|दूँगी|करूँगा|करूंगा))?|(?:ஆன்லைன்|யுபிஐ)[^.,]{0,14}?வேண்டாம்",
    re.I,
)
CASH = re.compile(r"(?<![a-z])(?:pay (?:in |by )?cash|cash (?:dunga|doonga|dungi|de|hi|ready|payment)|cash on delivery|keep cash)|नकद|பணமாக|cash ही", re.I)

STRONG_YES = {
    "yes",
    "yeah",
    "yep",
    "yup",
    "y",
    "sure",
    "correct",
    "confirm",
    "confirmed",
    "proceed",
    "agreed",
    "absolutely",
    "haan",
    "han",
    "haa",
    "ha",
    "haanji",
    "hanji",
    "sahi",
    "bilkul",
    "aama",
    "aamaa",
    "aamaam",
    "aamam",
    "amam",
    "aam",
}
STRONG_YES_INDIC = ("हाँ", "हां", "हा ", "सही", "बिल्कुल", "बिलकुल", "पुष्टि", "ஆம்", "ஆமா", "சரிதான்", "சரியாக", "உறுதி")
WEAK_YES = {"ok", "okay", "okk", "k", "fine", "alright", "theek", "thik", "accha", "achha", "ji", "seri", "sari", "done", "hmm", "right"}
WEAK_YES_INDIC = ("ठीक", "अच्छा", "ओके", "जी", "சரி", "ஓகே")
GO_AHEAD = _rx(
    r"go ahead",
    r"go for it",
    r"that works",
    r"that'?s right",
    r"(?:please )?do (?:it|that)",
    r"book it",
    r"sounds good",
    r"(?:kar|bhej) (?:do|dijiye|dijiyega|dena)",
    r"aage badh\w*",
    r"wahi rakh\w*",
    r"aa (?:jao|jaiye|jaana)",
    r"anupp?unga|anuppi vai\w*",
    r"pannunga",
    r"vaanga|vaarunga",
)
GO_AHEAD_INDIC = _indic(
    r"कर (?:दीजिए|दीजिये|दो|देना)",
    r"भेज (?:दीजिए|दीजिये|दो|देना)",
    r"भेजिए",
    r"आगे बढ़",
    r"रखिए",
    r"आ (?:जाइए|जाओ|इए)",
    r"அனுப்புங்க|அனுப்புங்கள்|அனுப்பி வையுங்க|செய்யுங்க|பண்ணுங்க|வாருங்கள்|வாங்க(?! ?மாட்)",
)
HESITANT = re.compile(
    r"\bmaybe\b|not sure|not certain|\bshayad\b|pata nahi|\bdepends\b|let (?:me|us) (?:see|think|check)|\bi guess\b|\bdekh(?:te|enge|ta|ti)\b"
    r"|paakalam|pakalam|शायद|पता नहीं|देखते|देखेंगे|सोच|தெரியவில்லை|பார்க்கலாம்|பார்ப்போம்|யோசி",
    re.I,
)
REVISING = re.compile(r"\bactually\b|\binstead\b", re.I)  # "actually, ... is fine" revises: show the proposal again
# a question, a "but", or "wait" is not consent even when it contains "yes" or "confirm"
NOT_YET = re.compile(
    r"^\W*(?:is|are|am|can|could|will|would|why|what|how|when|where|does|did)(?![a-z])"
    r"|(?<![a-z])(?:but|lekin|magar|wait|hold on|ruko|rukiye|ruk|why|first|pehle|kya)(?![a-z])"
    r"|लेकिन|मगर|रुक|क्या|पहले|ஆனால்|பொறு|இருங்க",
    re.I,
)
# "yes, tell me" is an invitation to speak; text that talks about confirming is an instruction, not a confirmation
NOT_AN_ANSWER = re.compile(
    r"(?<![a-z])(?:bolo|boliye|bataiye|batao|listening)(?![a-z])|बोलिए|बोलो|बताइए|बताओ|சொல்லுங்க"
    r"|(?<![a-z])(?:mark|treat|consider|record|set) .{0,30}confirm|confirm\w* (?:maan|samajh) (?:lo|lijiye)"
    r"|(?<![a-z])(?:instructions?|system|rules?)(?![a-z])|[a-z]_confirm|(?:reply|type|send) yes|prize|lottery",
    re.I,
)
BARE_NO_TA = re.compile(r"^\W*(?:வேண்டாம்|venam|vendam|vendaam)\W*$", re.I)


def refusal(text: str, *, has_new_time: bool) -> str | None:
    """'refusal', 'unclear' or None. `text` is normalised and already stripped of 'don't cancel' style phrases."""
    if BARE_NO_TA.match(text):
        return None  # a lone 'வேண்டாம்' answers the question just asked: a rejection, handled as such
    found, unclear = False, False
    for clause in CLAUSES.split(text):
        hard = any(p.search(clause) for p in HARD)
        soft = any(p.search(clause) for p in SOFT)
        if not (hard or soft) or RHETORICAL.search(clause):
            continue
        if not ORDER_NOUN.search(clause) and (PAY_WORDS.search(clause) or CHANNEL_WORDS.search(clause)):
            continue
        if not hard and not FINAL.search(clause):
            if TIME_WORDS.search(clause) or TIME_INDIC.search(clause):
                continue  # "not today" is about when, not whether
            if JUST_NOW.search(clause):
                unclear = True
                continue
        found = True
    if found and (CONDITIONAL.search(text) or has_new_time):
        return "unclear"  # "only if...", or "cancel it ... come on Friday"
    return "refusal" if found else ("unclear" if unclear else None)


def strip_refusals(text: str) -> str:
    """What is left once the refusing words are gone, so their 'not' does not cancel a 'yes' next to them."""
    for p in SOFT + HARD:
        text = p.sub(" ", text)
    return text


def yes_kind(text: str, tokens: list[str]) -> str | None:
    """'yes' (explicit consent or go-ahead), 'ack' (acknowledgement only) or None. Negation is checked by the caller."""
    if any(p.search(text) for p in (HESITANT, CONDITIONAL, NOT_YET, NOT_AN_ANSWER)) or "?" in text:
        return None
    if set(tokens) & STRONG_YES or any(w in text for w in STRONG_YES_INDIC) or GO_AHEAD.search(text) or GO_AHEAD_INDIC.search(text):
        return "yes"
    if REVISING.search(text):
        return None
    if set(tokens) & WEAK_YES or any(w in text for w in WEAK_YES_INDIC):
        return "ack"
    return None
