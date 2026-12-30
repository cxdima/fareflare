"""Shared application use cases for HTTP, MCP and background workers."""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import islice

from fareflare.collection_limits import CHALLENGE_PAUSE_SECONDS as CHALLENGE_PAUSE_SECONDS
from fareflare.collection_limits import (
    collection_limit,
    note_refusal,
    outage,
    outage_turns,
    pause,
    pauses,
    price_recorded,
    reserve_probe,
)
from fareflare.contracts import (
    CHECK_INTERVAL_SECONDS,
    FARE_NOTES,
    LONGEST_INTERVAL_SECONDS,
    CollectionFailure,
    DeliverySink,
    ObservedOffer,
    PriceProvider,
    ProbeProvider,
    Reading,
    RetryAwareProvider,
    SliceTimes,
    read_at,
)
from fareflare.domain import AlertPolicy, alert_baseline, evaluate, recent_high
from fareflare.failures import describe_failure
from fareflare.links import import_link
from fareflare.outbox import DeliveryOutbox
from fareflare.preferences import merge_preferences, stored_preferences
from fareflare.refusals import LinkRefused, RefusalLog
from fareflare.sources import (
    ASK_AGAIN_AT,
    ASK_AGAIN_SECONDS,
    GOOGLE,
    SKIPLAGGED,
    Search,
    Source,
    left_to_google,
    search_of,
    source_of,
    takes,
)
from fareflare.store import Conflict, Document, Store
from fareflare.switches import switches
from fareflare.webhooks import WebhookRegistry, WebhookTransport

log = logging.getLogger(__name__)
# A burst of early retries is normal. Only a sustained run is worth a notice.
FAILURE_NOTICE_THRESHOLD = 5
_NOTICE_STATUS = {
    "collection_failing": "retrying",
    "collection_blocked": "blocked",
    "collection_recovered": "ready",
}
_NOTICE_LIFETIME = 2 * 86400
_NOTICE_ATTEMPTS = 3
_MAX_NOTICES = 50
_CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
# How long one check may hold a flight before its result is no longer accepted.
LEASE_SECONDS = 120
# Where a target lives. Only collecting targets are checked: idle ones have no active
# watcher, blocked ones wait for Retry collection and expired ones have departed.
COLLECTING, IDLE, BLOCKED, EXPIRED = "targets", "targets_idle", "targets_blocked", "targets_expired"
TARGET_PARTITIONS = (COLLECTING, IDLE, BLOCKED, EXPIRED)
# A monitor in one of these states is sent its flight's alerts.
WATCHING = ("pending", "active", "degraded")


class NotFound(LookupError):
    """Missing resource, including a resource owned by another tenant."""


class QuotaReached(ValueError):
    """The account already watches as many flights as it may."""


class CapacityReached(ValueError):
    """The installation is checking as many itineraries as it is configured for."""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def receives_alerts(
    store: Store, monitor: Document, *, planning_accounts: dict[str, bool] | None = None
) -> bool:
    """Whether a monitor is sent its flight's alerts: it is watching, and the account
    it belongs to, when it belongs to one, is active."""
    if monitor.data["status"] not in WATCHING:
        return False
    tenant = monitor.data["tenant"]
    if not tenant.startswith("acct_"):
        return True
    if planning_accounts is not None and tenant in planning_accounts:
        return planning_accounts[tenant]
    account = store.get("account:" + tenant)
    active = account is not None and account.data.get("status") == "active"
    if planning_accounts is not None:
        planning_accounts[tenant] = active
    return active


# A create request that names no interval is written down with this one, or a longer one if
# that is the shortest offered. It was the default when requests began to be written down.
UNNAMED_INTERVAL_SECONDS = 600


def request_hash(
    target_id: str, policy: dict, interval_seconds: int, webhook_id: str | None
) -> str:
    """What a create request asked for, so a retry with its key can be recognized."""
    # Preserve the v1 request fingerprint layout for retries across releases.
    payload = [target_id, policy, interval_seconds, None, False]
    if webhook_id is not None:
        payload.append(webhook_id)
    return _digest(json.dumps(payload, sort_keys=True))


def _interval(monitor: dict, flight: dict) -> int:
    """How often a monitor's flight is checked: as often as it asks for, or as its source
    allows when that is less."""
    return max(monitor["interval_seconds"], source_of(flight).interval_seconds)


def _prices_so_far(monitor: dict, note: str | None) -> dict:
    """What a monitor remembers of its prices of one kind: those with this fare note, or
    those with none.

    A ticket that may be Basic costs less than one that is not, and that is no price
    drop. Each kind has its own low, so a flight that moves between sources is never
    announced as if its price had moved.
    """
    if note is None:
        return monitor.get("rule_state", {})
    return monitor.get("noted_rule_states", {}).get(note, {})


def _remember(monitor: dict, note: str | None, state: dict) -> dict:
    """The monitor's fields that ``_prices_so_far`` reads back, with one kind's updated."""
    if note is None:
        return {"rule_state": state}
    return {"noted_rule_states": {**monitor.get("noted_rule_states", {}), note: state}}


@dataclass(frozen=True)
class CollectionBatch:
    counts: dict[str, int]
    event_ids: tuple[str, ...]
    # How many collections ended with each failure code, for operators.
    failure_codes: dict[str, int] = field(default_factory=dict)
    challenge_wait_seconds: int = 0
    outage_wait_seconds: int = 0
    outage_probe: bool = False


@dataclass(frozen=True)
class EventBatch:
    processed: int
    delivery_ids: tuple[str, ...]


class MonitoringService:
    def __init__(
        self,
        store: Store,
        clock: Callable[[], float] = time.time,
        link_importer: Callable[[str], dict] = import_link,
        capability: Callable[[dict], str | None] | None = None,
        *,
        refusals: RefusalLog | None = None,
        webhook_transport: WebhookTransport | None = None,
        monitor_limit: int = 100,
        min_interval_seconds: int = CHECK_INTERVAL_SECONDS,
        global_target_limit: int | None = None,
    ):
        self.store, self.clock = store, clock
        self.outbox = DeliveryOutbox(self)
        self.webhooks = WebhookRegistry(self, webhook_transport)
        self.link_importer, self.capability = link_importer, capability
        # Built at startup on the real store: a copy of this service whose store is
        # fenced for one request still counts its refusals outside that request.
        self.refusals = refusals
        intervals = range(CHECK_INTERVAL_SECONDS, LONGEST_INTERVAL_SECONDS + 1)
        if (
            not 1 <= monitor_limit <= 100
            or min_interval_seconds not in intervals
            or (global_target_limit is not None and not 1 <= global_target_limit <= 1000)
        ):
            raise ValueError("Invalid development capacity limits")
        self.monitor_limit, self.min_interval_seconds = monitor_limit, min_interval_seconds
        self.global_target_limit = global_target_limit

    def _now(self) -> int:
        return int(self.clock())

    @property
    def default_interval_seconds(self) -> int:
        """The interval of a flight whose request names none."""
        return max(CHECK_INTERVAL_SECONDS, self.min_interval_seconds)

    @property
    def interval_range(self) -> str:
        return f"{self.min_interval_seconds}–{LONGEST_INTERVAL_SECONDS}"

    def allows_interval(self, seconds: int) -> bool:
        return (
            type(seconds) is int
            and self.min_interval_seconds <= seconds <= LONGEST_INTERVAL_SECONDS
        )

    def accept_link(self, url: str) -> dict:
        """The target a link names, if Fareflare can watch it; otherwise LinkRefused.

        Every refusal is counted by its check, never with the link.
        """
        try:
            target = self.link_importer(url)
            check = self.capability(target) if self.capability else None
            if check is None and self.departure_day_elapsed(target):
                check = "departed"
            if check is not None:
                raise LinkRefused(check)
        except LinkRefused as refusal:
            self._count(refusal.check)
            raise
        return target

    def _count(self, check: str) -> None:
        """Counting a refusal is a diagnostic: it never changes the answer."""
        if self.refusals is None:
            return
        try:
            self.refusals.record(check)
        except Exception as error:  # noqa: BLE001 - the person still gets their answer
            log.warning("Refusal not counted check=%s failure=%s", check, describe_failure(error))

    def departure_day_elapsed(self, target: dict) -> bool:
        # The imported link has airport-local dates but no departure timezone.
        # Leave a whole UTC day of grace rather than expire a US evening flight
        # as soon as UTC crosses midnight. A validated collector can refine this.
        cutoff = datetime.fromtimestamp(self._now(), UTC).date() - timedelta(days=1)
        return target["segments"][0]["date"] < cutoff.isoformat()

    @staticmethod
    def _tenant(tenant: str) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", tenant):
            raise ValueError("Invalid tenant identifier")

    def create_monitor(
        self,
        tenant: str,
        url: str,
        request_key: str,
        policy: AlertPolicy | None = None,
        interval_seconds: int | None = None,
        *,
        webhook_id: str | None = None,
    ) -> dict:
        self._tenant(tenant)
        if not re.fullmatch(r"[a-zA-Z0-9_.:-]{8,128}", request_key):
            raise ValueError("Provide an 8–128 character idempotency key")
        if interval_seconds is None:
            interval_seconds = self.default_interval_seconds
            asked_interval = max(UNNAMED_INTERVAL_SECONDS, self.min_interval_seconds)
        else:
            asked_interval = interval_seconds
        if not self.allows_interval(interval_seconds):
            raise ValueError(f"Check interval must be {self.interval_range} seconds")
        target = self.accept_link(url)
        policy = policy or AlertPolicy()
        payload_hash = request_hash(target["id"], asdict(policy), asked_interval, webhook_id)
        request_id = "request:" + _digest(tenant + ":" + request_key)
        for _ in range(5):
            existing = self.store.get(request_id)
            if existing:
                if existing.data["payload_hash"] != payload_hash:
                    raise Conflict("Idempotency key was already used with a different request")
                return self.get_monitor(tenant, existing.data["monitor_id"])
            endpoint = (
                self.webhooks.active_document(tenant, webhook_id)
                if webhook_id is not None
                else None
            )
            account = self.store.get("account:" + tenant) if tenant.startswith("acct_") else None
            if tenant.startswith("acct_") and (
                account is None or account.data.get("status") != "active"
            ):
                raise ValueError("Account is not active")
            monitor_id = uuid.uuid4().hex
            target_doc = self.store.get("target:" + target["id"])
            current = target_doc.data if target_doc else {"spec": target, "sequence": 0}
            target_doc = target_doc or Document("target:" + target["id"], COLLECTING, current)
            subscribers = current.get("subscribers", [])
            tenant_doc = self.store.get("tenant:" + tenant) or Document(
                "tenant:" + tenant, "tenants", {"monitors": 0}
            )
            if tenant_doc.data["monitors"] >= self.monitor_limit or len(subscribers) >= 1000:
                raise QuotaReached("Monitor quota reached")
            # Preserve a shared flight's wait. A new or re-registered flight
            # starts now, never at time zero or at a cancelled watcher's due time.
            created_at = self._now()
            due = created_at
            if subscribers and target_doc.partition == COLLECTING:
                due = min(target_doc.due, created_at)
            current = {
                **current,
                "subscribers": [*subscribers, monitor_id],
                "interval_seconds": min(
                    interval_seconds, current.get("interval_seconds", interval_seconds)
                ),
            }
            monitor = {
                "id": monitor_id,
                "tenant": tenant,
                "target_id": target["id"],
                "policy": asdict(policy),
                "interval_seconds": interval_seconds,
                "status": "pending",
                "created_at": created_at,
                "last_sequence": current["sequence"],
                "rule_state": {},
                "webhook_id": webhook_id,
            }
            writes = [
                target_doc.update(current, partition=COLLECTING, due=due),
                Document("monitor:" + monitor_id, "monitors:" + tenant, monitor),
                tenant_doc.update({**tenant_doc.data, "monitors": tenant_doc.data["monitors"] + 1}),
                Document(
                    request_id,
                    "requests:" + tenant,
                    {"payload_hash": payload_hash, "monitor_id": monitor_id},
                    expires_at=self._now() + 30 * 86400,
                ),
            ]
            if endpoint:
                # Fence registration against a concurrent endpoint disable/delete.
                writes.append(endpoint.update(endpoint.data))
            if account:
                writes.append(account.update(account.data))
            if self.global_target_limit is not None:
                capacity = self.store.get("capacity:collection")
                if capacity is None:
                    # Seed from existing live targets when the product is first enabled.
                    reserved = [
                        d.data["spec"]["id"]
                        for d in self.store.query(COLLECTING)
                        if d.data.get("subscribers")
                    ]
                    capacity = Document(
                        "capacity:collection", "configuration", {"targets": reserved}
                    )
                reserved = capacity.data["targets"]
                if target["id"] not in reserved:
                    if len(reserved) >= self.global_target_limit:
                        raise CapacityReached(
                            "Development collection capacity reached; try again later"
                        )
                    reserved = [*reserved, target["id"]]
                writes.append(capacity.update({"targets": reserved}))
            try:
                self.store.commit(writes)
                return self.get_monitor(tenant, monitor_id)
            except Conflict:
                continue
        raise Conflict("Concurrent monitor creation; retry with the same idempotency key")

    def _monitor(self, tenant: str, monitor_id: str) -> Document:
        self._tenant(tenant)
        doc = self.store.get("monitor:" + monitor_id)
        if not doc or doc.data["tenant"] != tenant:
            raise NotFound("Monitor not found")
        return doc

    def get_monitor(self, tenant: str, monitor_id: str) -> dict:
        return self._monitor_view(tenant, monitor_id, pauses(self.store))

    def _monitor_view(self, tenant: str, monitor_id: str, resume_at: dict[str, int]) -> dict:
        monitor = self._monitor(tenant, monitor_id).data
        target = self.store.get("target:" + monitor["target_id"])
        assert target is not None
        source = source_of(target.data)
        interval_seconds = _interval(monitor, target.data)
        latest = target.data.get("latest")
        # The flight's latest price can be of a kind this monitor has not recorded yet:
        # it was paused, or another watcher's check is newer.
        so_far = _prices_so_far(monitor, latest.get("fare_note") if latest else None)
        return {
            **monitor,
            "interval_seconds": interval_seconds,
            "target": target.data["spec"],
            "latest": latest,
            # The lowest price of the latest one's kind this monitor has recorded, and since
            # when. States from before there were two kinds go back to the start.
            "low_minor": so_far.get("low_minor"),
            "low_since": so_far.get("since", monitor["created_at"]) if so_far else None,
            "last_error": target.data.get("last_error"),
            "collection_failures": target.data.get("failures", 0),
            "next_check_at": None
            if target.partition in (BLOCKED, EXPIRED)
            else max(target.due, resume_at[source.name]),
            "collection_status": "blocked"
            if target.partition == BLOCKED
            else "retrying"
            if target.data.get("last_error")
            else "ready",
            "stale": not latest or self._now() - latest["observed_at"] > interval_seconds * 2,
        }

    def _monitor_documents(self, tenant: str) -> list[Document]:
        self._tenant(tenant)
        documents, cursor = [], None
        while True:
            page = self.store.page("monitors:" + tenant, limit=1000, cursor=cursor)
            documents += page.items
            cursor = page.cursor
            if cursor is None:
                return documents

    def current_monitors(self, tenant: str) -> list[dict]:
        """Flights still watched or paused, without the stopped and departed ones.

        The archive only grows, so it is skipped from the index before any flight is
        read in full; the status is then checked again on that fresh copy.
        """
        archived = ("cancelled", "expired")
        resume_at = pauses(self.store)
        monitors = (
            self._monitor_view(tenant, d.data["id"], resume_at)
            for d in self._monitor_documents(tenant)
            if d.data["status"] not in archived
        )
        return [monitor for monitor in monitors if monitor["status"] not in archived]

    def monitors_checked_every(self, seconds: int) -> list[str]:
        """The monitors with this interval that watch a flight or have paused it."""
        subscribed = [
            identifier
            for partition in (COLLECTING, BLOCKED, IDLE)
            for target in self.store.query(partition)
            for identifier in target.data.get("subscribers", [])
        ]
        found = (self.store.get("monitor:" + identifier) for identifier in subscribed)
        return [m.data["id"] for m in found if m and m.data["interval_seconds"] == seconds]

    def change_interval(self, monitor_id: str, old: int, new: int) -> bool:
        """Give a monitor another interval, unless it no longer has the old one. Its flight's
        next check stays when it is; the one after it follows the new interval."""
        for _ in range(5):
            monitor = self.store.get("monitor:" + monitor_id)
            if monitor is None or monitor.data["interval_seconds"] != old:
                return False
            with suppress(Conflict):
                self.store.commit([monitor.update({**monitor.data, "interval_seconds": new})])
                return True
        raise Conflict("A monitor kept changing; run this again for the rest")

    def set_status(self, tenant: str, monitor_id: str, status: str) -> dict:
        if status not in ("paused", "active", "cancelled"):
            raise ValueError("Unsupported monitor status")
        return self._transition_status(tenant, monitor_id, status)

    def _transition_status(self, tenant: str, monitor_id: str, status: str) -> dict:
        monitor = self._monitor(tenant, monitor_id)
        if monitor.data["status"] == "cancelled" and status != "cancelled":
            raise ValueError("A cancelled monitor cannot be reactivated")
        if monitor.data["status"] == status or (
            status == "active" and monitor.data["status"] in WATCHING
        ):
            return self.get_monitor(tenant, monitor_id)
        if monitor.data["status"] == "expired" and status not in ("expired", "cancelled"):
            raise ValueError("An expired itinerary cannot be reactivated")
        data = {**monitor.data, "status": status}
        if status in ("paused", "cancelled", "expired"):
            data["notification_epoch"] = data.get("notification_epoch", 0) + 1
        writes = []
        if status == "active":
            target = self.store.get("target:" + data["target_id"])
            assert target is not None
            data.update(last_sequence=target.data["sequence"], status="pending")
            writes.append(target.update(target.data, partition=COLLECTING, due=self._now()))
        if status in ("cancelled", "expired") and not monitor.data.get("quota_released", False):
            target = self.store.get("target:" + data["target_id"])
            tenant_doc = self.store.get("tenant:" + tenant)
            assert target is not None and tenant_doc is not None
            subscribers = [mid for mid in target.data["subscribers"] if mid != monitor_id]
            writes.append(target.update({**target.data, "subscribers": subscribers}))
            capacity = self.store.get("capacity:collection")
            if not subscribers and capacity and data["target_id"] in capacity.data["targets"]:
                writes.append(
                    capacity.update(
                        {
                            "targets": [
                                identifier
                                for identifier in capacity.data["targets"]
                                if identifier != data["target_id"]
                            ]
                        }
                    )
                )
            writes.append(
                tenant_doc.update(
                    {**tenant_doc.data, "monitors": max(0, tenant_doc.data["monitors"] - 1)}
                )
            )
            data["quota_released"] = True
        writes.append(monitor.update(data))
        self.store.commit(writes)
        return self.get_monitor(tenant, monitor_id)

    def resume_account(self, tenant: str) -> None:
        """Watch again for an account that was suspended and is active again.

        Its monitors saw none of the prices recorded meanwhile, and a flight nobody else
        watched left the queue of checks. Each goes on from its flight's latest price.
        """
        for listed in self.store.query("monitors:" + tenant):
            for _ in range(5):
                monitor = self.store.get(listed.key)
                if monitor is None or monitor.data["status"] not in WATCHING:
                    break
                target = self.store.get("target:" + monitor.data["target_id"])
                assert target is not None
                idle = target.partition == IDLE
                # The flight is always written: a worker that still saw the account
                # suspended must not take it out of the queue after this.
                writes = [
                    monitor.update({**monitor.data, "last_sequence": target.data["sequence"]}),
                    target.update(
                        target.data,
                        partition=COLLECTING if idle else target.partition,
                        due=self._now() if idle else target.due,
                    ),
                ]
                try:
                    self.store.commit(writes)
                    break
                except Conflict:
                    continue
            else:
                raise Conflict("A flight changed while its account was reactivated; try again")

    def history(self, tenant: str, monitor_id: str, limit: int = 100) -> list[dict]:
        monitor = self._monitor(tenant, monitor_id)
        docs = self.store.page(
            "history:" + monitor.data["target_id"], limit=min(max(limit, 1), 1000), reverse=True
        ).items
        return [d.data for d in reversed(docs)]

    def _active_subscribers(self, target_id: str) -> list[Document]:
        # Strong reads are required here. GSI lag must never drop an event or
        # strand a monitor's sequence cursor. Bounded to 1000 subscriptions.
        target = self.store.get("target:" + target_id)
        assert target is not None
        monitors = [self.store.get("monitor:" + mid) for mid in target.data.get("subscribers", [])]
        return [
            monitor
            for monitor in monitors
            if monitor is not None and receives_alerts(self.store, monitor)
        ]

    def record(
        self,
        reading: Reading,
        run_id: str,
        lease_token: str | None = None,
        *,
        started: int | None = None,
    ) -> bool:
        """Commit a checked observation and pending event atomically; no delivery I/O.

        ``started`` is when the run that made this check began: the next check is
        counted from it. A reading recorded outside a run counts from now.

        Returns whether the reading is new. A source can answer with a price it read
        before the one already recorded: that completes the check, and the later price
        stays the latest.
        """
        if (
            type(reading.amount_minor) is not int
            or not 0 < reading.amount_minor <= 100_000_000
            or type(reading.observed_at) is not int
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", reading.source)
            or reading.price_basis not in ("unspecified", "total")
            or (reading.fare_note is not None and reading.fare_note not in FARE_NOTES)
            or (
                reading.fare_name is not None
                and (
                    not isinstance(reading.fare_name, str) or not 1 <= len(reading.fare_name) <= 120
                )
            )
            or reading.observed_at > self._now() + 60
            or reading.observed_at < 0
            or (
                reading.priced_at is not None
                and (
                    type(reading.priced_at) is not int
                    or not 0 <= reading.priced_at <= reading.observed_at
                )
            )
            or not 1 <= len(run_id) <= 128
        ):
            raise ValueError("Invalid price observation")
        if reading.evidence is not None and (
            reading.evidence.identity_verified is not True
            or reading.evidence.eligibility_verified is not True
            or reading.evidence.party_verified is not True
            or reading.price_basis != "total"
            or reading.evidence.display_precision_minor not in (1, 100)
        ):
            raise ValueError("Unverified price evidence")
        target = self.store.get("target:" + reading.target_id)
        if target is None:
            raise NotFound("Target not found")
        if reading.currency != target.data["spec"]["currency"]:
            raise ValueError("Observation currency does not match the target")
        self._verify_observed_offer(target.data["spec"], reading)
        self._verify_schedule(target.data["spec"], reading)
        event_id = _digest(reading.target_id + ":" + run_id)
        # Normalize immutable offer tuples to the JSON shape used by both stores.
        observation = json.loads(json.dumps(asdict(reading)))
        prior = self.store.get("observation:" + event_id)
        if prior:
            if prior.data != observation:
                raise Conflict("A run ID cannot be reused with a different observation")
            return False
        if target.data.get("lease_token") != lease_token or (
            lease_token is not None and target.data.get("lease_until", 0) <= self._now()
        ):
            raise Conflict("Collector lease was superseded")
        latest = target.data.get("latest")
        if latest and latest["observed_at"] >= reading.observed_at:
            raise ValueError("Observation must be newer than the last successful observation")
        data = {
            **target.data,
            "failures": 0,
            "last_error": None,
            "lease_token": None,
            "lease_until": 0,
        }
        if reading.source == SKIPLAGGED.name:
            data.pop(ASK_AGAIN_AT, None)
        writes = []
        if latest and read_at(observation) < read_at(latest):
            data["latest"] = {
                **latest,
                "observed_at": reading.observed_at,
                "priced_at": read_at(latest),
            }
        else:
            data.update(latest=observation, sequence=target.data["sequence"] + 1)
            writes = [
                Document(
                    "observation:" + event_id,
                    "history:" + reading.target_id,
                    observation,
                    due=reading.observed_at,
                    expires_at=self._now() + 365 * 86400,
                ),
                Document(
                    "event:" + event_id,
                    "events_pending",
                    {"id": event_id, "sequence": data["sequence"], "observation": observation},
                    due=reading.observed_at,
                ),
            ]
        # A single price during a long outage is useful immediately, but does
        # not yet mean checks are reliable. Leave the incident open until the
        # next success in a row. A manual restart already cleared the failures.
        recovered = []
        warned = data.get("failure_noticed")
        if warned and not target.data.get("failures"):
            del data["failure_noticed"]
            watchers = self._active_subscribers(reading.target_id)
            # Older targets recorded only a boolean, without the recipients.
            if warned is not True:
                watchers = [m for m in watchers if m.data["id"] in warned]
            recovered = self._collection_notices(watchers, "collection_recovered", None, 0, run_id)
        counted_from = self._now() if started is None else started
        checked = target.update(data, due=counted_from + data["interval_seconds"])
        self.store.commit([checked, *writes, *recovered])
        return bool(writes)

    def failed(
        self,
        target: Document,
        subscribers: list[Document],
        failure: CollectionFailure,
        run_id: str,
        due: int,
    ) -> list[Document]:
        """What a failed check writes: the target, retried at ``due`` or stopped when
        retrying cannot change the answer, and notices for watchers who asked for them.

        The collector and a release that re-reads stored links both use it, so a flight
        is stopped, and its watchers told, one way.
        """
        failures = target.data.get("failures", 0) + 1
        # Do not persist exception text: provider errors can contain cookies/URLs.
        data = {
            **target.data,
            "failures": failures,
            "last_error": failure.code,
            # Whether its own stored link is why: only that stop is lifted by a release.
            "link_refusal": failure.link_refusal,
            "lease_token": None,
            "lease_until": 0,
        }
        notices = []
        if not failure.retryable or (
            failures == FAILURE_NOTICE_THRESHOLD and not data.get("failure_noticed")
        ):
            notices = self._collection_notices(
                subscribers,
                "collection_failing" if failure.retryable else "collection_blocked",
                failure.code,
                failures,
                run_id,
            )
        if notices:
            data["failure_noticed"] = [notice.data["monitor_id"] for notice in notices]
        partition = COLLECTING if failure.retryable else BLOCKED
        return [target.update(data, partition=partition, due=due), *notices]

    def _collection_notices(
        self, monitors: list[Document], kind: str, code: str | None, failures: int, run_id: str
    ) -> list[Document]:
        """Queue diagnostic notices, only for accounts that opted in to receive them."""
        notices = []
        for monitor in monitors[: _MAX_NOTICES * 4]:
            if len(notices) >= _MAX_NOTICES:
                break
            tenant = monitor.data["tenant"]
            if not self.preferences(tenant)["diagnostics"]:
                continue
            identifier = _digest(f"{kind}:{monitor.data['id']}:{run_id}")
            notices.append(
                Document(
                    "notice:" + identifier,
                    "notices_pending",
                    {
                        "id": identifier,
                        "tenant": tenant,
                        "monitor_id": monitor.data["id"],
                        "kind": kind,
                        "code": code,
                        "failures": failures,
                        "created_at": self._now(),
                        "attempts": 0,
                    },
                    due=self._now(),
                    expires_at=self._now() + _NOTICE_LIFETIME,
                )
            )
        return notices

    def deliver_notices(
        self,
        sink: object | None,
        limit: int = 20,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> int:
        """Send queued diagnostic notices; at-least-once, and dropped after a few attempts.

        A sink reports ``True`` when sent, ``False`` to retry, and ``None`` when
        the account has no channel that can carry a notice. ``should_continue``
        is consulted before each notice so a slow channel cannot outrun a budget.
        """
        notify = getattr(sink, "notify", None)
        sent = 0
        for candidate in self.store.page("notices_pending", self._now(), limit=limit).items:
            if should_continue is not None and not should_continue():
                break
            notice = self.store.get(candidate.key)
            if not notice or notice.partition != "notices_pending" or notice.due > self._now():
                continue
            data = notice.data
            untold = []
            try:
                monitor = self.get_monitor(data["tenant"], data["monitor_id"])
                status = monitor["collection_status"]
                # A price may have ended the original streak while a
                # failed delivery waited, followed by a new short streak.
                short = (
                    status == "retrying"
                    and monitor["collection_failures"] < FAILURE_NOTICE_THRESHOLD
                )
                holds = status == _NOTICE_STATUS.get(data["kind"]) and not short
                if data["kind"] != "collection_recovered" and (status == "ready" or short):
                    untold = self._untold(monitor)
                wanted = (
                    holds
                    and callable(notify)
                    and (notice.expires_at is None or notice.expires_at > self._now())
                    and self.preferences(data["tenant"])["diagnostics"]
                    and monitor["status"] in WATCHING
                    and not self.notifications_muted(monitor)
                )
            except (NotFound, ValueError):
                monitor, wanted = None, False
            outcome = None
            if wanted and monitor is not None and callable(notify):
                attempts = data.get("attempts", 0) + 1
                try:
                    # Lease before I/O so a concurrent worker cannot send it twice.
                    self.store.commit(
                        [notice.update({**data, "attempts": attempts}, due=self._now() + 300)]
                    )
                except Conflict:
                    continue
                try:
                    # The send may have been retried since the original check.
                    outcome = notify(
                        {
                            **data,
                            "monitor": monitor,
                            "code": monitor["last_error"],
                            "failures": monitor["collection_failures"],
                        }
                    )
                except Exception as error:  # noqa: BLE001 - a sink is a plugin; the notice is retried
                    log.warning("Notice delivery raised: %s", describe_failure(error))
                    outcome = False
                sent += int(outcome is True)
                if outcome is False and attempts < _NOTICE_ATTEMPTS:
                    continue
                notice = self.store.get(notice.key)
                if notice is None:
                    continue
            try:
                self.store.commit(
                    [
                        notice.update(
                            notice.data,
                            partition="notices_done",
                            expires_at=self._now() + 7 * 86400,
                        ),
                        *untold,
                    ]
                )
            except Conflict:
                continue
        return sent

    def _untold(self, monitor: dict) -> list[Document]:
        """For trouble that ended before its watcher heard of it: nothing then says that
        checks work again, and the next trouble is told as if it were the first."""
        target = self.store.get("target:" + monitor["target_id"])
        warned = target.data.get("failure_noticed") if target else None
        # Older targets recorded only a boolean, without the recipients.
        if target is None or not isinstance(warned, list) or monitor["id"] not in warned:
            return []
        data = {k: v for k, v in target.data.items() if k != "failure_noticed"}
        if others := [identifier for identifier in warned if identifier != monitor["id"]]:
            data["failure_noticed"] = others
        return [target.update(data)]

    @staticmethod
    def _verify_schedule(target: dict, reading: Reading) -> None:
        """Clock times are optional, but a recorded schedule must describe every direction."""
        schedule = reading.schedule
        if schedule is None:
            return
        offer = reading.observed_offer
        directions = len(offer.segments) if offer is not None else len(target["segments"])
        if (
            not isinstance(schedule, tuple)
            or not 1 <= len(schedule) == directions
            or any(
                not isinstance(item, SliceTimes)
                or not all(
                    isinstance(clock, str) and _CLOCK.fullmatch(clock)
                    for clock in (item.departs, item.arrives)
                )
                or type(item.arrival_day_offset) is not int
                or not 0 <= item.arrival_day_offset <= 3
                or (
                    item.duration_minutes is not None
                    and (
                        type(item.duration_minutes) is not int
                        or not 0 < item.duration_minutes <= 24 * 60
                    )
                )
                for item in schedule
            )
        ):
            raise ValueError("Invalid flight schedule")

    @staticmethod
    def _verify_observed_offer(target: dict, reading: Reading) -> None:
        offer = reading.observed_offer
        if offer is None:
            if target.get("kind") == "search":
                raise ValueError("A route-search price requires its verified selected offer")
            return
        if not isinstance(offer, ObservedOffer) or reading.evidence is None:
            raise ValueError("An observed offer requires verified price evidence")
        try:
            selected = import_link(offer.url)
        except LinkRefused as refusal:
            log.warning("Observed offer address refused check=%s", refusal.check)
            raise CollectionFailure("unexpected_page") from None
        serialized = json.loads(json.dumps(asdict(offer)))
        if (
            selected["id"] != offer.target_id
            or selected["segments"] != serialized["segments"]
            or any(
                selected[key] != target[key] for key in ("adults", "cabin", "currency", "market")
            )
            or offer.adults != selected["adults"]
            or offer.cabin != selected["cabin"]
        ):
            raise ValueError("Observed offer does not match its selected itinerary")
        if target.get("kind") == "search":
            from fareflare.search_links import offer_matches_search

            if not offer_matches_search(target, selected):
                raise ValueError("Observed offer does not match the route search")
        elif offer.target_id != target["id"]:
            raise ValueError("Observed offer does not match the monitored itinerary")

    def collect_due(self, provider: PriceProvider, limit: int = 20) -> dict:
        return self.collect_batch(provider, limit).counts

    def collect_batch(
        self,
        provider: PriceProvider,
        limit: int = 20,
        *,
        source: Source | None = None,
        early_seconds: int = 0,
        should_continue: Callable[[], bool] | None = None,
    ) -> CollectionBatch:
        """Check due flights, oldest first. During a shared outage accounts take turns.

        ``provider`` reads the prices of ``source``, and only the flights that source
        ``takes`` are checked. Without a source it prices every flight, as Google's
        browser would.

        One search at Skiplagged prices every flight that has it, so there ``limit`` is for
        searches, and what comes of one goes for all its flights, those included that come
        due before the next one. Each on its own, minutes apart, they would keep one old
        answer alive between them.

        Every time this run sets is counted from its own start: a flight's next check,
        and the retry of a check that fails or is never settled. A flight checked by
        one run therefore comes due exactly when a later run starts, however long its
        check took.

        Scheduled runs do not start at the same second each time. A worker passes up to
        half the time between its runs as ``early_seconds``, and a run then takes every
        flight due within that time, so each check goes to the run nearest its time.
        Without it a check always waits for the first run after its time, and every
        interval is one run longer than asked.
        """
        # Outage discovery can use a saved turn without reading a store page.
        # Validate the caller's batch size on both collection paths.
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Collection limit must be 1–1000")
        if early_seconds < 0:
            raise ValueError("A run cannot take checks from the past")
        event_ids = []
        counts = {"collected": 0, "failed": 0, "skipped": 0}
        codes: dict[str, int] = {}
        # An admin can pause every price check, for example while Google is refusing
        # them; due flights simply wait and are checked once checks resume.
        if switches(self.store)["collection_paused"]:
            return CollectionBatch(counts, (), codes)
        started = self._now()
        asked = source or GOOGLE

        def mine(flight: Document) -> bool:
            return source is None or takes(source, flight.data, started)

        def own(flight: Document) -> bool:
            return source is None or source_of(flight.data) == source

        # The searches this run has made, and until when a flight with one of them is due
        # to be checked with it: up to the next one.
        searched: set[Search] = set()
        shared_until = started + asked.interval_seconds - 1
        # The source has turned this run away, or does not answer: it is not asked again.
        over = False
        # Whether the flights whose search met the limit let the others go first.
        gives_way = False

        held = collection_limit(self.store, asked)
        probing = outage(held, started)
        # The schedule can round a flight's due time, never a provider's pause.
        # Leave waiting flights in order, with no lease or failure charged.
        if held.due > started:
            # A source without a flight of its own makes none wait.
            waits = held.due - started if next(self._due(None, limit, own), None) else 0
            if probing:
                return CollectionBatch(counts, (), codes, outage_wait_seconds=waits)
            return CollectionBatch(counts, (), codes, challenge_wait_seconds=waits)
        probe = None
        due_by = started + early_seconds
        if probing:
            # Read each account once while ranking a backlog. The actual
            # claim below always rechecks its subscribers without this cache.
            planning_accounts: dict[str, bool] = {}
            candidates = outage_turns(
                self.store,
                held,
                COLLECTING,
                due_by,
                mine,
                lambda m: receives_alerts(self.store, m, planning_accounts=planning_accounts),
                should_continue,
            )
        else:
            # Re-querying the head after each collection can return the same
            # stale GSI row and starve other due targets.
            due = (
                self._by_search(due_by, shared_until, limit, mine)
                if source == SKIPLAGGED
                else self._due(due_by, limit, mine)
            )
            candidates = ((flight.key, None) for flight in due)
        for key, remaining in candidates:
            target = self.store.get(key)
            # What came of its search is known: its check takes no time to speak of.
            known = (
                source == SKIPLAGGED
                and target is not None
                and search_of(target.data["spec"]) in searched
            )
            if not known and (over or (should_continue is not None and not should_continue())):
                break
            if (
                target is None
                or target.partition != COLLECTING
                or target.due > (shared_until if known else due_by)
                or target.data.get("lease_until", 0) > self._now()
                or not mine(target)
            ):
                counts["skipped"] += 1
                continue
            subscribers = self._active_subscribers(target.data["spec"]["id"])
            if not subscribers:
                # A concurrent reactivation has already requeued the flight.
                with suppress(Conflict):
                    self.store.commit(
                        [target.update(target.data, partition=IDLE, due=self._now() + 3600)]
                    )
                counts["skipped"] += 1
                continue
            if self.departure_day_elapsed(target.data["spec"]):
                # Release account/global reservations, including paused subscribers.
                # Each transition is atomic and idempotent across worker retries.
                for identifier in target.data.get("subscribers", []):
                    for _ in range(5):
                        monitor = self.store.get("monitor:" + identifier)
                        if not monitor or monitor.data["status"] in ("cancelled", "expired"):
                            break
                        try:
                            self._transition_status(monitor.data["tenant"], identifier, "expired")
                            break
                        except Conflict:
                            continue
                current = self.store.get(target.key)
                if current and not current.data.get("subscribers"):
                    # On a conflict, a later tick finishes the state transition.
                    with suppress(Conflict):
                        self.store.commit([current.update(current.data, partition=EXPIRED)])
                continue
            token = uuid.uuid4().hex
            leased = {
                **target.data,
                "lease_token": token,
                "lease_until": self._now() + LEASE_SECONDS,
                "interval_seconds": max(
                    min(d.data["interval_seconds"] for d in subscribers),
                    source.interval_seconds if source else 0,
                ),
            }
            retry_at = started + asked.retry_seconds
            try:
                # Until this check is settled the flight is due at its retry time, so a
                # worker that stops before it finishes leaves the check to be run again.
                writes = [target.update(leased, due=retry_at)]
                # Reserve the shared slot and this flight together so a second
                # worker cannot take a different flight while the probe runs.
                reservation = reserve_probe(held, started, remaining) if probing else None
                if reservation:
                    writes.append(reservation)
                self.store.commit(writes)
                probe = reservation
            except Conflict:
                counts["skipped"] += 1
                continue
            if source == SKIPLAGGED:
                searched.add(search_of(leased["spec"]))
            try:
                if probe and isinstance(provider, ProbeProvider):
                    reading = provider.collect_probe(leased["spec"])
                elif leased.get("last_error") and isinstance(provider, RetryAwareProvider):
                    reading = provider.collect_retry(leased["spec"], leased["last_error"])
                else:
                    reading = provider.collect(leased["spec"])
                if reading.target_id != leased["spec"]["id"]:
                    raise ValueError("Provider returned a different itinerary")
                if self.record(reading, token, lease_token=token, started=started):
                    event_ids.append(_digest(reading.target_id + ":" + token))
                counts["collected"] += 1
            except Exception as exc:  # noqa: BLE001 - any provider fault becomes a finite code
                if isinstance(exc, CollectionFailure):
                    failure = exc
                else:
                    # A fault outside the expected vocabulary is a defect worth finding.
                    log.warning("Unexpected collection error: %s", describe_failure(exc))
                    failure = CollectionFailure("collection_failed")
                if probe is None and failure.code in CollectionFailure.REFUSED:
                    note_refusal(self.store, leased["spec"]["id"], failure.code, self._now())
                again_at = retry_at
                if failure.wait_seconds:
                    if not known:
                        pause(self.store, asked, self._now() + failure.wait_seconds)
                        # A limit is not about the flights that met it, which keep their
                        # place: due again with the ones priced before them, they could meet
                        # the limit every time. If they do so twice in a row, their own search
                        # may be what brings the limit, and chance decides whether the others
                        # go first. Any fixed order can fall into step with a limit and leave
                        # a flight out for good.
                        met_before = target.data.get("last_error") == failure.code
                        gives_way = met_before and random.choice((False, True))
                    again_at = retry_at if gives_way else target.due
                current = self.store.get(target.key)
                passed_on = source == SKIPLAGGED and left_to_google(target.data, failure)
                if current and current.data.get("lease_token") == token:
                    # A conflict means another worker already settled this lease.
                    with suppress(Conflict):
                        self.store.commit(
                            [self._pass_on(current, target.due)]
                            if passed_on
                            else self.failed(current, subscribers, failure, token, again_at)
                        )
                if passed_on:
                    counts["skipped"] += 1
                else:
                    counts["failed"] += 1
                    codes[failure.code] = codes.get(failure.code, 0) + 1
                # The source has just turned this worker away, or does not answer: due
                # flights wait for the next run instead of asking it again straight away.
                over = over or failure.code in asked.ends_run
            else:
                if counts["collected"] == 1:
                    price_recorded(self.store, held, probe)
            if probe:
                # Return to delivery immediately, even on a timeout or a good price.
                break
        return CollectionBatch(counts, tuple(event_ids), codes, outage_probe=probe is not None)

    def _pass_on(self, target: Document, due: int) -> Document:
        """Leave a flight Skiplagged has no price for to Google, whose part of the run comes
        next. Nothing has failed: the flight has yet to be checked, and keeps its place."""
        data = {
            **target.data,
            ASK_AGAIN_AT: self._now() + ASK_AGAIN_SECONDS,
            "lease_token": None,
            "lease_until": 0,
        }
        return target.update(data, due=due)

    def _due(
        self, due_by: int | None, limit: int, mine: Callable[[Document], bool]
    ) -> Iterator[Document]:
        """Due flights of one source, oldest first, or all of its flights without a time.
        The others neither count nor block."""
        cursor, left = None, limit
        while left:
            page = self.store.page(COLLECTING, due_by, limit=limit, cursor=cursor)
            for flight in filter(mine, page.items):
                yield flight
                left -= 1
                if not left:
                    return
            cursor = page.cursor
            if cursor is None:
                return

    def _by_search(
        self, due_by: int, shared_until: int, limit: int, mine: Callable[[Document], bool]
    ) -> Iterator[Document]:
        """Skiplagged's flights for up to ``limit`` searches: the due ones, oldest first,
        each with the others that have its search and are due by ``shared_until``."""
        if next(self._due(due_by, limit, mine), None) is None:
            return  # Most runs. The flights that are not due need no reading then.
        searches: dict[Search, list[Document]] = {}
        for flight in self._due(shared_until, 1000, mine):
            searches.setdefault(search_of(flight.data["spec"]), []).append(flight)
        due = (flights for flights in searches.values() if flights[0].due <= due_by)
        for flights in islice(due, limit):
            yield from flights

    def process_events(self, limit: int = 100) -> int:
        return self.process_event_batch(limit).processed

    def process_event_batch(
        self, limit: int = 100, *, event_ids: tuple[str, ...] = ()
    ) -> EventBatch:
        processed, delivery_ids = 0, []
        candidates = {d.key: d for d in self.store.page("events_pending", limit=limit).items}
        for identifier in event_ids:
            doc = self.store.get("event:" + identifier)
            if doc and doc.partition == "events_pending":
                candidates[doc.key] = doc
        examined = 0
        for candidate in candidates.values():
            event = self.store.get(candidate.key)
            if not event or event.partition != "events_pending":
                continue
            if examined >= limit:
                break
            examined += 1
            observation, sequence = event.data["observation"], event.data["sequence"]
            complete = True
            for monitor in self._active_subscribers(observation["target_id"]):
                data = monitor.data
                if data["last_sequence"] >= sequence:
                    continue
                if data["last_sequence"] + 1 != sequence:
                    complete = False  # An earlier event must be consumed first.
                    continue
                note = observation.get("fare_note")
                rules = _prices_so_far(data, note)
                state, reason = evaluate(
                    AlertPolicy(**data["policy"]), rules, observation["amount_minor"]
                )
                if not rules:
                    state["since"] = observation["observed_at"]
                endpoint = (
                    self.store.get("webhook:" + data["webhook_id"])
                    if data.get("webhook_id")
                    else None
                )
                destination_ready = data.get("webhook_id") is None or bool(
                    endpoint
                    and endpoint.data["tenant"] == data["tenant"]
                    and endpoint.data["status"] == "active"
                )
                # A price with a note may be for a ticket the link leaves out. It is shown,
                # and nobody is alerted about a ticket they did not ask for.
                queue_alert = bool(
                    reason
                    and note is None
                    and destination_ready
                    and not self.notifications_muted(data)
                )
                if reason and not queue_alert:
                    # Nobody was told, so the next alert is still measured from before.
                    state["last_alert_minor"] = alert_baseline(rules, observation["amount_minor"])
                    state["high_minor"] = recent_high(rules, observation["amount_minor"])
                writes = [
                    monitor.update(
                        {
                            **data,
                            **_remember(data, note, state),
                            "last_sequence": sequence,
                            "status": "active",
                        }
                    )
                ]
                if queue_alert:
                    delivery_id = _digest(event.data["id"] + ":" + data["id"])
                    target = self.store.get("target:" + data["target_id"])
                    assert target is not None
                    spec = observation.get("observed_offer") or target.data["spec"]
                    payload = {
                        "itinerary": {k: spec[k] for k in ("segments", "adults", "cabin", "url")},
                        "id": delivery_id,
                        "event_id": event.data["id"],
                        "tenant": data["tenant"],
                        "monitor_id": data["id"],
                        "reason": reason,
                        "observation": observation,
                        # The monitor's own state before this observation.
                        "previous": {
                            "price_minor": rules.get("price_minor"),
                            "low_minor": rules.get("low_minor"),
                            "high_minor": recent_high(rules, observation["amount_minor"])
                            if rules
                            else None,
                        },
                        "status": "pending",
                        "attempts": 0,
                        "sequence": sequence,
                        "predecessor": data.get("delivery_tail"),
                        "predecessor_sequence": data.get("delivery_tail_sequence", 0),
                        "notification_epoch": data.get("notification_epoch", 0),
                        "tenant_epoch": self.tenant_notification_epoch(data["tenant"]),
                    }
                    if endpoint:
                        payload.update(
                            webhook_id=endpoint.data["id"],
                            webhook_generation=endpoint.data["generation"],
                        )
                        writes.append(endpoint.update(endpoint.data))
                    due, settled = observation["observed_at"], {}
                    predecessor = (
                        self.store.get("delivery:" + data["delivery_tail"])
                        if data.get("delivery_tail")
                        else None
                    )
                    if predecessor and predecessor.data["status"] not in ("sent", "suppressed"):
                        try:
                            self.outbox.release(predecessor)
                        except Conflict:
                            complete = False
                            continue
                        predecessor = self.store.get(predecessor.key)
                    waiting = predecessor is not None and predecessor.data["status"] not in (
                        "sent",
                        "suppressed",
                    )
                    if waiting and predecessor and self.outbox.replaceable(predecessor):
                        # Telegram is not answering. One alert keeps trying: the newest.
                        waiting = False
                        writes.extend(self.outbox.settle(predecessor, "suppressed"))
                        settled = {"delivery_sequence": predecessor.data["sequence"]}
                        payload["attempts"], due = predecessor.data["attempts"], predecessor.due
                    if waiting and predecessor:
                        writes.append(
                            predecessor.update({**predecessor.data, "successor": delivery_id})
                        )
                    writes.extend(
                        [
                            Document(
                                "delivery:" + delivery_id,
                                "deliveries_waiting" if waiting else "deliveries_pending",
                                payload,
                                due=due,
                            ),
                            Document(
                                "delivery-index:" + delivery_id,
                                "deliveries:" + data["tenant"],
                                {"id": delivery_id},
                                due=observation["observed_at"],
                            ),
                        ]
                    )
                    writes[0] = writes[0].update(
                        {
                            **writes[0].data,
                            **settled,
                            "delivery_tail": delivery_id,
                            "delivery_tail_sequence": sequence,
                        }
                    )
                try:
                    self.store.commit(writes)
                    if queue_alert:
                        delivery_ids.append(delivery_id)
                except Conflict:
                    complete = False
            if complete:
                try:
                    self.store.commit(
                        [
                            event.update(
                                event.data,
                                partition="events_processed",
                                expires_at=self._now() + 7 * 86400,
                            )
                        ]
                    )
                    processed += 1
                except Conflict:
                    pass
        return EventBatch(processed, tuple(delivery_ids))

    def list_deliveries(self, tenant: str) -> list[dict]:
        return self.outbox.list(tenant)

    def deliver_due(self, sink: DeliverySink, limit: int = 100) -> int:
        return self.outbox.deliver(sink, limit).sent

    def retry_delivery(self, tenant: str, delivery_id: str) -> dict:
        return self.outbox.retry(tenant, delivery_id)

    @staticmethod
    def _delivery_missing() -> None:
        raise NotFound("Delivery not found")

    def retry_collection(self, tenant: str, monitor_id: str) -> dict:
        monitor = self._monitor(tenant, monitor_id)
        target = self.store.get("target:" + monitor.data["target_id"])
        assert target is not None
        if target.partition != BLOCKED:
            raise ValueError("Only blocked collection can be retried")
        self.store.commit(
            [
                target.update(
                    {**target.data, "last_error": None, "link_refusal": None, "failures": 0},
                    partition=COLLECTING,
                    due=self._now(),
                )
            ]
        )
        return self.get_monitor(tenant, monitor_id)

    def history_page(
        self, tenant: str, monitor_id: str, limit: int = 100, cursor: str | None = None
    ) -> dict:
        monitor = self._monitor(tenant, monitor_id).data
        page = self.store.page(
            "history:" + monitor["target_id"], limit=limit, cursor=cursor, reverse=True
        )
        target = self.store.get("target:" + monitor["target_id"])
        assert target is not None
        lasts = {"lasts_seconds": _interval(monitor, target.data)}
        return {"items": [{**d.data, **lasts} for d in page.items], "next_cursor": page.cursor}

    def alerts_page(self, tenant: str, limit: int = 100, cursor: str | None = None) -> dict:
        self._tenant(tenant)
        page = self.store.page("deliveries:" + tenant, limit=limit, cursor=cursor, reverse=True)
        items = [self.store.get("delivery:" + d.data["id"]) for d in page.items]
        return {
            "items": [d.data for d in items if d and d.data["tenant"] == tenant],
            "next_cursor": page.cursor,
        }

    def preferences(self, tenant: str) -> dict:
        self._tenant(tenant)
        doc = self.store.get("tenant:" + tenant)
        return stored_preferences(doc.data.get("preferences") if doc else None).model_dump()

    def set_preferences(
        self,
        tenant: str,
        muted: bool | None = None,
        muted_routes: list[str] | None = None,
        **updates,
    ) -> dict:
        self._tenant(tenant)
        # Preserve omitted fields, including when an older MCP client only edits muting.
        if muted is not None:
            updates["muted"] = muted
        if muted_routes is not None:
            updates["muted_routes"] = muted_routes
        for _ in range(5):
            doc = self.store.get("tenant:" + tenant) or Document(
                "tenant:" + tenant, "tenants", {"monitors": 0}
            )
            current = stored_preferences(doc.data.get("preferences"))
            preferences = merge_preferences(current.model_dump(), updates)
            if current == preferences:
                return preferences.model_dump()
            muting_changed = (
                current.muted != preferences.muted
                or current.muted_routes != preferences.muted_routes
            )
            # Presentation edits keep queued alerts valid. Muting revisions fence
            # pending delivery so alerts do not reappear after later unmuting.
            data = {
                **doc.data,
                "preferences": preferences.model_dump(),
                "notification_epoch": doc.data.get("notification_epoch", 0) + int(muting_changed),
            }
            try:
                self.store.commit([doc.update(data)])
                return preferences.model_dump()
            except Conflict:
                continue
        raise Conflict("Concurrent settings update; please retry")

    def notifications_muted(self, monitor: dict) -> bool:
        preferences = self.preferences(monitor["tenant"])
        target = self.store.get("target:" + monitor["target_id"])
        assert target is not None
        legs = target.data["spec"]["segments"][0]["legs"]
        route = legs[0]["origin"] + "-" + legs[-1]["destination"]
        return bool(preferences["muted"] or route in preferences["muted_routes"])

    def tenant_notification_epoch(self, tenant: str) -> int:
        doc = self.store.get("tenant:" + tenant)
        return doc.data.get("notification_epoch", 0) if doc else 0

    def set_policy(self, tenant: str, monitor_id: str, policy: AlertPolicy) -> dict:
        monitor = self._monitor(tenant, monitor_id)
        if monitor.data["status"] in ("cancelled", "expired"):
            raise ValueError("Cannot change a terminal monitor")
        self.store.commit([monitor.update({**monitor.data, "policy": asdict(policy)})])
        return self.get_monitor(tenant, monitor_id)

    def monitors_page(self, tenant: str, limit: int = 100, cursor: str | None = None) -> dict:
        self._tenant(tenant)
        page = self.store.page("monitors:" + tenant, limit=limit, cursor=cursor)
        tenant_doc = self.store.get("tenant:" + tenant)
        resume_at = pauses(self.store)
        return {
            "items": [self._monitor_view(tenant, d.data["id"], resume_at) for d in page.items],
            "next_cursor": page.cursor,
            "active_count": tenant_doc.data.get("monitors", 0) if tenant_doc else 0,
        }
