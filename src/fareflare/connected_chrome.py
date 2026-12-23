"""Price checks made in a connected Chrome, for when Google refuses the worker.

The Fareflare extension asks for a flight, opens its page in an admin's own Chrome and
sends back what the page shows. The rules that judge the worker's pages judge these, so
nothing in Chrome decides what a price is. It is given only flights that have no price or
an old one: while the worker gets prices, a connected Chrome has next to nothing to open.
"""

from __future__ import annotations

import json
import logging
import uuid
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from fareflare.contracts import (
    CONNECTED_CHROME,
    RETRY_SECONDS,
    CollectionFailure,
    Reading,
    price_lasts,
)
from fareflare.google_pages import Refused, booking_price, error_page, home_page, timeout_detail
from fareflare.health import record_check
from fareflare.preferences import short_price
from fareflare.public_quotes import PageEvidence
from fareflare.service import COLLECTING, LEASE_SECONDS, MonitoringService, collection_failure
from fareflare.store import Conflict, Document
from fareflare.switches import switches
from fareflare.telegram_messages import failure_meaning, flight_numbers, trip_route

log = logging.getLogger(__name__)
# The longest a Chrome with nothing to check waits before it asks again, so that a flight
# someone has just added gets its first price within minutes.
ASK_AGAIN_SECONDS = 5 * 60
# The most a page may take. One flight with six booking options took 4 KB in December 2026;
# each option adds about 200 bytes.
PAGE_BYTES = 64 * 1024
# The extension that belongs to this release. One loaded from a folder is not updated for
# its owner, so it compares this with its own version.
VERSION = json.loads((Path(__file__).with_name("chrome_extension") / "manifest.json").read_text())[
    "version"
]


def _due(target: dict, asked_at: int) -> int:
    """When a connected Chrome should check a flight: once its price is old, a retry's wait
    after the last time it was tried, or at once when it was not looked at since ``asked_at``."""
    latest = target.get("latest")
    tried = target.get("chrome_tried_at", 0)
    looked_at = max(latest["observed_at"] if latest else 0, tried)
    if looked_at < asked_at:
        return looked_at  # The longest ago comes first, however often a person asks.
    lasts = price_lasts(CONNECTED_CHROME, target["interval_seconds"])
    return max(latest["observed_at"] + lasts if latest else 0, tried + RETRY_SECONDS)


def _flight(spec: dict) -> dict:
    """What a person needs to recognize a flight in the extension."""
    segments = spec["segments"]
    return {
        "route": trip_route(segments),
        "date": segments[0]["date"],
        "numbers": flight_numbers(segments),
    }


class ConnectedChrome:
    """``chrome`` is always the record of the Chrome that is asking, whose key works. It also
    holds how that Chrome is doing, for the admin panel and for its own next request."""

    def __init__(self, service: MonitoringService):
        self.service, self.store = service, service.store

    def _now(self) -> int:
        return int(self.service.clock())

    def _note(self, chrome: Document, **changes) -> None:
        # A conflict means that it sent two requests at once. The other one's note will do.
        with suppress(Conflict):
            self.store.commit([chrome.update({**chrome.data, **changes})])

    def claim(self, chrome: Document, *, at_once: bool = False) -> dict:
        """The next flight for this Chrome to open, or how long to wait before asking again.

        ``at_once`` is a person asking: every flight is due once more, and a rest is over.
        """
        now = self._now()
        asked = {"asked_at": now, "resting_until": 0} if at_once else {}
        self._note(chrome, seen_at=now, **asked)
        state = {**chrome.data, **asked}
        if switches(self.store)["collection_paused"]:
            return self._answer(now, None, paused=True)
        if state.get("resting_until", 0) > now:
            return self._answer(now, state["resting_until"])
        asked_at = state.get("asked_at", 0)
        turns = sorted(
            (_due(document.data, asked_at), document.key)
            for document in self.store.query(COLLECTING)
            if document.data["spec"].get("kind") != "search"
        )
        for due, name in turns:
            if due > now:
                return self._answer(now, due)
            if check := self._lease(name, asked_at, now):
                return self._answer(now, now, check=check)
        return self._answer(now, None)

    @staticmethod
    def _answer(
        now: int, next_check_at: int | None, *, check: dict | None = None, paused: bool = False
    ) -> dict:
        until = ASK_AGAIN_SECONDS if next_check_at is None else next_check_at - now
        return {
            "check": check,
            "wait_seconds": min(until, ASK_AGAIN_SECONDS),
            "next_check_at": next_check_at,
            "paused": paused,
            "version": VERSION,
        }

    def _lease(self, name: str, asked_at: int, now: int) -> dict | None:
        """Take a flight, unless the worker has it or nobody is watching it any more."""
        target = self.store.get(name)
        if (
            target is None
            or target.partition != COLLECTING
            or target.data.get("lease_until", 0) > now
            or _due(target.data, asked_at) > now
        ):
            return None
        spec = target.data["spec"]
        if self.service.departure_day_elapsed(spec) or not self.service.active_subscribers(
            spec["id"]
        ):
            return None
        token = uuid.uuid4().hex
        # Counting from here, a Chrome that never reports back does not get the same
        # flight again before the usual wait. The worker's own schedule is unchanged.
        leased = {
            **target.data,
            "lease_token": token,
            "lease_until": now + LEASE_SECONDS,
            "chrome_tried_at": now,
        }
        try:
            self.store.commit([target.update(leased)])
        except Conflict:
            return None
        return {"id": f"{spec['id']}.{token}", "url": spec["url"], "flight": _flight(spec)}

    def _leased(self, check: str) -> tuple[Document, str]:
        identifier, _, token = check.partition(".")
        target = self.store.get("target:" + identifier)
        if (
            not token
            or target is None
            or target.data.get("lease_token") != token
            or target.data.get("lease_until", 0) <= self._now()
        ):
            raise Conflict("This check is over; ask for the next one")
        return target, token

    def report(
        self, chrome: Document, check: str, page: PageEvidence | None, *, last: bool
    ) -> dict:
        """What a flight's page shows now, and what that makes of the check.

        A page without its price is read again until ``last``: then Chrome has stopped
        waiting. No page at all means it never opened.
        """
        target, token = self._leased(check)
        spec, now = target.data["spec"], self._now()
        try:
            price = booking_price(spec, page, now) if page else "page"
            if isinstance(price, str):
                if not last:
                    return {"state": "reading"}
                raise self._unfinished(page, price)
            self._record(replace(price, source=CONNECTED_CHROME), token)
        except Conflict:
            raise
        except Exception as exc:  # noqa: BLE001 - any fault in reading a page becomes a finite code
            return self._failed(chrome, target, collection_failure(exc))
        self._note(chrome, seen_at=now, priced_at=now, last_error=None)
        record_check(self.store, now, priced=True)
        return {
            "state": "priced",
            "flight": _flight(spec),
            "price": short_price(price.amount_minor, price.currency, "en-US"),
        }

    def _record(self, reading: Reading, token: str) -> None:
        # Someone adding or pausing this flight meanwhile changes the same record.
        for attempt in range(3):
            try:
                self.service.record(reading, token, lease_token=token)
                return
            except Conflict:
                if attempt == 2:
                    raise

    @staticmethod
    def _unfinished(page: PageEvidence | None, waiting: str) -> CollectionFailure:
        """Why a page that Chrome gave up on never had its price."""
        if page and home_page(page.body):
            return Refused("flights_home", "home_page")
        if page and error_page(page.body):
            return CollectionFailure("provider_error")
        shown = page.body if page and waiting == "flight_numbers" else None
        log.warning("Connected Chrome timeout %s", timeout_detail(shown, waiting))
        return CollectionFailure("timeout")

    def _failed(self, chrome: Document, target: Document, failure: CollectionFailure) -> dict:
        """Give the flight back. A refusal rests this Chrome; none of it counts as the
        worker's failure, whose retries and notices go on as they were."""
        now = self._now()
        log.warning("Connected Chrome check failed code=%s", failure.code)
        with suppress(Conflict):
            self.store.commit(
                [target.update({**target.data, "lease_token": None, "lease_until": 0})]
            )
        refused = failure.code in CollectionFailure.REFUSED
        self._note(
            chrome,
            seen_at=now,
            last_error=failure.code,
            resting_until=now + RETRY_SECONDS if refused else 0,
        )
        record_check(self.store, now, priced=False)
        return {
            "state": "failed",
            "flight": _flight(target.data["spec"]),
            "reason": failure_meaning(failure.code),
            "refused": refused,
        }
