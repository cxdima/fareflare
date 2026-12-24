"""Collection problems stay quiet by default; details and notices are an explicit opt-in."""

import json
from unittest.mock import Mock

import httpx
import pytest

from fareflare.accounts import Accounts
from fareflare.contracts import CollectionFailure, Reading
from fareflare.product_config import ProductConfig
from fareflare.service import FAILURE_NOTICE_THRESHOLD
from fareflare.telegram_accounts import TelegramConnections
from fareflare.webhooks import RoutedSink
from fareflare.worker import Worker
from tests.test_telegram_accounts import BOT_TOKEN, PASSWORD, bind
from tests.test_telegram_bot import _call, _press, native_bot  # noqa: F401


class Recorder:
    """A notice channel that records what it was asked to send."""

    def __init__(self, outcome=True):
        self.outcome, self.notices = outcome, []

    def send(self, delivery):
        return True

    def notify(self, notice):
        self.notices.append(notice)
        return self.outcome


def fail(service, clock, code="timeout", times=1):
    """Run failing checks, moving the clock past each retry delay."""
    provider = Mock()
    provider.collect.side_effect = CollectionFailure(code)
    failed = 0
    for _ in range(times):
        failed += service.collect_due(provider)["failed"]
        clock[0] += 3700
    return failed


def succeed(service, monitor, clock, amount=30000):
    provider = Mock()
    provider.collect.side_effect = lambda target: Reading(
        monitor["target_id"], amount, "USD", clock[0], "test-fixture"
    )
    return service.collect_due(provider)


def pending(service):
    return [doc.data for doc in service.store.query("notices_pending")]


def test_nothing_is_queued_for_accounts_that_did_not_opt_in(service, flight_url, clock):
    service.create_monitor("alice", flight_url, "quiet-default")
    assert fail(service, clock, times=FAILURE_NOTICE_THRESHOLD + 2) == FAILURE_NOTICE_THRESHOLD + 2
    assert pending(service) == []
    sink = Recorder()
    assert service.deliver_notices(sink) == 0 and sink.notices == []


def test_a_sustained_run_of_failures_queues_one_notice_then_one_recovery(
    service, flight_url, clock
):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", flight_url, "opted-in")
    service.create_monitor("bob", flight_url, "shares-the-check")  # did not opt in
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD - 1)
    assert pending(service) == []  # A few early retries are normal.
    fail(service, clock)
    notices = pending(service)
    assert [(n["tenant"], n["kind"], n["code"], n["failures"]) for n in notices] == [
        ("alice", "collection_failing", "timeout", FAILURE_NOTICE_THRESHOLD)
    ]
    fail(service, clock, times=3)
    assert len(pending(service)) == 1  # Not repeated on every later failure.
    view = service.get_monitor("alice", monitor["id"])
    assert view["last_error"] == "timeout"
    assert view["collection_failures"] == FAILURE_NOTICE_THRESHOLD + 3

    sink = Recorder()
    assert service.deliver_notices(sink) == 1
    assert sink.notices[0]["monitor"]["id"] == monitor["id"]
    assert service.deliver_notices(sink) == 0 and len(sink.notices) == 1

    assert succeed(service, monitor, clock)["collected"] == 1
    assert service.get_monitor("alice", monitor["id"])["collection_failures"] == 0
    assert pending(service) == []
    # Confirm the recovery on the next scheduled check, without delaying the price.
    clock[0] += monitor["interval_seconds"]
    succeed(service, monitor, clock, amount=29000)
    recovered = pending(service)
    assert [(n["tenant"], n["kind"]) for n in recovered] == [("alice", "collection_recovered")]
    clock[0] += monitor["interval_seconds"]
    succeed(service, monitor, clock)
    assert len(pending(service)) == 1


def test_isolated_prices_during_an_outage_do_not_repeat_notices(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", flight_url, "intermittent-prices")
    sink = Recorder()
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD - 1)
    fail(service, clock, code="challenge")
    assert service.deliver_notices(sink) == 1
    assert sink.notices[0]["code"] == "challenge"
    # Another watcher joining mid-incident should not get someone else's recovery.
    service.set_preferences("bob", diagnostics=True)
    service.create_monitor("bob", flight_url, "new-watcher")
    for amount in (30000, 29000):
        assert succeed(service, monitor, clock, amount)["collected"] == 1
        view = service.get_monitor("alice", monitor["id"])
        assert view["latest"]["amount_minor"] == amount
        assert view["collection_status"] == "ready"
        assert view["next_check_at"] == clock[0] + view["interval_seconds"]
        clock[0] = view["next_check_at"]
        fail(service, clock, times=FAILURE_NOTICE_THRESHOLD + 1)
        assert pending(service) == []
    assert succeed(service, monitor, clock)["collected"] == 1
    clock[0] += monitor["interval_seconds"]
    assert succeed(service, monitor, clock)["collected"] == 1
    assert service.deliver_notices(sink) == 1
    assert [(n["tenant"], n["kind"]) for n in sink.notices] == [
        ("alice", "collection_failing"),
        ("alice", "collection_recovered"),
    ]
    clock[0] += monitor["interval_seconds"]
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD)
    assert {n["tenant"] for n in pending(service)} == {"alice", "bob"}


def test_delayed_diagnostic_delivery_never_reports_an_obsolete_state(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", flight_url, "stale-notice")
    sink = Recorder(outcome=False)
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD)
    assert service.deliver_notices(sink) == 0
    assert len(sink.notices) == 1
    clock[0] += 301
    succeed(service, monitor, clock)
    assert service.deliver_notices(sink) == 0
    assert len(sink.notices) == 1 and pending(service) == []
    clock[0] += monitor["interval_seconds"]
    succeed(service, monitor, clock)
    clock[0] += monitor["interval_seconds"]
    fail(service, clock)
    assert service.deliver_notices(sink) == 0
    assert len(sink.notices) == 1 and pending(service) == []


def test_trouble_nobody_heard_of_is_not_said_to_be_over(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", flight_url, "never-told")
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD)
    assert service.deliver_notices(Recorder(outcome=False)) == 0  # Telegram is away for a while.
    clock[0] += 301
    sink = Recorder()
    for _ in range(2):  # Two prices in a row end the incident.
        assert succeed(service, monitor, clock)["collected"] == 1
        assert service.deliver_notices(sink) == 0
        clock[0] += monitor["interval_seconds"]
    # The next trouble is told as the first one, because to its watcher it is.
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD)
    assert service.deliver_notices(sink) == 1
    assert [n["kind"] for n in sink.notices] == ["collection_failing"]


def test_a_stop_that_overtakes_a_waiting_warning_is_still_followed_by_a_recovery(
    service, flight_url, clock
):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", flight_url, "stopped-meanwhile")
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD)
    assert service.deliver_notices(Recorder(outcome=False)) == 0  # Telegram is away for a while.
    clock[0] += 301
    fail(service, clock, code="unsupported_itinerary")
    sink = Recorder()
    assert service.deliver_notices(sink) == 1
    service.retry_collection("alice", monitor["id"])
    succeed(service, monitor, clock)
    assert service.deliver_notices(sink) == 1
    assert [n["kind"] for n in sink.notices] == ["collection_blocked", "collection_recovered"]


def test_a_delayed_warning_reports_the_current_streak_or_drops_it(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", flight_url, "fresh-notice")
    sink = Recorder(outcome=False)
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD)
    fail(service, clock, code="flights_home")
    assert service.deliver_notices(sink) == 0
    assert [(n["failures"], n["code"]) for n in sink.notices] == [
        (FAILURE_NOTICE_THRESHOLD + 1, "flights_home")
    ]
    succeed(service, monitor, clock)
    clock[0] += monitor["interval_seconds"]
    fail(service, clock)
    sink.outcome = True
    assert service.deliver_notices(sink) == 0
    assert len(sink.notices) == 1 and pending(service) == []


def test_expired_notice_is_dropped_even_before_database_cleanup(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    service.create_monitor("alice", flight_url, "old-notice")
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD)
    clock[0] = service.store.query("notices_pending")[0].expires_at
    sink = Recorder()
    assert service.deliver_notices(sink) == 0
    assert sink.notices == [] and pending(service) == []


def test_a_blocked_check_is_reported_immediately(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", flight_url, "blocked-check")
    fail(service, clock, code="unsupported_itinerary")
    assert [(n["kind"], n["code"], n["failures"]) for n in pending(service)] == [
        ("collection_blocked", "unsupported_itinerary", 1)
    ]
    assert service.deliver_notices(Recorder()) == 1
    service.retry_collection("alice", monitor["id"])
    succeed(service, monitor, clock)
    assert [n["kind"] for n in pending(service)] == ["collection_recovered"]


def test_an_outage_in_progress_at_upgrade_still_recovers(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", flight_url, "already-failing")
    fail(service, clock, times=FAILURE_NOTICE_THRESHOLD)
    assert service.deliver_notices(Recorder()) == 1
    target = service.store.get("target:" + monitor["target_id"])
    service.store.commit([target.update({**target.data, "failure_noticed": True})])
    succeed(service, monitor, clock)
    assert pending(service) == []
    clock[0] += monitor["interval_seconds"]
    succeed(service, monitor, clock)
    assert [n["kind"] for n in pending(service)] == ["collection_recovered"]
    assert "failure_noticed" not in service.store.get(target.key).data


def test_a_challenge_pause_does_not_stop_alert_delivery(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "send-while-waiting")
    succeed(service, monitor, clock)
    clock[0] += monitor["interval_seconds"]
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("challenge")
    assert service.collect_due(provider)["failed"] == 1
    result = Worker(service, provider, Recorder()).tick()
    assert result["challenge_wait_seconds"] > 0
    assert result["events_processed"] == result["alerts_sent"] == 1
    provider.collect.assert_called_once()


def test_notices_respect_later_opt_out_muting_and_paused_flights(service, flight_url, clock):
    tenants = ("opted-out", "muted", "paused")
    for tenant in tenants:
        service.set_preferences(tenant, diagnostics=True)
    monitors = {
        tenant: service.create_monitor(tenant, flight_url, "notice-" + tenant) for tenant in tenants
    }
    fail(service, clock, code="unsupported_itinerary")
    assert len(pending(service)) == 3
    service.set_preferences("opted-out", diagnostics=False)
    service.set_preferences("muted", muted=True)
    service.set_status("paused", monitors["paused"]["id"], "paused")
    sink = Recorder()
    assert service.deliver_notices(sink) == 0 and sink.notices == []
    assert pending(service) == []  # Dropped, never held back for later.


def test_failed_sends_retry_a_bounded_number_of_times(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    monitor = service.create_monitor("alice", flight_url, "retrying")
    fail(service, clock, code="unsupported_itinerary")
    sink = Recorder(outcome=False)
    for attempt in range(1, 4):
        assert service.deliver_notices(sink) == 0
        assert len(sink.notices) == attempt
        clock[0] += 301
    assert pending(service) == []
    assert service.deliver_notices(sink) == 0 and len(sink.notices) == 3

    # A channel that raises is treated as a failed attempt, never as a crash.
    service.retry_collection("alice", monitor["id"])
    fail(service, clock, code="unsupported_itinerary")
    broken = Mock()
    broken.notify.side_effect = RuntimeError("transport detail that must not escape")
    assert service.deliver_notices(broken) == 0
    broken.notify.assert_called_once()


def test_no_channel_means_nothing_is_sent_and_nothing_is_retried(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    service.create_monitor("alice", flight_url, "no-channel")
    fail(service, clock, code="unsupported_itinerary")
    assert RoutedSink(service.webhooks).notify({}) is None
    assert service.deliver_notices(RoutedSink(service.webhooks)) == 0
    assert pending(service) == []
    assert service.deliver_notices(None) == 0  # Shadow mode has no channel either.


def test_worker_sends_notices_after_price_alerts(service, flight_url, clock):
    service.set_preferences("alice", diagnostics=True)
    service.create_monitor("alice", flight_url, "worker-notice")
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("unsupported_itinerary")
    sink = Recorder()
    result = Worker(service, provider, sink).tick()
    assert result["failed"] == 1 and result["notices_sent"] == 1
    assert sink.notices[0]["kind"] == "collection_blocked"
    shadow = Worker(service, provider).tick()
    assert shadow["notices_sent"] == 0 and shadow["shadow"] is True


@pytest.fixture
def connected(service, store, clock):
    accounts = Accounts(store, ProductConfig(), lambda: clock[0])
    tenant = accounts.register("diagnostic-reader@example.com", PASSWORD)["account"]["id"]
    sent = []

    def transport(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    connections = TelegramConnections(
        store,
        accounts,
        BOT_TOKEN,
        "fareflare_bot",
        "https://fareflare.test",
        transport=httpx.MockTransport(transport),
        clock=lambda: clock[0],
        service=service,
    )
    return connections, tenant, sent


def test_telegram_delivers_an_opted_in_notice_with_the_readers_settings(
    connected, service, flight_url, clock
):
    connections, tenant, sent = connected
    assert connections.notify({"tenant": tenant}) is None  # No chat connected yet.
    bind(connections, tenant)
    sent.clear()
    service.set_preferences(tenant, diagnostics=True, telegram_silent=True, locale="de-DE")
    service.create_monitor(tenant, flight_url, "telegram-notice")
    fail(service, clock, code="unsupported_itinerary")
    assert service.deliver_notices(RoutedSink(service.webhooks, connections)) == 1
    payload = sent[-1]
    assert payload["chat_id"] == "123" and payload["disable_notification"] is True
    assert payload["parse_mode"] == "HTML"
    assert "<b>⚠️ Price checks have stopped</b>" in payload["text"]
    assert "14.03.2027" in payload["text"]
    assert "Diagnostic code: unsupported_itinerary" in payload["text"]
    assert connections.notify({"tenant": "not-an-account"}) is None
    assert connections.notify({"tenant": "acct_" + "0" * 32}) is None


def test_a_blocked_bot_is_final_and_other_telegram_errors_are_retried(
    service, store, clock, flight_url
):
    accounts = Accounts(store, ProductConfig(), lambda: clock[0])
    tenant = accounts.register("blocked-reader@example.com", PASSWORD)["account"]["id"]
    replies = [(200, {"ok": True})]

    def transport(request):
        status, body = replies[-1]
        return httpx.Response(status, json=body)

    connections = TelegramConnections(
        store,
        accounts,
        BOT_TOKEN,
        "fareflare_bot",
        "https://fareflare.test",
        transport=httpx.MockTransport(transport),
        clock=lambda: clock[0],
        service=service,
    )
    bind(connections, tenant)
    monitor = service.create_monitor(tenant, flight_url, "blocked-bot")
    notice = {
        "tenant": tenant,
        "kind": "collection_failing",
        "code": "timeout",
        "failures": 5,
        "monitor": service.get_monitor(tenant, monitor["id"]),
    }
    replies.append((403, {"ok": False, "error_code": 403}))
    assert connections.notify(notice) is True
    replies.append((500, {"ok": False, "error_code": 500}))
    assert connections.notify(notice) is False


def test_the_bot_explains_failures_plainly_and_shows_codes_only_on_request(
    native_bot,  # noqa: F811
    service,
    flight_url,
    clock,
):
    _, tenant, _ = native_bot
    monitor = service.create_monitor(tenant, flight_url, "bot-diagnostics")
    fail(service, clock, times=2)
    detail = _press(native_bot, _call(native_bot, "/flights"), "Manage this flight")
    assert "The last check could not finish. Fareflare will try again." in detail.text
    assert "No price yet." in detail.text and "Waiting for the first" not in detail.text
    assert "timeout" not in detail.text and "Diagnostic" not in detail.text
    assert "Diagnostic notices" not in _call(native_bot, "/settings").text

    service.set_preferences(tenant, diagnostics=True)
    detail = _press(native_bot, _call(native_bot, "/flights"), "Manage this flight")
    assert "Diagnostic code: timeout · failed checks in a row: 2" in detail.text

    settings = _call(native_bot, "/settings")
    assert "Diagnostic notices: on" in settings.text
    off = _press(native_bot, settings, "Turn off diagnostic notices")
    assert "Diagnostic notices" not in off.text
    assert service.preferences(tenant)["diagnostics"] is False
    assert service.get_monitor(tenant, monitor["id"])["collection_status"] == "retrying"


def test_a_blocked_flight_tells_the_reader_what_to_do(native_bot, service, flight_url, clock):  # noqa: F811
    _, tenant, _ = native_bot
    service.create_monitor(tenant, flight_url, "bot-blocked")
    fail(service, clock, code="unsupported_itinerary")
    detail = _press(native_bot, _call(native_bot, "/flights"), "Manage this flight")
    assert "Price checks have stopped. Choose Retry collection to try again." in detail.text
    assert "unsupported_itinerary" not in detail.text


def test_notice_delivery_stops_when_its_time_budget_is_spent(service, flight_url, clock):
    for tenant in ("first", "second", "third"):
        service.set_preferences(tenant, diagnostics=True)
        service.create_monitor(tenant, flight_url, "budget-" + tenant)
    fail(service, clock, code="unsupported_itinerary")
    sink = Recorder()
    allowed = iter([True, False])
    assert service.deliver_notices(sink, should_continue=lambda: next(allowed)) == 1
    assert len(sink.notices) == 1 and len(pending(service)) == 2
    assert service.deliver_notices(sink) == 2
