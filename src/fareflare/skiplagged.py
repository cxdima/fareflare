"""Prices from Skiplagged's flight search, as Skiplagged offers it to programs.

Skiplagged publishes its search as an MCP server (https://skiplagged.github.io/mcp/):
free, without an account or a key, and with a limit on the searches a minute and an
hour. One search lists the nonstop flights between two airports on one day, each with
its total for the travelers asked about. It answers a new search in about seven seconds,
and one it still has the answer to at once, with the prices it read then
(``sources.SKIPLAGGED`` says how long). Each price is recorded with the time it was read.

A price is the flight's cheapest economy ticket. That is a Basic fare when one is on
sale, and the answer does not say so: a link that leaves Basic fares out gets a note.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from urllib.parse import unquote

import httpx

from fareflare.contracts import CURRENCIES, MAY_BE_BASIC, CollectionFailure, Reading, SliceTimes
from fareflare.links import excludes_basic, parse_token
from fareflare.sources import SKIPLAGGED, Search, search_of, searchable

log = logging.getLogger(__name__)
URL = "https://mcp.skiplagged.com/mcp"
_PROTOCOL = "2025-06-18"
_CLIENT = {"name": "flight-price-monitor", "version": "1"}
# Everything one search may take, and with the first of a run its greeting.
SEARCH_SECONDS = 15
# A hundred flights, the most one answer holds, take about 150 kB. Few routes have as many
# in a day; of one that has more, the cheapest are listed.
_LONGEST_ANSWER = 2_000_000
_MOST_FLIGHTS = 100
# How long to wait when the limit is reached: what Skiplagged asks for, within reason.
_PAUSE_SECONDS, _LONGEST_PAUSE_SECONDS = 5 * 60, 60 * 60
# More than anyone's trip costs, in whole units of any currency.
_HIGHEST_PRICE = 1_000_000
_SESSION = re.compile(r"[\x21-\x7e]{1,2000}")
# An entry's name is that of the trip, and the airline with the flight's number.
_TRIP = "{origin}-{destination}-{date}-trip="
_FLIGHT = r"[A-Z0-9]{2}\d{1,4}"
# In the link to a flight's page: when a price was read, and that price in cents. Nothing
# documents it, so a price is as good without it.
_READ_AT = re.compile(r"\[(\d{10}),(\d{1,9})\]")
_OLDEST_PRICE_SECONDS = 30 * 24 * 60 * 60


def _failed(code: str, reason: str) -> CollectionFailure:
    """A failure and its log line. Both use fixed names: an answer's text is never logged."""
    log.warning("Skiplagged search failed code=%s reason=%s", code, reason)
    return CollectionFailure(code)


class SkiplaggedFares:
    """Prices the flights ``sources.searchable`` describes."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.transport, self.clock = transport, clock

    def collect(self, target: dict) -> Reading:
        with self.batch() as searches:
            return searches.collect(target)

    @contextmanager
    def batch(self) -> Iterator[_Searches]:
        """One run's checks. No search is made twice: flights with the same one share its
        answer, or its failure."""
        # Not an asyncio.Runner: closing one waits for a name lookup that hangs, long after
        # the search that needed it was given up.
        loop = asyncio.new_event_loop()
        client = httpx.AsyncClient(
            timeout=SEARCH_SECONDS,
            follow_redirects=False,
            trust_env=False,
            transport=self.transport,
        )
        try:
            yield _Searches(client, loop, self.clock)
        finally:
            loop.run_until_complete(client.aclose())
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()


class _Searches:
    def __init__(
        self,
        client: httpx.AsyncClient,
        loop: asyncio.AbstractEventLoop,
        clock: Callable[[], float],
    ):
        self._client, self._loop, self._clock = client, loop, clock
        self._headers: dict[str, str] = {}
        self._greeted = False
        self._answers: dict[Search, list[dict] | CollectionFailure] = {}

    def collect(self, target: dict) -> Reading:
        if not searchable(target):
            raise CollectionFailure(CollectionFailure.UNREADABLE)
        search = search_of(target)
        if search not in self._answers:
            try:
                self._answers[search] = self._loop.run_until_complete(self._search(search))
            except CollectionFailure as failure:
                self._answers[search] = failure
        answer = self._answers[search]
        if isinstance(answer, CollectionFailure):
            raise answer
        return _reading(target, answer, int(self._clock()))

    async def _search(self, search: Search) -> list[dict]:
        arguments = {
            "origin": search.origin,
            "destination": search.destination,
            "departureDate": search.date,
            "maxStops": "none",
            "fareClass": "economy",
            "adults": search.adults,
            "currency": search.currency,
            # Tickets sold for the whole trip, not ones where a traveler leaves early or
            # changes between airlines that do not know of each other.
            "includeStandard": True,
            "includeHiddenCity": False,
            "includeVirtualInterlining": False,
            "sort": "price",
            "limit": _MOST_FLIGHTS,
        }
        try:
            # The client's own limit is for each step, and an answer can take any number
            # of them: headers or a body that arrive a byte at a time.
            async with asyncio.timeout(SEARCH_SECONDS):
                if not self._greeted:
                    await self._greet()
                call = {"name": "sk_flights_search", "arguments": arguments}
                result = await self._ask("tools/call", call)
        except TimeoutError:
            raise _failed("timeout", "no_answer") from None
        if result.get("isError"):
            # An airport it does not know, say. Asking again would not help this flight.
            raise _failed(CollectionFailure.NOT_LISTED, "search_refused")
        content = result.get("structuredContent")
        flights = content.get("flights") if isinstance(content, dict) else None
        if not isinstance(flights, list) or not all(isinstance(item, dict) for item in flights):
            raise _failed("source_unreadable", "no_flight_list")
        return flights

    async def _greet(self) -> None:
        """What the protocol asks of a client before its first request."""
        self._headers = {"Accept": "application/json, text/event-stream"}
        hello = {"protocolVersion": _PROTOCOL, "capabilities": {}, "clientInfo": _CLIENT}
        version = (await self._ask("initialize", hello)).get("protocolVersion")
        if isinstance(version, str) and re.fullmatch(r"[0-9a-zA-Z.-]{1,20}", version):
            self._headers["MCP-Protocol-Version"] = version
        await self._post({"method": "notifications/initialized"})
        self._greeted = True

    async def _ask(self, method: str, params: dict) -> dict:
        body = await self._post({"id": 1, "method": method, "params": params})
        for text in _payloads(body):
            try:
                message = json.loads(text, parse_float=Decimal)
            # A number with an exponent of twenty digits is an ArithmeticError.
            except (ValueError, ArithmeticError, RecursionError):
                continue
            if isinstance(message, dict) and message.get("id") == 1:
                if isinstance(message.get("result"), dict):
                    return message["result"]
                raise _failed("source_unavailable", "error_reply")
        raise _failed("source_unreadable", "no_reply")

    async def _post(self, message: dict) -> str:
        body = bytearray()
        try:
            async with self._client.stream(
                "POST", URL, json={"jsonrpc": "2.0", **message}, headers=self._headers
            ) as response:
                # The limit can also come as an ordinary answer that says how long to wait.
                if response.status_code == 429 or "Retry-After" in response.headers:
                    raise _limited(response.headers.get("Retry-After", ""))
                if response.status_code not in (200, 202):
                    raise _failed("source_unavailable", f"status_{response.status_code}")
                session = response.headers.get("Mcp-Session-Id", "")
                if _SESSION.fullmatch(session):
                    self._headers["Mcp-Session-Id"] = session
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > _LONGEST_ANSWER:
                        raise _failed("source_unreadable", "too_long")
            return body.decode()
        except httpx.TimeoutException:
            raise _failed("timeout", "no_answer") from None
        except httpx.HTTPError:
            raise _failed("source_unavailable", "network") from None
        except UnicodeDecodeError:
            raise _failed("source_unreadable", "not_text") from None


def _limited(retry_after: str) -> CollectionFailure:
    """Skiplagged's limit is one for every flight, so every flight waits."""
    asked = _PAUSE_SECONDS
    if re.fullmatch(r"0*[1-9][0-9]*", retry_after):
        digits = retry_after.lstrip("0")
        # Python does not read a number of thousands of digits, and it is long enough.
        asked = int(digits) if len(digits) < 10 else _LONGEST_PAUSE_SECONDS
    failure = _failed("source_limit", "asked_to_wait")
    failure.wait_seconds = min(asked, _LONGEST_PAUSE_SECONDS)
    return failure


def _payloads(body: str) -> Iterator[str]:
    """The JSON texts of an answer, which is one itself or a stream of events with them."""
    if body.lstrip().startswith("{"):
        yield body
        return
    for event in body.replace("\r\n", "\n").split("\n\n"):
        # Not splitlines(): JSON may hold other line separators inside a string.
        data = [line[5:] for line in event.split("\n") if line.startswith("data:")]
        if data:
            yield "\n".join(data)


def _reading(target: dict, flights: list[dict], observed_at: int) -> Reading:
    """The price of the one flight in the answer that is the target's own.

    One entry that cannot be used says something about its flight only: it has no price
    there. When none of several can, it is the answer that has changed.
    """
    leg = target["segments"][0]["legs"][0]
    amounts = [_amount(flight, leg, target["currency"]) for flight in flights]
    if len(amounts) > 1 and not any(amounts):
        raise _failed("source_unreadable", "no_usable_entry")
    name = _TRIP.format(**leg) + leg["airline"] + leg["number"]
    found = [index for index, flight in enumerate(flights) if flight.get("id") == name]
    if not found:
        raise _failed(CollectionFailure.NOT_LISTED, "flight_missing")
    flight, amount = flights[found[0]], amounts[found[0]]
    if len(found) > 1 or amount is None:
        raise _failed(CollectionFailure.NOT_LISTED, "unusable_entry")
    leaves_basic_out = excludes_basic(parse_token(target["provider_query"]["tfs"]))
    times = _times(flight)
    return Reading(
        target["id"],
        amount,
        target["currency"],
        observed_at,
        SKIPLAGGED.name,
        fare_note=MAY_BE_BASIC if leaves_basic_out else None,
        price_basis="total",
        schedule=(times,) if times else None,
        priced_at=_priced_at(flight, amount, observed_at),
    )


def _amount(flight: dict, leg: dict, currency: str) -> int | None:
    """An entry's price in minor units, or None when it is not one for a whole ticket on a
    nonstop flight of this trip."""
    try:
        amount = flight["price"]["amount"]
        if not (
            re.fullmatch(re.escape(_TRIP.format(**leg)) + _FLIGHT, flight["id"])
            and flight["departure"]["airport"] == leg["origin"]
            and flight["arrival"]["airport"] == leg["destination"]
            and flight["departure"]["dateTime"][:10] == leg["date"]
            and flight["layovers"] == 0
            and "standard" in flight["attributes"]
            and flight["price"]["currency"] == currency
            and (type(amount) is int or isinstance(amount, Decimal))
            # Before any arithmetic: a number can be written with an exponent of a million.
            and 0 < amount <= _HIGHEST_PRICE
        ):
            return None
    except (KeyError, TypeError):
        return None
    minor = amount * 10 ** CURRENCIES[currency].exponent
    return int(minor) if minor == int(minor) > 0 else None


def _priced_at(flight: dict, amount: int, now: int) -> int | None:
    """When Skiplagged read this price, or None when its answer does not tell.

    The link can hold what several sellers ask, each with its own time. Only a time that
    comes with the flight's own price says when that price was read.
    """
    link = flight.get("deepLink")
    pairs = _READ_AT.findall(unquote(link)) if isinstance(link, str) else []
    latest = max((int(at) for at, cents in pairs if int(cents) == amount), default=0)
    return latest if now - _OLDEST_PRICE_SECONDS < latest <= now else None


def _times(flight: dict) -> SliceTimes | None:
    """Clock times go with a price and never decide it: any that are missing or do not
    make sense for one flight are left out."""
    try:
        departs, arrives = (
            datetime.fromisoformat(flight[end]["dateTime"]) for end in ("departure", "arrival")
        )
        minutes = int((arrives - departs).total_seconds() // 60)
    except (KeyError, TypeError, ValueError):
        return None
    days = (arrives.date() - departs.date()).days
    if not 0 < minutes <= 24 * 60 or not 0 <= days <= 3:
        return None
    return SliceTimes(f"{departs:%H:%M}", f"{arrives:%H:%M}", days, minutes)
