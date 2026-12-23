"""Search navigation boundaries, evidence freshness, and cumulative worker budget."""

import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from selenium.common.exceptions import InvalidSessionIdException, TimeoutException

from fareflare import public_browser
from fareflare.links import import_link
from fareflare.public_browser import PublicGoogleFlightsProvider
from fareflare.public_quotes import QuoteUnavailable
from tests.test_public_browser import FLIGHTS_HOME


@pytest.fixture
def search_browser(monkeypatch):
    data = json.loads(
        (Path(__file__).parent / "fixtures/search_nonstop_oneway_usd.json").read_text()
    )
    target = import_link(data["search"]["url"], allow_search=True)
    driver = Mock()
    driver.current_url = target["url"]
    driver.find_element.return_value.text = data["search"]["body"] + data["booking"]["body"]
    sort, detail, select, booked = Mock(), Mock(), Mock(), Mock()
    sort.get_attribute.return_value = data["search"]["sort_label"]
    detail.find_element.return_value.find_element.return_value.get_attribute.return_value = data[
        "search"
    ]["rows"][0]["label"]

    def select_flight():
        driver.current_url = data["booking"]["url"]

    select.click.side_effect = select_flight
    elements = {
        'button[aria-label^="Sorted by"]': [sort],
        'li button[aria-label^="Flight details."]': [detail],
        'button[aria-label="Select flight"]': [select],
        'button[aria-label^="Flight details."]': [booked],
    }
    driver.find_elements.side_effect = lambda by, selector: elements.get(selector, [])
    driver.execute_script.side_effect = [data["search"], data["search"], data["booking"]]
    launch = Mock(return_value=driver)
    monkeypatch.setattr(public_browser.webdriver, "Chrome", launch)
    clock, waits = [0.0], []
    monkeypatch.setattr(public_browser.time, "monotonic", lambda: clock[0])

    class ImmediateWait:
        def __init__(self, browser, timeout):
            self.browser = browser
            waits.append(timeout)

        def until(self, condition):
            value = condition(self.browser)
            if not value:
                raise TimeoutException()
            return value

    monkeypatch.setattr(public_browser, "WebDriverWait", ImmediateWait)
    return data, target, driver, launch, detail, select, clock, waits


def test_search_browser_selects_only_verified_result_then_booking(search_browser):
    _, target, driver, launch, detail, select, _, _ = search_browser
    reading = PublicGoogleFlightsProvider(clock=lambda: 42).collect(target)
    assert (
        reading.amount_minor == 19100
        and reading.observed_offer.segments[0].legs[0].number == "2550"
    )
    driver.get.assert_called_once_with(target["url"])
    # The results are read for prices labelled in the search's currency, named as in
    # the one currency table.
    snapshots = [call for call in driver.execute_script.call_args_list if len(call.args) == 2]
    assert snapshots and {call.args[1] for call in snapshots} == {"US dollars"}
    detail.click.assert_called_once()
    select.click.assert_called_once()
    driver.quit.assert_called_once()
    assert "fareflare-public-" in str(launch.call_args.kwargs["options"].arguments)
    assert all("Continue to book" not in str(call) for call in driver.find_elements.call_args_list)


@pytest.mark.parametrize("recovers", [True, False])
def test_search_loads_the_link_again_when_google_shows_its_error_page(
    search_browser, monkeypatch, caplog, recovers
):
    _, target, driver, _, detail, select, _, _ = search_browser
    pauses = []
    monkeypatch.setattr(public_browser.time, "sleep", pauses.append)
    body, controls = driver.find_element.return_value.text, driver.find_elements.side_effect
    # The error page has none of the controls a search page has.
    driver.find_element.return_value.text = "Sign in\nOops, something went wrong.\nReload"
    driver.find_elements.side_effect = lambda by, selector: []

    def load(_url):
        if recovers and driver.get.call_count == 2:
            driver.find_element.return_value.text = body
            driver.find_elements.side_effect = controls

    driver.get.side_effect = load
    provider = PublicGoogleFlightsProvider(clock=lambda: 42)
    if recovers:
        assert provider.collect(target).amount_minor == 19100
        detail.click.assert_called_once()
        select.click.assert_called_once()
        assert caplog.text == ""
    else:
        with pytest.raises(QuoteUnavailable) as caught:
            provider.collect(target)
        assert caught.value.code == "provider_error"
        assert "Public browser provider error page reloads=2" in caplog.text
        assert "Oops" not in caplog.text
        detail.click.assert_not_called()
        select.click.assert_not_called()
    loads = 2 if recovers else 3
    assert [call.args for call in driver.get.call_args_list] == [(target["url"],)] * loads
    assert pauses == [1] * (loads - 1)
    driver.quit.assert_called_once()


def test_search_starts_a_new_browser_when_the_first_dies_loading_the_link(search_browser, caplog):
    _, target, driver, launch, detail, select, _, _ = search_browser
    dead = Mock()
    dead.get.side_effect = InvalidSessionIdException("invalid session id")
    launch.side_effect = [dead, driver]
    assert PublicGoogleFlightsProvider(clock=lambda: 42).collect(target).amount_minor == 19100
    assert launch.call_count == 2
    dead.quit.assert_called_once()
    dead.find_elements.assert_not_called()
    driver.get.assert_called_once_with(target["url"])
    detail.click.assert_called_once()
    select.click.assert_called_once()
    assert "Public browser restart attempt=2 reason=session_lost launch=" in caplog.text


def test_search_cumulative_deadline_stops_before_selection(search_browser):
    data, target, driver, _, detail, select, clock, waits = search_browser

    def capture(*_):
        clock[0] = 101
        return data["search"]

    driver.execute_script.side_effect = capture
    with pytest.raises(QuoteUnavailable, match="timeout"):
        PublicGoogleFlightsProvider().collect(target)
    detail.click.assert_not_called()
    select.click.assert_not_called()
    driver.quit.assert_called_once()
    assert all(0 < timeout <= 25 for timeout in waits)


def test_remaining_budget_bounds_each_wait_and_navigation(search_browser):
    data, target, driver, _, _, _, clock, waits = search_browser
    snapshots = iter([data["search"], data["search"], data["booking"]])

    def capture(*_):
        clock[0] += 40
        return next(snapshots)

    driver.execute_script.side_effect = capture
    with pytest.raises(QuoteUnavailable, match="timeout"):
        PublicGoogleFlightsProvider().collect(target)
    assert min(waits) <= 20
    assert min(call.args[0] for call in driver.set_page_load_timeout.call_args_list) <= 20
    driver.quit.assert_called_once()


def test_reordered_rows_or_changed_first_result_are_not_selected(search_browser):
    data, target, driver, _, detail, select, _, _ = search_browser
    changed = copy.deepcopy(data["search"])
    changed["rows"][0], changed["rows"][1] = changed["rows"][1], changed["rows"][0]
    driver.execute_script.side_effect = [data["search"], changed]
    with pytest.raises(QuoteUnavailable, match="price_disagreement"):
        PublicGoogleFlightsProvider().collect(target)
    detail.click.assert_not_called()
    select.click.assert_not_called()
    driver.quit.assert_called_once()


def test_search_initial_sort_transition_waits_instead_of_selecting(search_browser):
    data, target, driver, _, detail, select, _, _ = search_browser
    changed = copy.deepcopy(data["search"])
    changed["rows"][0], changed["rows"][-1] = changed["rows"][-1], changed["rows"][0]
    driver.execute_script.side_effect = [changed]
    with pytest.raises(QuoteUnavailable, match="timeout"):
        PublicGoogleFlightsProvider().collect(target)
    detail.click.assert_not_called()
    select.click.assert_not_called()
    driver.quit.assert_called_once()


@pytest.fixture
def polling_wait(monkeypatch):
    class PollingWait:
        def __init__(self, browser, timeout):
            self.browser = browser

        def until(self, condition):
            for _ in range(3):
                value = condition(self.browser)
                if value:
                    return value
            raise TimeoutException()

    monkeypatch.setattr(public_browser, "WebDriverWait", PollingWait)


@pytest.mark.parametrize(
    "pending",
    [
        {"matching_options": []},
        {"summary_prices": ["190 US dollars"]},
        {"body": "Getting prices"},
    ],
)
def test_search_waits_for_matching_booking_evidence_without_repeating_selection(
    search_browser, polling_wait, pending
):
    data, target, driver, _, detail, select, _, _ = search_browser
    driver.execute_script.side_effect = [
        data["search"],
        data["search"],
        {**data["booking"], **pending},
        data["booking"],
    ]
    reading = PublicGoogleFlightsProvider(clock=lambda: 42).collect(target)
    assert reading.amount_minor == 19100
    assert reading.observed_offer.segments[0].legs[0].number == "2550"
    assert driver.execute_script.call_count == 4
    detail.click.assert_called_once()
    select.click.assert_called_once()
    driver.get.assert_called_once_with(target["url"])
    driver.quit.assert_called_once()


def test_search_price_change_is_not_recorded_without_agreement_with_results(
    search_browser, polling_wait
):
    data, target, driver, _, _, _, _, _ = search_browser
    repriced = {
        **data["booking"],
        "summary_prices": ["190 US dollars"],
        "matching_options": ["Continue to book with Frontier, Economy for 190 US dollars"],
    }
    driver.execute_script.side_effect = [
        data["search"],
        data["search"],
        repriced,
        repriced,
        repriced,
    ]
    with pytest.raises(QuoteUnavailable, match="timeout"):
        PublicGoogleFlightsProvider().collect(target)
    assert driver.execute_script.call_count == 5
    driver.quit.assert_called_once()


@pytest.mark.parametrize(
    "body,held",
    [
        (
            "Find and book cheap flights private\nKnow when to book with price insights",
            "page=price_insights,home_title chars=0",
        ),
        ("", "page=none chars=0"),
    ],
)
def test_a_search_timeout_names_what_the_page_held_while_opening(
    search_browser, caplog, body, held
):
    _, target, driver, _, _, _, _, _ = search_browser
    driver.find_element.return_value.text = body
    driver.find_elements.side_effect = lambda by, selector: []
    with pytest.raises(QuoteUnavailable, match="timeout"):
        PublicGoogleFlightsProvider().collect(target)
    assert f"Public search timeout phase=search_navigation {held}\n" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize("stuck", ["loading the link", "opening the sort menu"])
def test_a_search_timeout_describes_only_a_page_that_is_still_opening(
    search_browser, caplog, stuck
):
    _, target, driver, _, _, _, _, _ = search_browser
    if stuck == "loading the link":
        driver.get.side_effect = TimeoutException()
    else:
        sort = driver.find_elements("css selector", 'button[aria-label^="Sorted by"]')[0]
        sort.get_attribute.return_value = "Sorted by top flights, Change sort order."
    with pytest.raises(QuoteUnavailable, match="timeout"):
        PublicGoogleFlightsProvider().collect(target)
    assert "Public search timeout phase=search_navigation waiting=page\n" in caplog.text


def test_a_search_timeout_names_what_the_results_lacked(search_browser, polling_wait, caplog):
    data, target, driver, _, _, select, _, _ = search_browser
    # On some routes Google does not say whether its results count Basic fares.
    body = data["search"]["body"].replace("Economy (exclude Basic)", "Economy")
    driver.execute_script.side_effect = None
    driver.execute_script.return_value = {**data["search"], "body": body}
    with pytest.raises(QuoteUnavailable, match="timeout"):
        PublicGoogleFlightsProvider().collect(target)
    line = "Public search timeout phase=search_results waiting=incomplete_trip_context\n"
    assert line in caplog.text
    select.click.assert_not_called()


@pytest.mark.parametrize("phase", ["search_selection", "search_booking"])
def test_a_later_search_timeout_does_not_repeat_what_the_results_lacked(
    search_browser, polling_wait, caplog, phase
):
    data, target, driver, _, _, _, _, _ = search_browser
    loading = {**data["search"], "rows": []}
    driver.execute_script.side_effect = [loading, data["search"], data["search"]]
    driver.find_element.return_value.text = data["search"]["body"]  # No booking page follows.
    shown = driver.find_elements.side_effect
    if phase == "search_selection":
        driver.find_elements.side_effect = lambda by, selector: (
            [] if "Select flight" in selector else shown(by, selector)
        )
    with pytest.raises(QuoteUnavailable, match="timeout"):
        PublicGoogleFlightsProvider().collect(target)
    assert f"Public search timeout phase={phase} waiting=page\n" in caplog.text


@pytest.mark.parametrize(
    "lacking,waiting",
    [
        ({"flight_numbers": []}, "flight_numbers"),
        ({"summary_prices": ["192 US dollars"]}, "price_disagreement"),
    ],
)
def test_a_search_timeout_names_what_the_booking_page_lacked(
    search_browser, polling_wait, caplog, lacking, waiting
):
    data, target, driver, _, _, _, _, _ = search_browser
    booking = {**data["booking"], **lacking}
    driver.execute_script.side_effect = [data["search"], data["search"], *[booking] * 3]
    with pytest.raises(QuoteUnavailable, match="timeout"):
        PublicGoogleFlightsProvider().collect(target)
    assert f"Public search timeout phase=search_booking waiting={waiting}\n" in caplog.text


def test_search_challenge_after_selection_stops_before_booking_capture(search_browser, caplog):
    data, target, driver, _, _, select, _, _ = search_browser

    def challenge_after_selection():
        driver.current_url = data["booking"]["url"]
        driver.find_element.return_value.text = "Our systems detected unusual traffic"

    select.click.side_effect = challenge_after_selection
    with pytest.raises(QuoteUnavailable, match="challenge"):
        PublicGoogleFlightsProvider().collect(target)
    assert driver.execute_script.call_count == 2
    driver.quit.assert_called_once()
    assert (
        "Public search refused code=challenge signal=unusual_traffic phase=search_booking"
        in caplog.text
    )


def test_a_search_can_reopen_its_own_link_before_selection(search_browser, monkeypatch):
    _, target, driver, _, detail, select, _, _ = search_browser
    body, controls = driver.find_element.return_value.text, driver.find_elements.side_effect
    monkeypatch.setattr(public_browser.time, "sleep", lambda _: None)

    def load(url):
        assert url == target["url"]
        if driver.get.call_count == 1:
            driver.find_element.return_value.text = FLIGHTS_HOME
            driver.find_elements.side_effect = lambda *_: []
        else:
            driver.find_element.return_value.text = body
            driver.find_elements.side_effect = controls

    driver.get.side_effect = load
    reading = PublicGoogleFlightsProvider().collect(target)
    assert driver.get.call_count == 2 and reading.amount_minor == 19100
    detail.click.assert_called_once()
    select.click.assert_called_once()


def test_homepage_after_selection_never_replays_a_search_or_accepts_the_row_price(
    search_browser, caplog
):
    data, target, driver, _, _, select, _, _ = search_browser

    def home_after_selection():
        driver.current_url = data["booking"]["url"]
        driver.find_element.return_value.text = FLIGHTS_HOME

    select.click.side_effect = home_after_selection
    with pytest.raises(QuoteUnavailable, match="flights_home"):
        PublicGoogleFlightsProvider().collect(target)
    assert "signal=home_page phase=search_booking" in caplog.text
    assert "private page text" not in caplog.text
    assert driver.execute_script.call_count == 2
    driver.get.assert_called_once_with(target["url"])
    select.click.assert_called_once()


def test_a_booking_page_whose_address_does_not_import_is_an_unexpected_page(search_browser, caplog):
    _, target, driver, _, _, select, _, _ = search_browser

    def elsewhere():
        # A booking page, but its itinerary token does not decode.
        driver.current_url = "https://www.google.com/travel/flights/booking?tfs=AAAA&secret=1"

    select.click.side_effect = elsewhere
    with (
        caplog.at_level("WARNING", logger="fareflare.public_browser"),
        pytest.raises(QuoteUnavailable, match="unexpected_page"),
    ):
        PublicGoogleFlightsProvider(clock=lambda: 42).collect(target)
    assert "Landed address refused check=token_undecodable" in caplog.text
    assert "secret" not in caplog.text
