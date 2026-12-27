"""Durable per-monitor FIFO delivery, independent of collection and API transports."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple

from fareflare.contracts import DeliverySink
from fareflare.failures import describe_failure
from fareflare.store import Conflict, Document

if TYPE_CHECKING:
    from fareflare.service import MonitoringService

log = logging.getLogger(__name__)
# A failed alert is tried again after a minute, then after twice as long each time, up to
# this.
RETRY_SECONDS = 900
# A webhook's receiver gets every event in order, so its queue stops at one it keeps
# refusing until the owner retries it. Telegram is retried for as long as the flight is
# watched, with the newest alert in place of the ones before it.
WEBHOOK_ATTEMPTS = 5


class DeliveryRun(NamedTuple):
    """``handled`` counts the alerts that were tried or dropped, ``sent`` those delivered."""

    handled: int
    sent: int


class DeliveryOutbox:
    def __init__(self, owner: MonitoringService):
        self.owner, self.store, self._now = owner, owner.store, owner._now

    def replaceable(self, delivery: Document) -> bool:
        """Whether a newer alert may take the place of this one: one for Telegram that
        is being retried and that no worker is sending now."""
        data = delivery.data
        if data.get("webhook_id") is not None:
            return False
        sending = data.get("lease_token") is not None and delivery.due > self._now()
        return delivery.partition == "deliveries_pending" and data["attempts"] > 0 and not sending

    def release(self, newest: Document) -> None:
        """Finish a flight's Telegram alerts that wait for one that will never be sent.

        Earlier releases gave an alert up after five tries, and those after it waited for
        its owner to retry it.
        """
        if newest.data.get("webhook_id") is not None:
            return
        head, waiting = newest, []
        while head is not None and head.partition == "deliveries_waiting":
            waiting.append(head)
            head = self.store.get("delivery:" + (head.data.get("predecessor") or ""))
        if head is None or head.data["status"] == "pending":
            return
        given_up = [head] if head.data["status"] == "dead_letter" else []
        # Newest last: if this stops halfway, the next alert finds the rest again.
        for alert in [*given_up, *reversed(waiting)]:
            self.store.commit(self.settle(alert, "suppressed"))

    def settle(self, delivery: Document, status: str) -> list[Document]:
        """The writes that finish an alert: it is kept as history for a year."""
        expires = self._now() + 365 * 86400
        writes = [
            delivery.update(
                {**delivery.data, "status": status, "lease_token": None},
                partition="deliveries_done",
                expires_at=expires,
            )
        ]
        index = self.store.get("delivery-index:" + delivery.data["id"])
        if index:
            writes.append(index.update(index.data, expires_at=expires))
        return writes

    def _complete(self, current: Document, payload: dict, status: str) -> None:
        for _ in range(5):
            # Event fan-out can append a successor while the network send runs.
            # Retry persistence only; never send the external message again here.
            attempts, now = payload["attempts"], self._now()
            current_data = {**current.data, "attempts": attempts}
            retry_at = now + min(30 * 2 ** min(attempts, 10), RETRY_SECONDS)
            successor = (
                self.store.get("delivery:" + current.data["successor"])
                if current.data.get("successor")
                else None
            )
            if successor and successor.partition != "deliveries_waiting":
                successor = None
            # A newer alert is waiting, so it takes over the retries of this one.
            replaced = (
                status == "pending"
                and successor is not None
                and current.data.get("webhook_id") is None
            )
            if replaced or status in ("sent", "suppressed"):
                writes = self.settle(
                    current.update(current_data), "suppressed" if replaced else status
                )
                monitor = self.owner._monitor(payload["tenant"], payload["monitor_id"])
                writes.append(
                    monitor.update(
                        {
                            **monitor.data,
                            "delivery_sequence": max(
                                payload["sequence"], monitor.data.get("delivery_sequence", 0)
                            ),
                        }
                    )
                )
                if successor:
                    writes.append(
                        successor.update(
                            {**successor.data, "attempts": attempts}
                            if replaced
                            else successor.data,
                            partition="deliveries_pending",
                            due=retry_at if replaced else now,
                        )
                    )
            else:
                writes = [
                    current.update(
                        {**current_data, "status": status, "lease_token": None},
                        partition="deliveries_pending"
                        if status == "pending"
                        else "deliveries_done",
                        due=retry_at,
                    )
                ]
            try:
                self.store.commit(writes)
                return
            except Conflict:
                latest = self.store.get(current.key)
                if (
                    not latest
                    or latest.partition != "deliveries_pending"
                    or latest.data.get("lease_token") != current.data.get("lease_token")
                ):
                    return
                current = latest
        raise Conflict("Delivery acknowledgment contention; the durable lease will recover it")

    def list(self, tenant: str) -> list[dict]:
        self.owner._tenant(tenant)
        items = [
            self.store.get("delivery:" + d.data["id"])
            for d in self.store.page("deliveries:" + tenant, limit=1000).items
        ]
        return [d.data for d in items if d and d.data["tenant"] == tenant]

    def deliver(
        self,
        sink: DeliverySink | None,
        limit: int = 100,
        *,
        force_suppress: bool = False,
        delivery_ids: tuple[str, ...] = (),
        should_continue: Callable[[], bool] | None = None,
    ) -> DeliveryRun:
        sent = 0
        candidates = {
            d.key: d for d in self.store.page("deliveries_pending", self._now(), limit=limit).items
        }
        # Strong direct reads avoid waiting for GSI propagation after event fan-out.
        for identifier in delivery_ids:
            doc = self.store.get("delivery:" + identifier)
            if doc and doc.partition == "deliveries_pending" and doc.due <= self._now():
                candidates[doc.key] = doc
        examined = blocked = 0
        # One slow webhook must not hold up everyone's Telegram messages.
        for candidate in sorted(
            candidates.values(), key=lambda d: d.data.get("webhook_id") is not None
        ):
            if should_continue is not None and not should_continue():
                break
            delivery = self.store.get(candidate.key)
            if (
                not delivery
                or delivery.partition != "deliveries_pending"
                or delivery.due > self._now()
            ):
                continue
            if examined >= limit:
                break
            examined += 1
            monitor = self.owner._monitor(delivery.data["tenant"], delivery.data["monitor_id"])
            predecessor = delivery.data.get("predecessor")
            if predecessor:
                previous = self.store.get("delivery:" + predecessor)
                retired = previous is None and monitor.data.get(
                    "delivery_sequence", 0
                ) >= delivery.data.get("predecessor_sequence", 1)
                if not retired and (
                    not previous or previous.data["status"] not in ("sent", "suppressed")
                ):
                    blocked += 1
                    continue  # A failed or leased head blocks this monitor, never another tenant.
            if (
                force_suppress
                or monitor.data["status"] in ("paused", "cancelled", "expired")
                or delivery.data.get("notification_epoch", 0)
                != monitor.data.get("notification_epoch", 0)
                or delivery.data.get("tenant_epoch", 0)
                != self.owner.tenant_notification_epoch(delivery.data["tenant"])
                or self.owner.notifications_muted(monitor.data)
                or not self.owner.webhooks.accepts(delivery.data)
            ):
                self._complete(delivery, {**delivery.data, "status": "suppressed"}, "suppressed")
                sent += int(force_suppress)
                continue
            token = uuid.uuid4().hex
            try:
                self.store.commit(
                    [delivery.update({**delivery.data, "lease_token": token}, due=self._now() + 60)]
                )
            except Conflict:
                continue
            try:
                ok = sink.send(delivery.data) if sink else False
            except Exception as error:  # noqa: BLE001 - a sink is a plugin; the alert is retried
                log.warning("Alert delivery raised: %s", describe_failure(error))
                ok = False
            current = self.store.get(delivery.key)
            if not current or current.data.get("lease_token") != token:
                continue
            attempts = current.data["attempts"] + 1
            if ok is None:
                status = "suppressed"
            elif ok:
                status = "sent"
            elif delivery.data.get("webhook_id") is not None and attempts >= WEBHOOK_ATTEMPTS:
                status = "dead_letter"
            else:
                status = "pending"
            payload = {**current.data, "attempts": attempts, "status": status, "lease_token": None}
            self._complete(current, payload, status)
            sent += int(bool(ok))
        return DeliveryRun(examined - blocked, sent)

    def retry(self, tenant: str, delivery_id: str) -> dict:
        self.owner._tenant(tenant)
        delivery = self.store.get("delivery:" + delivery_id)
        if not delivery or delivery.data["tenant"] != tenant:
            from fareflare.service import NotFound

            raise NotFound("Delivery not found")
        if delivery.data["status"] != "dead_letter":
            raise ValueError("Only dead-letter deliveries can be requeued")
        data = {**delivery.data, "status": "pending", "attempts": 0}
        self.store.commit([delivery.update(data, partition="deliveries_pending", due=self._now())])
        return data
