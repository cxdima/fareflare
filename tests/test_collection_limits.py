"""Google can turn away a worker across flights and across cold starts."""

from unittest.mock import Mock

import pytest

from fareflare.collection_limits import KEY, WINDOW_SECONDS, collection_limit
from fareflare.contracts import CHECK_INTERVAL_SECONDS, RETRY_SECONDS, CollectionFailure, Reading
from fareflare.links import itinerary_link
from fareflare.service import MonitoringService
from fareflare.store import Conflict, Document
from fareflare.worker import Worker
from tests.test_links import change_token

# Flights only Google prices, because their prices are in yen.
URLS = [
    itinerary_link(
        [
            {
                "date": "2027-03-14",
                "legs": [
                    {"origin": "DEN", "destination": "DFW", "airline": "UA", "number": number}
                ],
            }
        ],
        adults=adults,
        currency="JPY",
    )
    for number, adults in (("414", 1), ("414", 2), ("1565", 1))
]


@pytest.fixture
def flights(service):
    return [
        service.create_monitor(tenant, url, "failing-flight")
        for tenant, url in zip(("alice", "bob", "charlie"), URLS, strict=True)
    ]


def good_price(target, now, amount=20000):
    return Reading(target["id"], amount, target["currency"], now, "test-fixture")


def start_outage(service, clock):
    for index, code in enumerate(
        ("challenge", "flights_home", "flights_home", "provider_error", "challenge")
    ):
        if index:
            clock[0] += 300
        provider = Mock()
        provider.collect.side_effect = CollectionFailure(code)
        batch = service.collect_batch(provider)
        assert batch.failure_codes == {code: 1} and not batch.outage_probe
        if index < 4:
            assert collection_limit(service.store).due <= clock[0] + 300
    limit = collection_limit(service.store)
    assert limit.due == clock[0] + RETRY_SECONDS
    assert limit.data == {"outage": True}
    return limit.due


def test_shared_pause_rotates_oldest_first_and_never_charges_waiting_flights(
    service, clock, flights
):
    resume = start_outage(service, clock)
    store = service.store
    before = store.query("targets")
    assert len(before) == len(flights) == 3
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("timeout")
    clock[0] = resume - 1
    worker = Worker(MonitoringService(store, lambda: clock[0]), provider)
    waiting = worker.tick(max_targets=5, period_seconds=60)
    assert waiting["outage_wait_seconds"] == 1 and not waiting["outage_probe"]
    assert waiting["challenge_wait_seconds"] == 0
    assert waiting["collected"] == waiting["failed"] == waiting["skipped"] == 0
    assert store.query("targets") == before
    provider.collect.assert_not_called()
    for flight in flights:
        tenant = flight["tenant"]
        assert service.get_monitor(tenant, flight["id"])["next_check_at"] == resume
        assert service.current_monitors(tenant)[0]["next_check_at"] == resume
        assert service.monitors_page(tenant)["items"][0]["next_check_at"] == resume
    for i in range(6):
        clock[0] = resume + i * RETRY_SECONDS
        result = worker.tick(max_targets=5, period_seconds=60)
        assert result["outage_probe"] and result["failure_codes"] == {"timeout": 1}
        # The other flights waited in this run too.
        assert result["sources"]["google"] == {"collected": 0, "failed": 1, "held": 1}
        assert worker.tick(max_targets=5)["outage_wait_seconds"] == RETRY_SECONDS
    checked = [call.args[0]["id"] for call in provider.collect.call_args_list]
    assert checked == [doc.data["spec"]["id"] for doc in before] * 2
    assert all(store.get(doc.key).data["failures"] == doc.data["failures"] + 2 for doc in before)


def test_a_bulk_import_gets_one_turn_per_round_across_pages_and_cold_starts(
    service, clock, flights, monkeypatch
):
    store = service.store
    clock[0] = start_outage(service, clock) + 60
    original = [doc.data["spec"]["id"] for doc in store.query("targets")]
    bulk = []
    for index in range(23):
        url = change_token(
            URLS[0], lambda msg, i=index: setattr(msg.segments[0].legs[0], "number", str(500 + i))
        )
        flight = service.create_monitor("bulk", url, f"new-flight-{index}")
        assert flight["next_check_at"] == clock[0]
        key = "target:" + flight["target_id"]
        doc = store.get(key)
        assert doc.due == clock[0]
        if index < 7:
            # Flights imported before this change used zero as "due now".
            store.commit([doc.update(doc.data, due=0)])
        bulk.append(flight["target_id"])
        clock[0] += 1

    page = store.page

    def short_pages(partition, due_before=None, *, limit=100, cursor=None, reverse=False):
        return page(partition, due_before, limit=min(limit, 5), cursor=cursor, reverse=reverse)

    monkeypatch.setattr(store, "page", short_pages)
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("flights_home")
    for n in range(12):
        # A single-check worker can still see past a whole page from one owner.
        restarted = MonitoringService(store, lambda: clock[0])
        result = restarted.collect_batch(provider, limit=1)
        assert result.outage_probe and result.counts["failed"] == 1
        state = collection_limit(store).data
        expected = [*original, bulk[n // 4]]
        assert provider.collect.call_args.args[0]["id"] == expected[n % 4]
        assert state.get("remaining", []) == ["target:" + k for k in expected[n % 4 + 1 :]]
        assert set(state) <= {"outage", "remaining"}
        assert restarted.collect_batch(provider).outage_wait_seconds == RETRY_SECONDS
        clock[0] += RETRY_SECONDS
    assert provider.collect.call_count == 12


def test_shared_flight_takes_one_slot_and_cancelled_turn_is_skipped(service, clock, flights):
    clock[0] = start_outage(service, clock)
    store = service.store
    first, second, third = store.query("targets")
    service.create_monitor("also-watching", first.data["spec"]["url"], "shared-flight")
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("timeout")
    assert service.collect_batch(provider, limit=1).outage_probe
    assert collection_limit(store).data["remaining"] == [second.key, third.key]
    cancel = next(f for f in flights if "target:" + f["target_id"] == second.key)
    service.set_status(cancel["tenant"], cancel["id"], "cancelled")
    clock[0] += RETRY_SECONDS
    result = service.collect_batch(provider, limit=1)
    assert result.outage_probe and provider.collect.call_count == 2
    assert provider.collect.call_args.args[0]["id"] == third.data["spec"]["id"]
    assert store.get(second.key).partition == "targets_idle"
    assert collection_limit(store).data == {"outage": True}


def test_new_watchers_preserve_an_existing_wait_but_cannot_inherit_a_cancelled_one(service, clock):
    original = service.create_monitor("alice", URLS[0], "original-flight")
    key = "target:" + original["target_id"]
    queued_at = clock[0]
    clock[0] += 60
    shared = service.create_monitor("bob", URLS[0], "shared-flight")
    assert service.store.get(key).due == queued_at
    service.set_status("alice", original["id"], "cancelled")
    service.set_status("bob", shared["id"], "cancelled")

    clock[0] += RETRY_SECONDS
    service.create_monitor("charlie", URLS[0], "later-flight")
    assert service.store.get(key).due == clock[0]


def test_outdated_saved_turns_cannot_consume_the_only_slot(service, clock, flights):
    clock[0] = start_outage(service, clock)
    store = service.store
    state = collection_limit(store)
    first, second, third = store.query("targets")
    store.commit(
        [
            state.update({"outage": True, "remaining": ["target:missing", first.key, second.key]}),
            first.update(first.data, due=clock[0] + 3600),
            second.update(second.data, partition="targets_idle"),
        ]
    )
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("challenge")
    result = service.collect_batch(provider, limit=1)
    assert result.outage_probe and result.counts["skipped"] == 3
    provider.collect.assert_called_once_with(third.data["spec"])
    assert collection_limit(store).due == clock[0] + RETRY_SECONDS


def test_reactivation_during_idle_cleanup_keeps_the_flight_queued(
    service, clock, flights, monkeypatch
):
    clock[0] = start_outage(service, clock)
    store = service.store
    first, second, _ = store.query("targets")
    paused = next(f for f in flights if "target:" + f["target_id"] == first.key)
    service.set_status(paused["tenant"], paused["id"], "paused")
    commit = store.commit

    def reactivate(writes):
        assert writes[0].key == first.key and writes[0].partition == "targets_idle"
        monkeypatch.setattr(store, "commit", commit)
        service.set_status(paused["tenant"], paused["id"], "active")
        commit(writes)

    monkeypatch.setattr(store, "commit", reactivate)
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("timeout")
    result = service.collect_batch(provider, limit=1)
    assert result.outage_probe and result.counts["skipped"] == 1
    provider.collect.assert_called_once_with(second.data["spec"])
    assert store.get(first.key).partition == "targets"
    assert store.get(first.key).due == clock[0]


def test_an_invalid_batch_size_never_spends_an_outage_slot(service, clock, flights):
    clock[0] = start_outage(service, clock)
    before = collection_limit(service.store)
    provider = Mock()
    for limit in (0, -1, True, 1001):
        with pytest.raises(ValueError):
            service.collect_batch(provider, limit=limit)
    assert collection_limit(service.store) == before
    provider.collect.assert_not_called()


def test_account_is_read_once_for_planning_and_rechecked_before_a_probe(
    service, clock, monkeypatch
):
    store = service.store
    account = Document("account:acct_bulk", "accounts", {"status": "active"})
    store.commit([account])
    for i, url in enumerate(URLS[:2]):
        service.create_monitor("acct_bulk", url, f"bulk-flight-{i}")
    clock[0] += 1
    other = service.create_monitor("alice", URLS[2], "other-flight")
    store.commit(
        [Document(KEY, "provider_limits", {"outage": True}, expires_at=clock[0] + WINDOW_SECONDS)]
    )
    get = store.get
    reads = []

    def disable_before_claim(key):
        if key == account.key:
            reads.append(key)
            if len(reads) == 2:
                store.commit([get(key).update({"status": "disabled"})])
        return get(key)

    monkeypatch.setattr(store, "get", disable_before_claim)
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("timeout")
    batch = service.collect_batch(provider)
    assert batch.outage_probe and batch.counts["skipped"] == 1
    assert len(reads) == 2
    provider.collect.assert_called_once()
    assert provider.collect.call_args.args[0]["id"] == other["target_id"]


def test_outage_discovery_honors_the_worker_budget_without_charging_a_turn(service, clock, flights):
    clock[0] = start_outage(service, clock)
    prior = collection_limit(service.store)
    provider = Mock()
    result = service.collect_batch(provider, should_continue=Mock(side_effect=[True, False]))
    assert not result.outage_probe
    assert collection_limit(service.store) == prior
    assert all(not d.data.get("lease_token") for d in service.store.query("targets"))
    provider.collect.assert_not_called()


def test_first_verified_probe_sends_a_drop_and_restores_the_normal_schedule(
    service, clock, flights
):
    provider, sink = Mock(), Mock()
    sink.send.return_value = True
    provider.collect = Mock(side_effect=lambda target: good_price(target, clock[0], 30000))
    worker = Worker(service, provider, sink)
    assert worker.tick(max_targets=5)["alerts_sent"] == len(flights)
    clock[0] += CHECK_INTERVAL_SECONDS
    clock[0] = start_outage(service, clock)
    # A provider that supports a single load must receive a probe, even on a retry.
    provider.collect_probe = Mock(side_effect=lambda target: good_price(target, clock[0]))
    result = worker.tick(max_targets=5)
    assert result["outage_probe"] and result["collected"] == result["alerts_sent"] == 1
    assert provider.collect_probe.call_count == 1
    ident = provider.collect_probe.call_args.args[0]["id"]
    target = service.store.get("target:" + ident)
    assert target.due == clock[0] + CHECK_INTERVAL_SECONDS
    assert target.data["latest"]["amount_minor"] == 20000
    delivery = sink.send.call_args.args[0]
    assert delivery["reason"] == "new_low" and delivery["observation"]["observed_at"] == clock[0]
    assert delivery["tenant"] == next(f["tenant"] for f in flights if f["target_id"] == ident)
    limit = collection_limit(service.store)
    assert not limit.data and not limit.due
    assert worker.tick(max_targets=5)["collected"] == 2
    clock[0] += CHECK_INTERVAL_SECONDS
    assert worker.tick(max_targets=5)["collected"] == 3


def test_waiting_for_google_does_not_hold_a_queued_alert(service, clock, flights):
    provider, sink = Mock(), Mock()
    provider.collect.side_effect = lambda target: good_price(target, clock[0])
    assert service.collect_due(provider)["collected"] == len(flights)
    clock[0] += CHECK_INTERVAL_SECONDS
    start_outage(service, clock)
    result = Worker(service, provider, sink).tick()
    assert result["outage_wait_seconds"] == RETRY_SECONDS
    assert result["events_processed"] == result["alerts_sent"] == len(flights)


def test_a_mismatched_reading_cannot_reopen_collection(service, clock, flights):
    clock[0] = start_outage(service, clock)
    wrong = Mock()
    wrong.collect.return_value = Reading("wrong", 10000, "USD", clock[0], "test-fixture")
    result = service.collect_batch(wrong)
    assert result.outage_probe and result.failure_codes == {"collection_failed": 1}
    assert service.collect_batch(wrong).outage_wait_seconds == RETRY_SECONDS
    assert all(service.history(f["tenant"], f["id"]) == [] for f in flights)


def test_a_crash_mid_probe_holds_the_slot_but_only_until_the_next_turn(service, clock, flights):
    clock[0] = start_outage(service, clock)
    provider = Mock()
    provider.collect.side_effect = SystemExit
    with pytest.raises(SystemExit):
        service.collect_batch(provider)
    first = provider.collect.call_args.args[0]["id"]
    clock[0] += 180
    assert service.collect_batch(provider).outage_wait_seconds == RETRY_SECONDS - 180
    clock[0] += RETRY_SECONDS - 180
    provider.collect.side_effect = CollectionFailure("flights_home")
    assert service.collect_batch(provider).outage_probe
    assert provider.collect.call_args.args[0]["id"] != first


def test_two_workers_competing_for_different_flights_can_take_only_one_slot(
    service, clock, flights, monkeypatch
):
    clock[0] = start_outage(service, clock)
    store = service.store
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("challenge")
    commit = store.commit

    def race(writes):
        monkeypatch.setattr(store, "commit", commit)
        assert MonitoringService(store, lambda: clock[0]).collect_batch(provider).outage_probe
        commit(writes)

    monkeypatch.setattr(store, "commit", race)
    losing = service.collect_batch(provider)
    assert not losing.outage_probe and not losing.counts["failed"]
    assert provider.collect.call_count == 1
    assert all(not d.data.get("lease_token") for d in store.query("targets"))


def test_one_flight_even_with_two_watchers_cannot_delay_another(service, clock):
    for tenant in ("alice", "bob"):
        service.create_monitor(tenant, URLS[0], "same-flight")
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("flights_home")
    for _ in range(7):
        assert service.collect_batch(provider).counts["failed"] == 1
        clock[0] += RETRY_SECONDS
    service.create_monitor("carol", URLS[1], "different-flight")
    provider.collect.side_effect = lambda target: good_price(target, clock[0])
    assert service.collect_batch(provider).counts["collected"] == 2


def test_timeouts_do_not_open_an_outage_and_idle_installations_start_fresh(service, clock, flights):
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("timeout")
    for _ in range(3):
        assert service.collect_due(provider)["failed"] == len(flights)
        clock[0] += RETRY_SECONDS
    start_outage(service, clock)
    clock[0] += WINDOW_SECONDS
    # No background TTL cleanup is needed, even on SQLite.
    result = service.collect_batch(provider)
    assert not result.outage_probe and result.counts["failed"] == len(flights)


@pytest.mark.parametrize("reset", ["age", "verified"])
def test_old_refusals_do_not_count_toward_a_new_outage(service, clock, flights, reset):
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("flights_home")
    for _ in range(4):
        assert service.collect_due(provider)["failed"] == 1
        clock[0] += 300
    if reset == "verified":
        priced = Mock()
        priced.collect.side_effect = lambda target: good_price(target, clock[0])
        assert service.collect_due(priced, limit=1)["collected"] == 1
        clock[0] += 300
    else:
        clock[0] += WINDOW_SECONDS
    assert service.collect_due(provider)["failed"] == 1
    assert len(collection_limit(service.store).data["recent"]) == 1


def test_a_legacy_pause_is_respected_and_a_write_conflict_preserves_the_retry(
    service, clock, flights, monkeypatch
):
    store = service.store
    store.commit([Document(KEY, "provider_limits", {}, due=clock[0] + 60)])
    provider = Mock()
    provider.collect.side_effect = CollectionFailure("challenge")
    assert service.collect_batch(provider).challenge_wait_seconds == 60
    clock[0] += 60
    commit = store.commit

    def conflict(writes):
        if writes[0].key == KEY:
            monkeypatch.setattr(store, "commit", commit)
            raise Conflict("competing update")
        commit(writes)

    monkeypatch.setattr(store, "commit", conflict)
    assert service.collect_due(provider)["failed"] == 1
    assert service.collect_batch(provider).challenge_wait_seconds == 300
    assert sum(d.data.get("failures", 0) for d in store.query("targets")) == 1
