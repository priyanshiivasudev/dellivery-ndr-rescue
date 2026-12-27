"""One automated call to a customer who answered neither the opening message nor the reminder (Twilio).
NOT verified against Twilio: tested only with a mock transport.

The call only asks the customer to reply on chat. No key press books, changes or returns anything; pressing 9 is STOP.
A call whose outcome is unknown is never redialled.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from xml.sax.saxutils import escape, quoteattr
from zoneinfo import ZoneInfo

import httpx

from . import i18n as I
from .config import Settings
from .db import Store, now
from .outreach import last10, reachable_number

log = logging.getLogger("voice")
IST = ZoneInfo("Asia/Kolkata")
CALL_HOURS = range(9, 21)  # IST
# Trial accounts may not send their own TwiML: only Twilio's template URLs are accepted.
TRIAL_TEMPLATE = "https://webhooks.twilio.com/v1/Voice/Template/voice_text_to_speech"
SPEECH = {"en": "en-IN", "hi": "hi-IN", "hinglish": "hi-IN", "ta": "ta-IN"}


class VoiceCaller:
    def __init__(self, store: Store, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.store, self.s = store, settings
        self.http = httpx.Client(transport=transport, timeout=10)

    def number(self, conv: dict) -> str | None:
        """VOICE_TEST_NUMBER, when set, receives every call instead of the customer: sandbox numbers are made up."""
        if self.s.voice_test_number:
            return f"91{last10(self.s.voice_test_number)}" if conv.get("source") != "eval" else None
        return reachable_number(self.s, conv)

    def eligible(self, conv: dict) -> bool:
        return bool(not conv.get("voice_called_at") and not conv.get("opted_out") and not conv.get("human_owner") and self.number(conv))

    def script(self, conv: dict) -> tuple[str, str]:
        code = SPEECH.get(conv.get("language") or "en", "en-IN")
        lang = code.split("-")[0]  # Hinglish is spoken from the Hindi script: a Hindi voice misreads Roman text
        return code, I.t("voice_reminder", lang, name=conv.get("customer_first_name") or "", brand=conv.get("brand") or "")

    def twiml(self, conv: dict) -> str:
        code, text = self.script(conv)
        action = f"{self.s.public_base_url}/api/webhooks/voice/{conv['id']}"
        say = f"<Say language={quoteattr(code)} voice={quoteattr(f'Google.{code}-Standard-A')}>{escape(text)}</Say>"
        return f'<Response><Gather numDigits="1" action={quoteattr(action)} method="POST">{say}</Gather></Response>'

    def call(self, conv: dict) -> str:
        """placed | failed | unknown | skipped. The claim is made first, so a conversation is dialled at most once."""
        if self.store.x("UPDATE conversations SET voice_called_at=? WHERE id=? AND voice_called_at IS NULL AND opted_out=0 AND human_owner IS NULL", (now(), conv["id"])) != 1:
            return "skipped"
        data = {"To": f"+{self.number(conv)}", "From": self.s.twilio_from}
        data.update({"Url": TRIAL_TEMPLATE} if self.s.twilio_trial else {"Twiml": self.twiml(conv)})
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.s.twilio_sid}/Calls.json"
        detail = {"test_number": True} if self.s.voice_test_number else {}
        try:
            auth = (self.s.twilio_sid, self.s.twilio_token)
            r = self.http.post(url, data=data, auth=auth)
            if r.status_code == 400 and self.s.twilio_trial:  # nothing was placed; trials may also refuse a chosen From
                r = self.http.post(url, data={"To": data["To"], "Url": TRIAL_TEMPLATE}, auth=auth)
            result = "placed" if r.status_code < 300 else "unknown" if r.status_code >= 500 else "failed"
            if r.status_code >= 300:
                detail.update(http_status=r.status_code, provider_code=_error_code(r))
        except (httpx.ConnectError, httpx.ConnectTimeout):
            result = "failed"
        except httpx.HTTPError:
            result = "unknown"
        self.store.event(conv["id"], conv["awb"], "voice_call", result=result, **detail)
        return result


def _error_code(r: httpx.Response) -> int | None:
    """Twilio's numeric error code only: its message text can quote the phone number."""
    try:
        return int(r.json()["code"])
    except (ValueError, KeyError, TypeError):
        return None


def valid_signature(token: str, url: str, params: dict, header: str | None) -> bool:
    """X-Twilio-Signature: base64 HMAC-SHA1 of the full URL followed by the sorted POST parameters."""
    if not token or not header:
        return False
    signed = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    expected = base64.b64encode(hmac.new(token.encode(), signed.encode(), hashlib.sha1).digest())
    return hmac.compare_digest(expected, header.encode())
