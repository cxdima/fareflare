"""Which source checks a flight, and how the two share a worker run."""

import inspect
import json
import random
from copy import deepcopy
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from fareflare.collection_limits import collection_limit, pause
from fareflare.contracts import (
    CHECK_INTERVAL_SECONDS,
    MAY_BE_BASIC,
    RETRY_SECONDS,
    CollectionFailure,
    Reading,
)
from fareflare.domain import AlertPolicy
from fareflare.health import record_run, status_report
from fareflare.links import import_link
from fareflare.skiplagged import SEARCH_SECONDS, SkiplaggedFares
from fareflare.sources import (
    ASK_AGAIN_AT,
    ASK_AGAIN_SECONDS,
    GOOGLE,
    SKIPLAGGED,
    search_of,
    source_of,
)
from fareflare.worker import BROWSER_SECONDS, FARE_SECONDS, Worker
from tests.test_links import change_token
from tests.test_skiplagged import Search, flight, link, replied, without_basic

ONE_WAY, IN_YEN, RETURN = link(), link(currency="JPY"), link(back=True)
ROUTE = json.loads((Path(__file__).parent / "fixtures/search_nonstop_oneway_usd.json").read_text())
DAYS = [f"2027-03-{day}" for day in range(14, 28)]
SEARCHES = [link(day=day) for day in DAYS]  # No two of these flights share a search.
NOT_LISTED = CollectionFailure(CollectionFailure.NOT_LISTED)


def limited(seconds):
    """What a search raises when Skiplagged's limit is reached: every flight has to wait."""
    failure = CollectionFailure("source_limit")
    failure.wait_seconds = seconds
    return failure


class Prices:
    """A source that answers with ``amount``, or with the failure put in its place.

    ``age`` is how long before the check it read that price, when it says so.
    """

    def __init__(self, clock, name, amount, note=None, age=None):
        self.clock, self.name, self.amount, self.note, self.age = clock, name, amount, note, age
        self.asked = []

    def collect(self, target):
        self.asked.append(target["id"])
        if isinstance(self.amount, Exception):
            raise self.amount
        return Reading(
            target["id"],
            self.amount,
            target["currency"],
            self.clock[0],
            self.name,
            price_basis="total",
            fare_note=self.note,
            priced_at=None if self.age is None else self.clock[0] - self.age,
        )


@pytest.fixture
def fares(clock):
    return Prices(clock, SKIPLAGGED.name, 19200)


@pytest.fixture
def browser(clock):
    return Prices(clock, "google-flights-public", 24200)


@pytest.fixture
def run(service, clock, fares, browser):
    """One scheduled run ``after`` seconds; returns what the worker reports."""
    worker = Worker(service, browser, monotonic=lambda: 0, fares=fares)

    def tick(after=0):
        clock[0] += after
        return worker.tick(max_targets=5, period_seconds=60)

    return tick


def target_of(service, monitor):
    return service.store.get("target:" + monitor["target_id"])


def test_each_flight_has_one_source():
    def source(url, **stored):
        return source_of({"spec": import_link(url, allow_search=True), **stored})

    assert source(ONE_WAY) == source(link(adults=2)) == SKIPLAGGED
    assert source(without_basic(ONE_WAY)) == SKIPLAGGED
    assert source(IN_YEN) == source(RETURN) == source(ROUTE["search"]["url"]) == GOOGLE
    # Skiplagged had no price for the flight. It stays Google's until it has one, also
    # when it is time to ask again.
    assert source(ONE_WAY, **{ASK_AGAIN_AT: 1}) == GOOGLE


@pytest.mark.parametrize(
    "ask",
    [
        lambda message: setattr(message, "bags", b"\x10\x01"),
        lambda message: setattr(message, "hide_separate_tickets", 1),
        # Field 60 is not one Fareflare knows.
        lambda message: message.MergeFromString(b"\xe0\x03\x01"),
        None,
    ],
)
def test_a_link_that_asks_for_more_than_the_search_can_be_told_is_google_s(ask):
    url = change_token(ONE_WAY, ask) if ask else ONE_WAY + "&fares=refundable"
    more = import_link(url)
    assert more["id"] != import_link(ONE_WAY)["id"]
    assert source_of({"spec": more}) == GOOGLE
    # It would price the flight without the bag, say, so it is never asked.
    search = Search(flight())
    with pytest.raises(CollectionFailure, match="unsupported_itinerary"):
        SkiplaggedFares(httpx.MockTransport(search)).collect(more)
    assert search.requests == []


def test_one_run_asks_each_source_for_its_own_flights(service, run, fares, browser):
    plain = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    yen = service.create_monitor("alice", IN_YEN, "priced-in-yen")
    back = service.create_monitor("bob", RETURN, "round-trip")
    result = run()
    assert result["collected"] == 3 and result["failure_codes"] == {}
    assert fares.asked == [plain["target_id"]]
    assert sorted(browser.asked) == sorted([yen["target_id"], back["target_id"]])
    assert service.get_monitor("alice", plain["id"])["latest"]["source"] == "skiplagged"
    assert service.get_monitor("alice", yen["id"])["latest"]["source"] == "google-flights-public"


def test_google_is_asked_less_often_than_skiplagged(service, run, fares, browser):
    plain = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    yen = service.create_monitor("alice", IN_YEN, "priced-in-yen")
    slow = service.create_monitor("alice", SEARCHES[1], "slower-flight", interval_seconds=1800)
    for _ in range(31):
        run(after=60)
    assert fares.asked.count(plain["target_id"]) == 6 and fares.asked.count(slow["target_id"]) == 2
    assert browser.asked == [yen["target_id"]] * 4
    # Everyone is told how often the flight is really checked.
    views = {item["id"]: item for item in service.current_monitors("alice")}
    assert [views[item["id"]]["interval_seconds"] for item in (plain, yen, slow)] == [
        360,
        600,
        1800,
    ]
    assert not any(view["stale"] for view in views.values())


def test_a_failed_search_waits_for_the_next_one_and_a_failed_page_waits_longer(
    service, clock, run, fares, browser
):
    fares.amount, browser.amount = CollectionFailure("timeout"), CollectionFailure("timeout")
    plain = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    yen = service.create_monitor("alice", IN_YEN, "priced-in-yen")
    assert run()["failure_codes"] == {"timeout": 2}
    assert target_of(service, plain).due == clock[0] + CHECK_INTERVAL_SECONDS
    assert target_of(service, yen).due == clock[0] + RETRY_SECONDS
    # However often it fails, only an answer without the flight moves it to Google.
    for _ in range(5):
        run(after=CHECK_INTERVAL_SECONDS)
    assert len(fares.asked) == 6 and plain["target_id"] not in browser.asked
    assert target_of(service, plain).data["failures"] == 6


def test_google_prices_a_flight_skiplagged_does_not_list_in_the_same_run(
    service, clock, run, fares, browser
):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    fares.amount = NOT_LISTED
    result = run()
    # Nothing failed: the flight was checked where it is listed.
    assert (result["collected"], result["failed"], result["failure_codes"]) == (1, 0, {})
    view = service.get_monitor("alice", monitor["id"])
    assert view["latest"]["amount_minor"] == 24200 and view["collection_failures"] == 0
    assert view["interval_seconds"] == GOOGLE.interval_seconds
    start, asked = clock[0], []
    for _ in range(125):
        before = len(fares.asked)
        run(after=60)
        if len(fares.asked) > before:
            asked.append(clock[0] - start)
    # Skiplagged is asked again every hour, which never costs the flight a check.
    assert asked == [ASK_AGAIN_SECONDS, 2 * ASK_AGAIN_SECONDS]
    assert len(browser.asked) == 13
    assert service.store.query("notices_pending") == []


@pytest.mark.parametrize("trouble", ["down", "paused"])
def test_a_flight_is_google_s_until_skiplagged_prices_it(
    service, clock, run, fares, browser, trouble
):
    monitor = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    fares.amount = NOT_LISTED
    run()
    # Skiplagged is in trouble when the hour is over, and for two hours more.
    fares.amount = CollectionFailure("timeout")
    if trouble == "paused":
        # Another flight's search reached the limit, so this one's turn is not even used.
        pause(service.store, SKIPLAGGED, clock[0] + 3 * 3600 + 1)
    for _ in range(18):
        result = run(after=GOOGLE.interval_seconds)
        assert (result["collected"], result["failed"]) == (1, 0)
    assert len(browser.asked) == 19 and len(fares.asked) == (4 if trouble == "down" else 1)
    view = service.get_monitor("alice", monitor["id"])
    assert view["collection_failures"] == 0 and not view["stale"]
    assert view["interval_seconds"] == GOOGLE.interval_seconds
    # An answer with a price takes the flight back.
    fares.amount = 18900
    clock[0] += 2 * 3600
    run()
    view = service.get_monitor("alice", monitor["id"])
    assert view["latest"]["source"] == "skiplagged" and len(browser.asked) == 19
    assert view["interval_seconds"] == CHECK_INTERVAL_SECONDS
    assert ASK_AGAIN_AT not in target_of(service, monitor).data


def test_a_flight_passed_on_keeps_its_place_in_line(service, clock, fares, browser):
    waiting = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    due = target_of(service, waiting).due
    clock[0] += 3000
    fares.amount = NOT_LISTED
    service.collect_batch(fares, source=SKIPLAGGED)
    # Google may be checking one flight every 15 minutes: the longest wait goes first.
    assert target_of(service, waiting).due == due


def test_a_flight_skiplagged_priced_before_may_be_missing_from_an_answer(
    service, clock, run, fares, browser
):
    monitor = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    run()
    fares.amount = NOT_LISTED
    for failures in (1, 2):
        assert run(after=CHECK_INTERVAL_SECONDS)["failure_codes"] == {"not_listed": 1}
        assert target_of(service, monitor).data["failures"] == failures and browser.asked == []
    # One good answer starts the count again.
    fares.amount = 19200
    assert run(after=CHECK_INTERVAL_SECONDS)["collected"] == 1
    fares.amount = NOT_LISTED
    run(after=CHECK_INTERVAL_SECONDS)
    run(after=CHECK_INTERVAL_SECONDS)
    assert browser.asked == []
    third = run(after=CHECK_INTERVAL_SECONDS)
    assert third["collected"] == 1 and third["failed"] == 0
    assert browser.asked == [monitor["target_id"]]
    # Listed again: Skiplagged takes it back at its next turn after the hour.
    fares.amount = 18900
    run(after=ASK_AGAIN_SECONDS)
    view = service.get_monitor("alice", monitor["id"])
    assert view["latest"]["amount_minor"] == 18900 and view["latest"]["source"] == "skiplagged"


def test_a_limit_reached_holds_every_flight_of_that_source_and_no_other(
    service, clock, run, fares, browser
):
    first = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    second = service.create_monitor("bob", SEARCHES[1], "another-flight")
    yen = service.create_monitor("alice", IN_YEN, "priced-in-yen")
    fares.amount = limited(900)
    result = run()
    # Asked once, not once a flight; the other flight is not charged with a failure.
    assert result["failure_codes"] == {"source_limit": 1} and len(fares.asked) == 1
    assert browser.asked == [yen["target_id"]]
    failures = [target_of(service, item).data.get("failures", 0) for item in (first, second)]
    assert sorted(failures) == [0, 1]
    until = clock[0] + 900
    for tenant, item in (("alice", first), ("bob", second)):
        assert service.get_monitor(tenant, item["id"])["next_check_at"] == until
    assert service.get_monitor("alice", yen["id"])["next_check_at"] == clock[0] + 600
    fares.amount = 19200
    waiting = run(after=600)
    assert waiting["limit_wait_seconds"] == 300 and len(fares.asked) == 1
    assert waiting["collected"] == 1 and len(browser.asked) == 2
    assert [source["held"] for source in waiting["sources"].values()] == [1, 0]
    assert run(after=300)["collected"] == 2 and len(fares.asked) == 3
    assert run(after=300)["limit_wait_seconds"] == 0


@pytest.fixture
def chance():
    """What is left to chance goes the same way each time a test runs."""
    random.seed(1)


@pytest.mark.parametrize(
    ("flights", "requests", "seconds", "wait", "longest"),
    [
        # A limit that asks to wait until there is room again.
        (6, 4, 60, None, 6),
        (8, 6, 130, None, 7),
        # One that lasts longer than the wait it asks for.
        (14, 10, 130, 5, 30),
    ],
)
@pytest.mark.usefixtures("chance")
def test_every_flight_has_its_turn_under_a_tight_limit(
    service, clock, run, fares, flights, requests, seconds, wait, longest
):
    watched = [
        service.create_monitor("alice", SEARCHES[number], f"one-way-{number}")
        for number in range(flights)
    ]
    answer, sent, opened = fares.collect, [], []
    priced = {item["target_id"]: [clock[0]] for item in watched}

    def collect(target):
        # Two requests open a run's conversation, and each search is one more.
        for _ in range(1 if opened[-1:] == [clock[0]] else 3):
            counted = [at for at in sent if at > clock[0] - seconds]
            if len(counted) >= requests:
                raise limited(wait or counted[0] + seconds - clock[0])
            sent.append(clock[0])
        opened.append(clock[0])
        priced[target["id"]].append(clock[0])
        return answer(target)

    fares.collect = collect
    for _ in range(61):
        run(after=60)
    waits = [b - a for times in priced.values() for a, b in pairwise([*times, clock[0]])]
    assert max(waits) <= longest * 60


def test_chance_has_a_say_only_when_a_search_meets_the_limit_twice(
    service, clock, run, fares, monkeypatch
):
    monkeypatch.setattr(random, "choice", lambda options: options[-1])  # Always gives way.
    monitor = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    place = target_of(service, monitor).due
    fares.amount = limited(60)
    run(after=10)
    assert target_of(service, monitor).due == place
    run(after=60)
    assert target_of(service, monitor).due == clock[0] + CHECK_INTERVAL_SECONDS


@pytest.mark.parametrize("shared", [1, 12])
@pytest.mark.usefixtures("chance")
def test_a_search_that_always_meets_the_limit_does_not_hold_up_the_others(
    service, run, fares, browser, shared
):
    odd = [
        service.create_monitor("alice", link(str(500 + number)), f"odd-flight-{number}")
        for number in range(shared)
    ]
    others = [
        service.create_monitor("alice", SEARCHES[number], f"one-way-{number}")
        for number in range(1, 6)
    ]
    answer = fares.collect

    def collect(target):
        if target["id"] in {item["target_id"] for item in odd}:
            raise limited(60)
        return answer(target)

    fares.collect = collect
    for _ in range(61):
        run(after=60)
    assert min(fares.asked.count(item["target_id"]) for item in others) >= 9
    # Its flights keep in step, however many there are.
    (failures,) = {target_of(service, item).data["failures"] for item in odd}
    assert failures >= 15 and browser.asked == []


def test_google_turning_checks_away_does_not_hold_the_other_flights(
    service, clock, run, fares, browser
):
    plain = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    service.create_monitor("alice", IN_YEN, "priced-in-yen")
    service.create_monitor("bob", RETURN, "round-trip")
    browser.amount = CollectionFailure("challenge")
    prices = 0
    for _ in range(61):
        result = run(after=60)
        prices += result["collected"]
    assert collection_limit(service.store, GOOGLE).data["outage"]
    assert prices == len(fares.asked) == 11
    next_check = service.get_monitor("alice", plain["id"])["next_check_at"]
    assert next_check <= clock[0] + CHECK_INTERVAL_SECONDS


def test_a_source_without_flights_of_its_own_makes_none_wait(service, clock, run, fares):
    service.create_monitor("alice", ONE_WAY, "one-way-trip")
    fares.amount = NOT_LISTED
    record_run(service.store, clock[0], run())
    # Asked about Google's flight every hour, Skiplagged wants to be left alone for another.
    fares.amount = limited(3600)
    for _ in range(48):
        result = run(after=300)
        record_run(service.store, clock[0], result)
        assert result["limit_wait_seconds"] == result["sources"]["skiplagged"]["held"] == 0
    assert len(fares.asked) == 5
    report = status_report(service.store, clock[0])
    checks = next(item for item in report["components"] if item["id"] == "price_checks")
    assert [source["status"] for source in checks["sources"]] == ["none", "operational"]
    assert report["status"] == "operational"


@pytest.mark.parametrize("name", ["skiplagged", "google"])
def test_the_status_page_says_when_a_source_turns_its_flights_away(
    service, clock, run, fares, browser, name
):
    service.create_monitor("alice", ONE_WAY, "one-way-trip")
    service.create_monitor("alice", IN_YEN, "priced-in-yen")
    if name == "skiplagged":
        fares.amount = limited(3600)
    else:
        browser.amount = CollectionFailure("challenge")
    for _ in range(121):
        record_run(service.store, clock[0], run(after=60))
    report = status_report(service.store, clock[0])
    checks = next(item for item in report["components"] if item["id"] == "price_checks")
    trouble = {source["id"]: source["status"] for source in checks["sources"]}
    assert trouble.pop(name) == report["status"] == "major"
    assert list(trouble.values()) == ["operational"]
    assert report["hours"][-2]["sources"][name]["status"] == "major"


def test_flights_of_the_other_source_take_no_place_in_a_batch(service, clock, fares, browser):
    # Due first, and more of them than one page of the batch holds.
    for index in range(7):
        service.create_monitor("alice", link(str(500 + index), currency="JPY"), f"in-yen-{index}")
    clock[0] += 1
    plain = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    batch = service.collect_batch(fares, limit=2, source=SKIPLAGGED)
    assert batch.counts == {"collected": 1, "failed": 0, "skipped": 0}
    assert fares.asked == [plain["target_id"]]
    assert service.collect_batch(browser, limit=2, source=GOOGLE).counts["collected"] == 2
    # Without a source one provider prices every flight.
    assert service.collect_batch(browser, limit=20).counts["collected"] == 5


def test_a_turn_saved_during_an_outage_is_not_kept_for_a_flight_that_moved(
    service, clock, fares, browser
):
    plain = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    yen = service.create_monitor("bob", IN_YEN, "priced-in-yen")
    turns = ["target:" + item["target_id"] for item in (plain, yen)]
    limit = collection_limit(service.store, GOOGLE)
    data = {"outage": True, "remaining": turns}
    service.store.commit([limit.update(data, due=clock[0], expires_at=clock[0] + 600)])
    batch = service.collect_batch(browser, source=GOOGLE)
    assert batch.outage_probe and browser.asked == [yen["target_id"]]


def test_searches_leave_a_run_the_time_a_browser_needs(service, clock, fares, browser):
    elapsed = [0]
    fares.collect = Mock(wraps=fares.collect)
    fares.collect.side_effect = lambda target: (
        elapsed.__setitem__(0, elapsed[0] + 7) or Prices(clock, "skiplagged", 100).collect(target)
    )
    for number in range(6):
        service.create_monitor("alice", SEARCHES[number], f"one-way-{number}")
    yen = service.create_monitor("alice", IN_YEN, "priced-in-yen")
    worker = Worker(service, browser, monotonic=lambda: elapsed[0], fares=fares)
    result = worker.tick(max_targets=5, period_seconds=60)
    # The last one starts at 14 seconds, and none after 15.
    assert fares.collect.call_count == 3 and browser.asked == [yen["target_id"]]
    assert result["collected"] == 4
    # The rest are first in the next run.
    elapsed[0] = 0
    worker.tick(max_targets=5, period_seconds=60)
    assert fares.collect.call_count == 6
    # Even a last search that takes all the time it may leaves a page its turn.
    budget = inspect.signature(Worker.tick).parameters["budget_seconds"].default
    assert budget - BROWSER_SECONDS >= FARE_SECONDS + SEARCH_SECONDS


def test_a_source_that_does_not_answer_is_asked_once_a_run(service, clock, fares, browser):
    elapsed, asked = [0], []

    def silent(target):
        asked.append(target["id"])
        elapsed[0] += SEARCH_SECONDS
        raise CollectionFailure("timeout")

    fares.collect = silent
    flights = [
        service.create_monitor("alice", SEARCHES[number], f"one-way-{number}")
        for number in range(10)
    ]
    back = service.create_monitor("alice", RETURN, "round-trip")
    worker = Worker(service, browser, monotonic=lambda: elapsed[0], fares=fares)
    for _ in range(61):
        elapsed[0] = 0
        worker.tick(max_targets=5, period_seconds=60)
        clock[0] += 60
    # Google's flight had every check it was due, and each of the others its turn.
    assert browser.asked == [back["target_id"]] * 7
    assert len(asked) == 61 and {asked.count(item["target_id"]) for item in flights} <= {6, 7}


@pytest.mark.parametrize("code", ["source_unavailable", "source_unreadable"])
def test_a_failed_search_leaves_the_other_flights_for_the_next_run(service, run, fares, code):
    flights = [
        service.create_monitor("alice", SEARCHES[number], f"one-way-{number}")
        for number in range(3)
    ]
    fares.amount = CollectionFailure(code)
    for asked in (1, 2, 3):
        assert run(after=60)["failure_codes"] == {code: 1}
        assert len(set(fares.asked)) == len(fares.asked) == asked
    assert [target_of(service, item).data["failures"] for item in flights] == [1, 1, 1]
    # Only what is wrong with one flight lets the run go on to the next.
    fares.amount = NOT_LISTED
    run(after=CHECK_INTERVAL_SECONDS)
    assert len(fares.asked) == 6


@pytest.mark.parametrize("status", [429, 503])
def test_a_run_stops_asking_skiplagged_when_a_search_fails(service, clock, browser, status):
    search = Search(answer=httpx.Response(status))
    for day in DAYS[:3]:
        service.create_monitor("alice", link(day=day), "one-way-on-" + day)
    fares = SkiplaggedFares(httpx.MockTransport(search), clock=lambda: clock[0])
    worker = Worker(service, browser, monotonic=lambda: 0, fares=fares)
    assert worker.tick(max_targets=5, period_seconds=60)["failed"] == 1
    # Two to open the conversation and one search.
    assert len(search.requests) == 3


def test_a_run_sends_skiplagged_few_requests(service, clock, browser):
    search = Search(*(flight(day=day) for day in DAYS))
    for day in DAYS[:8]:
        service.create_monitor("alice", link(day=day), "one-way-on-" + day)
    fares = SkiplaggedFares(httpx.MockTransport(search), clock=lambda: clock[0])
    worker = Worker(service, browser, monotonic=lambda: 0, fares=fares)
    for checked, requests in ((6, 8), (2, 4)):
        search.requests.clear()
        assert worker.tick(max_targets=5, period_seconds=60)["collected"] == checked
        assert len(search.requests) == requests
        clock[0] += 60


def test_flights_of_a_route_a_day_and_a_party_share_a_search():
    spec = import_link(ONE_WAY)
    assert search_of(import_link(link("1565", airline="AA"))) == search_of(spec)
    assert search_of(import_link(link(adults=2))) != search_of(spec)
    for part, other in (("origin", "ORD"), ("destination", "ORD"), ("date", DAYS[1])):
        changed = deepcopy(spec)
        changed["segments"][0]["legs"][0][part] = other
        assert search_of(changed) != search_of(spec)


class Repeats(Search):
    """Skiplagged with its memory, as measured on December 24, 2026. It keeps one answer for a
    route, a day and a number of travelers, whatever the airline, and gives it again until
    five minutes pass without that search. Every new look finds other prices."""

    def __init__(self, clock, *numbers):
        super().__init__(answer=self.again)
        self.clock, self.numbers, self.kept, self.looks = clock, numbers, {}, []
        self.unusable = 0  # So many looks, the first ones, find no price that can be used.

    def again(self, request):
        search = json.loads(request.content)["params"]["arguments"]
        day = search["departureDate"]
        asked = (search["origin"], search["destination"], day, search["adults"])
        look, last = self.kept.get(asked, (0, 0))
        if self.clock[0] - last >= 5 * 60:
            self.looks.append(self.clock[0])
            look = len(self.looks)
        self.kept[asked] = look, self.clock[0]
        cost = 200 + look
        page = f"https://example.test/?price=[{self.looks[look - 1]},{cost}00]"
        sold = [] if look <= self.unusable else ["standard", "nonstop"]
        flights = [
            flight(number, cost, day, deepLink=page, attributes=sold) for number in self.numbers
        ]
        return replied({"content": [], "structuredContent": {"flights": flights}})


@pytest.fixture
def remembering(service, clock, browser):
    """Runs the worker on its schedule with a Skiplagged that repeats itself."""
    skiplagged = Repeats(clock, "UA414", "UA1565", "UA1753", "AA414")
    fares = SkiplaggedFares(httpx.MockTransport(skiplagged), clock=lambda: clock[0])
    worker = Worker(service, browser, monotonic=lambda: 0, fares=fares)

    def runs(minutes, period=60):
        """The number of checks in that time that got a price, failed and were skipped."""
        first, counts = clock[0], []
        for number in range(minutes * 60 // period):
            # A run starts a little early or late, as the schedule's do.
            clock[0] = first + number * period + (0, 1, -1, 3, 0, -2, 2)[number % 7]
            counts.append(worker.tick(max_targets=5, period_seconds=period))
        clock[0] = first + minutes * 60
        return tuple(
            sum(count[name] for count in counts) for name in ("collected", "failed", "skipped")
        )

    skiplagged.runs = runs
    return skiplagged


def ages(service, monitor, since=0):
    """How old each recorded price of a flight was when its check got it."""
    page = service.store.page("history:" + monitor["target_id"], limit=1000)
    prices = [item.data for item in page.items if item.data["observed_at"] >= since]
    return [price["observed_at"] - price["priced_at"] for price in prices]


def test_every_check_gets_a_new_price(service, clock, remembering):
    one = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    assert remembering.runs(minutes=1) == (1, 0, 0)
    # Another account adds a flight with the same search a minute later, and a third one of
    # another airline two minutes after that. Each checked on its own, they would keep the
    # first price alive.
    two = service.create_monitor("bob", link("1565"), "same-search")
    assert remembering.runs(minutes=2) == (2, 0, 0)
    three = service.create_monitor("carol", link(airline="AA"), "same-search-too")
    assert remembering.runs(minutes=1) == (3, 0, 0)
    alone = service.create_monitor("carol", SEARCHES[1], "another-search")
    joined = clock[0]
    assert remembering.runs(minutes=120) == (3 * 20 + 20, 0, 0)
    # Whoever joins gets the price there is at once, and a new one with every check after.
    assert ages(service, three)[0] == 3 * 60 and ages(service, alone)[0] == 0
    for monitor, checks in ((one, 20), (two, 20), (three, 20), (alone, 19)):
        assert ages(service, monitor, since=joined + 4 * 60) == [0] * checks
    # Three flights cost Skiplagged no more searches than one.
    days = [search["departureDate"] for search in remembering.searches]
    assert days.count(DAYS[0]) - 3 == days.count(DAYS[1]) == 20


def test_a_worker_that_runs_seldom_gets_new_prices_too(service, remembering):
    monitor = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    # Every fifth minute would be too soon, so it is every tenth.
    assert remembering.runs(minutes=60, period=300) == (6, 0, 0)
    assert ages(service, monitor) == [0] * 6


def test_a_flight_checked_seldom_takes_part_in_the_searches_there_are(service, remembering):
    often = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    remembering.runs(minutes=2)
    seldom = service.create_monitor("bob", link("1565"), "half-hour", interval_seconds=1800)
    remembering.runs(minutes=121)
    assert set(ages(service, seldom)[1:]) == set(ages(service, often)[2:]) == {0}
    assert 5 <= len(ages(service, seldom)) <= 6
    assert len(remembering.searches) == len(ages(service, often))


def test_an_answer_that_cannot_be_used_is_not_kept_alive(service, remembering):
    watched = [
        service.create_monitor("alice", link(number), "one-way-" + number)
        for number in ("414", "1565", "1753")
    ]
    remembering.unusable = 1
    # The failed search counts for all three. Each repeating it on its own, a minute after
    # the one before, they would get the same answer for as long as they are watched.
    assert remembering.runs(minutes=30) == (12, 3, 0)
    assert [ages(service, monitor) for monitor in watched] == [[0] * 4] * 3
    assert len(remembering.searches) == 5


def test_a_shorter_interval_from_an_earlier_release_is_lifted(service, remembering):
    monitor = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    stored = service.store.get("monitor:" + monitor["id"])
    service.store.commit([stored.update({**stored.data, "interval_seconds": 300})])
    assert remembering.runs(minutes=30) == (5, 0, 0)
    assert ages(service, monitor) == [0] * 5
    assert service.get_monitor("alice", monitor["id"])["interval_seconds"] == CHECK_INTERVAL_SECONDS


def test_one_search_prices_every_flight_it_answers_for(service, clock, browser):
    numbers = [str(500 + number) for number in range(12)]
    search = Search(flight(day=DAYS[1]), *(flight("UA" + number) for number in numbers))
    elapsed = [0]

    def answer(request):
        # Each search takes longer than a run may go on starting them.
        elapsed[0] += FARE_SECONDS + 1 if b"tools/call" in request.content else 0
        return search(request)

    for number in numbers:
        service.create_monitor("alice", link(number), "one-way-" + number)
    clock[0] += 1
    service.create_monitor("alice", SEARCHES[1], "another-search")
    fares = SkiplaggedFares(httpx.MockTransport(answer), clock=lambda: clock[0])
    worker = Worker(service, browser, monotonic=lambda: elapsed[0], fares=fares)
    assert worker.tick(max_targets=5, period_seconds=60)["collected"] == 12
    assert len(search.searches) == 1
    elapsed[0] = 0
    clock[0] += 60
    # The others are not checked again for a search that has nothing to do with them.
    assert worker.tick(max_targets=5, period_seconds=60)["collected"] == 1
    assert len(search.searches) == 2


def test_a_search_that_always_fails_takes_no_run_from_the_others(service, clock, browser):
    search = Search(flight(day=DAYS[1]))

    def answer(request):
        if DAYS[0].encode() in request.content:
            return httpx.Response(503)
        return search(request)

    for number in range(12):
        service.create_monitor("alice", link(str(500 + number)), f"failing-{number}")
    clock[0] += 1
    well = service.create_monitor("bob", SEARCHES[1], "another-search")
    fares = SkiplaggedFares(httpx.MockTransport(answer), clock=lambda: clock[0])
    worker = Worker(service, browser, monotonic=lambda: 0, fares=fares)
    assert worker.tick(max_targets=5, period_seconds=60)["failure_codes"] == {
        "source_unavailable": 12
    }
    for _ in range(60):
        clock[0] += 60
        worker.tick(max_targets=5, period_seconds=60)
    assert len(service.store.query("history:" + well["target_id"])) == 10


def test_a_flight_that_another_worker_is_checking_brings_no_search_forward(
    service, clock, run, fares
):
    waiting = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    run()
    clock[0] += 120
    taken = target_of(service, service.create_monitor("bob", link("1565"), "same-search"))
    service.store.commit([taken.update({**taken.data, "lease_until": clock[0] + 100})])
    assert run()["collected"] == 0 and fares.asked == [waiting["target_id"]]


def test_a_flight_that_another_worker_has_just_priced_is_not_checked_again(service, fares):
    both = [
        service.create_monitor("alice", link(number), "one-way-" + number)
        for number in ("414", "1565")
    ]
    answer, others = fares.collect, []

    def collect(target):
        if not others:
            others.append(None)
            others[0] = service.collect_batch(fares, source=SKIPLAGGED).counts["collected"]
        return answer(target)

    fares.collect = collect
    batch = service.collect_batch(fares, source=SKIPLAGGED)
    assert others == [1] and batch.counts == {"collected": 1, "failed": 0, "skipped": 1}
    assert sorted(fares.asked) == sorted(item["target_id"] for item in both)


def alerts(service, tenant="alice"):
    """Every alert so far, oldest first: why, the price, and what it was compared with."""
    return [
        (item["reason"], item["observation"]["amount_minor"], item["previous"]["low_minor"])
        for item in sorted(
            service.list_deliveries(tenant), key=lambda item: item["observation"]["observed_at"]
        )
    ]


def test_a_fare_the_link_leaves_out_is_shown_and_never_alerts(service, clock, run, fares, browser):
    monitor = service.create_monitor("alice", without_basic(ONE_WAY), "no-basic")
    fares.amount, fares.note = NOT_LISTED, MAY_BE_BASIC
    run()
    assert alerts(service) == [("tracking_started", 24200, None)]
    # Skiplagged lists it now, at a price that may be a Basic fare's.
    fares.amount = 19200
    started = clock[0]
    run(after=ASK_AGAIN_SECONDS)
    assert len(alerts(service)) == 1
    view = service.get_monitor("alice", monitor["id"])
    assert view["latest"]["fare_note"] == MAY_BE_BASIC and view["low_minor"] == 19200
    # Each kind has a low of its own since its own first price.
    assert view["low_since"] == started + ASK_AGAIN_SECONDS
    # Neither a new low of its kind nor a big drop is news about the ticket asked for.
    for fares.amount in (18900, 26000, 19000):
        run(after=CHECK_INTERVAL_SECONDS)
    assert len(alerts(service)) == 1
    assert service.get_monitor("alice", monitor["id"])["low_minor"] == 18900
    # Back to Google: its price is compared with its own low, not with the Basic one.
    fares.amount = NOT_LISTED
    for _ in range(3):
        run(after=CHECK_INTERVAL_SECONDS)
    view = service.get_monitor("alice", monitor["id"])
    assert view["latest"]["amount_minor"] == 24200 and view["low_minor"] == 24200
    assert view["latest"]["fare_note"] is None and len(alerts(service)) == 1
    assert view["low_since"] == started
    browser.amount = 23900
    run(after=GOOGLE.interval_seconds)
    assert alerts(service)[1:] == [("new_low", 23900, 24200)]
    # And the other low is still known when Skiplagged lists the flight again.
    fares.amount = 19000
    run(after=ASK_AGAIN_SECONDS)
    assert service.get_monitor("alice", monitor["id"])["low_minor"] == 18900


def test_a_target_is_not_reached_by_a_fare_the_link_leaves_out(service, run, fares):
    policy = AlertPolicy("below_price", 0, 20000)
    service.create_monitor("alice", without_basic(ONE_WAY), "no-basic", policy)
    fares.note = MAY_BE_BASIC
    run()
    assert alerts(service) == []
    # The same amount for the ticket the link asks for is news.
    fares.note = None
    run(after=CHECK_INTERVAL_SECONDS)
    assert [reason for reason, *_ in alerts(service)] == ["below_price"]


def test_a_price_is_never_called_low_next_to_one_of_the_other_kind(
    service, clock, run, fares, browser
):
    url = without_basic(ONE_WAY)
    paused = service.create_monitor("alice", url, "alice-one")
    service.create_monitor("bob", url, "bob-one-trip")
    fares.amount, fares.note = NOT_LISTED, MAY_BE_BASIC
    run()
    service.set_status("alice", paused["id"], "paused")
    fares.amount = 19200
    run(after=ASK_AGAIN_SECONDS)
    # Bob's check is the flight's latest price. Alice has recorded none of that kind.
    view = service.get_monitor("alice", paused["id"])
    assert view["latest"]["amount_minor"] == 19200
    assert view["low_minor"] is None and view["low_since"] is None
    bobs = service.current_monitors("bob")[0]
    assert bobs["low_minor"] == 19200
    # The state an earlier version reads holds only prices it can compare: after a
    # rollback, a Google price is still a new low when it is one.
    stored = service.store.get("monitor:" + bobs["id"]).data
    assert stored["rule_state"]["low_minor"] == 24200
    # A state recorded before there were two kinds goes back to the monitor's start.
    old = service.store.get("monitor:" + paused["id"])
    state = {name: value for name, value in old.data["rule_state"].items() if name != "since"}
    service.store.commit([old.update({**old.data, "rule_state": state})])
    fares.amount = NOT_LISTED
    for _ in range(3):
        run(after=CHECK_INTERVAL_SECONDS)
    view = service.get_monitor("alice", paused["id"])
    assert (view["low_minor"], view["low_since"]) == (24200, paused["created_at"])


def test_an_answer_read_before_the_latest_price_is_a_check_and_no_news(
    service, clock, run, fares, browser
):
    monitor = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    fares.amount = NOT_LISTED
    run()
    googles = clock[0]
    # Skiplagged lists the flight now, with a price from ten minutes before Google's.
    fares.amount, fares.age = 19200, ASK_AGAIN_SECONDS + 600
    result = run(after=ASK_AGAIN_SECONDS)
    assert (result["collected"], result["failed"], result["events_processed"]) == (1, 0, 0)
    view = service.get_monitor("alice", monitor["id"])
    assert (view["latest"]["amount_minor"], view["latest"]["source"]) == (
        24200,
        "google-flights-public",
    )
    # It is still the latest price at this check, and says when it was read.
    assert (view["latest"]["observed_at"], view["latest"]["priced_at"]) == (clock[0], googles)
    assert not view["stale"] and view["next_check_at"] == clock[0] + CHECK_INTERVAL_SECONDS
    assert len(service.history("alice", monitor["id"])) == 1 and len(alerts(service)) == 1
    # The same price read again is news as soon as it is newer.
    fares.age = 60
    run(after=CHECK_INTERVAL_SECONDS)
    assert alerts(service)[1:] == [("new_low", 19200, 24200)]
    assert len(service.history("alice", monitor["id"])) == 2


def test_one_miss_moves_no_flight_that_has_a_price(service, run, fares, browser):
    service.create_monitor("alice", ONE_WAY, "one-way-trip")
    fares.amount = NOT_LISTED
    run()
    # Skiplagged lists the flight now. Google's price is newer, so it is still the latest.
    fares.amount, fares.age = 19200, ASK_AGAIN_SECONDS + 600
    run(after=ASK_AGAIN_SECONDS)
    fares.amount = NOT_LISTED
    for _ in range(2):
        assert run(after=CHECK_INTERVAL_SECONDS)["failure_codes"] == {"not_listed": 1}
    assert len(browser.asked) == 1
    run(after=CHECK_INTERVAL_SECONDS)
    assert len(browser.asked) == 2


def test_a_run_reports_the_checks_of_each_source(service, run, fares, browser):
    service.create_monitor("alice", ONE_WAY, "one-way-trip")
    service.create_monitor("alice", IN_YEN, "priced-in-yen")
    browser.amount = CollectionFailure("timeout")
    assert run()["sources"] == {
        "skiplagged": {"collected": 1, "failed": 0, "held": 0},
        "google": {"collected": 0, "failed": 1, "held": 0},
    }
    # A flight passed on is counted where it was checked.
    fares.amount = NOT_LISTED
    service.create_monitor("alice", SEARCHES[1], "another-flight")
    assert run(after=60)["sources"]["skiplagged"] == {"collected": 0, "failed": 0, "held": 0}


def test_a_note_is_one_of_a_few_and_a_price_is_never_read_after_its_check(service, clock):
    monitor = service.create_monitor("alice", ONE_WAY, "one-way-trip")
    now = clock[0]
    for extra in (
        {"fare_note": "<b>"},
        {"priced_at": now + 1},
        {"priced_at": -1},
        {"priced_at": "1"},
    ):
        reading = Reading(monitor["target_id"], 100, "USD", now, "skiplagged", **extra)
        with pytest.raises(ValueError, match="Invalid price observation"):
            service.record(reading, "first")
    noted = Reading(
        monitor["target_id"], 100, "USD", now, "skiplagged", fare_note=MAY_BE_BASIC, priced_at=now
    )
    assert service.record(noted, "first")
