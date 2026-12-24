"""Shared pauses: how long every flight of a source waits after it turned one away.

Skiplagged says how long to wait when its limit is reached. Google says nothing, so
refusals of several flights across worker runs are counted here instead.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import suppress

from fareflare.contracts import RETRY_SECONDS
from fareflare.sources import GOOGLE, SOURCES, Source
from fareflare.store import Conflict, Document, Store

KEY = GOOGLE.pause_key
CHALLENGE_PAUSE_SECONDS = 5 * 60
REFUSALS_FOR_OUTAGE = 5
WINDOW_SECONDS = 60 * 60
# The largest supported installation capacity. An outage round stores at most
# one entry per flight, even when many accounts are watching the same flight.
MAX_ROUND_FLIGHTS = 1000


def collection_limit(store: Store, source: Source = GOOGLE) -> Document:
    return store.get(source.pause_key) or Document(source.pause_key, "provider_limits", {})


def pauses(store: Store) -> dict[str, int]:
    """When each source, by name, can next be asked."""
    return {source.name: collection_limit(store, source).due for source in SOURCES}


def pause(store: Store, source: Source, until: int) -> None:
    """Hold every flight of a source. A conflict means another run has just done so."""
    limit = collection_limit(store, source)
    until = max(limit.due, until)
    with suppress(Conflict):
        store.commit([limit.update(limit.data, due=until, expires_at=until)])


def outage(limit: Document, now: int) -> bool:
    # TTL cleanup is asynchronous. A quiet installation should start fresh.
    return bool(limit.data.get("outage") and (limit.expires_at or 0) > now)


def reserve_probe(limit: Document, now: int, remaining: list[str] | None = None) -> Document:
    """Write with the flight lease. Even an interrupted probe uses its slot."""
    data = {"outage": True, "remaining": remaining} if remaining else {"outage": True}
    return limit.update(data, due=now + RETRY_SECONDS, expires_at=now + WINDOW_SECONDS)


def outage_turns(
    store: Store,
    limit: Document,
    partition: str,
    due_by: int,
    mine: Callable[[Document], bool],
    watching: Callable[[Document], bool],
    should_continue: Callable[[], bool] | None,
) -> Iterator[tuple[str, list[str]]]:
    """One oldest due flight per account. Persist only the order of flight keys.

    ``mine`` tells the flights Google checks from the others.

    A saved turn is a hint. The caller checks the target and its watchers again
    before claiming it. If all saved turns went away, start a new round now.
    """
    pending = limit.data.get("remaining", [])
    for index, key in enumerate(pending):
        yield key, pending[index + 1 :]

    # The worker's batch size limits attempts. Looking just that far ahead
    # would let one account fill the entire discovery page with its flights.
    choices: dict[str, tuple[int, str]] = {}
    last_due: dict[str, int] = {}
    idle: list[str] = []
    cursor, left = None, MAX_ROUND_FLIGHTS
    while left:
        if should_continue is not None and not should_continue():
            return
        page = store.page(partition, due_by, limit=left, cursor=cursor)
        for target in page.items:
            if not mine(target):
                continue
            active = False
            for identifier in target.data.get("subscribers", []):
                if should_continue is not None and not should_continue():
                    return
                monitor = store.get("monitor:" + identifier)
                if not monitor or not watching(monitor):
                    continue
                active = True
                # Older versions put new flights at time zero. Their real
                # arrival is available on the monitor without a migration.
                due = target.due or monitor.data["created_at"]
                tenant = monitor.data["tenant"]
                turn = (due, target.key)
                if tenant not in choices or turn < choices[tenant]:
                    choices[tenant] = turn
                # Each attempt sets a fresh due time. The most recent one
                # keeps an account with a backlog from jumping straight from
                # the end of one round to the beginning of the next.
                last_due[tenant] = max(last_due.get(tenant, 0), due)
            if not active:
                idle.append(target.key)
        left -= len(page.items)
        cursor = page.cursor
        if cursor is None:
            break

    # Multiple accounts can choose the same flight. One check serves them all.
    accounts = sorted(choices, key=lambda tenant: (last_due[tenant], choices[tenant]))
    order = list(dict.fromkeys(choices[tenant][1] for tenant in accounts))
    for key in idle:
        yield key, order
    for index, key in enumerate(order):
        yield key, order[index + 1 :]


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
