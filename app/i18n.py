"""Customer-facing message templates in English, Hinglish (Roman), Hindi (Devanagari) and Tamil (Tamil script).

Wording rules enforced here: no refunds / discounts / compensation / free-delivery promises, no delivery
commitments beyond what the TMS confirmed. Replies in the customer's language; language can switch mid-chat.
"""

from __future__ import annotations

import datetime as dt

LANGS = ("en", "hinglish", "hi", "ta")

SLOT_NAMES = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}
DAY_NAMES = {
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    "hinglish": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    "hi": ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
    "ta": ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"],
}
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def day_label(d: dt.date, lang: str) -> str:
    return f"{DAY_NAMES[lang][d.weekday()]}, {d.day} {MONTHS[d.month - 1]}"


def slot_label(slot: str, lang: str) -> str:
    return SLOT_NAMES[lang][slot]


T: dict[str, dict[str, str]] = {
    # ------------------------------------------------------------------ openers (one per NDR reason)
    "open_reschedule": {
        "en": "Hi {name}, this is the delivery assistant for your {brand} order ({item}). Our courier tried to deliver but couldn't reach you. Would you like us to try again? Please tell me a day (from today up to 3 days ahead, not Sunday) and a time: morning, afternoon or evening.",
        "hinglish": "Hi {name}, main aapke {brand} order ({item}) ki delivery assistant hoon. Courier delivery ke liye aaya tha par aap tak pahunch nahi paaya. Kya hum dobara try karein? Kripya din batayein (aaj se 3 din tak, Sunday nahi) aur time: subah, dopahar ya shaam.",
        "hi": "नमस्ते {name}, मैं आपके {brand} ऑर्डर ({item}) की डिलीवरी असिस्टेंट हूँ। कूरियर डिलीवरी के लिए आया था लेकिन आपसे संपर्क नहीं हो पाया। क्या हम दोबारा कोशिश करें? कृपया दिन बताइए (आज से 3 दिन तक, रविवार छोड़कर) और समय: सुबह, दोपहर या शाम।",
        "ta": "வணக்கம் {name}, நான் உங்கள் {brand} ஆர்டரின் ({item}) டெலிவரி உதவியாளர். கூரியர் டெலிவரிக்கு வந்தார், ஆனால் உங்களை தொடர்பு கொள்ள முடியவில்லை. மீண்டும் முயற்சிக்கலாமா? தயவுசெய்து நாள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர) மற்றும் நேரம் சொல்லுங்கள்: காலை, மதியம் அல்லது மாலை.",
    },
    "open_future": {
        "en": "Hi {name}, this is the delivery assistant for your {brand} order ({item}). We understand you'd like it delivered later. Which day (from today up to 3 days ahead, not Sunday) and time (morning, afternoon or evening) suits you?",
        "hinglish": "Hi {name}, main aapke {brand} order ({item}) ki delivery assistant hoon. Aapne baad mein delivery maangi thi. Kaun sa din (aaj se 3 din tak, Sunday nahi) aur time (subah, dopahar ya shaam) theek rahega?",
        "hi": "नमस्ते {name}, मैं आपके {brand} ऑर्डर ({item}) की डिलीवरी असिस्टेंट हूँ। आपने बाद में डिलीवरी मांगी थी। कौन सा दिन (आज से 3 दिन तक, रविवार छोड़कर) और समय (सुबह, दोपहर या शाम) ठीक रहेगा?",
        "ta": "வணக்கம் {name}, நான் உங்கள் {brand} ஆர்டரின் ({item}) டெலிவரி உதவியாளர். பிறகு டெலிவரி செய்ய வேண்டும் என்று கேட்டிருந்தீர்கள். எந்த நாள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர) மற்றும் நேரம் (காலை, மதியம், மாலை) வசதியாக இருக்கும்?",
    },
    "open_address": {
        "en": "Hi {name}, this is the delivery assistant for your {brand} order ({item}). We couldn't deliver because of an address problem ({problem}). Please send your full address with house/flat number, a nearby landmark and the 6-digit pincode.",
        "hinglish": "Hi {name}, main aapke {brand} order ({item}) ki delivery assistant hoon. Address ki problem ki wajah se delivery nahi ho payi ({problem}). Kripya poora address bhejein: ghar/flat number, paas ka landmark aur 6 digit pincode.",
        "hi": "नमस्ते {name}, मैं आपके {brand} ऑर्डर ({item}) की डिलीवरी असिस्टेंट हूँ। पते की समस्या के कारण डिलीवरी नहीं हो पाई ({problem})। कृपया पूरा पता भेजिए: घर/फ्लैट नंबर, पास का लैंडमार्क और 6 अंकों का पिनकोड।",
        "ta": "வணக்கம் {name}, நான் உங்கள் {brand} ஆர்டரின் ({item}) டெலிவரி உதவியாளர். முகவரி பிரச்சனையால் டெலிவரி செய்ய முடியவில்லை ({problem}). தயவுசெய்து முழு முகவரியை வீட்டு/ஃபிளாட் எண், அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடுடன் அனுப்புங்கள்.",
    },
    "open_cod": {
        "en": "Hi {name}, this is the delivery assistant for your {brand} order ({item}). The courier noted that cash wasn't available at delivery. You can pay online instead, and we'll arrange the payment link. Shall I switch this order to online payment? Or tell me a day and time for another try with cash.",
        "hinglish": "Hi {name}, main aapke {brand} order ({item}) ki delivery assistant hoon. Courier ne note kiya ki delivery par cash available nahi tha. Aap online pay kar sakte hain, hum payment link bhej denge. Kya order ko online payment par switch kar dein? Ya cash ke saath dobara delivery ka din aur time bataiye.",
        "hi": "नमस्ते {name}, मैं आपके {brand} ऑर्डर ({item}) की डिलीवरी असिस्टेंट हूँ। कूरियर ने बताया कि डिलीवरी पर नकद उपलब्ध नहीं था। आप ऑनलाइन भुगतान कर सकते हैं, हम पेमेंट लिंक की व्यवस्था कर देंगे। क्या ऑर्डर को ऑनलाइन पेमेंट पर बदल दूँ? या नकद के साथ दोबारा डिलीवरी का दिन और समय बताइए।",
        "ta": "வணக்கம் {name}, நான் உங்கள் {brand} ஆர்டரின் ({item}) டெலிவரி உதவியாளர். டெலிவரியின் போது பணம் இல்லை என்று கூரியர் குறிப்பிட்டார். நீங்கள் ஆன்லைனில் செலுத்தலாம், பேமெண்ட் லிங்க் ஏற்பாடு செய்கிறோம். ஆர்டரை ஆன்லைன் பேமெண்டிற்கு மாற்றலாமா? அல்லது பணத்துடன் மீண்டும் டெலிவரிக்கு நாள் மற்றும் நேரம் சொல்லுங்கள்.",
    },
    "open_refused": {
        "en": "Hi {name}, this is the delivery assistant for your {brand} order ({item}). Our courier noted the order was not accepted at delivery. If you'd still like it, tell me a day and time and I'll arrange another try. Otherwise tell me and I'll arrange its return to the seller.",
        "hinglish": "Hi {name}, main aapke {brand} order ({item}) ki delivery assistant hoon. Courier ne note kiya ki delivery par order accept nahi hua. Agar aap abhi bhi lena chahte hain to din aur time bataiye, hum dobara try karenge. Warna bataiye, hum order seller ko wapas bhej denge.",
        "hi": "नमस्ते {name}, मैं आपके {brand} ऑर्डर ({item}) की डिलीवरी असिस्टेंट हूँ। कूरियर ने बताया कि डिलीवरी पर ऑर्डर स्वीकार नहीं हुआ। अगर आप अब भी लेना चाहते हैं तो दिन और समय बताइए, हम दोबारा कोशिश करेंगे। नहीं तो बताइए, हम ऑर्डर विक्रेता को वापस भेज देंगे।",
        "ta": "வணக்கம் {name}, நான் உங்கள் {brand} ஆர்டரின் ({item}) டெலிவரி உதவியாளர். டெலிவரியில் ஆர்டர் ஏற்கப்படவில்லை என்று கூரியர் குறிப்பிட்டார். இன்னும் வேண்டுமென்றால் நாள் மற்றும் நேரம் சொல்லுங்கள், மீண்டும் முயற்சிக்கிறோம். இல்லையெனில் சொல்லுங்கள், ஆர்டரை விற்பனையாளருக்கு திருப்பி அனுப்ப ஏற்பாடு செய்கிறோம்.",
    },
    "open_notordered": {
        "en": "Hi {name}, this is the delivery assistant for your {brand} order ({item}). Our courier noted that you said you didn't order this. Could you confirm: would you like us to cancel and return this order, or would you still like it delivered?",
        "hinglish": "Hi {name}, main aapke {brand} order ({item}) ki delivery assistant hoon. Courier ne note kiya ki aapne kaha ki aapne ye order nahi kiya. Kripya confirm karein: kya hum is order ko cancel karke wapas bhej dein, ya aap ise phir bhi lena chahenge?",
        "hi": "नमस्ते {name}, मैं आपके {brand} ऑर्डर ({item}) की डिलीवरी असिस्टेंट हूँ। कूरियर ने बताया कि आपने कहा कि आपने यह ऑर्डर नहीं किया। कृपया बताइए: क्या हम इस ऑर्डर को रद्द करके वापस भेज दें, या आप इसे फिर भी लेना चाहेंगे?",
        "ta": "வணக்கம் {name}, நான் உங்கள் {brand} ஆர்டரின் ({item}) டெலிவரி உதவியாளர். இந்த ஆர்டரை நீங்கள் செய்யவில்லை என்று கூறியதாக கூரியர் குறிப்பிட்டார். தயவுசெய்து உறுதிப்படுத்துங்கள்: இந்த ஆர்டரை ரத்து செய்து திருப்பி அனுப்பலாமா, அல்லது இன்னும் வேண்டுமா?",
    },
    # ------------------------------------------------------------------ reschedule
    "ask_day_slot": {
        "en": "Sure. Which day (from today up to 3 days ahead, not Sunday) and which time: morning, afternoon or evening?",
        "hinglish": "Zaroor. Kaun sa din (aaj se 3 din tak, Sunday nahi) aur kaun sa time: subah, dopahar ya shaam?",
        "hi": "ज़रूर। कौन सा दिन (आज से 3 दिन तक, रविवार छोड़कर) और कौन सा समय: सुबह, दोपहर या शाम?",
        "ta": "சரி. எந்த நாள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர) மற்றும் எந்த நேரம்: காலை, மதியம் அல்லது மாலை?",
    },
    "reask_day_slot": {
        "en": "Which day (from today up to 3 days ahead, not Sunday) and which time: morning, afternoon or evening?",
        "hinglish": "Kaun sa din (aaj se 3 din tak, Sunday nahi) aur kaun sa time: subah, dopahar ya shaam?",
        "hi": "कौन सा दिन (आज से 3 दिन तक, रविवार छोड़कर) और कौन सा समय: सुबह, दोपहर या शाम?",
        "ta": "எந்த நாள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர) மற்றும் எந்த நேரம்: காலை, மதியம் அல்லது மாலை?",
    },
    "ask_slot": {
        "en": "Got it, {day}. Which time suits you: morning, afternoon or evening?",
        "hinglish": "Theek hai, {day}. Kaun sa time sahi rahega: subah, dopahar ya shaam?",
        "hi": "ठीक है, {day}। कौन सा समय सही रहेगा: सुबह, दोपहर या शाम?",
        "ta": "சரி, {day}. எந்த நேரம் வசதி: காலை, மதியம் அல்லது மாலை?",
    },
    "ask_day": {
        "en": "Noted, {slot}. Which day would you like: {options}?",
        "hinglish": "Theek hai, {slot}. Kaun sa din chahiye: {options}?",
        "hi": "ठीक है, {slot}। कौन सा दिन चाहिए: {options}?",
        "ta": "சரி, {slot}. எந்த நாள் வேண்டும்: {options}?",
    },
    "ask_slot_ambiguous": {
        "en": "I saw more than one time in your message. Which single time should the courier come: morning, afternoon or evening?",
        "hinglish": "Aapke message mein ek se zyada time the. Courier kis time aaye: subah, dopahar ya shaam?",
        "hi": "आपके संदेश में एक से ज़्यादा समय थे। कूरियर किस समय आए: सुबह, दोपहर या शाम?",
        "ta": "உங்கள் செய்தியில் ஒன்றுக்கு மேற்பட்ட நேரங்கள் இருந்தன. கூரியர் எந்த நேரத்தில் வர வேண்டும்: காலை, மதியம் அல்லது மாலை?",
    },
    "sunday": {
        "en": "Sorry, we can't deliver on Sundays. Available days: {options}. Which would you prefer?",
        "hinglish": "Maaf kijiye, Sunday ko delivery nahi hoti. Available din: {options}. Aap kaun sa chunenge?",
        "hi": "क्षमा करें, रविवार को डिलीवरी नहीं होती। उपलब्ध दिन: {options}। आप कौन सा चुनेंगे?",
        "ta": "மன்னிக்கவும், ஞாயிற்றுக்கிழமை டெலிவரி இல்லை. கிடைக்கும் நாட்கள்: {options}. எதை தேர்வு செய்கிறீர்கள்?",
    },
    "out_of_window": {
        "en": "I can only book a re-attempt from today up to 3 days ahead (not Sunday). Available days: {options}. Which would you prefer?",
        "hinglish": "Main sirf aaj se 3 din ke andar (Sunday nahi) dobara delivery book kar sakti hoon. Available din: {options}. Aap kaun sa chunenge?",
        "hi": "मैं केवल आज से 3 दिन के भीतर (रविवार नहीं) दोबारा डिलीवरी बुक कर सकती हूँ। उपलब्ध दिन: {options}। आप कौन सा चुनेंगे?",
        "ta": "இன்று முதல் 3 நாட்களுக்குள் (ஞாயிறு தவிர) மட்டுமே மீண்டும் டெலிவரி பதிவு செய்ய முடியும். கிடைக்கும் நாட்கள்: {options}. எதை தேர்வு செய்கிறீர்கள்?",
    },
    "confirm_reschedule": {
        "en": "To confirm: re-attempt delivery on {day}, {slot}. Is that correct? (yes / no)",
        "hinglish": "Confirm karne ke liye: {day}, {slot} ko dobara delivery try hogi. Kya ye sahi hai? (haan / nahi)",
        "hi": "पुष्टि के लिए: {day}, {slot} को दोबारा डिलीवरी की कोशिश होगी। क्या यह सही है? (हाँ / नहीं)",
        "ta": "உறுதிப்படுத்த: {day}, {slot} மீண்டும் டெலிவரி முயற்சி செய்யப்படும். இது சரியா? (ஆம் / இல்லை)",
    },
    "done_reschedule": {
        "en": "Done. Your delivery is scheduled for {day}, {slot}. Please keep your phone on. Thank you!",
        "hinglish": "Ho gaya. Aapki delivery {day}, {slot} ke liye schedule ho gayi hai. Kripya phone on rakhein. Dhanyavaad!",
        "hi": "हो गया। आपकी डिलीवरी {day}, {slot} के लिए निर्धारित हो गई है। कृपया फ़ोन चालू रखें। धन्यवाद!",
        "ta": "முடிந்தது. உங்கள் டெலிவரி {day}, {slot} நேரத்தில் திட்டமிடப்பட்டுள்ளது. தயவுசெய்து போனை ஆன் வைத்திருங்கள். நன்றி!",
    },
    # ------------------------------------------------------------------ address
    "ask_address_all": {
        "en": "Please send your full address: house/flat number and street, a nearby landmark, and the 6-digit pincode.",
        "hinglish": "Kripya poora address bhejein: ghar/flat number aur street, paas ka landmark, aur 6 digit pincode.",
        "hi": "कृपया पूरा पता भेजिए: घर/फ्लैट नंबर और गली, पास का लैंडमार्क और 6 अंकों का पिनकोड।",
        "ta": "தயவுசெய்து முழு முகவரியை அனுப்புங்கள்: வீட்டு/ஃபிளாட் எண் மற்றும் தெரு, அருகிலுள்ள அடையாளம், 6 இலக்க பின்கோடு.",
    },
    "ask_line1": {
        "en": "Thanks. Please send the house/flat number and street for the address.",
        "hinglish": "Shukriya. Kripya address ka ghar/flat number aur street bhejein.",
        "hi": "धन्यवाद। कृपया पते का घर/फ्लैट नंबर और गली भेजिए।",
        "ta": "நன்றி. தயவுசெய்து முகவரியின் வீட்டு/ஃபிளாட் எண் மற்றும் தெருவை அனுப்புங்கள்.",
    },
    "ask_landmark": {
        "en": "Thanks. Please share a nearby landmark (for example a shop, temple or school) so the courier can find you.",
        "hinglish": "Shukriya. Kripya paas ka koi landmark batayein (jaise dukaan, mandir ya school) taaki courier aap tak pahunch sake.",
        "hi": "धन्यवाद। कृपया पास का कोई लैंडमार्क बताइए (जैसे दुकान, मंदिर या स्कूल) ताकि कूरियर आप तक पहुँच सके।",
        "ta": "நன்றி. கூரியர் உங்களை கண்டுபிடிக்க அருகிலுள்ள அடையாளத்தை (கடை, கோயில் அல்லது பள்ளி) சொல்லுங்கள்.",
    },
    "ask_pincode": {
        "en": "Thanks. Please share the 6-digit pincode of your address.",
        "hinglish": "Shukriya. Kripya apne address ka 6 digit pincode bhejein.",
        "hi": "धन्यवाद। कृपया अपने पते का 6 अंकों का पिनकोड भेजिए।",
        "ta": "நன்றி. உங்கள் முகவரியின் 6 இலக்க பின்கோடை அனுப்புங்கள்.",
    },
    "bad_pincode_format": {
        "en": "That pincode doesn't look right: Indian pincodes have exactly 6 digits. Could you check and send it again?",
        "hinglish": "Ye pincode sahi nahi lag raha: pincode mein poore 6 digit hote hain. Kripya check karke dobara bhejein.",
        "hi": "यह पिनकोड सही नहीं लग रहा: पिनकोड में ठीक 6 अंक होते हैं। कृपया जाँचकर दोबारा भेजिए।",
        "ta": "இந்த பின்கோடு சரியாக இல்லை: பின்கோடில் சரியாக 6 இலக்கங்கள் இருக்கும். தயவுசெய்து சரிபார்த்து மீண்டும் அனுப்புங்கள்.",
    },
    "pincode_not_serviceable": {
        "en": "Sorry, we can't deliver to that pincode. Could you check it or share another pincode where you can receive the parcel?",
        "hinglish": "Maaf kijiye, hum us pincode par delivery nahi kar sakte. Kripya check karein ya koi aur pincode bhejein jahan aap parcel le sakein.",
        "hi": "क्षमा करें, हम उस पिनकोड पर डिलीवरी नहीं कर सकते। कृपया जाँचिए या कोई और पिनकोड भेजिए जहाँ आप पार्सल ले सकें।",
        "ta": "மன்னிக்கவும், அந்த பின்கோடுக்கு டெலிவரி செய்ய முடியாது. தயவுசெய்து சரிபார்க்கவும் அல்லது பார்சலை பெறக்கூடிய வேறு பின்கோடை அனுப்புங்கள்.",
    },
    "confirm_address": {
        "en": "To confirm, I'll update the delivery address to: {line1}{landmark}, pincode {pincode}. Is that correct? (yes / no)",
        "hinglish": "Confirm karne ke liye, main delivery address ye update karungi: {line1}{landmark}, pincode {pincode}. Kya ye sahi hai? (haan / nahi)",
        "hi": "पुष्टि के लिए, मैं डिलीवरी का पता यह अपडेट करूँगी: {line1}{landmark}, पिनकोड {pincode}। क्या यह सही है? (हाँ / नहीं)",
        "ta": "உறுதிப்படுத்த, டெலிவரி முகவரியை இவ்வாறு புதுப்பிக்கிறேன்: {line1}{landmark}, பின்கோடு {pincode}. இது சரியா? (ஆம் / இல்லை)",
    },
    "landmark_part": {"en": ", near {lm}", "hinglish": ", {lm} ke paas", "hi": ", {lm} के पास", "ta": ", {lm} அருகில்"},
    "done_address": {
        "en": "Done. Your delivery address has been updated. Would you like to choose a day and time for the delivery? (from today up to 3 days ahead, not Sunday)",
        "hinglish": "Ho gaya. Aapka delivery address update ho gaya hai. Kya aap delivery ka din aur time chunna chahenge? (aaj se 3 din tak, Sunday nahi)",
        "hi": "हो गया। आपका डिलीवरी पता अपडेट हो गया है। क्या आप डिलीवरी का दिन और समय चुनना चाहेंगे? (आज से 3 दिन तक, रविवार नहीं)",
        "ta": "முடிந்தது. உங்கள் டெலிவரி முகவரி புதுப்பிக்கப்பட்டது. டெலிவரிக்கு நாள் மற்றும் நேரம் தேர்வு செய்ய விரும்புகிறீர்களா? (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர)",
    },
    # ------------------------------------------------------------------ prepaid
    "confirm_prepaid": {
        "en": "To confirm: switch this order to online (prepaid) payment. A payment link will be shared for the order amount. Is that correct? (yes / no)",
        "hinglish": "Confirm karne ke liye: is order ko online (prepaid) payment par switch karna hai. Order amount ke liye payment link share kiya jayega. Kya ye sahi hai? (haan / nahi)",
        "hi": "पुष्टि के लिए: इस ऑर्डर को ऑनलाइन (प्रीपेड) पेमेंट पर बदलना है। ऑर्डर राशि के लिए पेमेंट लिंक साझा किया जाएगा। क्या यह सही है? (हाँ / नहीं)",
        "ta": "உறுதிப்படுத்த: இந்த ஆர்டரை ஆன்லைன் (ப்ரீபெய்ட்) பேமெண்டிற்கு மாற்றுகிறேன். ஆர்டர் தொகைக்கான பேமெண்ட் லிங்க் பகிரப்படும். இது சரியா? (ஆம் / இல்லை)",
    },
    "done_prepaid": {
        "en": "Done. Your order is now set for online payment.{link} Once paid, the delivery will go ahead. Thank you!",
        "hinglish": "Ho gaya. Aapka order ab online payment par set ho gaya hai.{link} Payment ke baad delivery aage badhegi. Dhanyavaad!",
        "hi": "हो गया। आपका ऑर्डर अब ऑनलाइन पेमेंट पर सेट हो गया है।{link} भुगतान के बाद डिलीवरी आगे बढ़ेगी। धन्यवाद!",
        "ta": "முடிந்தது. உங்கள் ஆர்டர் இப்போது ஆன்லைன் பேமெண்டிற்கு அமைக்கப்பட்டது.{link} பணம் செலுத்திய பிறகு டெலிவரி தொடரும். நன்றி!",
    },
    "link_part": {"en": " Payment link: {link}", "hinglish": " Payment link: {link}", "hi": " पेमेंट लिंक: {link}", "ta": " பேமெண்ட் லிங்க்: {link}"},
    # ------------------------------------------------------------------ RTO / refusal
    "confirm_rto": {
        "en": "I understand. To confirm: you don't want this order, and I'll arrange its return to the seller. Is that correct? (yes / no) If you'd rather receive it, just tell me a day and time.",
        "hinglish": "Samajh gayi. Confirm karne ke liye: aapko ye order nahi chahiye aur main ise seller ko wapas bhejne ka arrangement karungi. Kya ye sahi hai? (haan / nahi) Agar aap lena chahte hain to bas din aur time bataiye.",
        "hi": "समझ गई। पुष्टि के लिए: आपको यह ऑर्डर नहीं चाहिए और मैं इसे विक्रेता को वापस भेजने की व्यवस्था करूँगी। क्या यह सही है? (हाँ / नहीं) अगर आप लेना चाहते हैं तो बस दिन और समय बताइए।",
        "ta": "புரிகிறது. உறுதிப்படுத்த: உங்களுக்கு இந்த ஆர்டர் வேண்டாம், அதை விற்பனையாளருக்கு திருப்பி அனுப்ப ஏற்பாடு செய்கிறேன். இது சரியா? (ஆம் / இல்லை) நீங்கள் பெற விரும்பினால் நாள் மற்றும் நேரம் சொல்லுங்கள்.",
    },
    "done_rto": {
        "en": "Done. The order will be returned to the seller. Sorry for the trouble, and thank you for letting us know.",
        "hinglish": "Ho gaya. Order seller ko wapas bheja jayega. Takleef ke liye maaf kijiye, aur bataane ke liye dhanyavaad.",
        "hi": "हो गया। ऑर्डर विक्रेता को वापस भेजा जाएगा। असुविधा के लिए क्षमा करें, और बताने के लिए धन्यवाद।",
        "ta": "முடிந்தது. ஆர்டர் விற்பனையாளருக்கு திருப்பி அனுப்பப்படும். சிரமத்திற்கு மன்னிக்கவும், தெரிவித்ததற்கு நன்றி.",
    },
    # ------------------------------------------------------------------ safety / flow control
    "no_promise": {
        "en": "I'm sorry, I'm not able to change the price or offer any extra benefits. {options}",
        "hinglish": "Maaf kijiye, main price badal nahi sakti aur koi extra benefit nahi de sakti. {options}",
        "hi": "क्षमा करें, मैं कीमत नहीं बदल सकती और कोई अतिरिक्त लाभ नहीं दे सकती। {options}",
        "ta": "மன்னிக்கவும், என்னால் விலையை மாற்றவோ கூடுதல் சலுகைகள் வழங்கவோ முடியாது. {options}",
    },
    "options_generic": {
        "en": "I can arrange another delivery attempt (tell me a day and time), switch to online payment, or arrange the return. What would you like?",
        "hinglish": "Main dobara delivery attempt arrange kar sakti hoon (din aur time bataiye), online payment par switch kar sakti hoon, ya return arrange kar sakti hoon. Aap kya chahenge?",
        "hi": "मैं दोबारा डिलीवरी की कोशिश करवा सकती हूँ (दिन और समय बताइए), ऑनलाइन पेमेंट पर बदल सकती हूँ, या रिटर्न की व्यवस्था कर सकती हूँ। आप क्या चाहेंगे?",
        "ta": "நான் மீண்டும் டெலிவரி முயற்சியை ஏற்பாடு செய்யலாம் (நாள் மற்றும் நேரம் சொல்லுங்கள்), ஆன்லைன் பேமெண்டிற்கு மாற்றலாம், அல்லது திருப்பி அனுப்ப ஏற்பாடு செய்யலாம். என்ன விரும்புகிறீர்கள்?",
    },
    "redirect": {
        "en": "I can only help with your delivery. {reask}",
        "hinglish": "Main sirf aapki delivery mein madad kar sakti hoon. {reask}",
        "hi": "मैं केवल आपकी डिलीवरी में मदद कर सकती हूँ। {reask}",
        "ta": "நான் உங்கள் டெலிவரி தொடர்பாக மட்டுமே உதவ முடியும். {reask}",
    },
    "clarify_intro": {
        "en": "I'm the delivery assistant for your {brand} order ({item}); our courier couldn't complete the delivery and I'm helping fix that. {reask}",
        "hinglish": "Main aapke {brand} order ({item}) ki delivery assistant hoon; courier delivery poori nahi kar paaya aur main use theek karne mein madad kar rahi hoon. {reask}",
        "hi": "मैं आपके {brand} ऑर्डर ({item}) की डिलीवरी असिस्टेंट हूँ; कूरियर डिलीवरी पूरी नहीं कर पाया और मैं उसे ठीक करने में मदद कर रही हूँ। {reask}",
        "ta": "நான் உங்கள் {brand} ஆர்டரின் ({item}) டெலிவரி உதவியாளர்; கூரியரால் டெலிவரியை முடிக்க முடியவில்லை, அதை சரி செய்ய உதவுகிறேன். {reask}",
    },
    "didnt_understand": {
        "en": "Sorry, I didn't quite get that. {reask}",
        "hinglish": "Maaf kijiye, main samajh nahi paayi. {reask}",
        "hi": "क्षमा करें, मैं समझ नहीं पाई। {reask}",
        "ta": "மன்னிக்கவும், எனக்கு புரியவில்லை. {reask}",
    },
    "need_yes_no": {
        "en": "Please reply 'yes' to confirm, or tell me what to change.",
        "hinglish": "Kripya confirm karne ke liye 'haan' likhein, ya bataiye kya badalna hai.",
        "hi": "कृपया पुष्टि के लिए 'हाँ' लिखिए, या बताइए क्या बदलना है।",
        "ta": "உறுதிப்படுத்த 'ஆம்' என்று பதில் அளியுங்கள், அல்லது என்ன மாற்ற வேண்டும் என்று சொல்லுங்கள்.",
    },
    "cancelled_pending": {
        "en": "No problem, I haven't changed anything. {reask}",
        "hinglish": "Koi baat nahi, maine kuch change nahi kiya hai. {reask}",
        "hi": "कोई बात नहीं, मैंने कुछ नहीं बदला है। {reask}",
        "ta": "பரவாயில்லை, நான் எதையும் மாற்றவில்லை. {reask}",
    },
    "abuse_close": {
        "en": "I'm sorry for the inconvenience. I won't message you further about this. If you'd like help later, reply here or ask for {contact} and they will assist you. Take care.",
        "hinglish": "Asuvidha ke liye maaf kijiye. Main is baare mein aapko aur message nahi karungi. Agar baad mein madad chahiye to yahan reply karein ya {contact} se sampark maangein. Apna khayal rakhein.",
        "hi": "असुविधा के लिए क्षमा करें। मैं इस बारे में आपको और संदेश नहीं भेजूँगी। अगर बाद में मदद चाहिए तो यहाँ जवाब दें या {contact} से संपर्क माँगें। अपना ध्यान रखें।",
        "ta": "சிரமத்திற்கு மன்னிக்கவும். இதுபற்றி இனி உங்களுக்கு செய்தி அனுப்ப மாட்டேன். பிறகு உதவி தேவைப்பட்டால் இங்கே பதிலளியுங்கள் அல்லது {contact} ஐ தொடர்பு கொள்ளுங்கள். கவனமாக இருங்கள்.",
    },
    "opt_out_ack": {
        "en": "You've been unsubscribed. We won't send you any more messages. Take care.",
        "hinglish": "Aapko unsubscribe kar diya gaya hai. Hum aapko aur koi message nahi bhejenge. Apna khayal rakhein.",
        "hi": "आपको अनसब्सक्राइब कर दिया गया है। हम आपको और कोई संदेश नहीं भेजेंगे। अपना ध्यान रखें।",
        "ta": "நீங்கள் குழுவிலகப்பட்டீர்கள். இனி உங்களுக்கு எந்த செய்தியும் அனுப்ப மாட்டோம். கவனமாக இருங்கள்.",
    },
    "escalate_ack": {
        "en": "I'm passing this to our support team so a person can look into it. They'll get back to you here. Thank you for your patience.",
        "hinglish": "Main ise apni support team ko de rahi hoon taaki koi insaan ise dekh sake. Woh aapko yahin reply karenge. Dhairya ke liye dhanyavaad.",
        "hi": "मैं इसे अपनी सपोर्ट टीम को दे रही हूँ ताकि कोई व्यक्ति इसे देख सके। वे आपको यहीं जवाब देंगे। धैर्य के लिए धन्यवाद।",
        "ta": "இதை எங்கள் ஆதரவு குழுவுக்கு அனுப்புகிறேன், ஒரு நபர் இதை பார்ப்பார். அவர்கள் இங்கேயே பதிலளிப்பார்கள். பொறுமைக்கு நன்றி.",
    },
    "tms_trouble": {
        "en": "I couldn't complete that just now because of a technical problem, so I haven't made the change. I've passed it to our support team and they will confirm with you here.",
        "hinglish": "Technical problem ki wajah se main abhi ye complete nahi kar paayi, isliye koi change nahi hua hai. Maine ise support team ko de diya hai, woh aapko yahin confirm karenge.",
        "hi": "तकनीकी समस्या के कारण मैं अभी यह पूरा नहीं कर पाई, इसलिए कोई बदलाव नहीं हुआ है। मैंने इसे सपोर्ट टीम को दे दिया है, वे आपको यहीं पुष्टि करेंगे।",
        "ta": "தொழில்நுட்ப சிக்கலால் இப்போது இதை முடிக்க முடியவில்லை, அதனால் எந்த மாற்றமும் செய்யப்படவில்லை. இதை ஆதரவு குழுவுக்கு அனுப்பியுள்ளேன், அவர்கள் இங்கேயே உறுதிப்படுத்துவார்கள்.",
    },
    "already_done": {
        "en": "That's already taken care of. If you need anything else about this delivery, just tell me.",
        "hinglish": "Wo pehle hi ho chuka hai. Is delivery ke baare mein kuch aur chahiye to bataiye.",
        "hi": "वह पहले ही हो चुका है। इस डिलीवरी के बारे में कुछ और चाहिए तो बताइए।",
        "ta": "அது ஏற்கனவே முடிந்துவிட்டது. இந்த டெலிவரி பற்றி வேறு ஏதாவது தேவைப்பட்டால் சொல்லுங்கள்.",
    },
    "after_rto": {
        "en": "The return has already been arranged. I'll ask our support team to look at your request.",
        "hinglish": "Return pehle hi arrange ho chuka hai. Main aapki request support team ko dekhne ke liye de rahi hoon.",
        "hi": "रिटर्न पहले ही व्यवस्थित हो चुका है। मैं आपकी रिक्वेस्ट सपोर्ट टीम को देखने के लिए दे रही हूँ।",
        "ta": "திருப்பி அனுப்பும் ஏற்பாடு ஏற்கனவே செய்யப்பட்டுள்ளது. உங்கள் கோரிக்கையை ஆதரவு குழு பார்க்க அனுப்புகிறேன்.",
    },
    "reminder": {
        "en": "Hi {name}, just a gentle reminder about your {brand} order ({item}). {reask} If you've already sorted this out, please ignore this message.",
        "hinglish": "Hi {name}, aapke {brand} order ({item}) ke baare mein ek chhota sa reminder. {reask} Agar aap pehle hi ye kar chuke hain to is message ko ignore karein.",
        "hi": "नमस्ते {name}, आपके {brand} ऑर्डर ({item}) के बारे में एक छोटा सा रिमाइंडर। {reask} अगर आप पहले ही यह कर चुके हैं तो इस संदेश को अनदेखा करें।",
        "ta": "வணக்கம் {name}, உங்கள் {brand} ஆர்டர் ({item}) பற்றிய ஒரு சிறிய நினைவூட்டல். {reask} ஏற்கனவே இதை முடித்திருந்தால் இந்த செய்தியை புறக்கணிக்கலாம்.",
    },
    "ops_joined": {
        "en": "A member of our support team has joined this chat.",
        "hinglish": "Humari support team ka ek member is chat mein judd gaya hai.",
        "hi": "हमारी सपोर्ट टीम का एक सदस्य इस चैट में जुड़ गया है।",
        "ta": "எங்கள் ஆதரவு குழு உறுப்பினர் இந்த அரட்டையில் இணைந்துள்ளார்.",
    },
    "sandbox_no_action": {
        "en": "I can't help with that here, but I've noted it for our support team.",
        "hinglish": "Main yahan isme madad nahi kar sakti, par maine ise support team ke liye note kar liya hai.",
        "hi": "मैं यहाँ इसमें मदद नहीं कर सकती, लेकिन मैंने इसे सपोर्ट टीम के लिए नोट कर लिया है।",
        "ta": "இதில் இங்கே உதவ முடியாது, ஆனால் ஆதரவு குழுவுக்கு குறிப்பிட்டுள்ளேன்.",
    },
}

TONE_FORMAL = {"en": ("Hi ", "Hello "), "hinglish": ("Hi ", "Namaste ")}


T.update(
    {
        "no_guarantee": {
            "en": "I can't promise an exact time, but I can book the day and part of the day you prefer. {reask}",
            "hinglish": "Main exact time ka vaada nahi kar sakti, lekin aapka pasand ka din aur time slot book kar sakti hoon. {reask}",
            "hi": "मैं सटीक समय का वादा नहीं कर सकती, पर आपका पसंदीदा दिन और समय स्लॉट बुक कर सकती हूँ। {reask}",
            "ta": "சரியான நேரத்தை உறுதியளிக்க முடியாது, ஆனால் நீங்கள் விரும்பும் நாள் மற்றும் நேரப் பிரிவை பதிவு செய்ய முடியும். {reask}",
        },
        "pin_city_check": {
            "en": "Please check: this pincode doesn't usually belong to {city}.",
            "hinglish": "Kripya check karein: ye pincode aam taur par {city} ka nahi hota.",
            "hi": "कृपया जाँचें: यह पिनकोड आम तौर पर {city} का नहीं होता।",
            "ta": "தயவுசெய்து சரிபார்க்கவும்: இந்த பின்கோடு பொதுவாக {city} பகுதியைச் சேர்ந்ததல்ல.",
        },
        "pin_unverified": {
            "en": "I couldn't check whether we deliver to that pincode, so I haven't changed anything. Our team will verify it and get back to you.",
            "hinglish": "Main check nahi kar paayi ki us pincode par delivery hoti hai ya nahi, isliye kuch badla nahi hai. Hamari team verify karke aapse baat karegi.",
            "hi": "मैं जाँच नहीं पाई कि उस पिनकोड पर डिलीवरी होती है या नहीं, इसलिए कुछ नहीं बदला है। हमारी टीम पुष्टि करके आपसे संपर्क करेगी।",
            "ta": "அந்த பின்கோடுக்கு டெலிவரி உண்டா என்று சரிபார்க்க முடியவில்லை, அதனால் எதையும் மாற்றவில்லை. எங்கள் குழு சரிபார்த்து உங்களைத் தொடர்பு கொள்ளும்.",
        },
    }
)


def t(key: str, lang: str, tone: str = "friendly", **kw) -> str:
    lang = lang if lang in LANGS else "en"
    s = T[key][lang].format(**kw)
    if tone == "formal" and lang in TONE_FORMAL and s.startswith(TONE_FORMAL[lang][0]):
        s = TONE_FORMAL[lang][1] + s[len(TONE_FORMAL[lang][0]) :]
    return s


T.update(
    {
        "not_confirmed_yet": {
            "en": "I haven't changed anything yet. {reask}",
            "hinglish": "Maine abhi kuch change nahi kiya hai. {reask}",
            "hi": "मैंने अभी कुछ नहीं बदला है। {reask}",
            "ta": "நான் இன்னும் எதையும் மாற்றவில்லை. {reask}",
        },
        "clarify_refusal": {
            "en": "Just to be sure, I haven't changed anything. Do you still want this order? Tell me a day and time to deliver it, or reply 'cancel' to return it.",
            "hinglish": "Pakka karne ke liye, maine kuch change nahi kiya hai. Kya aapko ye order chahiye? Delivery ke liye din aur time bataiye, ya wapas bhejne ke liye 'cancel' likhiye.",
            "hi": "पक्का करने के लिए, मैंने कुछ नहीं बदला है। क्या आपको यह ऑर्डर चाहिए? डिलीवरी का दिन और समय बताइए, या वापस भेजने के लिए 'रद्द' लिखिए।",
            "ta": "உறுதிசெய்ய, நான் எதையும் மாற்றவில்லை. உங்களுக்கு இந்த ஆர்டர் வேண்டுமா? டெலிவரிக்கு நாள் மற்றும் நேரம் சொல்லுங்கள், அல்லது திருப்பி அனுப்ப 'ரத்து' என்று பதில் அளியுங்கள்.",
        },
        "cod_kept": {
            "en": "Okay, payment stays cash on delivery. Which day (from today up to 3 days ahead, not Sunday) and which time: morning, afternoon or evening?",
            "hinglish": "Theek hai, payment cash on delivery hi rahega. Kaun sa din (aaj se 3 din tak, Sunday nahi) aur time: subah, dopahar ya shaam?",
            "hi": "ठीक है, भुगतान कैश ऑन डिलीवरी ही रहेगा। कौन सा दिन (आज से 3 दिन तक, रविवार छोड़कर) और समय: सुबह, दोपहर या शाम?",
            "ta": "சரி, பணம் டெலிவரியின் போதே செலுத்தலாம். எந்த நாள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர) மற்றும் நேரம்: காலை, மதியம் அல்லது மாலை?",
        },
    }
)

T["ask_landmark_specific"] = {
    "en": "Which one is it? Please add a name or something that sets the landmark apart, so the courier can find it.",
    "hinglish": "Kaunsa wala? Landmark ka naam ya koi pehchaan batayein, taaki courier dhoondh sake.",
    "hi": "कौन सा वाला? कृपया लैंडमार्क का नाम या कोई पहचान बताइए, ताकि कूरियर उसे ढूँढ सके।",
    "ta": "எது என்று சொல்லுங்கள்: கூரியர் கண்டுபிடிக்க அடையாளத்தின் பெயர் அல்லது குறிப்பு சேருங்கள்.",
}

T["voice_reminder"] = {
    "en": "Hello {name}. This is the delivery assistant for your {brand} order, which could not be delivered. "
    "Please reply to our message to choose a new time. Press 9 to stop all calls and messages.",
    "hi": "नमस्ते {name}। आपके {brand} ऑर्डर की डिलीवरी नहीं हो पाई। नया समय चुनने के लिए कृपया हमारे मैसेज का जवाब दें। सभी कॉल और मैसेज बंद करने के लिए 9 दबाएँ।",
    "ta": "வணக்கம் {name}. உங்கள் {brand} ஆர்டரை டெலிவரி செய்ய முடியவில்லை. புதிய நேரத்தைத் தேர்வு செய்ய எங்கள் செய்திக்குப் பதிலளிக்கவும். அழைப்புகளையும் செய்திகளையும் நிறுத்த 9 அழுத்தவும்.",
}
