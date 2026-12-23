"""Fail-closed interpretation of the public selected-flight booking page.

This adapter verifies one or two adults, nonstop one-way or round-trip
economy itineraries, USD/JPY, and the US English page. A price is usable only when the
summary agrees with the booking option it belongs to (``_lowest_offer``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TypedDict

from fareflare.contracts import CURRENCIES, CollectionFailure, QuoteEvidence, Reading, SliceTimes
from fareflare.limits import FLIGHTS, WITH_BASIC, WITHOUT_BASIC
from fareflare.links import excludes_basic, import_link, parse_token
from fareflare.refusals import LinkRefused

QuoteUnavailable = CollectionFailure


class BookingOption(TypedDict):
    label: str  # What the button sells, for screen readers.
    button: str  # What the button says.


@dataclass(frozen=True)
class PageEvidence:
    """What a page shows. One that is not a flight's needs no more than its address."""

    url: str
    body: str = ""
    summary_prices: list[str] = field(default_factory=list)
    matching_options: list[str] = field(default_factory=list)
    selected_text: str = ""
    flight_numbers: list[str] = field(default_factory=list)
    departure_dates: list[str] = field(default_factory=list)
    offers: list[BookingOption] = field(default_factory=list)  # Every booking option shown.


def collection_refusal(target: dict) -> str | None:
    """Why this collector cannot price a target (a refusal check), or None if it can.

    The page is always read in US English, so the link's language never matters.
    """
    limits = FLIGHTS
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


def supported_target(target: dict) -> None:
    """Stop a collection the page reader cannot verify, before it opens a browser."""
    if check := collection_refusal(target):
        raise QuoteUnavailable.refused_link(check)


def _normal(text: str) -> str:
    return " ".join(text.split())


_CLOCK = re.compile(r"(?<![\d:])(1[0-2]|[1-9]):([0-5]\d) ?([AP]M)(?: ?\+ ?([1-3]))?(?!\d)")
_TRAVEL_TIME = re.compile(r"Travel time: (?:(\d{1,2}) hr)? ?(?:(\d{1,2}) min)?")


def _clock(match: re.Match) -> str:
    hour = int(match[1]) % 12 + (12 if match[3] == "PM" else 0)
    return f"{hour:02d}:{match[2]}"


def slice_times(section: str, origin: str, destination: str) -> SliceTimes | None:
    """Departure and arrival clock times of one nonstop direction, or None.

    Times decorate a verified price and never decide it, so anything short of
    exactly one time beside each airport is reported as unknown, not guessed.
    """
    section = _normal(section)
    start = section.find(f"({origin})")
    end = section.find(f"({destination})", start + 1)
    if start < 0 or end < 0:
        return None
    departures = list(_CLOCK.finditer(section, 0, start))
    arrivals = list(_CLOCK.finditer(section, start, end))
    if len(departures) != 1 or len(arrivals) != 1 or departures[0][4]:
        return None
    duration = None
    travel = _TRAVEL_TIME.search(section, start, end)
    if travel and (travel[1] or travel[2]):
        duration = int(travel[1] or 0) * 60 + int(travel[2] or 0)
        if not 0 < duration <= 24 * 60:
            duration = None
    return SliceTimes(
        _clock(departures[0]), _clock(arrivals[0]), int(arrivals[0][4] or 0), duration
    )


def _money(label: str, currency: str) -> int:
    # Accessible labels identify the currency; a dollar sign alone is ambiguous.
    unit = CURRENCIES[currency]
    decimals = rf"(\.\d{{{unit.exponent}}})?" if unit.exponent else r"()"
    match = re.fullmatch(
        r"([1-9]\d{0,7}|[1-9]\d{0,2}(?:,\d{3})+)" + decimals + " " + unit.name, label
    )
    if not match:
        raise QuoteUnavailable("unrecognized_price")
    amount = int(Decimal(match[1].replace(",", "") + (match[2] or "")) * 10**unit.exponent)
    if not 0 < amount <= 100_000_000:
        raise QuoteUnavailable("unrecognized_price")
    return amount


# A booking option's button names its seller, the fare if the seller lists several, and
# the price. A seller that charges in another currency adds that amount in brackets.
_OFFER = re.compile(
    r"Continue to book with (?:.+, (?P<fare>.+)|.+) for (?P<price>.+?)(?: \(Equivalent to .+\))?"
)
# A real label takes about a hundred characters. Matching a very long one could take seconds.
_OFFER_LENGTH = 500
# Fares are named in plain words, such as "Basic Economy". The name is shown in alerts, so
# one that could hold a link or a phone number is left out.
_FARE_NAME = re.compile(r"(?:[^\W\d_]|[ &+'’()-]){1,120}")


def _offer(label: str, currency: str) -> tuple[int, str | None]:
    """A booking option's price, and its fare when the seller names one."""
    label = _normal(label)
    offer = _OFFER.fullmatch(label) if len(label) <= _OFFER_LENGTH else None
    if not offer:
        raise QuoteUnavailable("unrecognized_fare")
    fare = offer["fare"]
    return _money(offer["price"], currency), fare if _FARE_NAME.fullmatch(fare or "") else None


def _lowest_offer(page: PageEvidence, currency: str, without_basic: bool) -> tuple[int, str | None]:
    """The booking option the lowest total has to belong to.

    Beside options the search leaves out, whose buttons say "Continue anyway", Google
    marks the cheapest one that matches. With none left out it marks nothing: every
    option matches, so the lowest total is the cheapest one listed. A Basic fare cannot
    match a link that leaves Basic out, so a page that counts one is not believed.
    """
    marked = page.matching_options
    if marked or any(offer["button"] != "Continue" for offer in page.offers):
        if len(marked) != 1:
            raise QuoteUnavailable("ambiguous_fare")
        return _offer(marked[0], currency)
    if without_basic and any("basic" in offer["label"].lower() for offer in page.offers):
        raise QuoteUnavailable("ambiguous_fare")
    matching = []
    for offer in page.offers:
        try:
            matching.append(_offer(offer["label"], currency))
        except QuoteUnavailable:
            continue  # A seller without a price here cannot be the lowest total.
    if not matching:
        raise QuoteUnavailable("ambiguous_fare")
    return min(matching, key=lambda offer: offer[0])


def verified_reading(target: dict, page: PageEvidence, observed_at: int) -> Reading:
    supported_target(target)
    try:
        actual = import_link(page.url)
    except LinkRefused:
        raise QuoteUnavailable("unexpected_page") from None
    if actual["id"] != target["id"]:
        raise QuoteUnavailable("itinerary_changed")
    body, selected = _normal(page.body), _normal(page.selected_text)
    adults, currency = target["adults"], target["currency"]
    party = f"{adults} passenger" + ("s" if adults > 1 else "")
    taxes = f"Prices include required taxes + fees for {adults} adult" + (
        "s." if adults > 1 else "."
    )
    trip_label = "Round trip" if len(target["segments"]) == 2 else "One way"
    # Some pages do not say whether their search counts Basic fares. None may disagree.
    without_basic = excludes_basic(parse_token(target["provider_query"]["tfs"]))
    other_search = WITH_BASIC if without_basic else WITHOUT_BASIC
    if (
        trip_label not in body
        or party not in body
        or taxes not in body
        or "Currency" + currency not in body.replace(" ", "")
        or "Economy" not in selected
        or other_search in body
    ):
        raise QuoteUnavailable("incomplete_trip_context")
    segments = target["segments"]
    sections = [selected]
    if len(segments) == 2:
        if selected.count("Departing flight") != 1 or selected.count("Returning flight") != 1:
            raise QuoteUnavailable("incomplete_trip_context")
        outbound, inbound = selected.split("Returning flight")
        sections = [outbound.split("Departing flight")[-1], inbound]
    numbers = {_normal(number) for number in page.flight_numbers}
    expected = {f"{s['legs'][0]['airline']} {s['legs'][0]['number']}" for s in segments}
    if numbers != expected or set(page.departure_dates) != {segments[0]["date"]}:
        raise QuoteUnavailable("flight_identity_mismatch")
    for segment, section in zip(segments, sections, strict=True):
        leg = segment["legs"][0]
        departure = date.fromisoformat(leg["date"])
        month = (
            "Jan",
            "Feb",
            "Mar",
            "Apr",
            "May",
            "Jun",
            "Jul",
            "Aug",
            "Sep",
            "Oct",
            "Nov",
            "Dec",
        )[departure.month - 1]
        day_label = f"{month} {departure.day}"
        if (
            not re.search(re.escape(day_label) + r"\b", section)
            or not re.search(re.escape(f"{leg['airline']} {leg['number']}") + r"\b", section)
            or re.findall(r"\(([A-Z]{3})\)", section) != [leg["origin"], leg["destination"]]
        ):
            raise QuoteUnavailable("flight_identity_mismatch")
    if len(page.summary_prices) != 1:
        raise QuoteUnavailable("ambiguous_fare")
    # The options come first: until they are all there, the total may not be either.
    amount, fare = _lowest_offer(page, currency, without_basic)
    summary = _money(_normal(page.summary_prices[0]), currency)
    if summary != amount:
        raise QuoteUnavailable("price_disagreement")
    times = [
        slice_times(section, segment["legs"][0]["origin"], segment["legs"][0]["destination"])
        for segment, section in zip(segments, sections, strict=True)
    ]
    return Reading(
        target["id"],
        summary,
        currency,
        observed_at,
        "google-flights-public-browser",
        fare_name=fare,
        price_basis="total",
        evidence=QuoteEvidence(
            "public-dom-v3",
            True,
            True,
            True,
            # A price shown without its decimals resolves to whole units.
            10 ** CURRENCIES[currency].exponent if "." not in page.summary_prices[0] else 1,
        ),
        # All directions or none: a half-known round trip would read as one-way times.
        schedule=tuple(item for item in times if item) if all(times) else None,
    )
