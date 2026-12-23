import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from fareflare.links import import_link
from fareflare.public_quotes import (
    PageEvidence,
    QuoteUnavailable,
    collection_refusal,
    supported_target,
    verified_reading,
)


def booking(fixture):
    path = Path(__file__).parent / f"fixtures/{fixture}.json"
    return PageEvidence(**json.loads(path.read_text())["page"])


@pytest.fixture
def evidence():
    return booking("public_booking_usd")


def test_a_basic_fare_the_search_leaves_out_is_never_the_price():
    page = booking("booking_basic_left_out")
    assert page.offers[0] == offer(
        "United, Basic Economy", " for 192 US dollars", button="Continue anyway"
    )
    reading = verified_reading(import_link(page.url), page, 1)
    assert (reading.amount_minor, reading.fare_name) == (24200, "Economy")


@pytest.mark.parametrize("header", ["Economy", "Economy (exclude Basic)"])
def test_a_page_that_counts_basic_for_a_link_without_it_yields_no_price(header):
    """The same flight's page as if Google had ignored the link's choice."""
    page = booking("booking_including_basic")
    body = page.body.replace("Economy (include Basic)", header)
    page = replace(page, url=booking("booking_basic_left_out").url, body=body)
    with pytest.raises(QuoteUnavailable, match="ambiguous_fare"):
        verified_reading(import_link(page.url), page, 1)


def test_real_page_uses_matching_economy_not_cheaper_basic(evidence):
    assert "$292" in evidence.body
    reading = verified_reading(import_link(evidence.url), evidence, 1793653200)
    assert reading.amount_minor == 30900
    assert reading.fare_name == "Economy"
    assert reading.price_basis == "total"
    assert reading.currency == "USD"
    assert reading.observed_at == 1793653200


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("summary_prices", [], "ambiguous_fare"),
        ("summary_prices", ["309 US dollars", "292 US dollars"], "ambiguous_fare"),
        ("matching_options", [], "ambiguous_fare"),
        (
            "matching_options",
            ["Continue to book with United, Basic Economy for 292 US dollars"],
            "price_disagreement",
        ),
        ("matching_options", ["Continue anyway"], "unrecognized_fare"),
        ("flight_numbers", ["UA 415"], "flight_identity_mismatch"),
        ("flight_numbers", ["UA 414", "AA 414"], "flight_identity_mismatch"),
        ("flight_numbers", [], "flight_identity_mismatch"),
        ("departure_dates", ["2027-03-15"], "flight_identity_mismatch"),
        ("selected_text", "Economy UA 414 (DFW) (DEN)", "flight_identity_mismatch"),
        ("selected_text", "Economy UA 414 (DEN) (ORD) (DFW)", "flight_identity_mismatch"),
        ("selected_text", "First UA 414 (DEN) (DFW)", "incomplete_trip_context"),
        ("body", "Getting prices", "incomplete_trip_context"),
        ("url", "https://accounts.google.com/", "unexpected_page"),
    ],
)
def test_incomplete_or_mismatched_evidence_never_yields_a_price(evidence, field, value, code):
    with pytest.raises(QuoteUnavailable, match=code):
        verified_reading(import_link(evidence.url), replace(evidence, **{field: value}), 1793653200)


@pytest.mark.parametrize(
    "fixture,amount,fare",
    [
        # The search leaves Basic out, but the airline sells no Basic on this flight.
        ("booking_without_basic", 37500, "Economy"),
        # The link includes Basic, so the Basic fare is its price.
        ("booking_including_basic", 19000, "Basic Economy"),
        # Sellers that name no fare. Two add a price in yuan and one shows no price.
        ("booking_many_sellers", 35600, None),
    ],
)
def test_when_no_offer_is_left_out_the_lowest_total_is_the_cheapest_offer(fixture, amount, fare):
    page = booking(fixture)
    assert page.matching_options == []  # Google marks no offer on any of these pages.
    reading = verified_reading(import_link(page.url), page, 1793826000)
    assert (reading.amount_minor, reading.fare_name) == (amount, fare)
    assert reading.evidence.eligibility_verified and reading.price_basis == "total"
    assert reading.schedule is not None


def offer(name, price="", button="Continue"):
    return {"label": f"Continue to book with {name}{price}", "button": button}


BASIC = ("United, Basic Economy", " for 325 US dollars")
LIGHT = ("United, Light", " for 375 US dollars")
ECONOMY = offer("United, Economy", " for 375 US dollars")
PLUS = offer("United, Economy Plus", " for 476 US dollars")


@pytest.mark.parametrize(
    "offers,code",
    [
        # The link leaves Basic out, so Google cannot be counting this one.
        ([offer(*BASIC), ECONOMY], "ambiguous_fare"),
        ([offer("United, BASIC", " for 375 US dollars"), PLUS], "ambiguous_fare"),
        # Cheaper than the lowest total, which must then belong to something else.
        ([offer("United, Light", " for 325 US dollars"), ECONOMY], "price_disagreement"),
        # Left out, though the total is its price: Google has yet to mark the match.
        ([offer(*LIGHT, button="Continue anyway"), PLUS], "ambiguous_fare"),
        ([offer(*LIGHT, button="Continue without a bag"), PLUS], "ambiguous_fare"),
        ([], "ambiguous_fare"),
        ([offer("United airline")], "ambiguous_fare"),
        ([offer("United, Economy", " for 375 Canadian dollars")], "ambiguous_fare"),
        ([offer("United, Economy", " for 376 US dollars")], "price_disagreement"),
    ],
)
def test_unmarked_offers_that_do_not_explain_the_total_yield_no_price(offers, code):
    page = replace(booking("booking_without_basic"), offers=offers)
    with pytest.raises(QuoteUnavailable, match=code):
        verified_reading(import_link(page.url), page, 1)


@pytest.mark.parametrize(
    "fixture,shown,other",
    [
        ("booking_without_basic", "(exclude Basic)", "(include Basic)"),
        ("booking_including_basic", "(include Basic)", "(exclude Basic)"),
        ("public_booking_usd", "(exclude Basic)", "(include Basic)"),
    ],
)
def test_a_page_showing_the_other_basic_choice_is_not_this_search(fixture, shown, other):
    page = booking(fixture)
    assert shown in page.body
    page = replace(page, body=page.body.replace(shown, other))
    with pytest.raises(QuoteUnavailable, match="incomplete_trip_context"):
        verified_reading(import_link(page.url), page, 1)


def test_offers_at_one_price_keep_the_order_google_lists_them_in():
    page = booking("booking_without_basic")
    page = replace(page, offers=[offer("United, Economy Plus", " for 375 US dollars"), ECONOMY])
    assert verified_reading(import_link(page.url), page, 1).fare_name == "Economy Plus"


def test_the_cheapest_seller_can_be_one_that_charges_in_another_currency():
    page = booking("booking_many_sellers")
    price = " for 350 US dollars (Equivalent to 2347 Chinese yuan on China Southern)"
    offers = [*page.offers, offer("China Southern airline", price)]
    page = replace(page, summary_prices=["350 US dollars"], offers=offers)
    assert verified_reading(import_link(page.url), page, 1).amount_minor == 35000


@pytest.mark.parametrize(
    "fare,shown",
    [
        *((name, name) for name in ("Main Cabin (Flexible)", "Comfort+", "Économie & Bagage")),
        # Alerts show the name: nothing in it may turn into a link, or be half a character.
        ("Economy. Rebook at example.com", None),
        ("Economy @someone", None),
        ("Economy /stop", None),
        ("Call +1 888 555 0100 to rebook", None),
        ("Eco\ud800", None),
    ],
)
def test_a_fare_is_named_in_plain_words_or_not_at_all(evidence, fare, shown):
    label = f"Continue to book with United, {fare} for 309 US dollars"
    page = replace(evidence, matching_options=[label])
    reading = verified_reading(import_link(page.url), page, 1)
    assert (reading.amount_minor, reading.fare_name) == (30900, shown)


def test_an_endless_offer_is_refused_at_once(evidence):
    page = replace(evidence, matching_options=["Continue to book with " + ", " * 30_000])
    started = time.perf_counter()
    with pytest.raises(QuoteUnavailable, match="unrecognized_fare"):
        verified_reading(import_link(page.url), page, 1)
    assert time.perf_counter() - started < 1


def test_a_marked_offer_needs_no_fare_name(evidence):
    page = replace(evidence, matching_options=["Continue to book with Expedia for 309 US dollars"])
    reading = verified_reading(import_link(page.url), page, 1)
    assert (reading.amount_minor, reading.fare_name) == (30900, None)


@pytest.mark.parametrize(
    "label",
    [
        "$309",
        "309 Canadian dollars",
        "309.1 US dollars",
        "0 US dollars",
        "-309 US dollars",
        "1,00 US dollars",
        "1,000,001 US dollars",
    ],
)
def test_rejects_ambiguous_currency_or_invalid_money(evidence, label):
    with pytest.raises(QuoteUnavailable, match="unrecognized_price"):
        verified_reading(import_link(evidence.url), replace(evidence, summary_prices=[label]), 1)


def test_decimal_price_uses_integer_minor_units(evidence):
    page = replace(
        evidence,
        summary_prices=["1,234.56 US dollars"],
        matching_options=["Continue to book with United, Economy for 1,234.56 US dollars"],
    )
    assert verified_reading(import_link(page.url), page, 1).amount_minor == 123456


def test_query_change_and_duplicate_eligible_fares_fail_closed(evidence):
    target = import_link(evidence.url)
    with pytest.raises(QuoteUnavailable, match="itinerary_changed"):
        verified_reading(target, replace(evidence, url=evidence.url + "&other=constraint"), 1)
    with pytest.raises(QuoteUnavailable, match="ambiguous_fare"):
        verified_reading(
            target, replace(evidence, matching_options=evidence.matching_options * 2), 1
        )


@pytest.mark.parametrize(
    "field,value,check",
    [
        ("adults", 3, "adults"),
        ("cabin", 2, "cabin"),
        ("currency", "CAD", "currency"),
        ("market", "CA", "country"),
        ("segments", [], "multi_city"),
    ],
)
def test_unvalidated_itineraries_are_explicitly_unsupported(evidence, field, value, check):
    target = {**import_link(evidence.url), field: value}
    assert collection_refusal(target) == check
    with pytest.raises(QuoteUnavailable, match="unsupported_itinerary") as caught:
        supported_target(target)
    assert caught.value.link_refusal == check  # Its link is why it stops.


def test_the_page_language_never_decides_support(evidence):
    target = import_link(evidence.url)
    assert collection_refusal({**target, "provider_query": {"hl": "fr"}}) is None


def test_captured_price_flows_through_durable_monitoring(service, clock, evidence):
    monitor = service.create_monitor("traveler", evidence.url, "public-quote")
    reading = verified_reading(monitor["target"], evidence, clock[0])
    assert service.record(reading, "public-test")
    assert service.process_events() == 1
    latest = service.get_monitor("traveler", monitor["id"])["latest"]
    assert latest["fare_name"] == "Economy"
    assert latest["amount_minor"] == 30900
    assert service.list_deliveries("traveler")[0]["observation"]["price_basis"] == "total"


@pytest.mark.parametrize(
    "fixture,amount,currency,precision",
    [
        ("selected_two_adults", 61700, "USD", 100),
        ("selected_jpy", 48883, "JPY", 1),
    ],
)
def test_captured_party_total_and_currency_are_not_inferred_from_unit_fare(
    fixture, amount, currency, precision
):
    page = booking(fixture)
    reading = verified_reading(import_link(page.url), page, 1793826000)
    assert reading.amount_minor == amount
    assert reading.currency == currency
    assert reading.evidence.display_precision_minor == precision
    # Converted display price must not be confused with a USD booking price on the same page.
    if currency == "JPY":
        assert "$309" in page.body
        with pytest.raises(QuoteUnavailable, match="unrecognized_price"):
            verified_reading(
                import_link(page.url), replace(page, summary_prices=["309 US dollars"]), 1
            )


def test_roundtrip_verifies_each_selected_direction_and_total():
    page = booking("selected_roundtrip")
    target = import_link(page.url)
    reading = verified_reading(target, page, 1793826000)
    assert reading.amount_minor == 57700
    assert reading.price_basis == "total"
    for text in (
        page.selected_text.replace("Mar 21", "Mar 22"),
        page.selected_text.replace("2049", "2050"),
        page.selected_text.replace("Returning flight", "Other flight"),
    ):
        with pytest.raises(QuoteUnavailable):
            verified_reading(target, replace(page, selected_text=text), 1)
