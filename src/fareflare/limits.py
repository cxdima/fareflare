"""What Fareflare can watch, as one table.

The checks that refuse a link, the sentence that says why, and the copy that tells
people what is supported are all written from these values, so they cannot drift.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from fareflare.contracts import CURRENCIES

# Google's codes for a cabin, a trip type and an adult traveler.
ECONOMY, PREMIUM_ECONOMY, BUSINESS, FIRST = 1, 2, 3, 4
CABINS = {
    ECONOMY: "Economy",
    PREMIUM_ECONOMY: "Premium economy",
    BUSINESS: "Business",
    FIRST: "First",
}
ROUND_TRIP, ONE_WAY, MULTI_CITY = 1, 2, 3
# How many directions each trip type has.
DIRECTIONS = {ONE_WAY: 1, ROUND_TRIP: 2}
ADULT = 1

COUNTRIES = {"US": "the United States"}


@dataclass(frozen=True)
class Limits:
    """One kind of link: what its trip, cabin, travelers and prices may be."""

    name: str
    trips: tuple[int, ...]
    adults: int  # The most adults; children and infants are not supported.
    currencies: tuple[str, ...]
    cabin: int = ECONOMY
    country: str = "US"
    nonstop: bool = True
    # Route searches name two airports and compare the fares that leave Basic out.
    exact_airports: bool = False
    exclude_basic: bool = False

    @property
    def directions(self) -> frozenset[int]:
        """How many directions a link of this kind may have."""
        return frozenset(DIRECTIONS[trip] for trip in self.trips)


FLIGHTS = Limits("Chosen flights", (ONE_WAY, ROUND_TRIP), adults=2, currencies=("USD", "JPY"))
ROUTE_SEARCHES = Limits(
    "Route searches",
    (ONE_WAY,),
    adults=1,
    currencies=("USD",),
    exact_airports=True,
    exclude_basic=True,
)
# The chosen flights Skiplagged's search prices. Google Flights prices the others.
FARE_SEARCH = Limits("Skiplagged", (ONE_WAY,), adults=2, currencies=("USD",))


def outside(limits: Limits, target: dict) -> str | None:
    """Why a target's flights are outside ``limits`` (a refusal check), or None.

    Prices are always read in US English, so the link's language never matters.
    """
    for unsupported, check in (
        (len(target["segments"]) not in limits.directions, "multi_city"),
        (
            limits.nonstop and any(len(segment["legs"]) != 1 for segment in target["segments"]),
            "connections",
        ),
        (target["cabin"] != limits.cabin, "cabin"),
        (not 1 <= target["adults"] <= limits.adults, "adults"),
        (target["currency"] not in limits.currencies, "currency"),
        (target["market"] != limits.country, "country"),
    ):
        if unsupported:
            return check
    return None


def either(words: Iterable[str]) -> str:
    """``A``, ``A or B``, ``A, B or C``."""
    items = list(words)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def adults(limits: Limits) -> str:
    return either(str(count) for count in range(1, limits.adults + 1)) + (
        " adult" if limits.adults == 1 else " adults"
    )


def currencies(limits: Limits) -> str:
    return either(CURRENCIES[code].name for code in limits.currencies)


def country(limits: Limits) -> str:
    return COUNTRIES[limits.country]


# What Google's pages say about a search that leaves Basic fares out, or counts them.
WITHOUT_BASIC, WITH_BASIC = "(exclude Basic)", "(include Basic)"


def cabin(limits: Limits) -> str:
    return CABINS[limits.cabin] + (f" {WITHOUT_BASIC}" if limits.exclude_basic else "")


def stops(limits: Limits) -> str:
    return "nonstop" if limits.nonstop else "with any number of stops"


_TRIPS = {ONE_WAY: "one-way", ROUND_TRIP: "round"}


def trips(limits: Limits) -> str:
    """``one-way and round trips``: what the kind watches."""
    return " and ".join(_TRIPS[trip] for trip in limits.trips) + " trips"


def a_trip(limits: Limits) -> str:
    """``a one-way or round trip``: what to search for instead."""
    return "a " + either(_TRIPS[trip] for trip in limits.trips) + " trip"


def supported(limits: Limits) -> str:
    """The one description the guide, the dashboard and the docs use for each kind."""
    airports = " between two airports on one date" if limits.exact_airports else ""
    sentence = (
        f"{limits.name}: {stops(limits)} {trips(limits)}{airports}, in {cabin(limits)}, for "
        f"{adults(limits)}, with prices for {country(limits)} in {currencies(limits)}."
    )
    if not limits.exact_airports:
        sentence += " Search by airport, city or several airports, in any language."
    if ROUND_TRIP in limits.trips:
        sentence += " For a round trip, choose both flights before copying the link."
    return sentence
