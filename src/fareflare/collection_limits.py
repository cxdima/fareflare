"""A shared pause when Google refuses multiple flights across worker runs."""

from __future__ import annotations

from contextlib import suppress

from fareflare.contracts import RETRY_SECONDS
from fareflare.store import Conflict, Document, Store

# Keep the previous key so an outstanding five-minute pause survives an upgrade.
KEY = "collection:google-challenge"
CHALLENGE_PAUSE_SECONDS = 5 * 60
REFUSALS_FOR_OUTAGE = 5
WINDOW_SECONDS = 60 * 60


def collection_limit(store: Store) -> Document:
    return store.get(KEY) or Document(KEY, "provider_limits", {})


def outage(limit: Document, now: int) -> bool:
    # TTL cleanup is asynchronous. A quiet installation should start fresh.
    return bool(limit.data.get("outage") and (limit.expires_at or 0) > now)


def reserve_probe(limit: Document, now: int) -> Document:
    """Write with the flight lease. Even an interrupted probe uses its slot."""
    return limit.update({"outage": True}, due=now + RETRY_SECONDS, expires_at=now + WINDOW_SECONDS)


def note_refusal(store: Store, target_id: str, code: str, now: int) -> None:
    """Count only explicit refusals, across distinct flights, since a verified price."""
    for _ in range(3):
        limit = collection_limit(store)
        if outage(limit, now):
            return
        # Only the last few timestamps and opaque flight IDs, never links or watchers.
        recent = [pair for pair in limit.data.get("recent", []) if pair[0] > now - WINDOW_SECONDS]
        recent = [*recent, [now, target_id]][-REFUSALS_FOR_OUTAGE:]
        if len(recent) == REFUSALS_FOR_OUTAGE and len({pair[1] for pair in recent}) > 1:
            updated = reserve_probe(limit, now)
        else:
            due = (
                max(limit.due, now + CHALLENGE_PAUSE_SECONDS) if code == "challenge" else limit.due
            )
            updated = limit.update({"recent": recent}, due=due, expires_at=now + WINDOW_SECONDS)
        try:
            store.commit([updated])
            return
        except Conflict:
            continue


def price_recorded(store: Store, limit: Document, probe: Document | None) -> None:
    """Clear only the pause this check saw. A concurrent refusal takes priority."""
    if probe is not None:
        limit = collection_limit(store)
        if limit.due != probe.due or limit.data != probe.data:
            return
    if limit.data:
        with suppress(Conflict):
            store.commit([limit.update({}, due=0, expires_at=None)])
