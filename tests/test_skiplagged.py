"""Prices read from Skiplagged's search: one flight's own, or none."""

import asyncio
import json
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest

from fareflare import skiplagged
from fareflare.contracts import MAY_BE_BASIC, CollectionFailure, SliceTimes
from fareflare.links import import_link, itinerary_link
from fareflare.skiplagged import URL, SkiplaggedFares
from tests.test_links import change_token

NOW = 1_793_653_200
DAY = "2027-03-14"


def link(number="414", *, airline="UA", day=DAY, adults=1, currency="USD", back=False):
    def direction(origin, destination, date):
        leg = {"origin": origin, "destination": destination, "airline": airline, "number": number}
        return {"date": date, "legs": [leg]}

    trip = [direction("DEN", "DFW", day)]
    if back:
        trip.append(direction("DFW", "DEN", "2027-03-20"))
    return itinerary_link(trip, adults=adults, currency=currency)


def without_basic(url):
    return change_token(url, lambda message: setattr(message, "exclude_basic", 1))


def flight(number="UA414", amount=279, day=DAY, **changes):
    """One entry of an answer, as Skiplagged writes it."""
    return {
        "id": f"DEN-DFW-{day}-trip={number}",
        "departure": {"airport": "DEN", "dateTime": f"{day}T15:35:00-06:00"},
        "arrival": {"airport": "DFW", "dateTime": f"{day}T18:39:00-05:00"},
        "duration": "2h 4m",
        "layovers": 0,
        "price": {"amount": amount, "currency": "USD", "usdAmount": amount},
        "attributes": ["standard", "nonstop"],
        "deepLink": "https://example.test/",
        **changes,
    }


def events(*messages, newline="\n"):
    lines = [f"event: message\ndata: {json.dumps(message)}\n\n" for message in messages]
    return "".join(lines).replace("\n", newline)


class Search:
    """Skiplagged's side: it greets a client and answers each search with ``flights``."""

    def __init__(self, *flights, answer=None):
        self.flights, self.answer, self.requests = list(flights), answer, []

    def __call__(self, request):
        message = json.loads(request.content)
        self.requests.append((message, request.headers))
        assert str(request.url) == URL
        if message["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "Skiplagged"}}
            return httpx.Response(200, text=events({"jsonrpc": "2.0", "id": 1, "result": result}))
        if message["method"] == "notifications/initialized":
            return httpx.Response(202)
        if self.answer is not None:
            return self.answer(request) if callable(self.answer) else self.answer
        content = {"flights": self.flights, "pagination": {"hasMoreResults": False}}
        result = {"content": [], "structuredContent": content}
        return httpx.Response(200, text=events({"jsonrpc": "2.0", "id": 1, "result": result}))

    @property
    def searches(self):
        return [
            message["params"]["arguments"]
            for message, _ in self.requests
            if message["method"] == "tools/call"
        ]


def fares(search):
    return SkiplaggedFares(httpx.MockTransport(search), clock=lambda: NOW)


def refused(search, url=None):
    with pytest.raises(CollectionFailure) as caught:
        fares(search).collect(import_link(url or link()))
    return caught.value


def replied(result):
    return httpx.Response(200, text=events({"jsonrpc": "2.0", "id": 1, "result": result}))


def test_a_flight_gets_its_own_price_and_times():
    target = import_link(link())
    search = Search(flight("UA41", 99), flight("UA4140", 98), flight(), flight("UA1565", 374))
    reading = fares(search).collect(target)
    assert (reading.target_id, reading.amount_minor, reading.currency) == (
        target["id"],
        27900,
        "USD",
    )
    assert (reading.source, reading.price_basis, reading.observed_at) == (
        "skiplagged",
        "total",
        NOW,
    )
    assert reading.schedule == (SliceTimes("15:35", "18:39", 0, 124),)
    # The link does not say which economy fares it wants, so any of them is its price.
    assert reading.fare_note is None and reading.fare_name is None and reading.evidence is None


def test_a_link_that_leaves_basic_fares_out_gets_a_note_with_its_price():
    target = import_link(without_basic(link()))
    assert fares(Search(flight())).collect(target).fare_note == MAY_BE_BASIC


def test_a_search_asks_for_whole_nonstop_tickets_and_says_nothing_about_who_asks():
    search = Search(flight(amount=558))
    reading = fares(search).collect(import_link(link(adults=2)))
    # The amount is what both travelers pay together.
    assert reading.amount_minor == 55800
    assert search.searches == [
        {
            "origin": "DEN",
            "destination": "DFW",
            "departureDate": DAY,
            "maxStops": "none",
            "fareClass": "economy",
            "adults": 2,
            "currency": "USD",
            "includeStandard": True,
            "includeHiddenCity": False,
            "includeVirtualInterlining": False,
            "sort": "price",
            "limit": 100,
        }
    ]
    hello, thanks, question = search.requests
    assert [message["method"] for message, _ in search.requests] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert "id" not in thanks[0]
    assert "mcp-protocol-version" not in hello[1]
    assert question[1]["mcp-protocol-version"] == "2025-06-18"
    assert "fareflare" not in repr(search.requests).lower()


def test_flights_that_share_a_search_share_its_answer():
    search = Search(flight(), flight("UA1565", 374), flight("AA414", 319))
    with fares(search).batch() as checks:
        flights = (link(), link("1565"), link(airline="AA"), link())
        amounts = [checks.collect(import_link(url)).amount_minor for url in flights]
        assert amounts == [27900, 37400, 31900, 27900] and len(search.searches) == 1
        checks.collect(import_link(link(adults=2)))
    assert len(search.searches) == 2 and len(search.requests) == 4  # Greeted once.
    # The next run asks again.
    fares(search).collect(import_link(link()))
    assert len(search.searches) == 3


@pytest.mark.parametrize(
    ("asked", "wait"),
    [
        ("90", 90),
        ("0090", 90),
        ("86400", 3600),
        ("9" * 5000, 3600),
        ("0", 300),
        ("", 300),
        ("Wed, 23 Dec 2026 18:00:00 GMT", 300),
    ],
)
def test_the_limit_on_searches_is_a_wait_for_everyone(asked, wait):
    search = Search(answer=httpx.Response(429, headers={"Retry-After": asked}))
    failure = refused(search)
    assert (failure.code, failure.wait_seconds) == ("source_limit", wait)
    # It can also come as the search's own answer. The flight is not missing then.
    answer = replied({"isError": True, "content": [{"type": "text", "text": "Wait a while."}]})
    answer.headers["Retry-After"] = asked
    failure = refused(Search(answer=answer))
    assert (failure.code, failure.wait_seconds) == ("source_limit", wait)


@pytest.mark.parametrize("status", [302, 400, 403, 404, 500, 503])
def test_an_answer_that_is_not_a_result_is_an_outage(status):
    search = Search(answer=httpx.Response(status, headers={"Location": "https://evil.example/"}))
    failure = refused(search)
    assert failure.code == "source_unavailable" and failure.retryable and not failure.wait_seconds
    assert len(search.requests) == 3  # A redirect is never followed.


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (httpx.ConnectTimeout, "timeout"),
        (httpx.ReadTimeout, "timeout"),
        (httpx.ConnectError, "source_unavailable"),
        (httpx.RemoteProtocolError, "source_unavailable"),
    ],
)
def test_a_connection_that_fails_is_reported_without_its_text(error, code, caplog):
    def answer(request):
        raise error("private detail", request=request)

    assert refused(Search(answer=answer)).code == code
    assert f"code={code}" in caplog.text and "private detail" not in caplog.text


@pytest.mark.parametrize("part", ["headers", "interim", "body", "nothing"])
def test_an_answer_that_never_ends_is_given_up_in_time(monkeypatch, part):
    """A server that keeps a request alive with a few bytes at a time, each one well within
    what a step may take."""

    def serve(server):
        connection, _ = server.accept()
        with connection:
            connection.recv(65536)
            if part == "body":
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 99999\r\n\r\n")
            if part == "headers":
                connection.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            while part != "nothing":
                late = b"HTTP/1.1 102 Processing\r\n\r\n" if part == "interim" else b"a"
                try:
                    connection.sendall(late)
                except OSError:
                    return  # The client has hung up.
                time.sleep(0.02)
            while connection.recv(65536):
                pass

    monkeypatch.setattr(skiplagged, "SEARCH_SECONDS", 0.3)
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setattr(skiplagged, "URL", f"http://127.0.0.1:{server.getsockname()[1]}/")
        thread = threading.Thread(target=serve, args=(server,), daemon=True)
        thread.start()
        started = time.monotonic()
        with pytest.raises(CollectionFailure, match="timeout"):
            SkiplaggedFares().collect(import_link(link()))
        assert time.monotonic() - started < 3
        thread.join(5)
        assert not thread.is_alive()


def test_a_search_and_its_greeting_share_one_limit(monkeypatch):
    monkeypatch.setattr(skiplagged, "SEARCH_SECONDS", 0.3)
    search, steps = Search(flight(day="2027-03-15")), []

    async def slow(request):
        steps.append(json.loads(request.content)["method"])
        await asyncio.sleep(0.2)
        return search(request)

    with SkiplaggedFares(httpx.MockTransport(slow), lambda: NOW).batch() as checks:
        with pytest.raises(CollectionFailure, match="timeout"):
            checks.collect(import_link(link()))
        assert steps == ["initialize", "notifications/initialized"]
        # What was cut short is made again from the start, for the next search.
        monkeypatch.setattr(skiplagged, "SEARCH_SECONDS", 5)
        assert checks.collect(import_link(link(day="2027-03-15"))).amount_minor == 27900


def test_a_name_lookup_that_hangs_does_not_hold_a_run_up(monkeypatch):
    """A lookup runs in a thread of its own, which giving up on it does not stop."""
    monkeypatch.setattr(skiplagged, "SEARCH_SECONDS", 0.1)
    answered = threading.Event()

    async def look_up(request):
        await asyncio.get_running_loop().run_in_executor(None, answered.wait, 20)

    started = time.monotonic()
    with pytest.raises(CollectionFailure, match="timeout"):
        SkiplaggedFares(httpx.MockTransport(look_up)).collect(import_link(link()))
    took = time.monotonic() - started
    answered.set()
    assert took < 3


def test_an_answer_has_a_longest_length():
    long = httpx.Response(200, content=b"x" * 2_000_001)
    assert refused(Search(answer=long)).code == "source_unreadable"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"<html>",
        b"\xff\xfe",
        b"data: {\n\n",
        b"data: [1]\n\n",
        b'data: {"id": 1, "result": {"amount": 1e1000000000000000000}}\n\n',
        b"data: " + b"[" * 200_000 + b"\n\n",
        b'{"a":' * 200_000,
        b'data: {"id": 2, "result": {}}\n\n',
        events({"id": 1, "result": {}}).encode(),
        events({"id": 1, "result": {"structuredContent": []}}).encode(),
        events({"id": 1, "result": {"structuredContent": {"flights": {}}}}).encode(),
        events({"id": 1, "result": {"structuredContent": {"flights": ["UA414"]}}}).encode(),
    ],
)
def test_an_answer_in_another_shape_is_not_guessed_at(body):
    assert refused(Search(answer=httpx.Response(200, content=body))).code == "source_unreadable"


def test_an_error_reply_is_an_outage_and_a_refused_search_is_not():
    error = {"id": 1, "error": {"code": -32603, "message": "private detail"}}
    assert refused(Search(answer=httpx.Response(200, text=events(error)))).code == (
        "source_unavailable"
    )
    # It does not know the airport, say. Another source has to price this flight.
    unknown = {"isError": True, "content": [{"type": "text", "text": "private detail"}]}
    assert refused(Search(answer=replied(unknown))).code == CollectionFailure.NOT_LISTED


def test_a_flight_missing_from_the_answer_has_no_price_there():
    assert refused(Search()).code == CollectionFailure.NOT_LISTED
    others = Search(flight("UA41"), flight("UA4140"), flight("AA414"))
    assert refused(others).code == CollectionFailure.NOT_LISTED


@pytest.mark.parametrize(
    "changes",
    [
        {"departure": {"airport": "COS", "dateTime": f"{DAY}T15:35:00-06:00"}},
        {"departure": {"airport": "DEN", "dateTime": "2027-03-15T15:35:00-06:00"}},
        {"departure": {"airport": "DEN", "dateTime": None}},
        {"departure": None},
        {"arrival": {"airport": "DAL", "dateTime": f"{DAY}T18:39:00-05:00"}},
        {"layovers": 1},
        # A ticket to somewhere else, meant to be left at the stop on the way.
        {"attributes": ["hidden-city", "nonstop"]},
        {"attributes": None},
        {"price": None},
        {"price": {"amount": 279}},
        {"price": {"amount": 279, "currency": "EUR"}},
        {"price": {"amount": "279", "currency": "USD"}},
        {"price": {"amount": True, "currency": "USD"}},
        {"price": {"amount": 0, "currency": "USD"}},
        {"price": {"amount": -279, "currency": "USD"}},
        {"price": {"amount": 279.005, "currency": "USD"}},
        {"price": {"amount": float("nan"), "currency": "USD"}},
        {"price": {"amount": 1e300, "currency": "USD"}},
        {"price": {"amount": 1_000_001, "currency": "USD"}},
    ],
)
def test_a_price_is_used_only_with_the_facts_that_make_it_this_flight_s(changes):
    # Nothing is wrong with the search. This flight has no price there, so another source
    # gets to price it.
    assert refused(Search(flight(**changes))).code == CollectionFailure.NOT_LISTED
    beside_another = Search(flight("UA1565", 374), flight(**changes))
    assert refused(beside_another).code == CollectionFailure.NOT_LISTED


@pytest.mark.parametrize(
    ("known", "new"),
    [
        ("-trip=UA", "-flight=UA"),
        ("-trip=UA", "-trip=ua-"),
        ("DEN-DFW-2027-03-14-trip=", ""),
        ('"price":{', '"fare":{'),
        ('"currency":"USD","usdAmount"', '"money":"USD","usdAmount"'),
        ('"dateTime":', '"time":'),
        ('"standard"', '"full"'),
        ('"layovers":', '"stops":'),
    ],
)
def test_an_answer_without_one_entry_that_can_be_used_has_changed(known, new):
    # Were the flights only missing from it, each would move to Google without a word about
    # Skiplagged.
    saved = (Path(__file__).parent / "fixtures/skiplagged_two_adults.txt").read_text()
    assert saved.count(known) >= 2
    changed = Search(answer=httpx.Response(200, text=saved.replace(known, new)))
    assert refused(changed, link(adults=2)).code == "source_unreadable"
    # One entry is enough to know its shape, also for a flight the answer does not have.
    one = Search(answer=httpx.Response(200, text=saved.replace(known, new, 1)))
    assert refused(one, link("41", adults=2)).code == CollectionFailure.NOT_LISTED


@pytest.mark.parametrize("amount", ["1e999999", "-1e999999", "1e-999999", "9" * 4000, "0.001"])
def test_an_amount_no_price_has_is_refused_before_it_is_worked_with(amount):
    listed = flight(amount=123456789)
    text = events({"id": 1, "result": {"structuredContent": {"flights": [listed]}}})
    answer = httpx.Response(200, text=text.replace("123456789", amount))
    assert refused(Search(answer=answer)).code == CollectionFailure.NOT_LISTED


def test_a_flight_listed_twice_has_no_one_price():
    twice = Search(flight(), flight(amount=199))
    assert refused(twice).code == CollectionFailure.NOT_LISTED


@pytest.mark.parametrize(("amount", "minor"), [(279, 27900), (279.5, 27950), (0.29, 29)])
def test_an_amount_is_read_exactly(amount, minor):
    assert fares(Search(flight(amount=amount))).collect(import_link(link())).amount_minor == minor


@pytest.mark.parametrize(
    "arrives",
    [
        {},
        {"dateTime": None},
        {"dateTime": "soon"},
        {"dateTime": "2027-03-14T18:39:00"},
        {"dateTime": "2027-03-14T15:00:00-06:00"},
        {"dateTime": "2027-03-19T18:39:00-05:00"},
    ],
)
def test_times_that_make_no_sense_are_left_out_and_the_price_stays(arrives):
    odd = flight(arrival={"airport": "DFW", **arrives})
    reading = fares(Search(odd)).collect(import_link(link()))
    assert reading.amount_minor == 27900 and reading.schedule is None


def page(*prices):
    """The link to a flight's page: what each seller asks, in cents, and when that was read."""
    sources = {f"S{index}": [at, cents] for index, (at, cents) in enumerate(prices)}
    meta = json.dumps({"cost": 27900, "source": [{"cost": 27900, "source": sources}]})
    return "https://example.test/start?" + urlencode(
        {"tripMeta": "062fb2a|" + meta.replace(" ", "")}
    )


@pytest.mark.parametrize(
    ("link_to_page", "read_at"),
    [
        (page((NOW - 2500, 27900)), NOW - 2500),
        (page((NOW - 2500, 27900), (NOW - 60, 27900)), NOW - 60),
        # Another seller's price is newer. It says nothing about this one.
        (page((NOW - 2500, 27900), (NOW - 60, 31900)), NOW - 2500),
        (page((NOW - 60, 31900)), None),
        (page((NOW, 27900)), NOW),
        # A clock ahead of ours, a time that cannot be right, and a link in another shape.
        (page((NOW + 5, 27900)), None),
        (page((NOW - 31 * 86400, 27900)), None),
        ("https://example.test/", None),
        (None, None),
        ([], None),
    ],
)
def test_a_price_says_when_it_was_read_if_the_answer_tells(link_to_page, read_at):
    reading = fares(Search(flight(deepLink=link_to_page))).collect(import_link(link()))
    assert reading.amount_minor == 27900 and reading.observed_at == NOW
    assert reading.priced_at == read_at


def test_an_answer_is_read_from_a_stream_or_from_one_document():
    result = {"structuredContent": {"flights": [flight(deepLink="a\u2028b\x85c")]}}
    reply = {"jsonrpc": "2.0", "id": 1, "result": result}
    progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
    text = json.dumps(reply, ensure_ascii=False)
    for body in (
        text,
        events(progress, reply),
        events(progress, reply, newline="\r\n"),
        f": comment\n\nid: 7\nevent: message\ndata: {text}\n\n",
    ):
        reading = fares(Search(answer=httpx.Response(200, text=body))).collect(import_link(link()))
        assert reading.amount_minor == 27900


@pytest.mark.parametrize("url", [link(back=True), link(currency="JPY")])
def test_a_flight_it_cannot_price_is_never_asked_about(url):
    search = Search(flight())
    assert refused(search, url).code == "unsupported_itinerary" and search.requests == []


@pytest.mark.parametrize(
    ("session", "sent"),
    [(b"abc-123", "abc-123"), (b"s\xe9ssion", None), ("s€ssion".encode(), None), (b"a b", None)],
)
def test_a_session_is_kept_only_if_it_can_be_sent_back(session, sent):
    search = Search(flight(), flight("UA1565", 374))

    def answer(request):
        response = search(request)
        if json.loads(request.content)["method"] == "initialize":
            response.headers = httpx.Headers([*response.headers.raw, (b"Mcp-Session-Id", session)])
        return response

    assert fares(answer).collect(import_link(link())).amount_minor == 27900
    assert [headers.get("mcp-session-id") for _, headers in search.requests] == [None, sent, sent]


def test_a_real_answer_for_two_is_read_as_their_total():
    # From a search on December 23, 2026, without its text for people and four other flights.
    saved = (Path(__file__).parent / "fixtures/skiplagged_two_adults.txt").read_text()
    answer = httpx.Response(200, text=saved)
    read_at = 1_798_073_952
    transport = httpx.MockTransport(Search(answer=answer))
    reading = SkiplaggedFares(transport, lambda: read_at + 1800).collect(
        import_link(link(adults=2))
    )
    assert (reading.amount_minor, reading.priced_at) == (55700, read_at)
    assert reading.schedule == (SliceTimes("15:35", "18:39", 0, 124),)


def test_a_failed_greeting_is_made_again_for_the_next_search():
    search, tries = Search(flight(day="2027-03-15")), []

    def answer(request):
        if json.loads(request.content)["method"] == "initialize":
            tries.append(1)
            if len(tries) == 1:
                return httpx.Response(503)
        return search(request)

    with SkiplaggedFares(httpx.MockTransport(answer), lambda: NOW).batch() as checks:
        with pytest.raises(CollectionFailure, match="source_unavailable"):
            checks.collect(import_link(link()))
        assert checks.collect(import_link(link(day="2027-03-15"))).amount_minor == 27900
    assert len(tries) == 2


def test_a_search_is_made_once_a_run_whatever_comes_of_it():
    search = Search(answer=replied({"isError": True, "content": []}))
    with fares(search).batch() as checks:
        for number in ("414", "1565", "1753"):
            with pytest.raises(CollectionFailure, match="not_listed"):
                checks.collect(import_link(link(number)))
    assert len(search.searches) == 1
