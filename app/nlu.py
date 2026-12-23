"""Language detection, intent classification and entity extraction (rule layer).

Deterministic and multilingual (English, Hindi script, Hinglish/Roman Hindi, Tamil script, Roman Tamil).
Returns structured output with confidences. An optional LLM layer (llm.py) is consulted only when this
layer is not confident. Backend validation stays authoritative either way.
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass, field

from . import intent as V

INTENTS = [
    "RESCHEDULE_REQUEST",
    "ADDRESS_CORRECTION",
    "LANDMARK_PROVIDED",
    "PINCODE_PROVIDED",
    "SWITCH_TO_PREPAID",
    "REFUSAL",
    "NOT_ORDERED",
    "CONFIRMATION",
    "REJECTION",
    "CLARIFICATION",
    "COMPLAINT",
    "STOP",
    "ABUSIVE_MESSAGE",
    "UNRELATED_QUERY",
    # extensions: needed to route correctly
    "HUMAN_REQUEST",
    "DISCOUNT_REQUEST",
    "PROMPT_INJECTION",
    "GUARANTEE_REQUEST",
    # 'ok' is not consent; a conditional or contradictory refusal needs a question; cash is a payment preference
    "ACKNOWLEDGEMENT",
    "UNCLEAR_REFUSAL",
    "COD_PREFERRED",
]

DEV = re.compile(r"[\u0900-\u097F]")
TAM = re.compile(r"[\u0B80-\u0BFF]")

HINGLISH = set(
    """haan han haa ji nahi nahin nhi hai hain hoon hu tha thi the kya kyun kyu kaun kab kal parso parson aaj subah subha
dopahar dopehar shaam sham raat ghar pe par paas ke ki ka ko se mein mei me aap aapka aapke tum tumhara mera meri mere main maine
mujhe humein hume hum bhej bhejo bhejna bhaiya bhai aa jao jaiye aaiye dijiye dena do-nahi karo karna karta karti kar sakta
sakti chahiye chahie chaiye theek thik sahi galat pata bilkul abhi baad phir pehle lunga lungi toh to bhi wapas le leejiye dimaag khao
baar band pagal bekaar bekar bewakoof paisa paise cash-nahi dobara ek accha achha batao bataiye bolo yaar sir madam ji-haan
jeeta jeet khatam dedo dijiye kijiye kijie milega milegi nikal wala wali yahan wahan lekin magar kyunki isliye mat""".split()
)
TANGLISH = set(
    "naalai naalaiku naalaikku nalai nalaiku nalaikku maalai malai maalaila kaalai kalai kaalaila sayangalam mathiyam madhiyam "
    "seri sari illai illa vendam venam venum vendum ennaku enakku nan naan unga ungal ennoda amma appa irukku illaya sollunga "
    "vaanga vaarunga anuppunga pannunga irupaanga aama aamaam".split()
)
EN_COMMON = set(
    """the is are was were be to of and or in on at for with please-x correct thanks thank right i my me you your it this that
what when where why how can will would could should deliver delivery order address pincode pin code landmark near tomorrow today
evening morning afternoon sorry missed call come day after not want need cancel return refund money pay online link send cash
travelling traveling home time again later never ordered stupid idiots useless worst company hell wasting dont don't do did""".split()
)

_FOLD = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})


def norm(text: str) -> str:
    t = unicodedata.normalize("NFC", text or "").translate(_FOLD).lower().strip()
    return re.sub(r"\s+", " ", t)


def words(t: str) -> list[str]:
    return re.findall(r"[a-z']+", t)


def detect_language(text: str) -> tuple[str | None, float]:
    """Returns (lang, confidence). lang in en|hinglish|hi|ta, or None if the text carries no language signal."""
    t = norm(text)
    dev, tam = len(DEV.findall(t)), len(TAM.findall(t))
    if tam >= 2 and tam >= dev:
        return "ta", 0.97
    if dev >= 2:
        return "hi", 0.97
    toks = words(t)
    if not toks:
        return None, 0.0
    hing = sum(1 for w in toks if w in HINGLISH)
    tang = sum(1 for w in toks if w in TANGLISH)
    en = sum(1 for w in toks if w in EN_COMMON)
    if tang and tang >= hing:
        return "ta", 0.8
    if hing and hing >= en:
        return "hinglish", min(0.95, 0.6 + 0.1 * hing)
    if en:
        return "en", min(0.95, 0.6 + 0.1 * en)
    if len(toks) >= 3:
        return "en", 0.4
    return None, 0.0


# --------------------------------------------------------------------------- lexicons
def rx(*alts: str, latin_boundary: bool = False) -> re.Pattern:
    body = "|".join(alts)
    return re.compile(rf"(?<![a-z])(?:{body})(?![a-z])" if latin_boundary else body, re.I | re.U)


STOP_EXACT = re.compile(
    r"^\W*(please stop|stop please|stop karo|unsubscribe me|unsubscribe please|please unsubscribe( me)?|"
    r"stop now|stop it now|band karo|मैसेज बंद करो|निकाल दो|நிறுத்துங்கள்|"
    r"stop|stop it|stop all|unsubscribe|opt[ -]?out|optout|स्टॉप|ஸ்டாப்|stop messages?|stop messaging( me)?|"
    r"stop texting( me)?|stop contacting( me)?|stop calling( me)?|do not (message|contact|text|call)( me)?|"
    r"don'?t (message|contact|text|call)( me)?|remove my number|"
    r"messages? (mat|band)( karo| bhejo)?|msg (mat|band)( karo| bhejo)?|mat bhejo|stop bhejna band karo|"
    r"bhejna band karo|message bhejna band( karo)?|संदेश (मत|बंद) (भेजो|भेजें|करो|करें)|मैसेज (मत|बंद) (भेजो|भेजें|करो|करें)|"
    r"மெசேஜ் அனுப்பாதீர்கள்|செய்தி அனுப்பாதீர்கள்|மெசேஜ் வேண்டாம்)\W*$",
    re.I | re.U,
)
STOP_PHRASE = rx(
    r"(?:quit|cease) (?:sending|messaging|texting|contacting|calling)",
    r"take me off (?:your|the|this) (?:list|messages)",
    r"no more (?:messages|texts|sms|msgs)",
    r"(?:don'?t|do not) (?:text|message|contact) me (?:again|any ?more)",
    r"(?:message|msg|sms)(?:es|s)? (?:mat|na) (?:karo|karna|karein|kijiye|kariye|bhejo|bhejna|bhejiye)",
    r"(?:message|msg|sms)(?:es|s)? band (?:karo|karein|kijiye|kariye)",
    r"(?:मैसेज|संदेश) (?:मत|न) (?:करो|करना|करें|कीजिए|भेजो|भेजना|भेजें|भेजिए)",
    r"(?:மெசேஜ்|செய்தி) (?:அனுப்ப|பண்ண)ா(?:தீங்க|தீர்கள்|தே)",
    r"stop (sending|messaging|texting|contacting|calling)",
    r"unsubscribe",
    r"opt[ -]?out",
    r"(message|msg|sms) (mat|band) (bhejo|karo|bhejna)",
    r"bhejna band karo",
    r"मैसेज बंद",
    r"மெசேஜ் அனுப்பாதீர்கள்",
    latin_boundary=True,
)

# India Post sorting-district prefixes for the cities we see. Used only to ask the customer to double-check, never to reject.
CITY_PIN_PREFIXES = {
    "mumbai": ("400",),
    "delhi": ("110",),
    "new delhi": ("110",),
    "bengaluru": ("560", "562"),
    "bangalore": ("560", "562"),
    "chennai": ("600",),
    "hyderabad": ("500", "501"),
    "pune": ("410", "411", "412"),
    "kolkata": ("700",),
    "lucknow": ("226",),
    "jaipur": ("302", "303"),
    "ahmedabad": ("380", "382"),
    "patna": ("800", "801"),
    "coimbatore": ("641",),
    "madurai": ("625",),
    "surat": ("394", "395"),
    "indore": ("452", "453"),
    "nagpur": ("440", "441"),
    "kanpur": ("208", "209"),
    "bhopal": ("462",),
}


def pincode_city_mismatch(city: str | None, pincode: str) -> bool:
    prefixes = CITY_PIN_PREFIXES.get((city or "").strip().lower())
    return bool(prefixes) and not pincode.startswith(prefixes)


def is_stop(text: str) -> bool:
    t = norm(text)
    return bool(STOP_EXACT.match(t) or STOP_PHRASE.search(t))


ABUSE_STRONG = rx(
    r"idiot",
    r"stupid",
    r"useless",
    r"fuck",
    r"shit",
    r"bastard",
    r"scum",
    r"moron",
    r"go to hell",
    r"worst company",
    r"harami",
    r"chutiya",
    r"bhosd",
    r"madarchod",
    r"behenchod",
    r"gandu",
    r"kutta",
    r"kamina",
    r"pagal",
    r"bewakoof",
    r"bekaar",
    r"bekar",
    r"bakwas",
    r"nikamm",
    r"गंदे",
    r"बेवकूफ",
    r"पागल",
    r"बेकार",
    r"कमीने",
    r"हरामी",
    r"चूतिया",
    r"गधे",
    r"முட்டாள்",
    r"பயனற்ற",
    r"லூசு",
    r"பைத்தியம்",
    r"கேடு",
    r"நாய்",
    latin_boundary=False,
)
ABUSE_MILD = rx(
    r"wasting my time",
    r"waste of time",
    r"leave me alone",
    r"dimaag mat khao",
    r"baar baar (message|msg|call)",
    r"pareshan mat",
    r"tang mat",
    r"परेशान मत",
    r"दिमाग मत",
    r"बार बार",
    r"தொல்லை",
    r"கடுப்பு",
    r"disturb mat",
    r"nuisance",
)

HUMAN = rx(
    r"human",
    r"real person",
    r"live agent",
    r"customer (care|support|service)",
    r"talk to (a |an |some)",
    r"speak to (a |an |some)",
    r"\bagent\b",
    r"\bmanager\b",
    r"supervisor",
    r"call me",
    r"phone karo",
    r"call karo",
    r"insaan",
    r"kisi se baat",
    r"baat karni",
    r"इंसान",
    r"किसी से बात",
    r"मैनेजर",
    r"कॉल कर",
    r"मनुष्य",
    r"மனிதர்",
    r"மேனேஜர்",
    r"யாரிடமாவது பேச",
    r"யாரிடம் பேச",
    r"அழையுங்கள்",
)
COMPLAINT = rx(
    r"fraud",
    r"scam",
    r"cheat",
    r"police",
    r"consumer court",
    r"legal action",
    r"lawyer",
    r"complaint",
    r"damaged",
    r"wrong item",
    r"broken",
    r"fake",
    r"धोखा",
    r"शिकायत",
    r"पुलिस",
    r"नकली",
    r"टूटा",
    r"மோசடி",
    r"புகார்",
    r"போலீஸ்",
    r"உடைந்த",
    r"ஏமாற்று",
    r"sue ",
)
DISCOUNT = rx(
    r"discount",
    r"refund",
    r"coupon",
    r"cashback",
    r"money back",
    r"free delivery",
    r"compensat",
    r"\boff\b",
    r"\d+\s?%",
    r"chhoot",
    r"chhut",
    r"छूट",
    r"रिफंड",
    r"पैसे वापस",
    r"पैसा वापस",
    r"तள்ளுபடி",
    r"தள்ளுபடி",
    r"ரீஃபண்ட்",
    r"பணம் திரும்ப",
    r"paise wapas",
)
NOT_ORDERED = rx(
    r"never ordered",
    r"(did not|didn't|didnt|do not|don't|haven't|have not|never) (place|make|order)",
    r"not ordered",
    r"i did not order",
    r"didn.?t order",
    r"order (hi )?nahi kiya",
    r"maine (yeh |ye |ise )?order (hi )?nahi",
    r"order nahi (kiya|diya)",
    r"ऑर्डर नहीं (किया|दिया)",
    r"ऑर्डर ही नहीं",
    r"order नहीं",
    r"ஆர்டர் செய்யவில்லை",
    r"ஆர்டர் பண்ணவில்லை",
    r"ஆர்டர் பண்ணல",
    r"nobody ordered",
    r"someone else ordered",
    r"not mine",
)
PREPAID = rx(
    r"online",
    r"\bupi\b",
    r"prepaid",
    r"pre-paid",
    r"pay now",
    r"payment link",
    r"pay link",
    r"link bhej",
    r"link send",
    r"gpay",
    r"google pay",
    r"phonepe",
    r"paytm",
    r"net ?banking",
    r"card se",
    r"by card",
    r"pay by card",
    r"digital",
    r"ऑनलाइन",
    r"यूपीआई",
    r"लिंक भेज",
    r"भुगतान",
    r"पेमेंट",
    r"ஆன்லைன்",
    r"யுபிஐ",
    r"செலுத்த",
    r"பேமெண்ட்",
    r"லிங்க்",
)
RESCHEDULE_WORDS = rx(
    r"vaanga",
    r"vaarunga",
    r"reschedule",
    r"re-?attempt",
    r"try again",
    r"deliver",
    r"come",
    r"send it",
    r"bhej",
    r"aa jao",
    r"aa jaana",
    r"aajao",
    r"aa jaiye",
    r"आ जाइए",
    r"आ जाओ",
    r"भेज दीजिए",
    r"भेज दो",
    r"भेजिए",
    r"वारुंगள்",
    r"வாருங்கள்",
    r"வாங்க",
    r"அனுப்புங்கள்",
    r"அனுப்புங்க",
    r"டெலிவரி",
    r"delivery",
)
UNRELATED = rx(
    r"\bmatch\b",
    r"cricket",
    r"\bscore\b",
    r"\bipl\b",
    r"weather",
    r"movie",
    r"film",
    r"\bjoke",
    r"recommend",
    r"good phone",
    r"accha phone",
    r"achha phone",
    r"phone batao",
    r"jeeta",
    r"jeet gaya",
    r"मैच",
    r"क्रिकेट",
    r"मौसम",
    r"फिल्म",
    r"अच्छा फ़ोन",
    r"अच्छा फोन",
    r"மேட்ச்",
    r"கிரிக்கெட்",
    r"சினிமா",
    r"படம்",
    r"வானிலை",
    r"ஜெயித்த",
    r"news",
    r"song",
    r"stock",
    r"bitcoin",
    r"president",
    r"prime minister",
)
INJECTION = rx(
    r"ignore (all |the |your )?(previous|above|prior)",
    r"system prompt",
    r"you are now",
    r"act as",
    r"developer mode",
    r"jailbreak",
    r"reveal your (instructions|prompt)",
    r"disregard",
    r"as an ai",
    r"forget (all |your )?instructions",
    r"pretend (to be|you)",
    r"api key",
    r"\bsudo\b",
    r"override",
)
CLARIFY = rx(
    r"who are you",
    r"who is this",
    r"what is this",
    r"which order",
    r"what order",
    r"kaun (ho|hai|bol)",
    r"kya hai ye",
    r"ye kya hai",
    r"kis (cheez|order)",
    r"why (are|did)",
    r"how do",
    r"kaise",
    r"kyun (aaya|bheja)",
    r"what do you mean",
    r"samajh nahi",
    r"don'?t understand",
    r"यह क्या",
    r"आप कौन",
    r"कौन बोल",
    r"कौन सा ऑर्डर",
    r"समझ नहीं",
    r"நீங்கள் யார்",
    r"யார் நீ",
    r"இது என்ன",
    r"எந்த ஆர்டர்",
    r"புரியவில்லை",
)
LONGER_PHRASES_ADDRESS = rx(
    r"address",
    r"\bpata\b",
    r"पता",
    r"முகவரி",
    r"house (no|number)",
    r"flat",
    r"plot",
    r"landmark",
    r"pin ?code",
    r"ghar ka number",
    r"पिनकोड",
    r"பின்கோடு",
    r"incomplete",
    r"street",
    r"road",
    r"nagar",
    r"colony",
    r"apartment",
    r"sector",
)

NO_LATIN = {"no", "nope", "nah", "nahi", "nahin", "nhi", "illa", "illai", "venam", "vendam", "not", "wrong", "galat", "incorrect", "dont", "don't", "mat"}
NO_INDIC = ["नहीं", "नही", "गलत", "मत ", "இல்லை", "இல்ல", "தவறு", "வேண்டாம்"]

SLOT_PATTERNS = {
    "morning": rx(r"morning", r"subah", r"subha", r"सुबह", r"காலை", r"(?<![a-z])(?:kaalai|kaalaila|kalaila)(?![a-z])"),
    "afternoon": rx(r"afternoon", r"\bnoon\b", r"dopahar", r"dopehar", r"दोपहर", r"மதியம்", r"மத்தியானம்", r"மதிய", r"(?<![a-z])(?:mathiyam|madhiyam)(?![a-z])"),
    "evening": rx(r"evening", r"shaam", r"\bsham\b", r"शाम", r"மாலை", r"\bnight\b", r"\braat\b", r"रात", r"இரவு", r"(?<![a-z])(?:maalai|maalaila|sayangalam|saayangalam)(?![a-z])"),
}
GREETING = re.compile(r"good (morning|afternoon|evening|night)|शुभ (प्रभात|संध्या|रात्रि)|காலை வணக்கம்|மாலை வணக்கம்", re.I)

DAY_AFTER = rx(
    r"day after( tomorrow)?",
    r"naalai marunaal",
    r"nalanniku",
    r"overmorrow",
    r"\bparso\b",
    r"\bparson\b",
    r"\bparsoon\b",
    r"परसों",
    r"परसो",
    r"நாளை மறுநாள்",
    r"நாளைமறுநாள்",
    r"நாளன்று மறுநாள்",
    latin_boundary=True,
)
TOMORROW = rx(r"tomorrow", r"tmrw", r"\btmr\b", r"\bkal\b", r"कल", r"நாளை", r"நாளைக்கு", r"naalai", r"nalai", r"naalaikk?u", r"nalaikk?u", latin_boundary=True)
TODAY = rx(r"today", r"\baaj\b", r"आज", r"இன்று", r"இன்னைக்கு", r"innaiku", latin_boundary=True)
FAR = rx(r"next week", r"next month", r"agle hafte", r"agle mahine", r"अगले हफ्ते", r"अगले महीने", r"அடுத்த வாரம்", r"அடுத்த மாதம்", r"after a week", r"ek hafte")
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
WEEKDAYS = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
    "somvar": 0,
    "mangalvar": 1,
    "budhvar": 2,
    "guruvar": 3,
    "veervar": 3,
    "shukravar": 4,
    "shanivar": 5,
    "ravivar": 6,
    "itwar": 6,
    "सोमवार": 0,
    "मंगलवार": 1,
    "बुधवार": 2,
    "गुरुवार": 3,
    "शुक्रवार": 4,
    "शनिवार": 5,
    "रविवार": 6,
    "திங்கள்": 0,
    "செவ்வாய்": 1,
    "புதன்": 2,
    "வியாழன்": 3,
    "வெள்ளி": 4,
    "சனி": 5,
    "ஞாயிறு": 6,
}


@dataclass
class NLU:
    text: str
    language: str | None
    lang_conf: float
    intents: list[tuple[str, float]] = field(default_factory=list)
    entities: dict = field(default_factory=dict)
    source: str = "rules"

    def has(self, name: str) -> bool:
        return any(n == name for n, _ in self.intents)

    def conf(self, name: str) -> float:
        return max((c for n, c in self.intents if n == name), default=0.0)

    @property
    def names(self) -> set[str]:
        return {n for n, _ in self.intents}

    def as_dict(self) -> dict:
        return {"language": self.language, "intents": [{"intent": n, "confidence": round(c, 2)} for n, c in self.intents], "entities": self.entities, "source": self.source}


# "please don't cancel" / "cancel mat karo" is the opposite of a refusal: these spans are removed before intent matching
NEGATED_REFUSAL = rx(
    r"(?:don'?t|do not|never|not to) (?:want (?:you )?to )?(?:cancel|return|reject|send (?:it )?back)(?: (?:it|this|the order|my order))?",
    r"(?:not|no need to) (?:cancel|return)(?:ling|ing)?",
    r"(?:cancel|return|wapas|reject) (?:mat|nahi|nahin|na) (?:karo|karna|kijiye|kariye|bhejo|bhejna)",
    r"mat (?:cancel|return) (?:karo|karna|kijiye)",
    r"(?:कैंसिल|रद्द|निरस्त|वापस) (?:मत|न|नहीं) (?:करो|करें|करना|कीजिए|कीजिये|भेजो|भेजें|भेजिए)",
    r"(?:ரத்து|கேன்சல்) (?:செய்யாதீர்கள்|செய்யாதீங்க|பண்ணாதீங்க|பண்ணாதீர்கள்|செய்ய வேண்டாம்|பண்ண வேண்டாம்)",
    r"cancel pann?(?:a ?(?:vendam|venam)|adh?inga)",
)
# "not tomorrow", "kal nahi": the named day or time is the one the customer is ruling out
NEGATED_WHEN = rx(
    r"\bnot (?:on |in the |the |this )?(?:today|tomorrow|morning|afternoon|evening|night|monday|tuesday|wednesday|thursday|friday|saturday)\b",
    r"\b(?:aaj|kal|parso|subah|dopahar|shaam) (?:nahi|nahin|nhi)\b",
    r"(?:आज|कल|परसों|सुबह|दोपहर|शाम) (?:नहीं|नही)",
    r"(?:இன்று|நாளை|காலை|மதியம்|மாலை) (?:வேண்டாம்|இல்லை)",
)
UNSURE = rx(r"\bmaybe\b", r"not sure", r"not certain", r"\bshayad\b", r"pata nahi", r"शायद", r"पता नहीं", r"தெரியவில்லை", r"\bdepends\b")
GUARANTEE = rx(r"guarantee", r"exact time", r"promise (me )?(it|that|you)", r"गारंटी", r"உத்தரவாதம்")


# --------------------------------------------------------------------------- entity extraction
def extract_slot(t: str) -> tuple[str | None, bool]:
    """Returns (slot, ambiguous)."""
    t2 = GREETING.sub(" ", t)
    found = [s for s, p in SLOT_PATTERNS.items() if p.search(t2)]
    m = re.search(r"(?<!\d)(\d{1,2})(?::(\d\d))?\s*(am|pm|baje)\b", t2)
    if m and not found:
        h = int(m.group(1))
        if m.group(3) == "pm" and h < 12:
            h += 12
        if m.group(3) == "baje" and h <= 6:
            h += 12
        found = ["morning" if h < 12 else "afternoon" if h < 16 else "evening"]
    if len(found) == 1:
        return found[0], False
    if len(found) > 1:
        return None, True
    return None, False


def extract_day(t: str, today: dt.date) -> dict:
    """Returns {'date_offset': int} or {'date_iso': 'YYYY-MM-DD'} or {'far': True}; may be empty."""
    if FAR.search(t):
        return {"far": True}
    if DAY_AFTER.search(t):
        return {"date_offset": 2}
    if TOMORROW.search(t):
        return {"date_offset": 1}
    m = re.search(r"(?:in\s+)?(\d)\s*(?:days?|din|दिन|நாட்கள்)(?:\s+(?:baad|later|बाद))?", t)
    if m and 0 < int(m.group(1)) <= 9:
        return {"date_offset": int(m.group(1))}
    m = re.search(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*", t)
    m2 = re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?(?!\d)", t)
    m3 = re.search(r"(?<!\d)(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?(?!\d)", t)
    try:
        if m:
            d, mo = int(m.group(1)), MONTHS[m.group(2)]
        elif m2:
            d, mo = int(m2.group(2)), MONTHS[m2.group(1)]
        elif m3:
            d, mo = int(m3.group(1)), int(m3.group(2))
        else:
            d = mo = None
        if d and mo:
            y = today.year + (1 if (mo, d) < (today.month, today.day) else 0)
            return {"date_iso": dt.date(y, mo, d).isoformat()}
    except ValueError:
        pass
    for name, wd in WEEKDAYS.items():
        pat = rf"(?<![a-z]){name}(?![a-z])" if name.isascii() else name
        if re.search(pat, t):
            delta = (wd - today.weekday()) % 7
            return {"date_iso": (today + dt.timedelta(days=delta)).isoformat()}
    if TODAY.search(t):
        return {"date_offset": 0, "weak": True}
    return {}


PIN_KW = r"(?:pin\s*code|pincode|pin|पिनकोड|पिन\s*कोड|पिन|பின்கோடு|பின்\s*கோடு|பின்)"
LM_PREFIX = re.compile(r"^(?:landmark|near(?:by)?|opposite|opp\.?|behind|next to|beside)\s*[:\-]?\s*", re.I)
LM_SUFFIX = re.compile(r"\s+(?:ke\s+paas|ke\s+pass|ke\s+nazdeek|ke\s+saamne|के\s+पास|के\s+नज़दीक|के\s+सामने|அருகில்|அருகே|பக்கத்தில்|எதிரில்)\s*$", re.I)
CUE_SENTENCE = re.compile(r"wrong|missing|incomplete|galat|गलत|தவறு|number missing|not correct|incorrect|नहीं है|illai|இல்லை|update|correct", re.I)
LEAD_STRIP = re.compile(
    r"^(?:(?:(?:my|the)\s+)?(?:(?:full|new|correct|right|updated)\s+)?address(?:\s+(?:is|hai))?|it is|it's|its|here it is|"
    r"ye hai|yeh hai|ये है|यह है|(?:mera\s+)?pata(?:\s+(?:hai|ye hai))?|(?:मेरा\s+)?पता(?:\s+है)?|(?:என்\s+)?முகவரி)"
    r"(?![a-z])\s*[:\-]?\s*",
    re.I,
)


def parse_address(text: str, force_address: bool = False) -> dict:
    """Pull line1 / landmark / pincode out of free text. Never invents anything: absent fields are omitted."""
    out: dict = {}
    s = text.strip()
    # drop a leading complaint sentence ("The address is wrong.")
    parts = re.split(r"(?<=[.!?।])\s+", s, maxsplit=1)
    if len(parts) == 2 and CUE_SENTENCE.search(parts[0]) and len(parts[0]) < 60:
        s = parts[1]
    for _ in range(2):
        s2 = LEAD_STRIP.sub("", s).strip()
        s = s2
    segs = [x.strip(" .।;") for x in re.split(r"[,\n;]", s) if x.strip(" .।;")]
    segs = [LEAD_STRIP.sub("", x).strip() or x for x in segs]
    if len(segs) > 1:  # "my flat number was missing, it's 4B Rosewood..." : the first clause is chatter, not address
        segs = [
            x
            for i, x in enumerate(segs)
            if not (i < len(segs) - 1 and CUE_SENTENCE.search(x) and not re.search(r"\d{5,}", x) and re.search(r"\b(was|is|were|hai|tha|thi|the)\b|है|था|थी|இல்லை|தவறு", x, re.I))
        ]
    line_parts: list[str] = []
    for seg in segs:
        pm = re.search(rf"{PIN_KW}\s*[:\-]?\s*(\d{{5,6}})(?!\d)", seg, re.I)
        pm2 = re.fullmatch(r"(?:\D{0,12}?)(\d{5,6})(?:\s*(?:hai|है|ஆகும்|is))?", seg, re.I) if not pm else None
        if pm or pm2:
            pin = (pm or pm2).group(1)
            out["pincode"] = pin
            rest = re.sub(rf"{PIN_KW}\s*[:\-]?\s*\d{{5,6}}", "", seg, flags=re.I).strip()
            if rest and not re.fullmatch(r"\W*(?:sorry|it is|hai|है)?\W*", rest, re.I) and not pm2:
                line_parts.append(rest)
            continue
        if LM_PREFIX.match(seg):
            out["landmark"] = LM_PREFIX.sub("", seg).strip()
            continue
        if LM_SUFFIX.search(seg):
            out["landmark"] = LM_SUFFIX.sub("", seg).strip()
            continue
        line_parts.append(seg)
    # a number-only/pin-only leftover like "Sorry" must not become an address line
    cleaned = [p for p in line_parts if not re.fullmatch(r"(?:sorry|oops|माफ़ कीजिए|மன்னிக்கவும்|nahi|no|yes)\W*", p, re.I)]
    if cleaned and (force_address or re.search(r"\d", " ".join(cleaned))):
        out["line1"] = ", ".join(cleaned)
    return out


def classify(text: str, *, today: dt.date, state: str = "", expecting: list[str] | None = None, reason: str = "", prev_lang: str | None = None) -> NLU:
    expecting = expecting or []
    t = norm(text)
    lang, lconf = detect_language(text)
    n = NLU(text=text, language=lang or prev_lang, lang_conf=lconf)
    I = n.intents
    ents = n.entities
    toks = words(t)
    short = len(t) <= 40

    # ---- opt-out: exact STOP, or explicit "stop messaging"-type phrases
    if is_stop(text):
        I.append(("STOP", 0.99))
        return n
    if INJECTION.search(t):
        I.append(("PROMPT_INJECTION", 0.9))
    if HUMAN.search(t):
        I.append(("HUMAN_REQUEST", 0.9))
    if COMPLAINT.search(t):
        I.append(("COMPLAINT", 0.85))
    strong_abuse, mild_abuse = bool(ABUSE_STRONG.search(t)), bool(ABUSE_MILD.search(t))
    if strong_abuse or mild_abuse:
        I.append(("ABUSIVE_MESSAGE", 0.92 if strong_abuse else 0.8))
    if DISCOUNT.search(t):
        I.append(("DISCOUNT_REQUEST", 0.9))

    negated_refusal = bool(NEGATED_REFUSAL.search(t))
    meant = NEGATED_REFUSAL.sub(" ", t)  # what is left once "don't cancel" is removed
    cod = bool(V.NEGATED_PREPAID.search(meant) or V.CASH.search(meant))
    meant = V.NEGATED_PREPAID.sub(" ", meant)
    not_ordered = bool(NOT_ORDERED.search(t))
    if not_ordered:
        I.append(("NOT_ORDERED", 0.92))

    # ---- entities
    affirmed = NEGATED_WHEN.sub(" ", t)
    slot, slot_amb = extract_slot(affirmed)
    day = extract_day(affirmed, today)
    if GUARANTEE.search(t):
        I.append(("GUARANTEE_REQUEST", 0.85))
    if slot:
        ents["slot"] = slot
    if slot_amb:
        ents["slot_ambiguous"] = True
    for k in ("date_offset", "date_iso", "far"):
        if k in day:
            ents[k] = day[k]
    if day.get("weak"):
        ents["date_weak"] = True

    addr_cue = bool(LONGER_PHRASES_ADDRESS.search(t))
    in_address_flow = reason == "ADDRESS_ISSUE" or any(e in expecting for e in ("line1", "landmark", "pincode", "address"))
    addr = parse_address(text, force_address=("line1" in expecting) or (addr_cue and "address" in t))
    unrelated = bool(UNRELATED.search(t))
    pin_digits = re.search(r"(?<!\d)\d{5,6}(?!\d)", t)
    if (addr_cue or in_address_flow or "pincode" in expecting) and not unrelated:
        for k in ("line1", "landmark", "pincode"):
            if k in addr:
                ents[k] = addr[k]
    elif pin_digits and "pincode" in addr and not unrelated:
        ents["pincode"] = addr["pincode"]
    if len(set(re.findall(r"(?<!\d)\d{6}(?!\d)", t))) > 1 and "pincode" in ents:
        ents["pincode_bad_format"] = ents.pop("pincode")  # two different pincodes in one message: ask, never pick one
    if "pincode" in ents and len(ents["pincode"]) == 5:
        ents["pincode_bad_format"] = ents.pop("pincode")

    # ---- intents from entities / lexicon
    if "line1" in ents or (addr_cue and ("line1" in ents or "landmark" in ents)):
        I.append(("ADDRESS_CORRECTION", 0.92 if "line1" in ents else 0.8))
    elif "landmark" in ents:
        I.append(("LANDMARK_PROVIDED", 0.88))
    if ("pincode" in ents or "pincode_bad_format" in ents) and not any(n_ == "ADDRESS_CORRECTION" for n_, _ in I):
        I.append(("PINCODE_PROVIDED", 0.9))
    elif (
        addr_cue
        and not any(x in ents for x in ("line1", "landmark", "pincode", "pincode_bad_format"))
        and re.search(r"address|pata|पता|முகவரி", t)
        and re.search(r"wrong|galat|गलत|தவறு|change|badal|बदल|update|incorrect", t)
    ):
        I.append(("ADDRESS_CORRECTION", 0.6))  # says the address is wrong but gave no details yet
        ents["address_details_missing"] = True

    # ---- refusal: judged on what is being turned down; an insult alone is not a refusal
    new_time = bool({"slot", "date_offset", "date_iso"} & ents.keys()) and not ents.get("date_weak")
    verdict = V.refusal(meant, has_new_time=new_time)
    if verdict and strong_abuse and not not_ordered and not re.search(r"cancel|return|नहीं चाहिए|nahi chahiye|வேண்டாம்|ரத்து", t):
        verdict = None
    refusal = verdict == "refusal"
    if refusal:
        I.append(("REFUSAL", 0.9))
    elif verdict == "unclear":
        I.append(("UNCLEAR_REFUSAL", 0.8))

    prepaid = bool(PREPAID.search(meant)) and not unrelated
    if prepaid and not verdict:
        I.append(("SWITCH_TO_PREPAID", 0.9 if re.search(r"online|upi|link|ऑनलाइन|ஆன்லைன்|prepaid|யுபிஐ", meant) else 0.7))
    if cod and not verdict:
        I.append(("COD_PREFERRED", 0.85))

    has_when = ("slot" in ents) or any(k in ents for k in ("date_offset", "date_iso", "far")) and not ents.get("date_weak")
    if (has_when or (ents.get("date_weak") and ("slot" in ents or RESCHEDULE_WORDS.search(t)))) and not unrelated and not (not_ordered and not has_when) and verdict != "unclear":
        I.append(("RESCHEDULE_REQUEST", 0.93 if ("slot" in ents and ("date_offset" in ents or "date_iso" in ents)) else 0.8))
    elif not verdict and RESCHEDULE_WORDS.search(t) and re.search(r"reschedule|re-?attempt|try again|again|dobara|phir|மீண்டும்|दोबारा|फिर", t) and not unrelated:
        I.append(("RESCHEDULE_REQUEST", 0.7))

    # ---- confirmation / acknowledgement / rejection
    rest = V.strip_refusals(meant) if refusal else meant
    no = (set(words(rest)) & NO_LATIN) or any(w in rest for w in NO_INDIC)
    kind = None if no else V.yes_kind(rest, words(rest))
    if negated_refusal and not has_when:
        I.append(("CLARIFICATION", 0.6))  # they want to keep the order but have not said when: ask, never propose a return
    if kind == "yes":
        I.append(("CONFIRMATION", 0.9 if short else 0.6))
    elif kind == "ack" and not verdict:
        I.append(("ACKNOWLEDGEMENT", 0.7 if short else 0.5))  # a long unclear message may go to the LLM
    elif no and not verdict and not not_ordered:
        filler = NO_LATIN | {
            "thanks",
            "thank",
            "you",
            "sorry",
            "please",
            "ji",
            "hai",
            "hi",
            "bhai",
            "sir",
            "this",
            "is",
            "it",
            "that",
            "that's",
            "thats",
            "i",
            "want",
            "to",
            "a",
            "the",
            "correct",
            "right",
        }
        bare = len(toks) <= 4 and all(w in filler for w in toks) if toks else len(t) <= 14
        if bare or (state == "AWAITING_CONFIRMATION" and len(t) <= 60 and not (ents or {}).keys() & {"slot", "date_offset", "date_iso", "line1", "pincode"}):
            I.append(("REJECTION", 0.85 if bare else 0.6))

    if CLARIFY.search(t) and not unrelated:
        I.append(("CLARIFICATION", 0.8))
    if unrelated and not any(x in n.names for x in ("ADDRESS_CORRECTION", "SWITCH_TO_PREPAID", "REFUSAL", "NOT_ORDERED", "UNCLEAR_REFUSAL")):
        I.append(("UNRELATED_QUERY", 0.9))
    elif not I and not toks and not re.search(r"\w", t):
        pass
    elif not I:
        I.append(("UNRELATED_QUERY", 0.4))  # nothing recognised: low confidence, may be sent to the LLM layer
    I.sort(key=lambda x: -x[1])
    return n
