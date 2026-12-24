"""Where prices come from, and which source checks a flight.

Skiplagged offers its search to programs and answers in seconds, so it prices every
flight it can. Google Flights prices the rest. It has to be opened in a browser and turns
automated ones away at will, which is why it comes second.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

from fareflare.contracts import CHECK_INTERVAL_SECONDS, RETRY_SECONDS, CollectionFailure
from fareflare.limits import FARE_SEARCH, currencies, outside
from fareflare.links import asks_for_more

_SEARCHES = "route searches"  # The one kind of flight an installation can leave out.


@dataclass(frozen=True)
class Source:
    name: str
    label: str  # What people call it.
    kinds: tuple[str, ...]  # The kinds of flight it prices, for people.
    # One flight is checked here at most this often, whatever its watchers ask for.
    interval_seconds: int
    # When a check that failed or was interrupted is due again.
    retry_seconds: int
    # The record that holds how long every flight checked here has to wait, if it does.
    pause_key: str
    # The failures that say something about the source and not about one flight. It is not
    # asked again in the same run: the flights still due wait for the next one.
    ends_run: frozenset[str]

    def flights(self, *, searches: bool) -> str:
        """The flights it prices, in words, where route searches are on or off."""
        kinds = [kind for kind in self.kinds if searches or kind != _SEARCHES]
        return ", ".join(kinds[:-1]) + ", and " + kinds[-1] if len(kinds) > 1 else kinds[0]


# Skiplagged keeps an answer until nobody has made the same ``Search`` for five minutes, and
# gives it again to everyone who does. Asked every five minutes or more often, it can repeat
# one price for hours. Six minutes apart, each search is a new look at the prices. A failed
# one is simply made again when the next one is due. Every failure of one is about the
# search, except NOT_LISTED.
SKIPLAGGED = Source(
    "skiplagged",
    "Skiplagged",
    (f"one-way flights in {currencies(FARE_SEARCH)}",),
    CHECK_INTERVAL_SECONDS,
    CHECK_INTERVAL_SECONDS,
    "collection:skiplagged",
    frozenset({"timeout", "source_limit", "source_unavailable", "source_unreadable"}),
)
# Opening a page takes a browser half a minute, so ten minutes is as often as it is free.
# The pause keeps the key it had when Google was the only source.
GOOGLE = Source(
    "google",
    "Google Flights",
    (
        "round trips",
        _SEARCHES,
        "links with bags",
        "other currencies",
        "flights Skiplagged does not list",
    ),
    10 * 60,
    RETRY_SECONDS,
    "collection:google-challenge",
    CollectionFailure.REFUSED,
)
SOURCES = (SKIPLAGGED, GOOGLE)

# A flight Skiplagged has no usable price for is Google's from then on. Skiplagged is asked
# about it this often, and has it back once it answers with a price. The flight's record
# holds when to ask next in this field, which only such a flight has.
ASK_AGAIN_SECONDS = 60 * 60
ASK_AGAIN_AT = "ask_skiplagged_at"
# One answer can miss a flight. One that has a price already is still Skiplagged's until
# this many checks in a row have failed; one without any is not kept waiting for it.
MISSES_BEFORE_UNLISTED = 3


def searchable(spec: dict) -> bool:
    """Whether Skiplagged's search can be asked for everything that decides the price."""
    return (
        spec.get("kind") != "search"
        and outside(FARE_SEARCH, spec) is None
        and not asks_for_more(spec)
    )


class Search(NamedTuple):
    """What Skiplagged is asked, and keeps one answer to: every airline's nonstop flights
    between two airports on one day."""

    origin: str
    destination: str
    date: str
    adults: int
    currency: str


def search_of(spec: dict) -> Search:
    """The search that prices a ``searchable`` flight."""
    leg = spec["segments"][0]["legs"][0]
    return Search(leg["origin"], leg["destination"], leg["date"], spec["adults"], spec["currency"])


def source_of(flight: dict) -> Source:
    """The source that checks a flight, from its stored record."""
    return SKIPLAGGED if searchable(flight["spec"]) and ASK_AGAIN_AT not in flight else GOOGLE


def takes(source: Source, flight: dict, now: int) -> bool:
    """Whether a source's part of a run checks a flight: its own ones, and for Skiplagged,
    whose part comes first, also those it is time to ask it about again."""
    if source == SKIPLAGGED:
        return searchable(flight["spec"]) and flight.get(ASK_AGAIN_AT, 0) <= now
    return source_of(flight) == source


def left_to_google(flight: dict, failure: CollectionFailure) -> bool:
    """Whether a search that has just failed leaves the flight to Google."""
    if ASK_AGAIN_AT in flight:
        return True  # It is Google's until Skiplagged has a price for it.
    if failure.code != CollectionFailure.NOT_LISTED:
        return False
    return not flight.get("latest") or flight.get("failures", 0) + 1 >= MISSES_BEFORE_UNLISTED
