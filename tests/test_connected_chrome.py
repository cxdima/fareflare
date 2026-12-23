"""A connected Chrome: what it is given to open, what its pages become, and who may use it."""

import json
import logging
import re
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from fareflare import connected_chrome
from fareflare.accounts import CHROME_KEY_SECONDS
from fareflare.api import MAX_REQUEST_BYTES
from fareflare.connected_chrome import ASK_AGAIN_SECONDS, PAGE_BYTES, VERSION
from fareflare.contracts import (
    CHECK_INTERVAL_SECONDS,
    CHROME_INTERVAL_SECONDS,
    CONNECTED_CHROME,
    RETRY_SECONDS,
    CollectionFailure,
    Reading,
)
from fareflare.credentials import Credentials
from fareflare.health import KEY as HEALTH
from fareflare.links import import_link
from fareflare.public_quotes import PageEvidence, verified_reading
from fareflare.service import FAILURE_NOTICE_THRESHOLD, LEASE_SECONDS
from fareflare.store import Document
from fareflare.switches import KEY as SWITCHES
from tests.test_admin import ADMIN, TEMPORARY, env, ready_admin, traveller  # noqa: F401
from tests.test_public_browser import FLIGHTS_HOME

FIXTURES = Path(__file__).parent / "fixtures"


def booking(name="public_booking_usd"):
    return PageEvidence(**json.loads((FIXTURES / f"{name}.json").read_text())["page"])


PAGE = booking()
OTHER = booking("selected_two_adults")


def later(next_check_at=None, wait=ASK_AGAIN_SECONDS, paused=False):
    """The answer to a Chrome that has nothing to open yet."""
    return {
        "check": None,
        "wait_seconds": wait,
        "next_check_at": next_check_at,
        "paused": paused,
        "version": VERSION,
    }


class Chrome:
    """The extension's side of the conversation."""

    def __init__(self, env, key):  # noqa: F811
        self.client = TestClient(env.app, base_url="https://app.example.com")
        self.headers = {"Authorization": "Bearer " + key}

    def post(self, path, body):
        return self.client.post("/v1/chrome/" + path, headers=self.headers, json=body)

    def ask(self, **body):
        response = self.post("checks", body)
        assert response.status_code == 200, response.text
        return response.json()

    def show(self, check, page, last=False):
        body = {"page": asdict(page) if page else None, "last": last}
        return self.post("checks/" + check["id"], body)


@pytest.fixture
def chrome(env):  # noqa: F811
    admin = env.accounts.create_admin(ADMIN, TEMPORARY)["account"]["id"]
    issued = env.accounts.connect_chrome(admin, "My Mac")
    connected = Chrome(env, issued["key"])
    connected.id, connected.admin = issued["id"], admin
    return connected


def watch(env, page=PAGE, tenant="alice", interval=None):  # noqa: F811
    monitor = env.service.create_monitor(
        tenant, page.url, f"watch-{tenant}-{len(page.url)}", interval_seconds=interval
    )
    return SimpleNamespace(
        id=monitor["id"],
        target=monitor["target_id"],
        view=lambda: env.service.get_monitor(tenant, monitor["id"]),
        stored=lambda: env.service.store.get("target:" + monitor["target_id"]),
    )


def worker(env, page=PAGE, *, code=None):  # noqa: F811
    """One run of the worker, priced by ``page`` or failing with ``code``."""
    provider = Mock()
    provider.collect.side_effect = (
        CollectionFailure(code)
        if code
        else lambda target: verified_reading(target, page, env.clock[0])
    )
    return env.service.collect_due(provider)


def test_a_connected_chrome_prices_a_flight_the_worker_cannot(env, chrome):  # noqa: F811
    flight = watch(env)
    assert worker(env, code="challenge")["failed"] == 1
    asked = chrome.ask()
    check = asked["check"]
    assert check["url"] == flight.stored().data["spec"]["url"]
    assert check["flight"] == {"route": "DEN → DFW", "date": "2027-03-14", "numbers": ["UA 414"]}

    answer = chrome.show(check, PAGE)
    assert answer.json() == {"state": "priced", "flight": check["flight"], "price": "$309"}
    view = flight.view()
    assert (view["latest"]["amount_minor"], view["latest"]["fare_name"]) == (30900, "Economy")
    assert view["latest"]["source"] == CONNECTED_CHROME
    assert view["latest"]["evidence"]["identity_verified"] is True
    assert view["collection_status"] == "ready" and view["stale"] is False
    # The worker goes on trying at its own pace, and its next run sends any alert.
    assert view["next_check_at"] == env.clock[0] + CHECK_INTERVAL_SECONDS
    assert env.service.process_events() == 1
    history = env.service.history("alice", flight.id)
    assert [item["source"] for item in history] == [CONNECTED_CHROME]


def test_a_chrome_is_given_only_flights_without_a_recent_price(env, chrome):  # noqa: F811
    assert chrome.ask() == later()
    flight = watch(env)
    assert worker(env)["collected"] == 1
    due = env.clock[0] + CHROME_INTERVAL_SECONDS
    assert chrome.ask() == later(due)
    env.clock[0] = due - 7
    assert chrome.ask() == later(due, wait=7)
    # A worker that gets prices leaves it nothing to open.
    assert worker(env)["collected"] == 1
    env.clock[0] = due
    assert chrome.ask()["next_check_at"] == due - 7 + CHROME_INTERVAL_SECONDS
    env.clock[0] = due - 7 + CHROME_INTERVAL_SECONDS
    assert chrome.ask()["check"]["id"].startswith(flight.target)


def test_a_flight_checked_less_often_is_opened_less_often(env, chrome):  # noqa: F811
    env.service.create_monitor("alice", PAGE.url, "every-two-hours", interval_seconds=7200)
    assert chrome.show(chrome.ask()["check"], PAGE).json()["state"] == "priced"
    assert chrome.ask()["next_check_at"] == env.clock[0] + 7200


def test_the_flight_waiting_longest_comes_first_and_each_is_given_once(env, chrome):  # noqa: F811
    first, second = watch(env), watch(env, OTHER)
    assert worker(env, code="timeout")["failed"] == 2
    env.clock[0] += 1
    given = [chrome.ask()["check"], chrome.ask()["check"]]
    assert {check["id"].split(".")[0] for check in given} == {first.target, second.target}
    assert chrome.ask()["check"] is None
    # One that never reports back is not opened again before the usual wait.
    env.clock[0] += RETRY_SECONDS - 1
    assert chrome.ask() == later(env.clock[0] + 1, wait=1)
    env.clock[0] += 1
    assert chrome.ask()["check"]


def test_however_often_a_person_asks_the_flight_waiting_longest_comes_first(env, chrome):  # noqa: F811
    """After each human check the person answers it and asks again, as the guide says."""
    names = ("public_booking_usd", "selected_two_adults", "booking_without_basic")
    pages = {import_link(booking(name).url)["id"]: booking(name) for name in names}
    assert len({watch(env, page).target for page in pages.values()}) == 3
    priced = []
    for _ in range(6):
        env.clock[0] += 60
        given = chrome.ask(now=True)["check"]
        name = given["id"].split(".")[0]
        assert chrome.show(given, pages[name]).json()["state"] == "priced"
        priced.append(name)
    assert sorted(priced[:3]) == sorted(pages) and priced[3:] == priced[:3]


def test_the_extension_opens_every_chosen_flight_it_is_given(env, chrome):  # noqa: F811
    script = Path(connected_chrome.__file__).with_name("chrome_extension") / "background.js"
    (start,) = re.findall(r"^const FLIGHT = '(.+)';$", script.read_text(), re.MULTILINE)
    for page in (PAGE, OTHER, booking("selected_roundtrip")):
        watch(env, page)
        assert chrome.ask()["check"]["url"].startswith(start)


def test_a_page_is_read_again_until_its_price_appears(env, chrome):  # noqa: F811
    flight = watch(env)
    check = chrome.ask()["check"]
    for page in (
        replace(PAGE, body="Loading", flight_numbers=[], selected_text=""),
        replace(PAGE, summary_prices=[]),
        replace(PAGE, body="Getting prices"),
    ):
        assert chrome.show(check, page).json() == {"state": "reading"}
        assert flight.view()["latest"] is None
        env.clock[0] += 5
    assert chrome.show(check, PAGE).json()["state"] == "priced"
    assert flight.view()["latest"]["observed_at"] == env.clock[0]


@pytest.mark.parametrize(
    "page,reason,rests",
    [
        (None, "the page took too long to load", False),
        (
            replace(PAGE, body="Loading", flight_numbers=[]),
            "the page took too long to load",
            False,
        ),
        (
            replace(PAGE, body=FLIGHTS_HOME, flight_numbers=[]),
            "Google Flights showed its home page instead of the trip",
            True,
        ),
        (
            replace(PAGE, body="Oops, something went wrong. Reload", flight_numbers=[]),
            "Google Flights showed an error page",
            True,
        ),
    ],
)
def test_a_page_that_never_shows_its_price_fails_when_chrome_stops_waiting(
    env,  # noqa: F811
    chrome,
    page,
    reason,
    rests,
):
    flight = watch(env)
    worker(env, code="challenge")
    before = flight.stored()
    check = chrome.ask()["check"]
    if page:
        assert chrome.show(check, page).json() == {"state": "reading"}
    env.clock[0] += 45
    assert chrome.show(check, page, last=True).json() == {
        "state": "failed",
        "flight": check["flight"],
        "reason": reason,
        "refused": rests,
    }
    # The worker's schedule, failures and notices are exactly as they were.
    after = flight.stored()
    assert after.due == before.due and after.partition == before.partition
    assert (after.data["failures"], after.data["last_error"]) == (1, "challenge")
    assert after.data["lease_until"] == 0
    asked = chrome.ask()
    assert asked["check"] is None
    assert asked["next_check_at"] == env.clock[0] + RETRY_SECONDS - (0 if rests else 45)


@pytest.mark.parametrize(
    "page,reason",
    [
        ({"url": "https://www.google.com/sorry/index"}, "Google asked for a human check"),
        (
            {"url": PAGE.url, "body": "Our systems have detected unusual traffic"},
            "Google asked for a human check",
        ),
        ({"url": "https://consent.google.com/m"}, "Google asked for a consent choice"),
    ],
)
def test_a_refusal_ends_the_check_and_rests_this_chrome_until_a_person_asks(
    env,  # noqa: F811
    chrome,
    page,
    reason,
):
    watch(env)
    watch(env, OTHER)
    check = chrome.ask()["check"]
    # The extension tells of such a page by its address alone.
    answer = chrome.post("checks/" + check["id"], {"page": page, "last": False}).json()
    assert (answer["state"], answer["reason"], answer["refused"]) == ("failed", reason, True)
    # The other flight is due, but Google is left alone for a while.
    assert chrome.ask() == later(env.clock[0] + RETRY_SECONDS)
    env.clock[0] += 1
    assert chrome.ask(now=True)["check"]


def test_asking_now_makes_every_flight_due_once(env, chrome):  # noqa: F811
    watch(env)
    watch(env, OTHER)
    pages = {import_link(page.url)["id"]: page for page in (PAGE, OTHER)}

    def check(**body):
        given = chrome.ask(**body)["check"]
        if given:
            page = pages[given["id"].split(".")[0]]
            assert chrome.show(given, page).json()["state"] == "priced"
        return given and given["id"].split(".")[0]

    assert {check(), check()} == set(pages)
    env.clock[0] += 60
    assert check() is None
    assert {check(now=True), check()} == set(pages)
    assert check() is None
    env.clock[0] += 60
    assert check() is None


@pytest.mark.parametrize(
    "change,state",
    [
        ({"flight_numbers": ["UA 415"]}, "failed"),
        ({"departure_dates": ["2027-03-15"]}, "failed"),
        ({"url": "https://www.google.com/search?q=flights"}, "failed"),
        ({"url": "https://flights.example.com/travel/flights"}, "failed"),
        ({"url": "http://www.google.com/travel/flights/booking"}, "failed"),
        ({"summary_prices": ["1 US dollars"]}, "reading"),
        ({"url": OTHER.url}, "failed"),
    ],
)
def test_a_page_of_something_else_is_never_a_price(env, chrome, change, state):  # noqa: F811
    flight = watch(env)
    answer = chrome.show(chrome.ask()["check"], replace(PAGE, **change)).json()
    assert answer["state"] == state
    assert flight.view()["latest"] is None


def test_a_page_the_extension_may_not_see_is_not_called_slow(env, chrome):  # noqa: F811
    watch(env)
    check = chrome.ask()["check"]
    answer = chrome.post("checks/" + check["id"], {"page": {"url": ""}, "last": True}).json()
    assert answer["reason"] == "Google opened something other than the flight"
    assert (answer["state"], answer["refused"]) == ("failed", False)


def test_a_flight_is_with_one_browser_at_a_time(env, chrome):  # noqa: F811
    flight = watch(env)
    check = chrome.ask()["check"]
    env.clock[0] += 1
    assert worker(env) == {"collected": 0, "failed": 0, "skipped": 1}
    # Past its lease the check is over, and the flight is the worker's again.
    env.clock[0] += LEASE_SECONDS
    assert chrome.show(check, PAGE).status_code == 409
    assert worker(env)["collected"] == 1
    assert chrome.show(check, PAGE, last=True).status_code == 409
    assert flight.view()["latest"]["source"] != CONNECTED_CHROME

    env.clock[0] += CHROME_INTERVAL_SECONDS
    taken = flight.stored()
    env.service.store.commit(
        [taken.update({**taken.data, "lease_token": "worker", "lease_until": env.clock[0] + 9})]
    )
    assert chrome.ask() == later()
    for made_up in (flight.target, flight.target + ".", flight.target + ".other", "x.worker"):
        assert chrome.show({"id": made_up}, PAGE).status_code == 409


@pytest.mark.parametrize("times", [1, 3])
def test_someone_joining_the_flight_meanwhile_rarely_costs_its_price(
    env,  # noqa: F811
    chrome,
    monkeypatch,
    times,
):
    flight = watch(env)
    check = chrome.ask()["check"]
    commit, joined = env.service.store.commit, []

    def crowded(documents):
        if len(joined) < times and any(d.key.startswith("observation:") for d in documents):
            joined.append(f"joined-{len(joined)}")
            env.service.create_monitor(joined[-1], PAGE.url, joined[-1])
        commit(documents)

    monkeypatch.setattr(env.service.store, "commit", crowded)
    answer = chrome.show(check, PAGE)
    assert len(joined) == times
    if times == 3:  # A flight that will not hold still is left for its next check.
        assert answer.status_code == 409 and flight.view()["latest"] is None
        return
    assert answer.json()["state"] == "priced"
    monitors = env.service.monitors_page("joined-0")["items"]
    assert [m["latest"]["amount_minor"] for m in monitors] == [30900]


def test_paused_checks_and_flights_nobody_needs_are_not_opened(env, chrome):  # noqa: F811
    flight = watch(env)
    env.service.store.commit([Document(SWITCHES, "configuration", {"collection_paused": True})])
    assert chrome.ask(now=True) == later(paused=True)
    switches = env.service.store.get(SWITCHES)
    env.service.store.commit([switches.update({"collection_paused": False})])
    env.service._transition_status("alice", flight.id, "paused")
    assert chrome.ask()["check"] is None
    env.service._transition_status("alice", flight.id, "active")
    env.clock[0] = 1804982400 + 3 * 86400  # Days after 2027-03-14.
    assert chrome.ask()["check"] is None


def test_a_connected_chromes_price_stays_current_for_its_own_interval(env, chrome):  # noqa: F811
    flight = watch(env)
    chrome.show(chrome.ask()["check"], PAGE)
    env.clock[0] += CHECK_INTERVAL_SECONDS
    assert worker(env, code="challenge")["failed"] == 1

    def told():
        view = flight.view()
        return [view[name] for name in ("stale", "collection_status", "collection_failures")]

    # The worker's failures are told only once they have cost someone a price.
    env.clock[0] += 2 * CHROME_INTERVAL_SECONDS - CHECK_INTERVAL_SECONDS
    assert told() == [False, "ready", 0] and flight.view()["last_error"] is None
    assert flight.stored().data["last_error"] == "challenge"
    env.clock[0] += 1
    assert told() == [True, "retrying", 1] and flight.view()["last_error"] == "challenge"


def test_the_history_tells_how_long_each_browsers_price_lasts(env, chrome):  # noqa: F811
    client, _, tenant = traveller(env)
    flight = watch(env, tenant=tenant)
    assert worker(env)["collected"] == 1
    env.clock[0] += CHROME_INTERVAL_SECONDS
    chrome.show(chrome.ask()["check"], PAGE)
    history = client.get(f"/v1/monitors/{flight.id}/history").json()["items"]
    assert [item["lasts_seconds"] for item in history] == [
        CHROME_INTERVAL_SECONDS,
        CHECK_INTERVAL_SECONDS,
    ]


def test_a_flight_the_worker_cannot_read_stays_stopped_after_a_price_from_chrome(env, chrome):  # noqa: F811
    flight = watch(env)
    chrome.show(chrome.ask()["check"], PAGE)
    env.clock[0] += CHECK_INTERVAL_SECONDS
    assert worker(env, code="unsupported_itinerary")["failed"] == 1
    view = flight.view()
    assert (view["collection_status"], view["last_error"]) == ("blocked", "unsupported_itinerary")
    env.clock[0] += CHROME_INTERVAL_SECONDS
    assert chrome.ask() == later()


def test_two_prices_in_a_row_from_chrome_end_the_incident_while_the_worker_still_fails(
    env,  # noqa: F811
    chrome,
):
    service, clock = env.service, env.clock
    service.set_preferences("alice", diagnostics=True)
    flight = watch(env)

    def notices():
        return [document.data["kind"] for document in service.store.query("notices_pending")]

    def fail(times):
        for _ in range(times):
            assert worker(env, code="timeout")["failed"] == 1
            clock[0] = flight.stored().due

    fail(FAILURE_NOTICE_THRESHOLD)
    assert notices() == ["collection_failing"]
    chrome.show(chrome.ask()["check"], PAGE)
    assert notices() == ["collection_failing"]  # One price is not yet a recovery.
    clock[0] += CHECK_INTERVAL_SECONDS
    fail(2)
    chrome.show(chrome.ask()["check"], PAGE)
    assert sorted(notices()) == ["collection_failing", "collection_recovered"]
    clock[0] += CHECK_INTERVAL_SECONDS
    fail(2)
    chrome.show(chrome.ask()["check"], PAGE)
    assert len(notices()) == 2


def test_an_old_price_from_chrome_is_not_the_one_before(env, chrome):  # noqa: F811
    """A Mac that was asleep all night starts counting again."""
    service, clock = env.service, env.clock
    service.set_preferences("alice", diagnostics=True)
    flight = watch(env)
    chrome.show(chrome.ask()["check"], PAGE)
    clock[0] += CHECK_INTERVAL_SECONDS
    for _ in range(FAILURE_NOTICE_THRESHOLD):
        worker(env, code="timeout")
        clock[0] = flight.stored().due
    chrome.show(chrome.ask()["check"], PAGE)
    assert [d.data["kind"] for d in service.store.query("notices_pending")] == [
        "collection_failing"
    ]


def test_a_warning_that_a_price_overtook_is_given_when_the_trouble_goes_on(env, chrome):  # noqa: F811
    service, clock, said = env.service, env.clock, []
    sink = SimpleNamespace(notify=lambda notice: said.append(notice["kind"]) or True)
    service.set_preferences("alice", diagnostics=True)
    service.set_preferences("bob", diagnostics=True)
    flight = watch(env)
    watch(env, tenant="bob")

    def fail(times):
        for _ in range(times):
            clock[0] = max(clock[0], flight.stored().due)
            assert worker(env, code="timeout")["failed"] == 1

    fail(FAILURE_NOTICE_THRESHOLD)
    chrome.show(chrome.ask()["check"], PAGE)
    service.deliver_notices(sink)
    assert said == [] and "failure_noticed" not in flight.stored().data
    # The Mac goes to sleep, and Google goes on refusing the worker.
    fail(2 * FAILURE_NOTICE_THRESHOLD)
    service.deliver_notices(sink)
    assert said == ["collection_failing"] * 2
    for _ in range(2):
        chrome.show(chrome.ask()["check"], PAGE)
        clock[0] += CHROME_INTERVAL_SECONDS
    service.deliver_notices(sink)
    assert said[2:] == ["collection_recovered"] * 2


def test_a_warning_about_the_worker_waits_until_chromes_price_is_old(env, chrome):  # noqa: F811
    """Checked every four hours, a flight can fail five times before anyone misses a price."""
    service, clock = env.service, env.clock
    service.set_preferences("alice", diagnostics=True)
    flight = watch(env, interval=4 * 3600)
    chrome.show(chrome.ask()["check"], PAGE)
    priced = clock[0]

    def fail_until(moment):
        while flight.stored().due <= moment:
            clock[0] = flight.stored().due
            assert worker(env, code="timeout")["failed"] == 1
        return [document.data["failures"] for document in service.store.query("notices_pending")]

    assert fail_until(priced + 2 * 4 * 3600) == []
    failures = flight.stored().data["failures"]
    assert failures > FAILURE_NOTICE_THRESHOLD
    assert fail_until(clock[0] + 3 * RETRY_SECONDS) == [failures + 1]  # And only once.


def test_a_fault_in_reading_a_page_becomes_a_code_and_says_nothing_else(
    env,  # noqa: F811
    chrome,
    monkeypatch,
    caplog,
):
    watch(env)
    check = chrome.ask()["check"]
    monkeypatch.setattr(
        connected_chrome, "booking_price", Mock(side_effect=KeyError("DEN to DFW on Sunday"))
    )
    with caplog.at_level(logging.WARNING):
        answer = chrome.show(check, PAGE).json()
    assert answer["reason"] == "the fare could not be verified"
    assert "code=collection_failed" in caplog.text and "KeyError" in caplog.text
    assert "Sunday" not in caplog.text


def test_a_timeout_is_logged_by_what_the_page_held_never_by_its_words(
    env,  # noqa: F811
    chrome,
    caplog,
):
    watch(env)
    page = replace(PAGE, body="Loading results. Denver to Dallas", flight_numbers=[])
    with caplog.at_level(logging.WARNING):
        chrome.show(chrome.ask()["check"], page, last=True)
    assert "Connected Chrome timeout page=loading chars=0" in caplog.text
    assert "code=timeout" in caplog.text and "Denver" not in caplog.text


def test_its_checks_count_in_the_services_health(env, chrome):  # noqa: F811
    watch(env)
    chrome.show(chrome.ask()["check"], None, last=True)
    assert chrome.client.get("/health").json()["last_worker_at"] is None
    env.clock[0] += RETRY_SECONDS
    chrome.show(chrome.ask()["check"], PAGE)
    hours = env.service.store.get(HEALTH).data["hours"]
    assert {
        name: sum(h.get(name, 0) for h in hours.values()) for name in ("collected", "failed")
    } == {
        "collected": 1,
        "failed": 1,
    }


@pytest.mark.parametrize(
    "body,status",
    [
        ({"last": True}, 422),
        ({"page": None}, 422),
        ({"page": "text", "last": False}, 422),
        ({"page": {"url": 1}, "last": False}, 422),
        ({"page": {**asdict(PAGE), "flight_numbers": [{"$gt": ""}]}, "last": False}, 422),
        ({"page": {**asdict(PAGE), "offers": [{"label": "x"}]}, "last": False}, 422),
        ({"page": {**asdict(PAGE), "body": "x" * PAGE_BYTES}, "last": False}, 413),
    ],
)
def test_a_malformed_page_is_refused_and_the_check_goes_on(env, chrome, body, status):  # noqa: F811
    watch(env)
    check = chrome.ask()["check"]
    assert chrome.post("checks/" + check["id"], body).status_code == status
    assert chrome.show(check, PAGE).json()["state"] == "priced"


@pytest.mark.parametrize("fare", ["Eco\ud800", "Economy. Rebook at example.com/x"])
def test_a_page_cannot_put_broken_text_or_a_link_before_people(env, chrome, fare):  # noqa: F811
    client, _, tenant = traveller(env)
    watch(env, tenant=tenant)
    label = f"Continue to book with United, {fare} for 309 US dollars"
    body = json.dumps({"page": asdict(replace(PAGE, matching_options=[label])), "last": False})
    headers = {**chrome.headers, "Content-Type": "application/json"}
    path = "/v1/chrome/checks/" + chrome.ask()["check"]["id"]
    assert chrome.client.post(path, headers=headers, content=body).json()["state"] == "priced"
    shown = client.get("/v1/monitors")
    assert shown.status_code == 200 and shown.json()["items"][0]["latest"]["fare_name"] is None


def test_a_page_with_many_sellers_fits(env, chrome):  # noqa: F811
    watch(env)
    offer = {"label": "Continue to book with Expedia for 312 US dollars", "button": "Continue"}
    page = replace(PAGE, offers=[offer] * 500)
    assert len(json.dumps(asdict(page))) > 2 * MAX_REQUEST_BYTES
    assert chrome.show(chrome.ask()["check"], page).json()["state"] == "priced"


# --- Who may connect one --------------------------------------------------------------


def test_a_chromes_key_opens_nothing_else_and_nothing_else_opens_its_door(env, chrome):  # noqa: F811
    watch(env)
    key = chrome.headers["Authorization"].removeprefix("Bearer ")
    for path in ("/v1/monitors", "/v1/account", "/v1/api-keys", "/v1/admin/overview"):
        assert chrome.client.get(path, headers=chrome.headers).status_code == 401
    # This is also how an older release would look the key up, should one be put back.
    credentials = Credentials(env.service.store, lambda: env.clock[0])
    for guess in (key, "chrome:" + key):
        assert env.accounts.authenticate_api_key(guess) is None
        assert credentials.authenticate(guess) is None
    assert env.accounts.list_api_keys(chrome.admin)["items"] == []

    ordinary = env.accounts.issue_api_key(chrome.admin, "script")["api_key"]
    assert env.accounts.authenticate_api_key(ordinary) == chrome.admin
    for headers in ({}, {"Authorization": "Bearer " + ordinary}, {"Authorization": key}):
        refused = chrome.client.post("/v1/chrome/checks", headers=headers, json={})
        assert refused.status_code == 401
        assert refused.json() == {"detail": "Connect this Chrome again"}


def test_only_an_admin_connects_a_chrome_and_names_it(env, chrome):  # noqa: F811
    _, _, tenant = traveller(env)
    for owner, name in [(tenant, "Mine"), *((chrome.admin, n) for n in (" ", "x" * 81, "a\nb"))]:
        with pytest.raises(ValueError, match="An admin connects a Chrome"):
            env.accounts.connect_chrome(owner, name)
    assert [item.key for _, item in env.accounts.chromes()] == ["chrome:" + chrome.id]


def test_connecting_and_disconnecting_hold_while_the_account_changes(
    env,  # noqa: F811
    chrome,
    monkeypatch,
):
    commit, changes = env.service.store.commit, []

    def contended(documents):
        if changes:
            change = changes.pop()
            change()
        commit(documents)

    monkeypatch.setattr(env.service.store, "commit", contended)
    changes.append(lambda: env.accounts.issue_api_key(chrome.admin, "script"))
    second = Chrome(env, env.accounts.connect_chrome(chrome.admin, "Mini")["key"])
    changes.append(lambda: env.accounts.issue_api_key(chrome.admin, "another"))
    assert env.accounts.disconnect_chrome(chrome.id).data["name"] == "My Mac"
    assert chrome.post("checks", {}).status_code == 401 and second.ask() == later()
    assert env.accounts.disconnect_chrome(chrome.id) is None
    assert env.accounts.disconnect_chrome("../" + chrome.id) is None
    # One who stops being an admin at that very moment connects nothing.
    changes.append(lambda: env.accounts.set_admin(ADMIN, False))
    with pytest.raises(ValueError, match="An admin connects a Chrome"):
        env.accounts.connect_chrome(chrome.admin, "Too late")
    env.accounts.set_admin(ADMIN, True)
    assert env.accounts.chromes() == [] and second.post("checks", {}).status_code == 401
    # Nor is there anything left to disconnect when the role ends first.
    third = env.accounts.connect_chrome(chrome.admin, "Studio")
    changes.append(lambda: env.accounts.set_admin(ADMIN, False))
    env.accounts.disconnect_chrome(third["id"])
    assert not changes and Chrome(env, third["key"]).post("checks", {}).status_code == 401


@pytest.mark.parametrize(
    "end", ["disconnect", "expire", "sign out", "suspend", "demote", "demote with an older release"]
)
def test_a_chrome_stops_when_its_key_or_its_admin_does(env, chrome, end):  # noqa: F811
    watch(env)
    check = chrome.ask()["check"]
    if end == "disconnect":
        env.accounts.disconnect_chrome(chrome.id)
    elif end == "expire":
        env.clock[0] += CHROME_KEY_SECONDS
    elif end == "sign out":
        env.accounts.revoke_access(chrome.admin)
    elif end == "suspend":
        env.accounts.suspend(chrome.admin, "left the team")
        env.accounts.reactivate(chrome.admin)  # The account comes back; the Chrome does not.
    elif end == "demote with an older release":  # It has never heard of Chromes.
        account = env.accounts.store.get("account:" + chrome.admin)
        data = {name: value for name, value in account.data.items() if name != "role"}
        env.accounts.store.commit([account.update(data)])
    else:
        env.accounts.set_admin(ADMIN, False)
        env.accounts.set_admin(ADMIN, True)
    assert chrome.post("checks", {}).status_code == 401
    assert chrome.show(check, PAGE).status_code == 401
    assert env.accounts.chromes() == []


def test_an_admin_connects_sees_and_disconnects_a_chrome(env):  # noqa: F811
    admin, csrf, _ = ready_admin(env)
    assert admin.get("/v1/admin/chromes").json() == {"items": []}
    assert admin.post("/v1/admin/chromes", json={"name": "My Mac"}).status_code == 403
    made = admin.post("/v1/admin/chromes", headers=csrf, json={"name": " My Mac "})
    assert made.status_code == 201
    chrome = Chrome(env, made.json()["key"])
    listed = {
        "id": made.json()["id"],
        "name": "My Mac",
        "admin": ADMIN,
        "created_at": env.clock[0],
        "expires_at": env.clock[0] + CHROME_KEY_SECONDS,
        "seen_at": None,
        "priced_at": None,
        "problem": None,
    }
    assert admin.get("/v1/admin/chromes").json() == {"items": [listed]}

    watch(env)
    env.clock[0] += 60
    chrome.show(chrome.ask()["check"], None, last=True)
    env.clock[0] += RETRY_SECONDS
    seen = {"seen_at": env.clock[0] - RETRY_SECONDS, "problem": "the page took too long to load"}
    assert admin.get("/v1/admin/chromes").json()["items"] == [{**listed, **seen}]
    chrome.show(chrome.ask()["check"], PAGE)
    priced = {"seen_at": env.clock[0], "priced_at": env.clock[0], "problem": None}
    assert admin.get("/v1/admin/chromes").json()["items"] == [{**listed, **priced}]

    path = "/v1/admin/chromes/" + made.json()["id"]
    assert admin.delete(path, headers=csrf).json() == {"disconnected": True}
    assert admin.delete(path, headers=csrf).status_code == 404
    assert admin.get("/v1/admin/chromes").json() == {"items": []}
    assert chrome.post("checks", {}).status_code == 401
    entries = admin.get("/v1/admin/audit").json()["items"]
    assert [(entry["action"], entry["detail"]) for entry in entries[:2]] == [
        ("disconnect-chrome", {"name": "My Mac"}),
        ("connect-chrome", {"name": "My Mac"}),
    ]
    assert made.json()["key"] not in json.dumps(entries)


def test_only_admins_reach_the_list_of_chromes(env):  # noqa: F811
    client, csrf, _ = traveller(env)
    assert client.get("/v1/admin/chromes").status_code == 404
    made = client.post("/v1/admin/chromes", headers=csrf, json={"name": "Mine"})
    assert made.status_code == 404
    assert "/v1/chrome/checks" not in json.dumps(client.get("/openapi.json").json())


def test_a_reading_from_anywhere_else_keeps_its_own_source(env):  # noqa: F811
    flight = watch(env)
    provider = Mock()
    provider.collect.side_effect = lambda target: Reading(
        flight.target, 30000, "USD", env.clock[0], "test-fixture"
    )
    assert env.service.collect_due(provider)["collected"] == 1
    env.clock[0] += 2 * CHECK_INTERVAL_SECONDS + 1
    assert flight.view()["stale"] is True
