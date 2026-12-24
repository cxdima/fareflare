"""The status page reports whether checks run and how the last day went."""

import pytest
from fastapi.testclient import TestClient

from fareflare.api import create_app
from fareflare.health import KEY, RETAINED_HOURS, record_run, status_report
from fareflare.sources import GOOGLE, SKIPLAGGED
from fareflare.store import Conflict, Document

HOUR = 3600
NOW = 1_800_000_000 - 1_800_000_000 % HOUR + 600  # ten minutes into an hour
NO_CHECKS = {"checks": 0, "succeeded": 0}
SKIPLAGGED_IS, GOOGLE_IS = (
    {"name": source.label, "flights": source.flights(searches=False)}
    for source in (SKIPLAGGED, GOOGLE)
)


def component(report, name):
    return next(item for item in report["components"] if item["id"] == name)


def run(skiplagged=(0, 0), google=(0, 0), held=()):
    """What a worker reports: prices recorded and checks failed, by source. The flights of
    the sources in ``held`` had to wait."""
    return {
        "collected": skiplagged[0] + google[0],
        "failed": skiplagged[1] + google[1],
        "sources": {
            name: {"collected": collected, "failed": failed, "held": int(name in held)}
            for name, (collected, failed) in (("skiplagged", skiplagged), ("google", google))
        },
    }


def of_source(report, name):
    sources = component(report, "price_checks")["sources"]
    return next(item for item in sources if item["id"] == name)


def test_runs_are_folded_into_hourly_counters_and_old_hours_are_dropped(store):
    record_run(store, NOW - 50 * HOUR, {"collected": 9, "failed": 0})
    record_run(store, NOW - HOUR, {"collected": 2, "failed": 1, "alerts_sent": 1})
    record_run(store, NOW, {"collected": 1, "failed": 0, "failure_codes": {}})
    record_run(store, NOW + 60, {"collected": 0, "failed": 1, "failure_codes": {"timeout": 1}})

    data = store.get(KEY).data
    current = str(NOW - NOW % HOUR)
    assert data["last_worker_at"] == NOW + 60
    # The latest run's own counters stay on the record for operators.
    assert data["failure_codes"] == {"timeout": 1}
    none = {"collected": 0, "failed": 0, "held": 0}
    assert data["hours"][current] == {
        "runs": 2,
        "collected": 1,
        "failed": 1,
        "alerts_sent": 0,
        # A run from before there were two sources checked Google.
        "sources": {"skiplagged": none, "google": {"collected": 1, "failed": 1, "held": 0}},
    }
    assert data["hours"][str(NOW - HOUR - 600)] == {
        "runs": 1,
        "collected": 2,
        "failed": 1,
        "alerts_sent": 1,
        "sources": {"skiplagged": none, "google": {"collected": 2, "failed": 1, "held": 0}},
    }
    assert len(data["hours"]) == 2
    assert all(int(start) > NOW - RETAINED_HOURS * HOUR for start in data["hours"])


def test_a_new_installation_reports_that_nothing_is_recorded_yet(store):
    report = status_report(store, NOW)

    assert report["status"] == "unknown"
    assert component(report, "website")["status"] == "operational"
    assert component(report, "price_checks") == {
        "id": "price_checks",
        "status": "unknown",
        "reason": None,
        "last_run_at": None,
        "checks": 0,
        "succeeded": 0,
        "sources": [
            {"id": "skiplagged", **SKIPLAGGED_IS, "status": "unknown", **NO_CHECKS},
            {"id": "google", **GOOGLE_IS, "status": "unknown", **NO_CHECKS},
        ],
    }
    assert [hour["status"] for hour in report["hours"]] == ["none"] * 24
    assert report["hours"][-1]["start"] == NOW - NOW % HOUR


def test_ordinary_failures_are_working_and_many_failures_are_trouble(store):
    for minute in range(10):
        record_run(store, NOW - 600 + minute * 60, {"collected": 1, "failed": int(minute == 0)})
    report = status_report(store, NOW)
    checks = component(report, "price_checks")
    assert (report["status"], checks["status"], checks["reason"]) == (
        "operational",
        "operational",
        None,
    )
    assert (checks["checks"], checks["succeeded"], checks["last_run_at"]) == (11, 10, NOW - 60)
    assert report["hours"][-1]["status"] == "operational"

    for minute in range(10):
        record_run(store, NOW + minute, {"collected": 0, "failed": 1})
    report = status_report(store, NOW + 60)
    checks = component(report, "price_checks")
    assert (report["status"], checks["status"], checks["reason"]) == (
        "degraded",
        "degraded",
        "failing",
    )
    assert component(report, "alerts")["status"] == "operational"

    for minute in range(200):
        record_run(store, NOW + 60 + minute, {"collected": 0, "failed": 1})
    assert status_report(store, NOW + 300)["status"] == "major"


def test_a_few_failed_checks_in_a_quiet_hour_are_not_an_incident(store):
    record_run(store, NOW, {"collected": 0, "failed": 3})
    report = status_report(store, NOW + 30)
    assert report["status"] == "operational"
    assert report["hours"][-1] == {
        "start": NOW - 600,
        "runs": 1,
        "collected": 0,
        "failed": 3,
        "alerts_sent": 0,
        "status": "operational",
        "sources": {
            # Nothing was due there, so nothing says whether it works.
            "skiplagged": {"collected": 0, "failed": 0, "status": "none"},
            "google": {"collected": 0, "failed": 3, "status": "operational"},
        },
    }


@pytest.mark.parametrize("probing", [False, True])
def test_a_source_that_answers_does_not_hide_one_that_does_not(store, probing):
    for minute in range(180):
        refused = minute % 15 == 0
        record_run(
            store,
            NOW - (180 - minute) * 60,
            run((1, 0), (0, int(refused)), held=("google",) if probing else ()),
        )
    report = status_report(store, NOW)
    checks = component(report, "price_checks")
    # 180 of 192 checks recorded a price, and none of Google's did.
    assert (checks["checks"], checks["succeeded"]) == (192, 180)
    assert (report["status"], checks["status"], checks["reason"]) == ("major", "major", "failing")
    assert of_source(report, "skiplagged") == {
        "id": "skiplagged",
        **SKIPLAGGED_IS,
        "status": "operational",
        "checks": 180,
        "succeeded": 180,
    }
    google = of_source(report, "google")
    assert (google["status"], google["checks"], google["succeeded"]) == ("major", 12, 0)
    last_full_hour = report["hours"][-2]
    assert last_full_hour["status"] == last_full_hour["sources"]["google"]["status"] == "major"
    assert last_full_hour["sources"]["skiplagged"]["status"] == "operational"


def test_runs_with_nothing_to_check_are_working(store):
    record_run(store, NOW - 60, run())
    report = status_report(store, NOW)
    assert report["status"] == report["hours"][-1]["status"] == "operational"
    assert component(report, "price_checks")["status"] == "operational"
    assert {source["status"] for source in component(report, "price_checks")["sources"]} == {"none"}
    # An hour in which nothing ran is no such answer.
    assert report["hours"][-2]["status"] == "none"


@pytest.mark.parametrize(("name", "other"), [("skiplagged", "google"), ("google", "skiplagged")])
def test_a_source_that_makes_its_flights_wait_is_judged_by_its_few_checks(store, name, other):
    # Both have one check an hour, and it fails. Only one of them is why there are so few.
    start = NOW - 600
    for minute in range(180):
        failed = (0, int(minute % 60 == 0))
        checks = {name: failed, other: failed}
        record_run(store, start + minute * 60, run(**checks, held=() if failed[1] else (name,)))
    report = status_report(store, start + 180 * 60 - 1)
    assert report["status"] == of_source(report, name)["status"] == "major"
    assert of_source(report, other)["status"] == "operational"
    hours = [hour["sources"] for hour in report["hours"][-3:]]
    assert [hour[name]["status"] for hour in hours] == ["major"] * 3
    assert [hour[other]["status"] for hour in hours] == ["operational"] * 3


@pytest.mark.parametrize(("allowed", "status"), [(20, "degraded"), (30, "operational")])
def test_prices_that_wait_most_of_the_time_are_late(store, allowed, status):
    for minute in range(60):
        waits = minute >= allowed
        record_run(
            store,
            NOW - 600 + minute * 60,
            run((int(not waits), 0), held=("skiplagged",) if waits else ()),
        )
    report = status_report(store, NOW - 600 + 3599)
    # Every check recorded a price.
    assert of_source(report, "skiplagged")["checks"] == allowed
    assert of_source(report, "skiplagged")["succeeded"] == allowed
    assert report["status"] == report["hours"][-1]["status"] == status


def test_one_short_pause_as_an_hour_begins_is_no_trouble(store):
    start = NOW - 600
    for minute in range(-120, 30):
        checks = (0, 1) if minute == 0 else (0, 0) if 0 < minute < 5 else (2, 0)
        at = start + minute * 60
        record_run(store, at, run(google=checks, held=("google",) if 0 < minute < 5 else ()))
        report = status_report(store, at)
        hour = report["hours"][-1]
        states = {report["status"], hour["status"], hour["sources"]["google"]["status"]}
        assert states == {"operational"}, minute


def test_an_outage_is_over_once_checks_have_shown_it_for_a_while(store):
    start, states = NOW - 600, []
    for minute in range(-180, 60):
        at = start + minute * 60
        # One check every fifteen minutes, and it fails. Then Google answers again.
        checks = (5, 0) if minute >= 10 else (0, int(minute % 15 == 0))
        record_run(store, at, run(google=checks, held=("google",) if minute < 10 else ()))
        report = status_report(store, at)
        states.append((report["status"], report["hours"][-1]["status"]))
    now = states[180:]
    # A new hour does not start with a clean slate, and the last hours do not count for long.
    assert now[:10] == [("major", "major")] * 10
    assert now[10:19] == [("degraded", "degraded")] * 9
    assert now[19:] == [("operational", "operational")] * 41


def test_an_hour_in_which_every_flight_waits_says_so(store):
    start, states = NOW - 600, []
    for minute in range(-180, 60):
        # All is well until ten minutes before the hour. Then one check an hour is allowed,
        # and it fails.
        failed = minute in (-10, 50)
        waiting = minute > -10 and not failed
        at = start + minute * 60
        checks = (0, 1) if failed else (0, 0) if waiting else (10, 0)
        record_run(store, at, run(checks, held=("skiplagged",) if waiting else ()))
        states.append(status_report(store, at)["hours"][-1]["sources"]["skiplagged"]["status"])
    # Its first minutes say little by themselves.
    assert states[180:] == ["none"] * 15 + ["degraded"] * 35 + ["major"] * 10


def test_a_source_that_let_no_check_through_has_trouble(store):
    start = NOW - 600
    for minute in range(-120, 5):
        at = start + minute * 60
        # The first check is told to wait two hours.
        first = minute == -120
        record_run(
            store,
            at,
            run((0, int(first)), (1, 0), held=() if first else ("skiplagged",)),
        )
    report = status_report(store, at)
    hours = [hour["sources"]["skiplagged"] for hour in report["hours"][-3:]]
    assert [hour["failed"] for hour in hours] == [1, 0, 0]
    assert [hour["status"] for hour in hours] == ["major", "degraded", "degraded"]
    assert report["status"] == of_source(report, "skiplagged")["status"] == "major"
    # Before the first run of an hour there is nothing to say about it.
    report = status_report(store, start + 3600)
    assert report["hours"][-1]["status"] == "none"
    assert {source["status"] for source in report["hours"][-1]["sources"].values()} == {"none"}
    assert report["status"] == "major"


@pytest.mark.parametrize(
    ("counts", "status"),
    [
        ({"failed": 3, "failed_probe": True}, "major"),
        ({"failed": 3}, "operational"),
        # An admin's Chrome gave prices in that hour, while every check of the worker failed.
        ({"collected": 60, "failed": 4, "failed_probe": True}, "operational"),
    ],
)
def test_an_hour_counted_before_there_were_two_sources_says_what_it_said(store, counts, status):
    hour = {"runs": 50, "collected": 0, "alerts_sent": 0, **counts}
    record = Document(KEY, "health", {"last_worker_at": NOW, "hours": {str(NOW - 600): hour}})
    store.commit([record])
    report = status_report(store, NOW)
    assert report["status"] == of_source(report, "google")["status"] == status
    assert of_source(report, "skiplagged")["status"] == "none"


def test_an_hour_that_spans_the_change_to_two_sources_keeps_all_its_checks(store):
    old = {"runs": 20, "collected": 1, "failed": 9, "alerts_sent": 0}
    record = Document(KEY, "health", {"last_worker_at": NOW, "hours": {str(NOW - 600): old}})
    store.commit([record])
    record_run(store, NOW + 60, run((3, 0), (0, 1)))
    report = status_report(store, NOW + 90)
    assert of_source(report, "google")["checks"] == 11
    assert of_source(report, "skiplagged")["checks"] == 3
    assert report["hours"][-1]["collected"] == 4 and report["hours"][-1]["failed"] == 10


@pytest.mark.parametrize(("schedule", "checks"), [(1, 3), (15, 2)])
def test_slowing_down_during_an_outage_does_not_turn_the_status_green(store, schedule, checks):
    # On a slow schedule every other run comes a moment before the next check may be made.
    every = max(15, schedule * 2)
    for minute in range(0, 45, schedule):
        record_run(
            store, NOW + minute * 60, run(google=(0, int(minute % every == 0)), held=("google",))
        )
    report = status_report(store, NOW + 45 * 60)
    assert report["hours"][-1]["runs"] == 45 // schedule
    assert report["hours"][-1]["status"] == report["status"] == "major"
    assert component(report, "price_checks")["checks"] == checks
    assert component(report, "alerts")["status"] == "operational"


def test_checks_that_stopped_running_pause_alerts_too(store):
    record_run(store, NOW, {"collected": 5, "failed": 0, "alerts_sent": 2})
    assert status_report(store, NOW + 20 * 60)["status"] == "operational"

    report = status_report(store, NOW + 20 * 60 + 1)
    assert report["status"] == "major"
    assert component(report, "price_checks")["reason"] == "stalled"
    assert {source["status"] for source in component(report, "price_checks")["sources"]} == {
        "major"
    }
    assert component(report, "alerts") == {
        "id": "alerts",
        "status": "major",
        "reason": "stalled",
        "sent": 2,
    }
    assert component(report, "website")["status"] == "operational"


def test_recording_never_fails_a_run_that_lost_a_race():
    class Racing:
        def get(self, key):
            return None

        def commit(self, documents):
            raise Conflict("changed")

    record_run(Racing(), NOW, {"collected": 1})


def test_the_status_endpoint_is_public_and_carries_counters_only(service, clock):
    client = TestClient(create_app(service, {"tenant": "k" * 40}))
    record_run(service.store, clock[0] - 30, {"collected": 4, "failed": 1, "alerts_sent": 1})

    response = client.get("/v1/status")

    assert response.status_code == 200
    report = response.json()
    assert report["status"] == "operational"
    assert report["updated_at"] == clock[0]
    assert report["window_hours"] == 24 and len(report["hours"]) == 24
    assert {item["id"] for item in report["components"]} == {"website", "price_checks", "alerts"}
    assert set(report["hours"][-1]) == {
        "start",
        "runs",
        "collected",
        "failed",
        "alerts_sent",
        "status",
        "sources",
    }
