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
from .outreach import reachable_number

log = logging.getLogger("voice")
IST = ZoneInfo("Asia/Kolkata")
CALL_HOURS = range(9, 21)  # IST
SPEECH = {"en": "en-IN", "hi": "hi-IN", "hinglish": "hi-IN", "ta": "ta-IN"}


class VoiceCaller:
    def __init__(self, store: Store, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.store, self.s = store, settings
        self.http = httpx.Client(transport=transport, timeout=10)

    def eligible(self, conv: dict) -> bool:
        return bool(not conv.get("voice_called_at") and not conv.get("opted_out") and not conv.get("human_owner") and reachable_number(self.s, conv))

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
        data = {"To": f"+{reachable_number(self.s, conv)}", "From": self.s.twilio_from, "Twiml": self.twiml(conv)}
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.s.twilio_sid}/Calls.json"
        try:
            r = self.http.post(url, data=data, auth=(self.s.twilio_sid, self.s.twilio_token))
            result = "placed" if r.status_code < 300 else "unknown" if r.status_code >= 500 else "failed"
        except (httpx.ConnectError, httpx.ConnectTimeout):
            result = "failed"
        except httpx.HTTPError:
            result = "unknown"
        self.store.event(conv["id"], conv["awb"], "voice_call", result=result)
        return result


def valid_signature(token: str, url: str, params: dict, header: str | None) -> bool:
    """X-Twilio-Signature: base64 HMAC-SHA1 of the full URL followed by the sorted POST parameters."""
    if not token or not header:
        return False
    signed = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    expected = base64.b64encode(hmac.new(token.encode(), signed.encode(), hashlib.sha1).digest())
    return hmac.compare_digest(expected, header.encode())
