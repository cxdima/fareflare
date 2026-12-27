from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from fareflare.refusals import LinkRefused
from fareflare.service import (
    BLOCKED,
    COLLECTING,
    IDLE,
    CapacityReached,
    MonitoringService,
    NotFound,
    QuotaReached,
    Reading,
)
from fareflare.store import Conflict, Document, DynamoStore, SQLiteStore
from fareflare.worker import Worker


def observe(service, monitor, clock, amount=50000, run="first"):
    return service.record(
        Reading(monitor["target_id"], amount, "USD", clock[0], "test-fixture"), run
    )


def test_a_flight_is_checked_every_six_minutes_unless_its_request_says_otherwise(
    service, flight_url, clock
):
    monitor = service.create_monitor("alice", flight_url, "default-interval")
    assert monitor["interval_seconds"] == service.default_interval_seconds == 360
    provider = Mock()
    provider.collect.side_effect = lambda target: Reading(
        monitor["target_id"], 30000, "USD", clock[0], "test-fixture"
    )
    assert service.collect_due(provider)["collected"] == 1
    target = service.store.get("target:" + monitor["target_id"])
    assert target.due == clock[0] + 360
    # Not checked again a second early, and checked when the six minutes are up.
    clock[0] += 359
    assert service.collect_due(provider) == {"collected": 0, "failed": 0, "skipped": 0}
    clock[0] += 1
    assert service.collect_due(provider)["collected"] == 1
    slower = service.create_monitor(
        "bob", flight_url.replace("hl=en-US", "hl=en"), "slower-interval", interval_seconds=1800
    )
    assert slower["interval_seconds"] == 1800


def test_customers_share_collection_but_not_monitor_ownership(service, flight_url):
    first = service.create_monitor("alice", flight_url, "request-one")
    second = service.create_monitor("bob", flight_url, "request-two")
    assert first["target_id"] == second["target_id"]
    assert first["id"] != second["id"]
    assert len(service.store.query("targets")) == 1
    assert [m["id"] for m in service.monitors_page("alice")["items"]] == [first["id"]]
    with pytest.raises(NotFound):
        service.get_monitor("bob", first["id"])
    with pytest.raises(NotFound):
        service.history("bob", first["id"])


def test_current_flights_are_read_from_every_page_and_leave_out_the_archive(
    service, store, flight_url, monkeypatch
):
    created = [service.create_monitor("alice", flight_url, f"listing-{i}")["id"] for i in range(5)]
    service.create_monitor("bob", flight_url, "listing-other")
    service.set_status("alice", created[0], "cancelled")
    service.set_status("alice", created[1], "paused")
    whole_page = store.page

    def two_at_a_time(partition, due_before=None, *, limit=100, cursor=None):
        return whole_page(partition, due_before, limit=min(limit, 2), cursor=cursor)

    # A listing must not stop at the first page the store returns.
    monkeypatch.setattr(store, "page", two_at_a_time)
    current = service.current_monitors("alice")
    assert {m["id"] for m in current} == set(created[1:])
    assert {m["status"] for m in current} == {"paused", "pending"}
    assert service.current_monitors("nobody") == []


def test_capacity_errors_are_typed_so_callers_never_match_on_wording(service, flight_url):
    service.monitor_limit = 1
    service.create_monitor("alice", flight_url, "quota-first")
    with pytest.raises(QuotaReached):
        service.create_monitor("alice", flight_url, "quota-second")
    # Both remain ordinary validation errors for callers that treat them alike.
    assert issubclass(QuotaReached, ValueError) and issubclass(CapacityReached, ValueError)


def test_idempotent_creation_and_conflicting_reuse(service, flight_url):
    first = service.create_monitor("alice", flight_url, "request-one")
    assert service.create_monitor("alice", flight_url, "request-one")["id"] == first["id"]
    with pytest.raises(Conflict):
        service.create_monitor("alice", flight_url, "request-one", interval_seconds=900)
    assert service.store.get("tenant:alice").data["monitors"] == 1


def test_a_request_without_an_interval_is_recognized_after_the_default_changed(service, flight_url):
    # As the version before wrote it down, when leaving the interval out meant ten minutes.
    before = service.create_monitor("alice", flight_url, "request-one", interval_seconds=600)
    retried = service.create_monitor("alice", flight_url, "request-one")
    assert retried["id"] == before["id"]
    assert service.store.get("tenant:alice").data["monitors"] == 1


def test_a_request_without_an_interval_is_recognized_where_the_shortest_is_longer(
    service, flight_url
):
    # Its default was, and is, the shortest interval this installation offers.
    service.min_interval_seconds = 900
    before = service.create_monitor("alice", flight_url, "request-one", interval_seconds=900)
    retried = service.create_monitor("alice", flight_url, "request-one")
    assert retried["id"] == before["id"] and retried["interval_seconds"] == 900


@pytest.mark.parametrize("partition", [COLLECTING, BLOCKED, IDLE])
def test_every_monitor_with_an_interval_is_found_however_its_flight_is_doing(
    service, flight_url, partition
):
    ten = service.create_monitor("alice", flight_url, "ten-minutes", interval_seconds=600)
    service.create_monitor("bob", flight_url, "half-an-hour", interval_seconds=1800)
    paused = service.create_monitor("carol", flight_url, "paused-flight", interval_seconds=600)
    stopped = service.create_monitor("dave", flight_url, "stopped-flight", interval_seconds=600)
    service.set_status("carol", paused["id"], "paused")
    service.set_status("dave", stopped["id"], "cancelled")
    target = service.store.get("target:" + ten["target_id"])
    service.store.commit([target.update(target.data, partition=partition)])
    found = service.monitors_checked_every(600)
    assert sorted(found) == sorted([ten["id"], paused["id"]])
    assert all(service.change_interval(monitor, 600, 360) for monitor in found)
    # The next check stays when it is.
    assert service.store.get(target.key).due == target.due
    assert service.monitors_checked_every(600) == []
    # One that has another interval by now is left as it is.
    assert not service.change_interval(ten["id"], 600, 1800)
    assert service.get_monitor("alice", ten["id"])["interval_seconds"] == 360


def test_changing_an_interval_keeps_what_happens_to_a_monitor_meanwhile(service, flight_url):
    monitor = service.create_monitor("alice", flight_url, "ten-minutes", interval_seconds=600)
    commit, raced = service.store.commit, []

    def race(documents):
        if not raced:
            raced.append(True)
            service.set_status("alice", monitor["id"], "paused")
        commit(documents)

    service.store.commit = race
    assert service.change_interval(monitor["id"], 600, 360)
    view = service.get_monitor("alice", monitor["id"])
    assert (view["status"], view["interval_seconds"]) == ("paused", 360)


def test_atomic_observation_and_durable_delivery_retry(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    observe(service, monitor, clock)
    # Simulate process death after price persistence, before event dispatch.
    restarted = MonitoringService(service.store, lambda: clock[0])
    assert restarted.process_events() == 1
    failing_sink = Mock()
    failing_sink.send.return_value = False
    assert restarted.deliver_due(failing_sink) == 0
    assert restarted.list_deliveries("alice")[0]["status"] == "pending"
    assert restarted.process_events() == 0
    clock[0] += 61
    failing_sink.send.return_value = True
    assert restarted.deliver_due(failing_sink) == 1
    assert restarted.deliver_due(failing_sink) == 0
    assert failing_sink.send.call_count == 2
    assert restarted.list_deliveries("alice")[0]["status"] == "sent"


def test_observation_deduplication_and_ordering(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    assert observe(service, monitor, clock)
    assert not observe(service, monitor, clock)
    with pytest.raises(Conflict):
        observe(service, monitor, clock, amount=49000)
    with pytest.raises(ValueError):
        observe(service, monitor, clock, run="older")
    assert len(service.history("alice", monitor["id"])) == 1


def test_event_fanout_is_independent_and_replay_safe(service, flight_url, clock):
    alice = service.create_monitor("alice", flight_url, "request-one")
    service.create_monitor("bob", flight_url, "request-two")
    observe(service, alice, clock)
    service.process_events()
    service.process_events()
    assert len(service.list_deliveries("alice")) == len(service.list_deliveries("bob")) == 1
    clock[0] += 900
    observe(service, alice, clock, amount=40000, run="drop")
    service.process_events()
    assert [d["reason"] for d in service.list_deliveries("alice")] == [
        "tracking_started",
        "new_low",
    ]


def test_cancel_does_not_remove_other_customer_or_target(service, flight_url, clock):
    alice = service.create_monitor("alice", flight_url, "request-one")
    bob = service.create_monitor("bob", flight_url, "request-two")
    service.set_status("alice", alice["id"], "cancelled")
    service.set_status("alice", alice["id"], "cancelled")
    assert service.store.get("tenant:alice").data["monitors"] == 0
    observe(service, bob, clock)
    service.process_events()
    assert not service.list_deliveries("alice")
    assert len(service.list_deliveries("bob")) == 1
    with pytest.raises(ValueError):
        service.set_status("alice", alice["id"], "active")


def test_pause_suppresses_queued_alerts_and_resume_rebases_cursor(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    observe(service, monitor, clock)
    service.process_events()
    service.set_status("alice", monitor["id"], "paused")
    sink = Mock()
    assert service.deliver_due(sink) == 0
    sink.send.assert_not_called()
    clock[0] += 900
    observe(service, monitor, clock, amount=40000, run="while-paused")
    service.process_events()
    service.set_status("alice", monitor["id"], "active")
    clock[0] += 900
    observe(service, monitor, clock, amount=35000, run="after-resume")
    service.process_events()
    assert service.get_monitor("alice", monitor["id"])["status"] == "active"
    assert service.list_deliveries("alice")[-1]["reason"] == "new_low"


def test_an_alert_is_retried_through_a_long_outage(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    observe(service, monitor, clock)
    service.process_events()
    sink = Mock()
    sink.send.side_effect = RuntimeError("temporary outage")
    for _ in range(30):
        service.deliver_due(sink)
        clock[0] += 900  # Never longer than this between two tries.
    assert sink.send.call_count == 30
    assert service.list_deliveries("alice")[0]["status"] == "pending"
    sink.send.side_effect = None
    sink.send.return_value = True
    assert service.deliver_due(sink) == 1


def test_the_newest_alert_takes_the_place_of_one_that_could_not_be_sent(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    failing, working = Mock(), Mock()
    failing.send.return_value = False
    working.send.return_value = True
    for run, amount in enumerate((50000, 40000, 35000)):
        observe(service, monitor, clock, amount=amount, run=str(run))
        service.process_events()
        service.deliver_due(failing)
        clock[0] += 60
    # The third inherited the wait of the ones it replaced: an outage is not asked faster.
    assert [d["status"] for d in service.list_deliveries("alice")] == [
        "suppressed",
        "suppressed",
        "pending",
    ]
    assert failing.send.call_count < 3
    clock[0] += 900
    assert service.deliver_due(working) == 1
    assert working.send.call_args.args[0]["observation"]["amount_minor"] == 35000
    clock[0] += 900
    observe(service, monitor, clock, amount=30000, run="after")
    service.process_events()
    assert service.deliver_due(working) == 1


@pytest.mark.parametrize("waiting", [0, 1, 3])
def test_an_alert_given_up_by_an_older_release_no_longer_blocks(
    service, flight_url, clock, waiting
):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    for index in range(waiting + 1):
        observe(service, monitor, clock, amount=50000 - index * 1000, run=str(index))
        service.process_events()
        clock[0] += 900
    stuck = service.store.get("delivery:" + service.list_deliveries("alice")[0]["id"])
    given_up = {**stuck.data, "status": "dead_letter", "attempts": 5}
    service.store.commit([stuck.update(given_up, partition="deliveries_done")])
    sink = Mock()
    sink.send.return_value = True
    assert service.deliver_due(sink) == 0
    for amount in (40000, 39000):
        observe(service, monitor, clock, amount=amount, run=str(amount))
        assert service.process_events() == 1
        assert service.deliver_due(sink) == 1
        assert sink.send.call_args.args[0]["observation"]["amount_minor"] == amount
        clock[0] += 900
    statuses = [d["status"] for d in service.list_deliveries("alice")]
    assert statuses == ["suppressed"] * (waiting + 1) + ["sent"] * 2


def test_a_big_drop_while_muted_is_measured_from_before(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")

    def price(amount):
        clock[0] += 900
        observe(service, monitor, clock, amount=amount, run=str(clock[0]))
        service.process_events()

    price(19200)
    price(26400)
    service.set_preferences("alice", muted=True)
    price(20000)
    service.set_preferences("alice", muted=False)
    price(20000)
    assert len(service.list_deliveries("alice")) == 1
    price(19900)
    alert = service.list_deliveries("alice")[-1]
    assert alert["reason"] == "price_drop"
    assert alert["previous"] == {"price_minor": 20000, "low_minor": 19200, "high_minor": 26400}


def test_an_alert_nobody_can_receive_is_not_retried(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    observe(service, monitor, clock)
    service.process_events()
    sink = Mock()
    sink.send.return_value = None
    assert service.deliver_due(sink) == 0
    clock[0] += 4000
    assert service.deliver_due(sink) == 0
    assert sink.send.call_count == 1
    assert service.list_deliveries("alice")[0]["status"] == "suppressed"


def test_one_failing_account_does_not_delay_the_others(service, flight_url, clock):
    for number in range(20):
        monitor = service.create_monitor("broken", flight_url, f"request-{number:03}")
    service.create_monitor("muted", flight_url, "request-muted")
    service.create_monitor("alice", flight_url, "request-one")
    observe(service, monitor, clock)
    service.process_events()
    service.set_preferences("muted", muted=True)
    clock[0] += 1
    received = []

    def send(delivery):
        received.append(delivery["tenant"])
        return delivery["tenant"] == "alice"

    sink = Mock()
    sink.send.side_effect = send
    result = Worker(service, Mock(), sink, monotonic=lambda: 0).tick()
    assert result["alerts_sent"] == 1
    assert received.count("alice") == 1 and "muted" not in received


def test_a_reactivated_account_is_watched_again_and_holds_up_nobody(service, flight_url, clock):
    def status(value):
        account = service.store.get("account:acct_a") or Document("account:acct_a", "accounts", {})
        data = {"id": "acct_a", "auth_epoch": 0, "status": value}
        service.store.commit([account.update(data)])

    status("active")
    shared = service.create_monitor("acct_a", flight_url, "shared-flight")
    paused = service.create_monitor("acct_a", flight_url, "paused-flight")
    service.set_status("acct_a", paused["id"], "paused")
    service.create_monitor("bob", flight_url, "request-bob")
    status("suspended")
    observe(service, shared, clock)
    assert service.process_events() == 1
    target = service.store.get("target:" + shared["target_id"])
    service.store.commit([target.update(target.data, partition=IDLE)])
    status("active")
    service.resume_account("acct_a")
    # A worker that read the account before this can no longer take the flight away.
    seen = service.store.get("target:" + shared["target_id"])
    service.resume_account("acct_a")
    with pytest.raises(Conflict):
        service.store.commit([seen.update(seen.data, partition=IDLE)])
    target = service.store.get("target:" + shared["target_id"])
    assert (target.partition, target.due) == (COLLECTING, clock[0])
    clock[0] += 900
    observe(service, shared, clock, amount=40000, run="after")
    assert service.process_events() == 1
    assert not service.store.query("events_pending")
    assert [d["monitor_id"] for d in service.list_deliveries("acct_a")] == [shared["id"]]
    assert service.get_monitor("acct_a", paused["id"])["status"] == "paused"


def test_collection_failure_keeps_intent_and_previous_price(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    provider = Mock()
    provider.collect.return_value = Reading(monitor["target_id"], 50000, "USD", clock[0], "fixture")
    assert service.collect_due(provider)["collected"] == 1
    service.process_events()
    clock[0] += 901
    provider.collect.side_effect = RuntimeError("cookie=DO-NOT-PERSIST")
    assert service.collect_due(provider)["failed"] == 1
    view = service.get_monitor("alice", monitor["id"])
    assert view["latest"]["amount_minor"] == 50000
    assert view["last_error"] == "collection_failed"
    assert "DO-NOT-PERSIST" not in str(view)
    assert service.collect_due(provider)["failed"] == 0  # Backoff, no immediate retry.


def test_leases_prevent_duplicate_collection_and_fence_old_workers(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    target = service.store.get("target:" + monitor["target_id"])
    service.store.commit(
        [target.update({**target.data, "lease_token": "new-worker", "lease_until": clock[0] + 120})]
    )
    provider = Mock()
    assert service.collect_due(provider)["skipped"] == 1
    provider.collect.assert_not_called()
    with pytest.raises(Conflict):
        service.record(
            Reading(monitor["target_id"], 40000, "USD", clock[0], "fixture"),
            "stale-worker",
            "old-worker",
        )


def test_currency_mismatch_and_wrong_target_are_rejected(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    with pytest.raises(ValueError):
        service.record(
            Reading(monitor["target_id"], 40000, "EUR", clock[0], "fixture"), "wrong-currency"
        )
    provider = Mock()
    provider.collect.return_value = Reading("different-target", 40000, "USD", clock[0], "fixture")
    assert service.collect_due(provider)["failed"] == 1
    assert service.history("alice", monitor["id"]) == []


def test_atomic_commit_rolls_back_all_documents_on_revision_conflict(store):
    doc = Document("existing", "test", {"value": 1})
    store.commit([doc])
    with pytest.raises(Conflict):
        store.commit([Document("new", "test", {}), doc.update({"value": 2})])
    assert store.get("new") is None
    assert store.get("existing").data == {"value": 1}


def test_dynamo_adapter_rejects_stable_resource_names():
    with pytest.raises(ValueError):
        DynamoStore("gfpricetracker-prices")


def test_concurrent_local_idempotent_creates_have_one_effect(tmp_path, flight_url, clock):
    service = MonitoringService(SQLiteStore(tmp_path / "concurrent.db"), lambda: clock[0])
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: service.create_monitor("alice", flight_url, "same-request"), range(4)
            )
        )
    assert len({m["id"] for m in results}) == 1
    assert len(service.monitors_page("alice")["items"]) == 1


def test_out_of_order_event_discovery_waits_for_missing_sequence(
    service, flight_url, clock, monkeypatch
):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    observe(service, monitor, clock)
    clock[0] += 900
    observe(service, monitor, clock, amount=40000, run="second")
    from fareflare.store import Page

    original_page = service.store.page

    def page(partition, *args, **kwargs):
        result = original_page(partition, *args, **kwargs)
        return (
            Page(list(reversed(result.items)), result.cursor)
            if partition == "events_pending"
            else result
        )

    monkeypatch.setattr(service.store, "page", page)
    assert service.process_events() == 1
    assert service.process_events() == 1
    assert [d["reason"] for d in service.list_deliveries("alice")] == [
        "tracking_started",
        "new_low",
    ]


def test_failed_observation_transaction_never_advances_price_without_event(
    service, flight_url, clock, monkeypatch
):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    commit = service.store.commit
    monkeypatch.setattr(
        service.store, "commit", Mock(side_effect=RuntimeError("storage unavailable"))
    )
    with pytest.raises(RuntimeError):
        observe(service, monitor, clock)
    assert service.get_monitor("alice", monitor["id"])["latest"] is None
    assert service.store.query("events_pending") == []
    monkeypatch.setattr(service.store, "commit", commit)
    assert observe(service, monitor, clock)
    assert service.process_events() == 1


def test_delivery_lease_excludes_another_worker(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "request-one")
    observe(service, monitor, clock)
    service.process_events()
    other = Mock()
    sink = Mock()

    def send(delivery):
        assert service.deliver_due(other) == 0
        other.send.assert_not_called()
        return True

    sink.send.side_effect = send
    assert service.deliver_due(sink) == 1
    sink.send.assert_called_once()


def test_expiry_preserves_customer_record_and_allows_local_date_grace(service, flight_url, clock):
    from datetime import UTC, datetime

    monitor = service.create_monitor("alice", flight_url, "request-one")
    provider = Mock()
    provider.collect.side_effect = lambda target: Reading(
        target["id"], 40000, "USD", clock[0], "fixture"
    )
    clock[0] = int(datetime(2027, 3, 15, tzinfo=UTC).timestamp())
    assert service.collect_due(provider)["collected"] == 1
    clock[0] = int(datetime(2027, 3, 16, tzinfo=UTC).timestamp())
    service.collect_due(provider)
    assert service.get_monitor("alice", monitor["id"])["status"] == "expired"
    assert len(service.monitors_page("alice")["items"]) == 1
    assert service.store.query("targets") == []


def test_creation_validates_interval_identity_quota_and_dates(service, flight_url, clock):
    with pytest.raises(ValueError):
        service.create_monitor("bad:tenant", flight_url, "valid-request")
    with pytest.raises(ValueError):
        service.create_monitor("alice", flight_url, "short")
    with pytest.raises(ValueError):
        service.create_monitor("alice", flight_url, "valid-request", interval_seconds=1)
    service.store.commit([Document("tenant:alice", "tenants", {"monitors": 100})])
    with pytest.raises(ValueError, match="quota"):
        service.create_monitor("alice", flight_url, "valid-request")
    clock[0] += 365 * 86400
    with pytest.raises(LinkRefused) as refused:
        service.create_monitor("bob", flight_url, "valid-request")
    assert refused.value.check == "departed"


def test_repeated_resume_does_not_skip_an_unprocessed_drop(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "resume-regression")
    observe(service, monitor, clock)
    service.process_events()
    clock[0] += 900
    observe(service, monitor, clock, amount=40000, run="drop")
    service.set_status("alice", monitor["id"], "active")
    service.process_events()
    assert [d["observation"]["amount_minor"] for d in service.list_deliveries("alice")] == [
        50000,
        40000,
    ]


def test_delivery_order_survives_failure_and_multiple_workers(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "ordered-regression")
    for index, amount in enumerate((50000, 40000, 35000)):
        observe(service, monitor, clock, amount=amount, run=str(index))
        clock[0] += 900
    service.process_events()
    failed = Mock()
    failed.send.return_value = False
    assert service.deliver_due(failed) == 0
    assert failed.send.call_count == 1
    received = []
    sink = Mock()

    def send(delivery):
        # A second worker cannot overtake a leased predecessor.
        assert service.deliver_due(Mock()) == 0
        received.append(delivery["observation"]["amount_minor"])
        return True

    sink.send.side_effect = send
    assert service.deliver_due(sink) == 0
    clock[0] += 61
    # The first could not be sent, so the next one, which is newer, took its place.
    assert sum(service.deliver_due(sink) for _ in range(3)) == 2
    assert received == [40000, 35000]


def test_pause_then_resume_suppresses_pre_pause_queue(service, flight_url, clock):
    monitor = service.create_monitor("alice", flight_url, "epoch-regression")
    observe(service, monitor, clock)
    service.process_events()
    service.set_status("alice", monitor["id"], "paused")
    service.set_status("alice", monitor["id"], "active")
    sink = Mock()
    assert service.deliver_due(sink) == 0
    sink.send.assert_not_called()


def test_unsupported_collection_is_blocked_without_losing_intent(service, flight_url):
    from fareflare.contracts import CollectionFailure

    monitor = service.create_monitor("alice", flight_url, "unsupported-test")
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("unsupported_itinerary")
    assert service.collect_due(provider)["failed"] == 1
    view = service.get_monitor("alice", monitor["id"])
    assert view["last_error"] == "unsupported_itinerary"
    assert view["collection_status"] == "blocked"
    assert service.collect_due(provider)["failed"] == 0
    provider.collect.assert_called_once()
