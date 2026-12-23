"""System health for the public status page.

The worker folds each run into hourly counters on the ``health:worker`` record, a
connected Chrome adds each of its checks to them, and the status report is read from that
one record. Counters only: no account, itinerary or provider text reaches this module.
"""

from __future__ import annotations

from collections.abc import Callable

from fareflare.store import Conflict, Document, Store

KEY = "health:worker"
HOUR = 3600
RETAINED_HOURS = 48
REPORT_HOURS = 24
# The scheduler runs every one to five minutes, so this is several missed runs.
STALLED_AFTER = 20 * 60
# With fewer checks than this, the share that failed says little.
MIN_CHECKS = 4
# A failed check is retried a quarter of an hour later, and about one in ten fails
# on an ordinary day; these shares mark an hour that is clearly worse than that.
DEGRADED_SHARE = 0.4
MAJOR_SHARE = 0.9
_COUNTERS = ("collected", "failed", "alerts_sent")
_SEVERITY = ("operational", "unknown", "degraded", "major")


def _add(store: Store, now: int, counts: dict, facts: Callable[[dict], dict]) -> None:
    """Add to this hour's counters, and set the record's other ``facts`` from what they were.

    A run and a Chrome's check can end together, so whoever comes second adds again. It may
    belong to the hour before: later hours stay as they are.
    """
    hour = now - now % HOUR
    for _ in range(5):
        record = store.get(KEY) or Document(KEY, "health", {})
        hours = {
            start: counted
            for start, counted in (record.data.get("hours") or {}).items()
            if hour - RETAINED_HOURS * HOUR < int(start)
        }
        hours[str(hour)] = bucket = dict(hours.get(str(hour)) or {})
        for name, count in counts.items():
            bucket[name] = bucket.get(name, 0) + count
        try:
            store.commit([record.update({**facts(record.data), "hours": hours})])
            return
        except Conflict:
            continue


def record_run(store: Store, now: int, result: dict) -> None:
    """Fold one worker run into the rolling hourly record. Never fails a run."""
    counts = {"runs": 1, **{name: int(result.get(name) or 0) for name in _COUNTERS}}
    if result.get("outage_probe") and result.get("failed"):
        counts["failed_probe"] = 1
    _add(store, now, counts, lambda _: {**result, "last_worker_at": now})


def record_check(store: Store, now: int, *, priced: bool) -> None:
    """Count a connected Chrome's check beside the worker's. Never fails the check."""
    _add(store, now, {"collected" if priced else "failed": 1}, dict)


def _state(collected: int, failed: int, *, failed_probe: bool = False) -> str:
    checks = collected + failed
    # Three failed probes in a quiet hour are evidence of an ongoing outage.
    # Waiting runs never add to the number of checks.
    if not checks or (checks < MIN_CHECKS and not failed_probe):
        return "operational"
    share = failed / checks
    if share >= MAJOR_SHARE:
        return "major"
    return "degraded" if share >= DEGRADED_SHARE else "operational"


def status_report(store: Store, now: int) -> dict:
    """What a visitor may know: whether checks run, and how the last day went."""
    record = store.get(KEY)
    data = record.data if record else {}
    last = data.get("last_worker_at")
    recorded = data.get("hours") or {}
    current = now - now % HOUR
    hours = []
    for index in range(REPORT_HOURS - 1, -1, -1):
        start = current - index * HOUR
        counts = recorded.get(str(start)) or {}
        runs, collected, failed, sent = (int(counts.get(name, 0)) for name in ("runs", *_COUNTERS))
        hours.append(
            {
                "start": start,
                "runs": runs,
                "collected": collected,
                "failed": failed,
                "alerts_sent": sent,
                "status": _state(collected, failed, failed_probe=bool(counts.get("failed_probe")))
                if runs
                else "none",
            }
        )
    stalled = last is not None and now - last > STALLED_AFTER
    recent = hours[-3:]
    if last is None:
        checks, reason = "unknown", None
    elif stalled:
        checks, reason = "major", "stalled"
    else:
        checks = _state(
            sum(h["collected"] for h in recent),
            sum(h["failed"] for h in recent),
            failed_probe=any(
                (recorded.get(str(h["start"])) or {}).get("failed_probe") for h in recent
            ),
        )
        reason = None if checks == "operational" else "failing"
    collected = sum(h["collected"] for h in hours)
    components = [
        {"id": "website", "status": "operational", "reason": None},
        {
            "id": "price_checks",
            "status": checks,
            "reason": reason,
            "last_run_at": last,
            "checks": collected + sum(h["failed"] for h in hours),
            "succeeded": collected,
        },
        {
            # Alerts leave in the same run that records a price change.
            "id": "alerts",
            "status": "unknown" if last is None else "major" if stalled else "operational",
            "reason": "stalled" if stalled else None,
            "sent": sum(h["alerts_sent"] for h in hours),
        },
    ]
    return {
        "status": max((item["status"] for item in components), key=_SEVERITY.index),
        "updated_at": now,
        "window_hours": REPORT_HOURS,
        "components": components,
        "hours": hours,
    }
