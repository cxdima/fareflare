"""Provider-independent price and offer contracts; no browser or AWS imports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

# The schedule of price checks. A flight is checked every CHECK_INTERVAL_SECONDS when
# its request names no interval; that is also the shortest interval an installation
# offers unless it is configured otherwise. A failed or interrupted check is due
# RETRY_SECONDS later. A shared provider pause can delay when it actually runs.
CHECK_INTERVAL_SECONDS = 10 * 60
RETRY_SECONDS = 15 * 60
# A connected Chrome (``connected_chrome.py``) stands in while the worker gets no prices, so
# it checks a flight only once its price is this old. Its prices carry their own source.
CHROME_INTERVAL_SECONDS = 30 * 60
CONNECTED_CHROME = "google-flights-connected-chrome"


@dataclass(frozen=True)
class FlightLeg:
    origin: str
    destination: str
    date: str  # Airport-local departure date, never inferred from UTC.
    airline: str  # Marketing carrier; operating carrier is not interchangeable.
    number: str


@dataclass(frozen=True)
class JourneySlice:
    date: str
    legs: tuple[FlightLeg, ...]


@dataclass(frozen=True)
class Offer:
    slices: tuple[JourneySlice, ...]
    adults: int
    cabin: int
    currency: str
    market: str
    constraints_digest: str  # Includes unknown provider pricing constraints.


@dataclass(frozen=True)
class Currency:
    name: str  # As Google's accessible labels and Fareflare's sentences write it.
    exponent: int  # Digits after the decimal point.
    symbol: str


#: Every currency an amount may be written in: the one definition of each.
CURRENCIES: dict[str, Currency] = {
    "USD": Currency("US dollars", 2, "$"),
    "CAD": Currency("Canadian dollars", 2, "CA$"),
    "EUR": Currency("euros", 2, "€"),
    "GBP": Currency("British pounds", 2, "£"),
    "AUD": Currency("Australian dollars", 2, "A$"),
    "JPY": Currency("Japanese yen", 0, "¥"),
}


@dataclass(frozen=True)
class Money:
    amount_minor: int
    currency: str

    @property
    def exponent(self) -> int:
        """Digits after the decimal point. Only a listed currency may be formatted."""
        return self._currency.exponent

    @property
    def symbol(self) -> str:
        return self._currency.symbol

    @property
    def _currency(self) -> Currency:
        try:
            return CURRENCIES[self.currency]
        except KeyError:
            raise ValueError("Unsupported currency") from None

    def display(self) -> str:
        exponent = self.exponent
        whole, fraction = divmod(self.amount_minor, 10**exponent)
        return f"{self.currency} {whole:,}" + (f".{fraction:0{exponent}d}" if exponent else "")


@dataclass(frozen=True)
class QuoteEvidence:
    adapter_version: str
    identity_verified: bool
    eligibility_verified: bool
    party_verified: bool
    display_precision_minor: int


@dataclass(frozen=True)
class ObservedOffer:
    """The actual selected itinerary behind a route-search price observation."""

    target_id: str
    segments: tuple[JourneySlice, ...]
    adults: int
    cabin: int
    url: str


@dataclass(frozen=True)
class SliceTimes:
    """Clock times for one direction of travel, as the provider displays them.

    Times are airport-local and carry no zone: ``departs`` is at the origin and
    ``arrives`` at the destination, so the two are not directly comparable.
    """

    departs: str  # HH:MM, 24-hour
    arrives: str  # HH:MM, 24-hour
    arrival_day_offset: int = 0  # Calendar days after the departure date.
    duration_minutes: int | None = None


@dataclass(frozen=True)
class Reading:
    target_id: str
    amount_minor: int
    currency: str
    observed_at: int
    source: str
    fare_name: str | None = None
    price_basis: str = "unspecified"
    evidence: QuoteEvidence | None = None
    observed_offer: ObservedOffer | None = None
    # One entry per direction of the priced itinerary, or None when not verified.
    schedule: tuple[SliceTimes, ...] | None = None


def price_lasts(source: str, interval_seconds: int) -> int:
    """Seconds until the browser that recorded a price is due to replace it."""
    if source == CONNECTED_CHROME:
        return max(interval_seconds, CHROME_INTERVAL_SECONDS)
    return interval_seconds


class PriceProvider(Protocol):
    def collect(self, target: dict) -> Reading: ...


@runtime_checkable
class RetryAwareProvider(PriceProvider, Protocol):
    """A provider that can limit extra requests after an unsuccessful check."""

    def collect_retry(self, target: dict, last_error: str) -> Reading: ...


@runtime_checkable
class ProbeProvider(PriceProvider, Protocol):
    """A provider that can check once without reloading a refusal during an outage."""

    def collect_probe(self, target: dict) -> Reading: ...


class DeliverySink(Protocol):
    """send must finish within the 60-second delivery lease; use bounded I/O."""

    def send(self, delivery: dict) -> bool: ...


class CollectionFailure(ValueError):
    """Safe, finite error vocabulary. Never expose provider exception strings."""

    # Only an itinerary the collector cannot read stops its checks until someone
    # chooses Retry collection: checking again cannot change that answer.
    UNREADABLE = "unsupported_itinerary"
    BLOCKING = frozenset({UNREADABLE})
    # Google turned the anonymous browser away: its robot check, its error page (the
    # booking options answered with an internal error while a normal browser gets
    # fares), the generic Flights home page, a consent page or a sign-in page.
    # These can pass without any change to the monitored flight. End this run
    # and leave the flight scheduled for a later retry.
    REFUSED = frozenset(
        {"challenge", "provider_error", "flights_home", "consent_required", "login_required"}
    )
    CODES = (
        BLOCKING
        | REFUSED
        | frozenset(
            {
                "unexpected_page",
                "itinerary_changed",
                "incomplete_trip_context",
                "flight_identity_mismatch",
                "ambiguous_fare",
                "unrecognized_price",
                "unrecognized_fare",
                "price_disagreement",
                "timeout",
                "browser_start_failed",
                "browser_failed",
                "collection_failed",
            }
        )
    )

    # The check the current rules refuse the flight's own stored link with, when that
    # link is why it cannot be checked. Only such a stop is lifted by a release whose
    # rules read the link again; any other is left for Retry collection.
    link_refusal: str | None = None

    def __init__(self, code: str):
        self.code = code if code in self.CODES else "collection_failed"
        super().__init__(f"A verified quote is unavailable ({self.code})")

    @classmethod
    def refused_link(cls, check: str) -> CollectionFailure:
        """The flight's own stored link, refused by the current rules for ``check``."""
        failure = cls(cls.UNREADABLE)
        failure.link_refusal = check
        return failure

    @property
    def retryable(self) -> bool:
        return self.code not in self.BLOCKING
