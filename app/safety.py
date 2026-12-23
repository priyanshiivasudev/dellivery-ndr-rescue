"""Startup safety guard: a lost or new database must not quietly resume automated contact.

STOP records, idempotency keys and event history live in the database. If it is recreated (Render Free wipes the disk
on every restart) the app no longer knows what it has already done, so automation that *starts* contact by itself
(webhook, polling, bulk ingest, reminders for those conversations) stays held until an operator arms it. The arming
record is stored in that same database: losing the safety state loses the permission with it.

Requests a person makes explicitly (evaluation hooks, starting one chat in the console, a customer's own reply) are
not held. The TMS keeps each shipment's opt-out, and it is checked before contact and before every write.

AUTOMATION = guarded (default in production) | on (no arming needed; default in development) | off (cannot be armed)
"""

from __future__ import annotations

from .config import Settings
from .db import Store

HELD = "held_recovery_mode"


def automation_state(store: Store, s: Settings) -> dict:
    armed = store.meta_get("automation_armed")
    allowed = s.automation == "on" or (s.automation == "guarded" and bool(armed))
    return {
        "mode": s.automation,
        "allowed": allowed,
        "armed": armed,
        "database_created_at": store.meta_get("created_at"),
        "held_events": store.one("SELECT COUNT(*) AS n FROM ingest_events WHERE last_error=?", (HELD,))["n"],
    }


def automation_allowed(store: Store, s: Settings) -> bool:
    return s.automation == "on" or (s.automation == "guarded" and bool(store.meta_get("automation_armed")))


def arm(store: Store, user: str) -> int:
    """Returns how many held events were released for processing."""
    store.meta_set("automation_armed", f"{store.now()} by {user}"[:120])
    return store.x("UPDATE ingest_events SET status='received', last_error=NULL, next_attempt_at=NULL, updated_at=? WHERE last_error=? AND status='failed'", (store.now(), HELD))


def disarm(store: Store) -> None:
    store.x("DELETE FROM meta WHERE k='automation_armed'")
