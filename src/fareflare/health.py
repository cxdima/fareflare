"""System health for the public status page.

The worker folds each run into hourly counters on the ``health:worker`` record,
and the status report is read from that one record. Counters only: no account,
itinerary or provider text reaches this module.

Each price source is judged by its own checks, and price checks are as well as the
worse of the two: added together, one that answers would hide one that does not.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from contextlib import suppress

from fareflare.sources import GOOGLE, SOURCES
from fareflare.store import Conflict, Document, Store

KEY = "health:worker"
HOUR = 3600
RETAINED_HOURS = 48
REPORT_HOURS = 24
RECENT_HOURS = 3  # What "now" is judged by.
# The first minutes of an hour say little by themselves about whether flights had to wait.
SETTLED_AFTER = 15 * 60
# The scheduler runs every one to five minutes, so this is several missed runs.
STALLED_AFTER = 20 * 60
# With fewer checks than this, the share that failed says little.
MIN_CHECKS = 4
# About one check in ten fails at Google on an ordinary day, and each is made again;
# these shares mark an hour that is clearly worse than that.
DEGRADED_SHARE = 0.4
MAJOR_SHARE = 0.9
_CHECKS = ("collected", "failed")
# What an hour keeps of each source: its checks, and the runs it made its flights wait.
_KEPT = (*_CHECKS, "held")
_COUNTERS = (*_CHECKS, "alerts_sent")
_SEVERITY = ("none", "operational", "unknown", "degraded", "major")


def _worst(states: Iterable[str]) -> str:
    return max(states, key=_SEVERITY.index)


def _by_source(counts: dict) -> dict[str, dict[str, int]]:
    """What is kept of each source from a run or an hour. Before there were two sources
    everything was Google's, and ``failed_probe`` said that an hour's checks counted even
    when they were few, because Google had made the flights wait."""
    stored = counts.get("sources")
    if not stored:
        few = sum(int(counts.get(name) or 0) for name in _CHECKS) < MIN_CHECKS
        held = counts.get("runs") if few and counts.get("failed_probe") else 0
        stored = {GOOGLE.name: {**counts, "held": held}}
    return {
        source.name: {name: int(stored.get(source.name, {}).get(name) or 0) for name in _KEPT}
        for source in SOURCES
    }


def _together(counts: Iterable[dict], source: str) -> dict[str, int]:
    """What is kept of one source from several runs or hours."""
    parts = [_by_source(item)[source] for item in counts]
    return {name: sum(part[name] for part in parts) for name in _KEPT}


def record_run(store: Store, now: int, result: dict) -> None:
    """Fold one worker run into the rolling hourly record. Never fails a run."""
    record = store.get(KEY) or Document(KEY, "health", {})
    hour = now - now % HOUR
    hours = {
        start: counts
        for start, counts in (record.data.get("hours") or {}).items()
        if hour - RETAINED_HOURS * HOUR < int(start) <= hour
    }
    bucket = dict(hours.get(str(hour)) or {})
    bucket["sources"] = {
        source.name: _together((bucket, result), source.name) for source in SOURCES
    }
    bucket["runs"] = bucket.get("runs", 0) + 1
    for name in _COUNTERS:
        bucket[name] = bucket.get(name, 0) + int(result.get(name) or 0)
    hours[str(hour)] = bucket
    with suppress(Conflict):
        store.commit([record.update({**result, "last_worker_at": now, "hours": hours})])


def _waited(hours: Sequence[dict], source: str) -> bool:
    """Whether a source made its flights wait in most of the runs of some hours."""
    runs = sum(int(hour.get("runs", 0)) for hour in hours)
    return _together(hours, source)["held"] * 2 > runs


def _waits(recent: Sequence[dict], source: str) -> bool:
    """Whether a source makes its flights wait now: in most runs of the recent hours, as one
    short pause is no trouble, and of the latest of them that have enough checks to show
    whether it is over."""
    latest, checks = len(recent), 0
    while latest and checks < MIN_CHECKS:
        latest -= 1
        checks += sum(_by_source(recent[latest])[source][name] for name in _CHECKS)
    return _waited(recent, source) and _waited(recent[latest:], source)


def _state(hours: Sequence[dict], source: str, *, waited: bool) -> dict:
    """How a source's checks went over some hours. ``waited`` is whether it made its flights
    wait most of that time: then prices are late at best, and the few checks it allowed show
    how it is."""
    kept = _together(hours, source)
    collected, failed = kept["collected"], kept["failed"]
    checks = collected + failed
    if not checks:
        status = "degraded" if waited else "none"
    elif checks < MIN_CHECKS and not waited:
        status = "operational"
    elif failed / checks >= MAJOR_SHARE:
        status = "major"
    else:
        status = "degraded" if waited or failed / checks >= DEGRADED_SHARE else "operational"
    return {"collected": collected, "failed": failed, "status": status}


def _overall(sources: dict[str, dict]) -> str:
    """Price checks as a whole, while they run: as well as the worse source."""
    return _worst(("operational", *(source["status"] for source in sources.values())))


def status_report(store: Store, now: int, *, searches: bool = False) -> dict:
    """What a visitor may know: whether checks run, and how the last day went. ``searches``
    is whether this installation takes route searches."""
    record = store.get(KEY)
    data = record.data if record else {}
    last = data.get("last_worker_at")
    recorded = data.get("hours") or {}
    current = now - now % HOUR
    starts = [current - index * HOUR for index in range(REPORT_HOURS - 1, -1, -1)]
    counted = [recorded.get(str(start)) or {} for start in starts]
    recent = counted[-RECENT_HOURS:]
    waits = {source.name: _waits(recent, source.name) for source in SOURCES}
    present = {name: _state(recent, name, waited=waits[name]) for name in waits}
    hours = []
    for start, counts in zip(starts, counted, strict=True):
        runs, collected, failed, sent = (int(counts.get(name, 0)) for name in ("runs", *_COUNTERS))
        new = runs > 0 and now - start < SETTLED_AFTER
        sources = {
            name: _state([counts], name, waited=waits[name] if new else _waited([counts], name))
            for name in waits
        }
        hours.append(
            {
                "start": start,
                "runs": runs,
                "collected": collected,
                "failed": failed,
                "alerts_sent": sent,
                "status": _overall(sources) if runs else "none",
                "sources": sources,
            }
        )
    stalled = last is not None and now - last > STALLED_AFTER
    if last is None:
        checks, reason = "unknown", None
    elif stalled:
        checks, reason = "major", "stalled"
    else:
        checks = _overall(present)
        reason = None if checks == "operational" else "failing"
    collected = sum(h["collected"] for h in hours)
    day = {name: _together(counted, name) for name in waits}
    components = [
        {"id": "website", "status": "operational", "reason": None},
        {
            "id": "price_checks",
            "status": checks,
            "reason": reason,
            "last_run_at": last,
            "checks": collected + sum(h["failed"] for h in hours),
            "succeeded": collected,
            "sources": [
                {
                    "id": source.name,
                    "name": source.label,
                    "flights": source.flights(searches=searches),
                    "status": checks if last is None or stalled else present[source.name]["status"],
                    "checks": sum(day[source.name][name] for name in _CHECKS),
                    "succeeded": day[source.name]["collected"],
                }
                for source in SOURCES
            ],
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
        "status": _worst(item["status"] for item in components),
        "updated_at": now,
        "window_hours": REPORT_HOURS,
        "components": components,
        "hours": hours,
    }
