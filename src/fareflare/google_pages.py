"""What a Google Flights page turned out to be, whichever browser opened it.

The worker's browser and a connected Chrome read their pages by these rules: a refusal,
the Flights home page, Google's error page, or a booking page that has its price or still
lacks something. Nothing here drives a browser.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from fareflare.contracts import Reading
from fareflare.public_quotes import PageEvidence, QuoteUnavailable, verified_reading

# What a page showed instead of its prices, as fixed labels. The text itself can
# describe a trip and is never logged; these names say only which parts of the page
# had rendered and whether it carried a known notice.
_PAGE_SIGNS = (
    ("selected_flights", "selected flights"),
    ("booking_options", "booking options"),
    ("lowest_total", "lowest total price"),
    ("cheapest_match", "cheapest option matching your search"),
    ("left_out", "continue anyway"),
    ("price_insights", "price insights"),
    ("getting_prices", "getting prices"),
    ("loading", "loading"),
    ("no_results", "no results"),
    ("no_options", "no booking options"),
    ("unavailable", "unavailable"),
    ("no_longer_available", "no longer available"),
    ("sold_out", "sold out"),
    ("went_wrong", "something went wrong"),
    ("try_again", "try again"),
    # With the first two, what ``home_page`` goes by. A timeout that shows a home page
    # heading usually means a version of that page the collector does not know yet.
    ("home_title", "find and book cheap flights"),
    ("to_anywhere", "to anywhere"),
    ("results_returned", "results returned"),
)


def timeout_detail(shown: str | None, waiting: str) -> str:
    """How a timeout's log line ends: what the page held while its link was opening, as
    labels and a rounded length, or else what was still missing."""
    if shown is None:
        return f"waiting={waiting}"
    lowered = shown.lower()
    signs = ",".join(label for label, phrase in _PAGE_SIGNS if phrase in lowered) or "none"
    return f"page={signs} chars={len(shown) // 100 * 100}"


# Google can name where the visitor seems to be: "Find cheap flights from United States
# to anywhere".
_HOME_HEADING = re.compile(r"find cheap flights (?:from .{1,80} )?to anywhere")


def home_page(text: str) -> bool:
    # The location can still be /booking with the exact itinerary token.
    # "Price insights" alone is common to both the landing and booking pages.
    text = " ".join(text.lower().split())
    return (
        "find and book cheap flights worldwide and track prices" in text
        and _HOME_HEADING.search(text) is not None
        and "selected flights" not in text
        and "booking options" not in text
        and "results returned" not in text
    )


def error_page(text: str) -> bool:
    """Google Flights sometimes answers a valid link with its own error page ("Oops,
    something went wrong." above a Reload button). It appears within a second and
    stays, so waiting cannot help; loading the same link again usually does."""
    return "something went wrong" in text.lower()


class Refused(QuoteUnavailable):
    """Google turned the browser away; ``signal`` is a fixed name for what showed it."""

    def __init__(self, code: str, signal: str):
        super().__init__(code)
        self.signal = signal


def check_text(text: str) -> None:
    """Google's robot check can also arrive as text on a flights address."""
    if "unusual traffic" in text.lower():
        raise Refused("challenge", "unusual_traffic")


def check_address(url: str) -> None:
    """Where Google took the browser: Flights, one of its refusals, or somewhere else."""
    parts = urlsplit(url)
    if parts.hostname == "consent.google.com":
        raise Refused("consent_required", "consent_page")
    if parts.hostname == "accounts.google.com":
        raise Refused("login_required", "sign_in_page")
    if parts.path.startswith("/sorry"):
        raise Refused("challenge", "sorry_page")
    if (
        parts.scheme != "https"
        or parts.hostname not in ("google.com", "www.google.com")
        or parts.path
        not in ("/travel/flights", "/travel/flights/booking", "/travel/flights/search")
    ):
        raise QuoteUnavailable("unexpected_page")


# These can occur while an otherwise correct booking page is being updated.
# Identity, currency parsing and eligibility rules still run on every snapshot.
PENDING_QUOTE_CODES = frozenset({"incomplete_trip_context", "ambiguous_fare", "price_disagreement"})


def booking_price(target: dict, page: PageEvidence, observed_at: int) -> Reading | str:
    """The verified price of a chosen flight's page, or a label for what it still lacks.

    A page that can never give this flight's price raises instead.
    """
    check_address(page.url)
    check_text(page.body)
    if len(page.flight_numbers) < len(target["segments"]):
        return "flight_numbers"
    try:
        return verified_reading(target, page, observed_at)
    except QuoteUnavailable as exc:
        if exc.code not in PENDING_QUOTE_CODES:
            raise
        return exc.code
